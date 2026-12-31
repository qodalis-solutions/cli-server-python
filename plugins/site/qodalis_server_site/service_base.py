"""The base of the site service: the caller, the options, the shared plumbing (permissions, locks, audit, routing table),
the info endpoints and the sites.  The rest of the service is in mixins (``service_pages``, ``service_publish``,
``service_menus_forms``, ``service_media``) that :class:`qodalis_server_site.service.SiteService` combines.

Method names are the Node plugin's (``service.ts``) in snake_case; private ones keep a leading underscore.  Results are
dicts with the API's camelCase keys."""

from __future__ import annotations

import asyncio
import contextvars
import copy
import re
from urllib.parse import urlsplit
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Awaitable, Callable, Optional, Sequence, Union

from . import inputs as v
from ._compat import SITE_DATA_CHANGED_EVENT

from .block_packs import SiteBlockPacks
from .bundle import canonical_json
from .data import SiteData, SiteDataOptions, explorer_of, sources_of
from .documents import load_catalog
from .theme_blocks import catalog_for
from .engine import ENGINE, default_theme, engine_version, template_document
from .media_type import MEDIA_TYPES
from .model import (
    LIMITS, RESERVED_PREFIX_SEGMENTS, RESERVED_ROOT_SLUGS, RevisionConflictError, SiteError, SitePermissions, Record, iso_now, join_path,
    new_id, snapshot_of,
)
from .site_scripts import script_summary
from .tree import block_types_of, parse_source
from .store import SiteStore
from .theme import validate_theme
from .theme_apply import keep_site_own, tokens_of
from .theme_store import SiteThemeStore
from .themes import BASE_THEME_ID, SiteThemes, SiteThemesOptions
from .documents import validate_chrome

Json = dict[str, Any]

#: The staged change of the request being served (see :meth:`SiteServiceBase.staged`): ``{"audits": [...], "undo": [...]}``.
_STAGE: "contextvars.ContextVar[Optional[Json]]" = contextvars.ContextVar("qd_site_stage", default=None)

ROUTING_TTL_SECONDS = 5.0
ADMIN_FIELDS = ("pathPrefix", "hosts", "baseUrl", "isolateHost", "indexable", "dataCollections", "mediaFolder")
DESIGN_FIELDS = ("name", "language", "title", "description", "logoMediaId", "faviconMediaId", "headerMenuId",
                 "footerMenuId", "footerText", "theme", "header", "footer")
#: FROZEN (never rename): the prefix of the hash that identifies a visitor's address in stored submissions; a changed
#: byte makes every stored hash unmatched.
SITE_IP_HASH_PREFIX = "qd-site:"
#: At most 32 characters: the column of the id is 32 wide on every database. (A collection id may be longer, which is why a
#: data set's id is the shorter.)
DATASET_ID = re.compile(r"[a-z0-9][a-z0-9-]{0,31}", re.ASCII)
COLLECTION_ID = re.compile(r"[a-z][a-z0-9-]{0,31}/[a-z0-9][a-z0-9-]{0,63}", re.ASCII)
#: The id of a block pack (the engine's).
_PACK_ID = re.compile(r"[a-z][a-z0-9-]{1,39}", re.ASCII)
PREFIX_PATTERN = re.compile(r"(/[a-z0-9][a-z0-9-]{0,62}){1,3}", re.ASCII)
HOST_PATTERN = re.compile(r"[a-z0-9]([a-z0-9-]*[a-z0-9])?(\.[a-z0-9]([a-z0-9-]*[a-z0-9])?)*", re.ASCII)
BUILD_PATH = re.compile(r"/[A-Za-z0-9._~/-]*", re.ASCII)
#: A file a theme or a block pack brought, as built: ``/assets/theme.<hash>.<ext>`` or ``/assets/pack.<id>.<hash>.<ext>`` (the hash is the first 20 hex characters
#: of its SHA-256), or a script file of the site's own (``/assets/site.<hash>.js``: the engine's forms and consent files, later the owner's scripts).
THEME_ASSET = re.compile(r"/assets/(?:(?:theme|pack\.[a-z][a-z0-9-]{1,39})\.[0-9a-f]{20}\.(js|css|png|jpg|jpeg|webp|gif|avif|svg|woff2)|site\.[0-9a-f]{20}\.(js))", re.ASCII)
ASSET_TYPES = {"js": "text/javascript", "css": "text/css", "png": "image/png", "jpg": "image/jpeg", "jpeg": "image/jpeg", "webp": "image/webp",
               "gif": "image/gif", "avif": "image/avif", "svg": "image/svg+xml", "woff2": "font/woff2"}
BUILD_TYPES = tuple(dict.fromkeys(("text/html", "text/css", "application/xml", "text/plain", *ASSET_TYPES.values())))
_BINARY_TYPE = re.compile(r"(?:image/(?:png|jpeg|webp|gif|avif)|font/woff2)", re.ASCII)


def is_binary_type(content_type: str) -> bool:
    """Built files that hold bytes, not text: sent and stored as base64."""
    return _BINARY_TYPE.fullmatch(content_type) is not None
BLOCK_ID = re.compile(r"[A-Za-z0-9_-]{1,32}", re.ASCII)
ID_PATTERN = re.compile(r"[A-Za-z0-9_-]{1,64}", re.ASCII)
FIELD_NAME = re.compile(r"[a-z][a-z0-9_]{0,39}", re.ASCII)
_JS_WS = v.JS_WS
RESERVED_FIELD_NAMES = ("website", "_page", "_block", "_consent")
FIELD_TYPES = ("text", "email", "tel", "url", "number", "date", "textarea", "select", "checkbox")
MAX_ACTOR_LENGTH = 200


@dataclass
class SiteCaller:
    """Who makes a request: the signed-in user (protected servers), or an open server's anonymous caller who may do
    everything."""

    name: Optional[str] = None
    user_id: Optional[str] = None
    signed_in: bool = False
    #: ``can(permission) -> bool``.
    can: Callable[[str], bool] = lambda permission: True
    #: The client's address, for the form rate limit (hashed before it is stored).
    ip: Optional[str] = None
    #: The caller as the data explorer service knows them (``can_query``): data sets are written and tested only on
    #: sources this caller may query.  ``None``: the system.
    explorer: Any = None


def explorer_caller(user_id: Optional[str], user_name: Optional[str], has_permission: Optional[Callable[[str], bool]],
                    remote_address: Optional[str] = None) -> Any:
    """The caller as the data explorer service knows them, from the signed-in account (what ``can_query`` judges)."""
    from qodalis_server_abstractions import DataExplorerCaller
    return DataExplorerCaller(user_id=user_id, user_name=user_name, remote_address=remote_address,
                              has_permission=has_permission)


def change_of(event: str) -> Json:
    """The kind and action of a ``site:changed`` event from the name of an audit entry: ``site.<kind>.<action>`` is kind
    ``<kind>``, action ``<action>`` (``site.page.update``: page, update); ``site.<action>`` (``site.publish``) is kind ``site``,
    action ``<action>``.  Anything else: kind ``site``, the whole name as the action."""
    parts = event.split(".")
    if parts[0] != "site" or len(parts) < 2:
        return {"kind": "site", "action": event}
    if len(parts) == 2:
        return {"kind": "site", "action": parts[1]}
    return {"kind": parts[1], "action": ".".join(parts[2:])}


def item_address(path: str) -> str:
    """The address pattern of an item page named ``path`` in the tree: its parent's path and ``[key]`` (``/blog/post`` is
    ``/blog/[key]``, ``/post`` is ``/[key]``)."""
    return f"{path[:path.rfind('/')]}/[key]"


def single_statement(query: str) -> str:
    """A data set's query is one statement: one trailing ``;`` is cut, any other ``;`` is refused (400, field ``query``), also
    inside a string literal (the rule is textual, so the three servers agree)."""
    text = query.strip(_JS_WS)
    if text.endswith(";"):
        text = text[:-1]
    if ";" in text:
        raise SiteError("a data set query is one statement: no semicolons (not even inside a text)", 400, "query")
    if not text:
        raise SiteError("query is required", 400, "query")
    return text


#: The caller of code (jobs, startup): may do everything.
SYSTEM_CALLER = SiteCaller()


def not_found_with_list(what: str, given: str, label: str, items: Optional[list]) -> str:
    """The message of an unknown site (or form): ``<what> not found: <given>; <label>: name (id), ...`` for a caller who may read them (sorted by name, ordinal, ties
    by id; at most 10, then ``, …``; an entry without a name is its id alone), ``...; there are no <label>`` when there is none, and only ``<what> not found: <given>``
    when ``items`` is ``None`` (the caller may not read them: nothing is said about what exists)."""
    if items is None:
        return f"{what} not found: {given}"
    if not items:
        return f"{what} not found: {given}; there are no {label}"
    ordered = sorted(items, key=lambda i: (_ordinal(i.get("name") or ""), _ordinal(i["id"])))
    shown = ", ".join(f"{i['name']} ({i['id']})" if i.get("name") else i["id"] for i in ordered[:10])
    return f"{what} not found: {given}; {label}: {shown}{', …' if len(items) > 10 else ''}"


def _ordinal(text: str) -> list[int]:
    """A sort key that compares UTF-16 code units, like the other servers (Python compares code points)."""
    units = text.encode("utf-16-be")
    return [int.from_bytes(units[i:i + 2], "big") for i in range(0, len(units), 2)]


@dataclass
class SiteServiceOptions:
    store: SiteStore
    #: ``() -> the file service of the filesystem plugin (``filesystem.files``) or None``, looked up on every use: the media of a site are files of Files.
    files: Optional[Callable[[], Any]] = None
    version: str = "0.0.0"
    #: ``client``: this server does not render (the Console builds and uploads).  Python only supports ``client``.
    render: str = "client"
    max_upload_mb: float = 10
    cache_seconds: int = 60
    submissions_per_hour: int = 10
    #: Most posts one form takes per hour in total (None: the built-in default of ``service_media.py``).
    submissions_per_form_per_hour: Optional[int] = None
    keep_versions: int = 20
    #: Setting ``dataMaxRows`` (default 1000, at most 5000): rows fetched of a collection.
    data_max_rows: int = 1000
    #: Setting ``dataCacheSeconds`` (default 30; 0: no cache).
    data_cache_seconds: float = 30
    #: The plugin services (``IQdPluginServices``): where ``site.sources:<id>`` and ``data-explorer`` are looked up, on every use.
    services: Any = None
    #: ``() -> [site data source]``, the sources other plugins share; default: the ones of ``services``.
    sources: Optional[Callable[[], list]] = None
    #: ``() -> the data explorer service or None``; default: the one of ``services``.
    explorer: Optional[Callable[[], Any]] = None
    #: ``async (entry: dict) -> None``; entry: ``{event, username, actor, target, details, properties}``.
    audit: Optional[Callable[[dict], Awaitable[None]]] = None
    #: ``async (event, properties) -> None``, called after every change (an audited action).
    changed: Optional[Callable[[str, dict], Union[None, Awaitable[None]]]] = None
    #: ``async (type, data[, chain]) -> None``: publishes the site's events (``site:published``, ``site:form-submitted``, ...); ``chain`` (``{hops,
    #: correlationId?}``) is passed only for what a step of a flow caused, so the flows plugin's loop guard works.
    publish_event: Optional[Callable[..., Union[None, Awaitable[None]]]] = None
    #: The flows plugin's service when it is mounted (``disable_scope``): flows scoped to a site are disabled when the site is deleted.
    flows: Optional[Callable[[], Any]] = None
    #: The tasks plugin's service when it is mounted (``get_members``, ``set_members``): a recipe that makes tasks adds its flow to the project's members.
    tasks: Optional[Callable[[], Any]] = None
    #: Presses of an action per visitor address per hour when the action sets none (default 10) and per site (default 1,000).
    actions_per_visitor_per_hour: Optional[int] = None
    actions_per_site_per_hour: Optional[int] = None
    #: ``() -> notifications service or None`` (holders of site:forms are told about new submissions).
    notifications: Optional[Callable[[], Any]] = None
    now: Optional[Callable[[], datetime]] = None
    logger: Any = None
    #: Setting ``themeScripts``: whether the scripts of installed themes run on the sites: ``allow`` (default), ``official`` (only bundled and Plugin store
    #: themes) or ``deny``.  A function is read on every use.
    theme_scripts: Union[str, Callable[[], str]] = "allow"
    #: Where the packed bundled themes are (``<id>-<version>.zip``, made by ``scripts/pack_themes.py``); ``None``: the folder inside the package; ``False``: none.
    bundled_themes_dir: Union[str, bool, None] = None
    #: Setting ``disabledBlockPacks``: ``() -> [pack id]`` read on every use and ``async (ids) -> None`` to save a change; without them the switches are kept in memory.
    block_packs_disabled: Optional[Callable[[], list]] = None
    block_packs_save: Optional[Callable[[list], Awaitable[None]]] = None
    #: The seam of the plugin capabilities: ``(plugin id) -> list of what it declared`` or ``None`` for a plugin the server did not load.  Absent: every plugin may
    #: register a pack (the capabilities are checked by a later step).
    capabilities_of: Optional[Callable[[str], Optional[list]]] = None
    #: ``() -> the Plugin store client the admin plugin shares (the service plugin-store) or None``, looked up on every use; default: the one of ``services``.  Without it
    #: (no admin plugin, or no store configured) every store route answers 503 ``store_unavailable``.
    plugin_store: Optional[Callable[[], Any]] = None
    #: Whether this process runs the background work (the check of the trust the Plugin store gave runs on a timer only then).
    background: bool = True


def actor_name(caller: SiteCaller) -> Optional[str]:
    return caller.name[:MAX_ACTOR_LENGTH] if caller.name else None


class SiteServiceBase:
    def __init__(self, options: SiteServiceOptions) -> None:
        self.options = options
        self.store = options.store
        self._now = options.now or (lambda: datetime.now(timezone.utc))
        services = options.services
        self.data = SiteData(SiteDataOptions(
            store=options.store, sources=options.sources or sources_of(services), explorer=options.explorer or explorer_of(services),
            max_rows=lambda: self.data_max_rows, cache_seconds=lambda: self.data_cache_seconds,
            now=lambda: self._now().timestamp() * 1000, warn=self._warn))
        self.themes = SiteThemes(SiteThemesOptions(
            store=options.store, require=self.require, audit=self.audit, locked=self.locked, now=self.iso, scripts=self.theme_scripts_mode,
            prefix="/api/v1/qd/site", reserved_segments=self._server_segments, emit=self._emit_theme_event, has_pack=lambda i: self.blocks.registered(i),
            update_of=lambda t: self.theme_store.peek_update(t), on_start=self._start_theme_trust_check))
        #: Themes from the Plugin store: browse, install, update, and the check of the trust the store gave.
        self.theme_store = SiteThemeStore(api=self._plugin_store, themes=self.themes, now=self.iso, warn=self._warn, system=SYSTEM_CALLER, prefix="/api/v1/qd/site")
        #: Blocks that other plugins add (``site.blocks``): ``register(pack, plugin)`` and ``unregister(id)``.
        self.blocks = SiteBlockPacks(
            now=self.iso, warn=self._warn, has_theme=lambda i: i in self.themes.known_ids, capabilities_of=options.capabilities_of,
            disabled=options.block_packs_disabled, save_disabled=options.block_packs_save)
        self.blocks.origin_allowed = self._origin_allowed
        self._routing: Optional[tuple[float, list[Record]]] = None
        #: ``(when, {host: siteId})`` of the sites that keep the Console off their hosts (``isolateHost``); see :meth:`isolated_hosts`.
        self._isolated: Optional[tuple[float, dict[str, str]]] = None
        #: The last table a read of the store returned (kept when a later read fails, also after ``invalidate_routing``); ``None`` until one was read.
        self._isolated_good: Optional[dict[str, str]] = None
        #: Monotonic time before which a failed read is not tried again; whether a read is failing now; the plugin's report of it (``message`` or ``None`` for ok).
        self._isolated_retry_at = 0.0
        self._isolated_failing = False
        self.on_isolation_health: Optional[Any] = None
        self._locks: dict[str, list] = {}  # key -> [lock, holders and waiters]
        self._background_events: set = set()
        #: What is behind the work being done: ``{hops, correlationId?, cause: 'flow'}`` for a step of a flow (``with_flow``), or ``None``.
        self._cause: "contextvars.ContextVar[Optional[Json]]" = contextvars.ContextVar("site_cause", default=None)
        #: ``site:page-not-found`` sampling: ``"<siteId>\n<path>"`` -> when it was last reported (monotonic seconds).
        self._not_found_seen: dict[str, float] = {}
        from .actions import SiteActions

        #: Buttons that start a flow: the actions, their recipes, the public press and its counters.
        self.actions = SiteActions(self)

    # -- plumbing

    async def _origin_allowed(self, origin: str) -> bool:
        """Whether a page of this origin is served by a site on its own host name: a plugin's public route sends CORS headers to exactly those (``site.blocks.origin_allowed``)."""
        try:
            host = (urlsplit(origin).hostname or "").lower()
            return bool(host) and any(host in (e.get("hosts") or []) for e in await self.routing_table())
        except Exception:  # noqa: BLE001
            return False

    def _plugin_store(self) -> Any:
        """The Plugin store client of the server (the service ``plugin-store`` of the admin plugin), or None."""
        if self.options.plugin_store is not None:
            return self.options.plugin_store()
        services = self.options.services
        try:
            return services.get("plugin-store") if services is not None and callable(getattr(services, "has", None)) and services.has("plugin-store") else None
        except Exception:  # noqa: BLE001
            return None

    def _start_theme_trust_check(self) -> None:
        """The check of store trust: at start (once the bundled themes are in) and every 10 minutes, on a timer (only where this process does the background work)."""
        if self.options.background:
            self.theme_store.start(self.themes.when_ready)

    def stop_theme_trust_check(self) -> None:
        self.theme_store.stop()

    def theme_scripts_mode(self) -> str:
        """The server's ``themeScripts`` policy now: ``allow``, ``official`` or ``deny`` (anything else is ``allow``, the default)."""
        mode = self.options.theme_scripts
        mode = mode() if callable(mode) else mode
        return mode if mode in ("allow", "official", "deny") else "allow"

    def _server_segments(self) -> list[str]:
        """The first path segments the server answers itself (the plugin service ``server.mounts``), looked up on use."""
        services = self.options.services
        try:
            mounts = services.get("server.mounts") if services is not None and callable(getattr(services, "get", None)) else None
            return [str(x) for x in mounts.segments()] if mounts is not None else []
        except Exception:  # noqa: BLE001
            return []

    async def _emit_theme_event(self, event_type: str, data: Json) -> None:
        """Raises an event that is not about one site (``site:theme-installed``); never raises: a failing bus is logged."""
        try:
            if self.options.publish_event:
                result = self.options.publish_event(event_type, data)
                if asyncio.iscoroutine(result):
                    await result
        except Exception as err:  # noqa: BLE001
            self._warn(f"site: publishing the event {event_type} failed: {err}")

    def iso(self) -> str:
        from .model import to_iso
        return to_iso(self._now())  # type: ignore[return-value]

    @property
    def render(self) -> str:
        return self.options.render

    @property
    def max_upload_bytes(self) -> int:
        return round(self.options.max_upload_mb * 1024 * 1024)

    @property
    def cache_seconds(self) -> int:
        return self.options.cache_seconds

    @property
    def data_max_rows(self) -> int:
        return min(LIMITS.MAX_DATA_MAX_ROWS, max(1, round(self.options.data_max_rows)))

    @property
    def data_cache_seconds(self) -> float:
        return max(0, self.options.data_cache_seconds)

    async def _data_changed(self, source: str, collection: Optional[str] = None) -> None:
        """Own writes that change rows: drops this process's cache and tells the other copies (``site:data-changed``)."""
        self.data.invalidate(source, collection)
        try:
            if self.options.publish_event:
                result = self.options.publish_event(SITE_DATA_CHANGED_EVENT,
                                                    {"source": source, **({"collection": collection} if collection else {})})
                if asyncio.iscoroutine(result):
                    await result
        except Exception as err:  # noqa: BLE001
            self._warn(f"site: publishing the event failed: {err}")

    async def emit(self, event_type: str, site: Json, data: Optional[Json] = None) -> None:
        """Raises one of the site's events with ``siteId`` and ``siteName`` (every event carries both, so a flow filters on its site).  Never raises: a
        failing bus is logged.  Callers inside a lock do not await it (``self.emit_later``): a subscriber must not be able to hold the site's lock."""
        try:
            if self.options.publish_event:
                payload = {"siteId": site["id"], "siteName": site["name"], **(data or {})}
                # what a step of a flow raises goes one hop deeper than its run, with the run's correlation id (the flows plugin's loop guard)
                chain = self.event_chain()  # type: ignore[attr-defined]
                result = self.options.publish_event(event_type, payload, chain) if chain else self.options.publish_event(event_type, payload)
                if asyncio.iscoroutine(result):
                    await result
        except Exception as err:  # noqa: BLE001
            self._warn(f"site: publishing the event {event_type} failed: {err}")

    def emit_later(self, event_type: str, site: Json, data: Optional[Json] = None) -> None:
        """:meth:`emit` without waiting for it (for callers that hold a lock)."""
        try:
            task = asyncio.get_running_loop().create_task(self.emit(event_type, site, data))
        except RuntimeError:
            return
        self._background_events.add(task)
        task.add_done_callback(self._background_events.discard)

    @asynccontextmanager
    async def locked(self, key: str):
        """One at a time per key (publishing and address changes of a site), in this process: ``async with self.locked(k):``."""
        entry = self._locks.get(key)
        if entry is None:
            entry = self._locks[key] = [asyncio.Lock(), 0]
        entry[1] += 1
        try:
            async with entry[0]:
                yield
        finally:
            entry[1] -= 1
            if entry[1] == 0 and self._locks.get(key) is entry:
                del self._locks[key]  # the last holder is done: no entry per form and address forever

    def _lock_site(self, site_id: str):
        """The lock of every write that can break a reference of the site's documents (pages, parts, the theme, header and
        footer, menus, media delete, form delete): ``async with self._lock_site(id):``.  In process, not re-entrant."""
        return self.locked(f"pages:{site_id}")

    def invalidate_routing(self) -> None:
        """Forgets the routing table (every write, and the event of another copy)."""
        self._routing = None
        self._isolated = None

    async def isolated_hosts(self) -> dict[str, str]:
        """``{host: siteId}`` of every site with ``isolateHost`` on (live or not), for the gate in front of the whole app.  Cached like the routing table: at most 5
        seconds old (another copy's change shows within that), forgotten at once by every write of this copy (``invalidate_routing``).  When the store fails the last
        known set is kept (never an empty one, which would open the Console on those hosts); with none known yet the answer is empty (the gate does nothing) and the plugin's health entry is failing; a failed read is not tried again for 5 seconds."""
        import time
        now = time.monotonic()
        cached = self._isolated
        if cached and now - cached[0] < ROUTING_TTL_SECONDS:
            return cached[1]
        if now < self._isolated_retry_at:  # a read failed a moment ago: not tried on every request
            return self._isolated_good or {}
        try:
            sites = await self.store.list_sites()
        except Exception as err:  # noqa: BLE001
            self._isolated_retry_at = now + ROUTING_TTL_SECONDS
            if not self._isolated_failing:  # one line per failure window
                self._isolated_failing = True
                self._warn(f"site: reading the isolated hosts failed, the last known table is kept: {err}")
                self._report_isolation(f"the isolated hosts of the sites could not be read: {err}")
            return self._isolated_good or {}
        if self._isolated_failing:
            self._isolated_failing = False
            self._warn("site: reading the isolated hosts works again")
            self._report_isolation(None)
        self._isolated_retry_at = 0.0
        found: dict[str, str] = {}
        for site in sites:
            if site.get("isolateHost"):
                for host in site.get("hosts") or []:
                    found.setdefault(host, site["id"])
        self._isolated_good = found
        self._isolated = (time.monotonic(), found)
        return found

    def _report_isolation(self, message: Optional[str]) -> None:
        report = self.on_isolation_health
        if report is not None:
            try:
                report(message)
            except Exception:  # noqa: BLE001
                pass

    async def routing_table(self) -> list[Record]:
        """The sites that have an active version, at most 5 seconds old."""
        import time
        cached = self._routing
        if cached and time.monotonic() - cached[0] < ROUTING_TTL_SECONDS:
            return cached[1]
        table = await self.store.routing_table()
        self._routing = (time.monotonic(), table)
        return table

    async def staged(self, fn: Callable[[], Awaitable[Any]]) -> Any:
        """Runs a change that writes several things as one: what it audits waits until it succeeds (then goes out in order), and when it raises, what it made
        (parts, forms, media rows and their files, pages) is taken back in reverse order, each undo that fails being logged.  Nested calls join the outer one.
        Nothing is audited for a change that did not happen.  Best effort, not a database transaction: a process that dies midway leaves what it had made."""
        if _STAGE.get() is not None:
            return await fn()
        stage: Json = {"audits": [], "undo": []}
        token = _STAGE.set(stage)
        try:
            result = await fn()
        except BaseException:
            _STAGE.reset(token)
            for undo in reversed(stage["undo"]):
                try:
                    await undo()
                except Exception as err:  # noqa: BLE001
                    self._warn(f"site: taking back a change failed: {err}")
            raise
        _STAGE.reset(token)
        for audit in stage["audits"]:
            await audit()
        return result

    def on_undo(self, undo: Callable[[], Awaitable[Any]]) -> None:
        """What to do to take back a write when the staged change fails (nothing outside one)."""
        stage = _STAGE.get()
        if stage is not None:
            stage["undo"].append(undo)

    async def audit(self, event: str, caller: SiteCaller, target: str, details: str,
                    properties: Optional[Json] = None) -> None:
        stage = _STAGE.get()
        if stage is not None:
            stage["audits"].append(lambda: self._audit_now(event, caller, target, details, properties))
            return
        await self._audit_now(event, caller, target, details, properties)

    async def _audit_now(self, event: str, caller: SiteCaller, target: str, details: str, properties: Optional[Json] = None) -> None:
        properties = properties or {}
        self.invalidate_routing()
        try:
            if self.options.changed:
                result = self.options.changed(event, properties)
                if asyncio.iscoroutine(result):
                    await result
        except Exception as err:  # noqa: BLE001
            self._warn(f"site: change hook failed: {err}")
        if not self.options.audit:
            return
        try:
            username = caller.name or "system"
            await self.options.audit({"event": event, "username": username, "actor": username, "target": target,
                                      "details": details, "properties": properties})
        except Exception as err:  # noqa: BLE001
            self._warn(f"site: audit failed: {err}")

    def _warn(self, message: str) -> None:
        logger = self.options.logger
        if logger is not None:
            logger.warning(message)

    def require(self, caller: SiteCaller, permission: str) -> None:
        if not caller.can(permission):
            raise SiteError(f"forbidden: missing permission {permission}", 403)

    def require_field(self, caller: SiteCaller, permission: str, field_name: str) -> None:
        if not caller.can(permission):
            raise SiteError(f"forbidden: changing {field_name} needs permission {permission}", 403, field_name)

    async def require_site(self, site_id: str) -> Record:
        site = await self.store.get_site(site_id) if ID_PATTERN.fullmatch(site_id or "") else None
        if not site:
            raise SiteError("site not found", 404)
        return site

    async def site_not_found_message(self, given: str, caller: SiteCaller) -> str:
        """The error text of an unknown site for an MCP tool or a command (never for a visitor): names the sites the caller may read, nothing about them without ``site:read``."""
        sites = await self.store.list_sites() if caller.can("site:read") else None
        return not_found_with_list("site", given, "sites", sites)

    async def find_site(self, ref: str) -> Optional[Record]:
        """A site by its id, else by its exact name (a flow names the site it works on); ``None`` when none."""
        if ID_PATTERN.fullmatch(ref or ""):
            by_id = await self.store.get_site(ref)
            if by_id:
                return by_id
        return next((s for s in await self.store.list_sites() if s["name"] == ref), None)

    async def require_page(self, page_id: str) -> tuple[Record, Record]:
        """``(page, site)``."""
        page = await self.store.get_page(page_id) if ID_PATTERN.fullmatch(page_id or "") else None
        if not page:
            raise SiteError("page not found", 404)
        return page, await self.require_site(page["siteId"])

    def paged(self, items: list, query: Any) -> Json:
        p = v.page_params(query)
        return {"items": items[p["skip"]: p["skip"] + p["size"]], "total": len(items)}

    # -- info

    def info(self) -> Json:
        return {"engine": ENGINE, "engineVersion": engine_version(), "render": self.render,
                "maxUploadBytes": self.max_upload_bytes, "mediaTypes": MEDIA_TYPES}

    def catalog(self) -> Json:
        return load_catalog()

    async def catalog_of_site(self, site_id: str) -> Json:
        """``GET /catalog?site=``: the catalogue of a site: the engine's blocks with its theme's block styles, then the theme's own blocks."""
        await self.require_site(site_id)
        return await self._catalog_of(site_id)

    async def _catalog_of(self, site_id: str) -> Json:
        """The catalogue of a site: the engine's blocks with its theme's block styles, then the theme's own blocks and the blocks of the packs of other plugins (each
        with ``pack: {id, name}``, so the palette groups them by plugin)."""
        site = await self.store.get_site(site_id)
        found = await self.themes.bundle_theme(site["themeId"]) if site and site.get("themeId") else None
        packs = self.blocks.bundle_packs()
        if not found and not packs:
            return load_catalog()
        made = catalog_for(found["theme"] if found else None, packs)
        names = {p["id"]: p["name"] for p in packs}
        out = []
        for b in made["blocks"]:
            pack_id = b["type"].split(":", 1)[0]
            out.append({**b, "pack": {"id": pack_id, "name": names[pack_id]}} if ":" in b["type"] and pack_id in names else b)
        return {**made, "blocks": out}

    def list_block_packs(self, query: Any) -> Json:
        """``GET /block-packs``: the packs the plugins registered (``site.blocks``), by id, paged."""
        p = v.page_params(query)
        return self.blocks.list(p["page"], p["size"])

    def get_block_pack(self, pack_id: str) -> Json:
        return self.blocks.get(pack_id)

    def block_pack_file(self, pack_id: str, path: str) -> Json:
        return self.blocks.file(pack_id, path)

    async def set_block_pack_disabled(self, pack_id: str, disabled: Any, caller: SiteCaller) -> Json:
        """``POST /block-packs/{id}/disable|enable`` and ``PUT /block-packs/{id}/disabled``: switches a pack off or on (``site:admin``); the setting ``disabledBlockPacks``.  A
        switched-off pack's blocks are placeholders and its scripts do not run."""
        self.require(caller, SitePermissions.ADMIN)
        if not _PACK_ID.fullmatch(pack_id) or not self.blocks.registered(pack_id):
            raise SiteError("block pack not found", 404, None, "not_found")
        was = self.blocks.is_disabled(pack_id)
        await self.blocks.set_disabled(pack_id, bool(disabled))
        # the live pages of a site that shows blocks of the pack are out of date: they have the placeholders (or the blocks) the other way round
        if was != bool(disabled):
            await self.store.bump_source(await self._sites_showing_pack(pack_id))
        await self.audit("site.blockpack.disable" if disabled else "site.blockpack.enable", caller, f"blockpack:{pack_id}",
                         f'Block pack "{pack_id}" {"switched off" if disabled else "switched on"}', {"packId": pack_id})
        return self.blocks.get(pack_id)

    async def stats(self) -> Json:
        sites, pages, new_submissions = await asyncio.gather(
            self.store.count_sites(), self.store.count_pages(), self.store.new_submission_count())
        return {"sites": sites, "pages": pages, "newSubmissions": new_submissions}

    # -- sites

    async def _sites_showing_pack(self, pack_id: str) -> list[str]:
        """The ids of the sites whose live version has a block of the pack in its pages (read from the source it was published from)."""
        out: list[str] = []
        for site in await self.store.list_sites():
            source = await self.store.get_version_source(site["activeVersionId"]) if site.get("activeVersionId") else None
            if not source:
                continue
            if any(t.startswith(f"{pack_id}:") for t in block_types_of(parse_source(source))):
                out.append(site["id"])
        return out

    async def _rebuild_needed(self, s: Record) -> bool:
        """Whether something that feeds the live pages changed after they were built: the site has a live version and its ``sourceRevision`` is above the one
        the live version was built from (null reads 0 on both sides, which is what every site and version had when the counter was added; a rollback compares
        with the version it activated)."""
        if not s.get("activeVersionId"):
            return False
        live = await self.store.get_version(s["activeVersionId"])
        fresh = ((await self.store.get_site(s["id"])) or s).get("sourceRevision") or 0
        return live is not None and fresh > (live.get("sourceRevision") or 0)

    async def _site_json(self, s: Record) -> Json:
        return {
            "id": s["id"], "name": s["name"], "pathPrefix": s["pathPrefix"], "hosts": s["hosts"], "baseUrl": s["baseUrl"],
            "language": s["language"], "title": s["title"], "description": s["description"],
            "logoMediaId": s["logoMediaId"], "faviconMediaId": s["faviconMediaId"], "headerMenuId": s["headerMenuId"],
            "footerMenuId": s["footerMenuId"], "footerText": s["footerText"], "indexable": s["indexable"],
            "theme": s["theme"], "homePageId": s["homePageId"], "header": s["header"], "footer": s["footer"],
            "dataCollections": s["dataCollections"], "mediaFolder": s.get("mediaFolder") or "",
            "maintenance": s.get("maintenance") or None,
            "scripts": s.get("scripts") or [], "consent": s.get("consent") or {},
            "activeVersionId": s["activeVersionId"],
            "revision": s["revision"], "createdAt": s["createdAt"], "updatedAt": s["updatedAt"],
            "themeId": s.get("themeId") or "base", "themeVersion": s.get("themeVersion"), "themeScheme": s.get("themeScheme"),
            "pageCount": await self.store.count_pages(s["id"]), "url": s["baseUrl"] or s["pathPrefix"] or "/",
            "rebuildNeeded": await self._rebuild_needed(s),
            "isolateHost": bool(s.get("isolateHost")),
            **await self._console_sharing(s),
        }

    async def _console_sharing(self, s: Record) -> Json:
        """``sharesConsoleAddress`` (the site can be reached on an address that serves the Console: it has no hosts, or ``isolateHost`` is off) and
        ``scriptsShareConsole`` (that, and the live pages run a script without the sandbox)."""
        shares = not s.get("hosts") or not s.get("isolateHost")
        return {"sharesConsoleAddress": shares, "scriptsShareConsole": shares and await self.live_runs_unsandboxed_script(s)}  # type: ignore[attr-defined]

    async def list_sites(self, query: Any) -> Json:
        p = v.page_params(query)
        everything = await self.store.list_sites()
        page = everything[p["skip"]: p["skip"] + p["size"]]
        return {"items": [await self._site_json(s) for s in page], "total": len(everything)}

    async def get_site(self, site_id: str) -> Json:
        site = await self.require_site(site_id)
        # ``mediaFolderResolved`` (read-only, only here): the folder uploads go to right now; ``None`` without the Files service or a writable root
        return {**await self._site_json(site), "mediaFolderResolved": await self._media_folder_resolved(site),
                "themeScripts": await self.theme_script_state(site),  # type: ignore[attr-defined]
                "packWarnings": await self.pack_origin_warnings(site)}  # type: ignore[attr-defined]

    async def _media_folder_resolved(self, site: Record) -> Optional[str]:
        if site.get("mediaFolder"):
            return site["mediaFolder"]
        try:
            return await self._media_folder_of(site)  # type: ignore[attr-defined]
        except Exception:  # noqa: BLE001
            return None

    async def reserved_roots(self, site: Record) -> set[str]:
        """The first path segments a page at the root of this site cannot take: the fixed ones, the server's own (Console, other plugins' mounts and public
        prefixes) and, for a site at ``/``, the prefixes of the other sites."""
        out = {*RESERVED_ROOT_SLUGS, *self._server_segments()}
        if site["pathPrefix"] == "":
            for other in await self.store.list_sites():
                if other["id"] != site["id"] and other["pathPrefix"]:
                    out.add(other["pathPrefix"].split("/")[1].lower())
        return out

    def _read_prefix(self, body: Json) -> Optional[str]:
        value = v.text(body, "pathPrefix", 200)
        if value is None:
            return None
        if value == "":
            return ""
        if not PREFIX_PATTERN.fullmatch(value):
            raise SiteError("pathPrefix must be empty or 1 to 3 segments like /blog (lowercase letters, digits and hyphens)", 400, "pathPrefix")
        first = value.split("/")[1]
        if first in RESERVED_PREFIX_SEGMENTS:
            raise SiteError(f"pathPrefix cannot start with /{first}", 400, "pathPrefix", "reserved_prefix")
        return value

    def _read_hosts(self, body: Json) -> Optional[list[str]]:
        if "hosts" not in body:
            return None
        value = body["hosts"]
        if value is None:
            return []
        if not isinstance(value, list):
            raise SiteError("hosts must be a list of host names", 400, "hosts")
        out: list[str] = []
        for item in value:
            if not isinstance(item, str):
                raise SiteError("hosts must be a list of host names", 400, "hosts")
            host = item.strip().lower()
            if not host or len(host) > 253 or not HOST_PATTERN.fullmatch(host):
                raise SiteError(f'"{item}" is not a host name (lowercase, without port)', 400, "hosts")
            if host not in out:
                out.append(host)
        if len(out) > LIMITS.MAX_HOSTS:
            raise SiteError(f"at most {LIMITS.MAX_HOSTS} hosts", 400, "hosts")
        return out

    def _read_base_url(self, body: Json) -> Optional[str]:
        value = v.text(body, "baseUrl", 500)
        if value is None:
            return None
        if value == "":
            return ""
        if not v.is_absolute_http_url(value) or value.endswith("/"):
            raise SiteError("baseUrl must be an absolute http or https URL without a trailing slash", 400, "baseUrl")
        return value

    async def _check_address(self, site_id: Optional[str], path_prefix: str, hosts: list[str]) -> None:
        """Two sites conflict when their prefixes are equal and either has no hosts or they share a host."""
        for other in await self.store.list_sites():
            if other["id"] == site_id or other["pathPrefix"] != path_prefix:
                continue
            if not other["hosts"] or not hosts or any(h in hosts for h in other["hosts"]):
                raise SiteError("another site already has this address (path prefix and hosts)", 409, "pathPrefix", "address_taken")

    async def _read_theme(self, body: Json, site_id: Optional[str] = None) -> Optional[Json]:
        """The theme of a request, validated with the engine; a custom font must be a ``font/woff2`` upload of the site
        (``unknown_media`` otherwise)."""
        if body.get("theme") is None:
            return None
        fonts = [m["id"] for m in (await self.usable_media(site_id)).values() if m["contentType"] == "font/woff2"] if site_id else []
        errors = validate_theme(body["theme"], fonts)
        if errors:
            raise SiteError("the theme is not valid", 400, "theme", "invalid_theme", {"errors": errors})
        return body["theme"]

    def _read_data_collections(self, body: Json) -> Optional[list[str]]:
        """``dataCollections``: a list of ``<source>/<collection>`` (at most 100, no repeats); what the sources offer is not
        checked here, a source may load later."""
        if "dataCollections" not in body:
            return None
        value = body["dataCollections"]
        if (not isinstance(value, list) or len(value) > LIMITS.MAX_DATA_COLLECTIONS
                or any(not isinstance(x, str) or not COLLECTION_ID.fullmatch(x) for x in value)):
            raise SiteError(f"dataCollections must be a list of at most {LIMITS.MAX_DATA_COLLECTIONS} collections like content/articles",
                            400, "dataCollections")
        return list(dict.fromkeys(value))

    @staticmethod
    def _check_isolation(isolate: bool, hosts: list[str], request_host: Union[str, Sequence[str], None], *, set_now: bool, hosts_changed: bool) -> None:
        """The rules of ``isolateHost``: it needs a host (400 ``hosts_required`` on the field ``isolateHost``, whether it is being set or the last host goes) and
        is refused (409 ``would_lock_out``) when the request that turns it on, or adds a host to a site that has it on, arrives on one of the site's hosts: the
        Console would be gone from under the person.  A request without a host (a command, MCP, a flow) is never refused."""
        if not isolate:
            return
        if not hosts:
            if set_now:
                raise SiteError("isolateHost needs at least one host on the site", 400, "isolateHost", "hosts_required")
            raise SiteError("the last host cannot be removed while isolateHost is on", 400, "isolateHost", "hosts_required")
        # the hosts the gate looks at: one host, or the list of the Host header, every X-Forwarded-Host value and the derived host (``serve.request_hosts``)
        seen = [request_host] if isinstance(request_host, str) else list(request_host or [])
        if (set_now or hosts_changed) and any(x.rstrip(".").lower() in hosts for x in seen if x):
            raise SiteError("this request comes from one of the site's hosts: the Console would no longer be reachable here; make the change from another address",
                            409, "isolateHost" if set_now else "hosts", "would_lock_out")

    async def create_site(self, body: Any, caller: SiteCaller, request_host: Union[str, Sequence[str], None] = None) -> Json:
        if not isinstance(body, dict):
            raise SiteError("the body must be a JSON object")
        self.require(caller, SitePermissions.ADMIN)
        name = v.text(body, "name", 200, required=True)
        path_prefix = self._read_prefix(body) or ""
        hosts = self._read_hosts(body) or []
        base_url = self._read_base_url(body) or ""
        language = v.language(v.text(body, "language", 35)) or "en"
        title = v.text(body, "title", 200) or name
        description = v.text(body, "description", 500) or ""
        indexable = v.boolean(body, "indexable")
        indexable = True if indexable is None else indexable
        isolate = bool(v.boolean(body, "isolateHost"))
        self._check_isolation(isolate, hosts, request_host, set_now=True, hosts_changed=False)
        from_theme = await self._read_new_site_theme(body)  # type: ignore[attr-defined]
        theme = await self._read_theme(body)
        if not theme:
            theme = keep_site_own(tokens_of(from_theme["manifest"], from_theme["scheme"]), default_theme(), set())["tokens"] if from_theme else default_theme()
        now = self.iso()
        # Lock order: the theme (after the bundled install), then the addresses
        async with self.theme_lock(from_theme["themeId"] if from_theme else None):  # type: ignore[attr-defined]
            async with self.locked("addresses"):
                if from_theme and from_theme["themeId"] != BASE_THEME_ID and not await self.themes.manifest_of(from_theme["themeId"]):
                    raise SiteError(f'the theme "{from_theme["themeId"]}" is not installed', 400, "themeId", "unknown_theme")
                await self._check_address(None, path_prefix, hosts)
                site_id, home_id = new_id(), new_id()
                home = {
                    "id": home_id, "siteId": site_id, "parentId": "", "slug": "", "title": name, "position": 0,
                    "layout": "default", "document": template_document("blank"), "seoTitle": "", "seoDescription": "",
                    "seoOgImageMediaId": None, "seoCanonicalUrl": "", "seoNoindex": False, "inSitemap": True,
                    "header": "default", "footer": "default", "kind": "page", "itemCollection": "", "status": "draft", "publishedRevision": None, "publishedAt": None, "revision": 1, "createdAt": now,
                    "updatedAt": now, "createdBy": actor_name(caller), "updatedBy": actor_name(caller),
                }
                on_theme = bool(from_theme and from_theme["themeId"] != BASE_THEME_ID)
                site = {
                    "id": site_id, "name": name, "pathPrefix": path_prefix, "hosts": hosts, "baseUrl": base_url, "isolateHost": isolate,
                    "language": language, "title": title, "description": description, "logoMediaId": None,
                    "faviconMediaId": None, "headerMenuId": None, "footerMenuId": None, "footerText": "",
                    "indexable": indexable, "theme": theme, "homePageId": home_id, "header": None, "footer": None, "dataCollections": [], "mediaFolder": "",
                    "themeId": from_theme["themeId"] if on_theme else None, "themeVersion": from_theme["manifest"]["version"] if on_theme else None,
                    "themeScheme": from_theme["scheme"] if from_theme else None, "activeVersionId": None, "revision": 1,
                    "createdAt": now, "updatedAt": now,
                }
                await self.store.save_site(site, create=True)
                await self.store.save_page(home, create=True, keep_revisions=LIMITS.MAX_REVISIONS, revision={
                    "pageId": home_id, "revision": 1, "snapshot": snapshot_of(home), "createdAt": now,
                    "createdBy": actor_name(caller)})
        with_theme, warnings = site, []
        if from_theme:
            try:
                with_theme, warnings = await self.staged(lambda: self._start_from_theme(site, from_theme, caller))  # type: ignore[attr-defined]
            except BaseException:
                # A site that could not be made from its theme is not left half made
                try:
                    await self.store.delete_site(site["id"])
                except Exception as err:  # noqa: BLE001
                    self._warn(f"site: removing the half-made site {site['id']} failed: {err}")
                raise
        origin = f" from theme {from_theme['themeId']}" if from_theme else ""
        await self.audit("site.site.create", caller, f"site:{site['id']}", f'Site "{name}" created{origin}',
                         {"siteId": site["id"], **({"themeId": from_theme["themeId"], "pages": len(from_theme["pages"])} if from_theme else {})})
        if from_theme:
            await self.emit("site:theme-applied", with_theme, {"themeId": from_theme["themeId"], "themeVersion": with_theme.get("themeVersion"),
                                                               "scheme": with_theme.get("themeScheme"), "change": "create"})
            return {**await self._site_json(with_theme), "warnings": warnings}
        return await self._site_json(site)

    async def update_site(self, site_id: str, body: Any, caller: SiteCaller, info: Optional[Json] = None, request_host: Union[str, Sequence[str], None] = None) -> Json:
        """``request_host`` (optional): the plain host the request arrived on, from the controller (a command, MCP or a flow pass none): see ``_check_isolation``.
        ``info`` (optional) receives, from inside the per-site lock, ``touched`` (the fields this request changed) and ``active`` (the
        active version of the site as read there): what a wrapper needs to decide ``rebuildNeeded``."""
        if not isinstance(body, dict):
            raise SiteError("the body must be a JSON object")
        first = await self.require_site(site_id)
        # The permission of every field the request changes comes first, before anything is parsed or looked up (403 before 400)
        nullable = ("header", "footer", "logoMediaId", "faviconMediaId", "headerMenuId", "footerMenuId")
        for key in (*ADMIN_FIELDS, *DESIGN_FIELDS):
            if key not in body:
                continue
            raw = body[key]
            if raw is None and key not in nullable:
                continue
            if isinstance(raw, str) and raw == "" and key in nullable:
                raw = None
            if canonical_json(raw) == canonical_json(bool(first.get(key)) if key == "isolateHost" else first.get(key)):
                continue
            self.require_field(caller, SitePermissions.ADMIN if key in ADMIN_FIELDS else SitePermissions.DESIGN, key)
        # The owner's own scripts run in every visitor's browser: changing them (or the consent banner texts) needs `site:scripts`, whatever else the request holds
        # (a value equal to the stored one is not a change)
        if "scripts" in body and canonical_json(body["scripts"]) != canonical_json(first.get("scripts") or []):
            self.require_field(caller, SitePermissions.SCRIPTS, "scripts")
        if "consent" in body and canonical_json(body["consent"]) != canonical_json(first.get("consent") or {}):
            self.require_field(caller, SitePermissions.SCRIPTS, "consent")
        async with self._lock_site(site_id):
            site = await self.require_site(site_id)
            nxt = copy.deepcopy(site)
            touched: list[str] = []

            def put(key: str, value: Any) -> None:
                if canonical_json(value) != canonical_json(site.get(key, {"scripts": [], "consent": {}, "isolateHost": False}.get(key))) and key not in touched:
                    touched.append(key)
                nxt[key] = value

            def set_(key: str, value: Any) -> None:
                if value is not None:
                    put(key, value)

            set_("name", v.text(body, "name", 200, required="name" in body))
            set_("pathPrefix", self._read_prefix(body))
            set_("hosts", self._read_hosts(body))
            set_("baseUrl", self._read_base_url(body))
            set_("isolateHost", v.boolean(body, "isolateHost"))
            set_("language", v.language(v.text(body, "language", 35)))
            set_("title", v.text(body, "title", 200, required="title" in body))
            set_("description", v.text(body, "description", 500))
            set_("footerText", v.text(body, "footerText", 2000, keep_whitespace=True))
            set_("indexable", v.boolean(body, "indexable"))
            set_("theme", await self._read_theme(body, site["id"]))
            for key in ("header", "footer"):
                if key not in body:
                    continue
                value = body[key]
                if value is None or (isinstance(value, str) and value == ""):
                    put(key, None)
                elif isinstance(value, str):
                    put(key, value)
                else:
                    raise SiteError(f"{key} must be a part id or null", 400, key, "invalid_type")
            set_("dataCollections", self._read_data_collections(body))
            set_("mediaFolder", self._read_media_folder(body))
            set_("scripts", await self._read_scripts(body, site["id"]))  # type: ignore[attr-defined]
            set_("consent", self._read_consent(body))  # type: ignore[attr-defined]
            for key in ("logoMediaId", "faviconMediaId", "headerMenuId", "footerMenuId"):
                if key not in body:
                    continue
                if body[key] is not None and not isinstance(body[key], str):
                    raise SiteError(f"{key} must be an id or null", 400, key)
                put(key, body[key] or None)
            # The permission again for what the parsed values changed
            for key in touched:
                if key in ADMIN_FIELDS:
                    self.require_field(caller, SitePermissions.ADMIN, key)
                elif key in DESIGN_FIELDS:
                    self.require_field(caller, SitePermissions.DESIGN, key)
                elif key in ("scripts", "consent"):
                    self.require_field(caller, SitePermissions.SCRIPTS, key)
            self._check_isolation(bool(nxt.get("isolateHost")), nxt["hosts"], request_host, set_now="isolateHost" in touched and bool(nxt.get("isolateHost")),
                                  hosts_changed="hosts" in touched)
            if "logoMediaId" in touched or "faviconMediaId" in touched:
                media = await self.usable_media(site["id"])
                for key in ("logoMediaId", "faviconMediaId"):
                    media_id = nxt[key]
                    if media_id and not (media.get(media_id) or {}).get("contentType", "").startswith("image/"):
                        raise SiteError(f"{key} must be an image of this site", 400, key, "unknown_media")
            for key in ("header", "footer"):
                if key not in touched or not nxt[key]:
                    continue
                errors = validate_chrome({key: nxt[key]}, await self._parts_map(site["id"]), site=True)
                if errors:
                    raise SiteError(errors[0]["message"], 400, key, errors[0]["code"])
            for key in ("headerMenuId", "footerMenuId"):
                if key in touched and nxt[key]:
                    menu = await self.store.get_menu(nxt[key])
                    if (menu or {}).get("siteId") != site["id"]:
                        raise SiteError(f"{key} must be a menu of this site", 400, key, "unknown_menu")
            # The revision is checked before the palette: a stale request is a conflict first
            expected = v.integer(body, "revision", 1, 2_000_000_000) if "revision" in body else None
            if expected is not None and expected != site["revision"]:
                raise SiteError("the site was changed by someone else", 409, "revision", "conflict")
            if "theme" in touched:
                await self._check_palette_removal(site, nxt["theme"])
            if info is not None:
                info.update(touched=list(touched), active=site["activeVersionId"])
            if not touched:
                return await self._site_json(site)
            nxt["revision"] = site["revision"] + 1
            nxt["updatedAt"] = self.iso()
            async with self.locked("addresses"):
                if "pathPrefix" in touched or "hosts" in touched:
                    await self._check_address(site["id"], nxt["pathPrefix"], nxt["hosts"])
                try:
                    # the store raises the source revision here when a field that feeds the pages changed (this server does not rebuild with an address change)
                    await self.store.save_site(nxt, create=False, expected_revision=site["revision"])
                except RevisionConflictError:
                    raise SiteError("the site was changed by someone else", 409, "revision", "conflict") from None
                self.invalidate_routing()
        await self.audit("site.site.update", caller, f"site:{site['id']}", f'Site "{nxt["name"]}" changed: {", ".join(touched)}',
                         {"siteId": site["id"], "fields": touched})
        if "isolateHost" in touched:
            await self.audit("site.isolate-host", caller, f"site:{site['id']}",
                             f'Site "{nxt["name"]}": the Console is {"kept off" if nxt["isolateHost"] else "served again on"} its hosts ({", ".join(nxt["hosts"]) or "none"})',
                             {"siteId": site["id"], "isolateHost": bool(nxt["isolateHost"]), "previousIsolateHost": bool(site.get("isolateHost")), "hosts": nxt["hosts"]})
        if "scripts" in touched:
            # the entries' names and kinds and a hash of what they run, never the code
            await self.audit("site.scripts.change", caller, f"site:{site['id']}", f'Scripts of "{nxt["name"]}" changed ({len(nxt.get("scripts") or [])})',
                             {"siteId": site["id"], "scripts": [script_summary(x) for x in nxt.get("scripts") or []]})
        if "theme" in touched:
            await self.emit("site:theme-applied", nxt, {"themeId": nxt.get("themeId") or "base", "themeVersion": nxt.get("themeVersion"),
                                                        "scheme": nxt.get("themeScheme"), "change": "tokens"})
        if "pathPrefix" in touched or "hosts" in touched:
            await self.emit("site:address-changed", nxt, {"pathPrefix": nxt["pathPrefix"], "hosts": nxt["hosts"], "previousPathPrefix": site["pathPrefix"],
                                                          "previousHosts": site["hosts"], "rebuilt": False})
        return await self._site_json(nxt)

    async def delete_site(self, site_id: str, caller: SiteCaller) -> int:
        """Deletes a site; answers how many flows scoped to it were disabled (0 without the flows plugin)."""
        self.require(caller, SitePermissions.ADMIN)
        site = await self.require_site(site_id)
        # The links go with the site, never the files
        await self.store.delete_site(site_id)
        self.invalidate_routing()
        disabled = 0
        try:
            flows = self.options.flows() if self.options.flows else None
            if flows is not None:
                disabled = int(await flows.disable_scope({"plugin": "site", "id": site_id}, getattr(caller, "name", None) or "system") or 0)
        except Exception as err:  # noqa: BLE001
            self._warn(f"site: disabling the flows of the deleted site failed: {err}")
        await self.audit("site.site.delete", caller, f"site:{site_id}", f'Site "{site["name"]}" deleted{f"; {disabled} flow(s) disabled" if disabled else ""}',
                         {"siteId": site_id, "disabledFlows": disabled})
        return disabled
