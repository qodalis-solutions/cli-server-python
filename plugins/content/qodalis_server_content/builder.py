"""Fluent builder of the content plugin."""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Awaitable, Callable, Optional, Sequence

from fastapi import APIRouter

from qodalis_server_abstractions import QdEventDeclaration, CliModule, QdRoutePermission, ICliCommandProcessor, event_fields

from .commands import CliContentCommandProcessor
from .common import (
    COMMENTS_MODERATE, CONTENT_ADMIN, CONTENT_PERMISSION_ENTRIES, CONTENT_PREFIX, CONTENT_PUBLIC_PREFIX, CONTENT_READ,
    CONTENT_SOURCES, CONTENT_WRITE, bad, utcnow,
)
from .console_page import content_page
from .controller import create_content_router
from .site_source import CONTENT_SITE_SOURCE_SERVICE, SITE_DATA_CHANGED, create_content_site_source
from .importer import ContentImporter, Fetcher, ImportHook, register_publish_job
from .memory_store import MemoryContentStore
from .public import create_public_router
from .service import ContentService
from .store import ContentStore

#: Source fields a host may give in code (camelCase or snake_case).
_SOURCE_FIELDS = {
    "id": "id", "name": "name", "feedUrl": "feedUrl", "feed_url": "feedUrl", "enabled": "enabled",
    "requireApproval": "requireApproval", "require_approval": "requireApproval", "summaryLength": "summaryLength",
    "summary_length": "summaryLength", "allowImages": "allowImages", "allow_images": "allowImages", "language": "language",
    "terms": "terms", "categories": "categories", "intervalMinutes": "intervalMinutes", "interval_minutes": "intervalMinutes",
    "excludeUrlPatterns": "excludeUrlPatterns", "exclude_url_patterns": "excludeUrlPatterns", "maxAgeDays": "maxAgeDays",
    "max_age_days": "maxAgeDays", "shortName": "shortName", "short_name": "shortName", "color": "color", "website": "website",
    "group": "group",
}


class _ContentModule(CliModule):
    def __init__(self, processor: ICliCommandProcessor) -> None:
        self._processors = [processor]

    @property
    def name(self) -> str:
        return "content"

    @property
    def version(self) -> str:
        return "1.0.0"

    @property
    def description(self) -> str:
        return "Content: articles, feed sources, comment moderation"

    @property
    def icon(self) -> str:
        return "📰"

    @property
    def processors(self) -> Sequence[ICliCommandProcessor]:
        return self._processors


CONTENT_CHANGED_EVENT = "content:changed"
CONTENT_EVENTS = [QdEventDeclaration(
    CONTENT_CHANGED_EVENT, "Content changed (an article, category or comment): cached public answers are dropped", "Content", audience="internal", triggers=False,
    sample={"kind": "article", "action": "publish", "slug": "hello"}, schema=event_fields({"kind": "string", "action": "string", "slug": "string"}),
)]


async def _publish_site_data_changed(bus: Any) -> None:
    try:
        await bus.publish(SITE_DATA_CHANGED, {"source": "content", "collection": "articles"})
    except Exception:  # noqa: BLE001 - a site that does not listen is no reason to fail a write
        pass


#: The store methods that change content: after each of them the cached public answers are dropped.
_STORE_WRITES = frozenset({
    "save_article", "set_comment_count", "delete_article", "save_category", "delete_category", "save_source", "delete_source", "save_comment",
    "add_report", "update_comment", "set_settings",
})


class _NotifyingStore:
    """The content store with a hook after every write (see ``written`` in ``QdContentBuilder.build``)."""

    def __init__(self, inner: Any, hook: list) -> None:
        self._inner, self._hook = inner, hook

    def __getattr__(self, name: str) -> Any:
        attr = getattr(self._inner, name)
        if name not in _STORE_WRITES or not callable(attr):
            return attr

        async def wrapped(*args: Any, **kwargs: Any) -> Any:
            result = await attr(*args, **kwargs)
            for hook in self._hook:
                await hook(name)
            return result

        return wrapped


@dataclass
class QdContentPlugin:
    """The built plugin: mount it with ``result.mount_plugin(plugin)``.  The admin API is at ``prefix``
    (``/api/v1/qd/content``); the public API at ``/api/qd/content/public`` (``extra_routers``, anonymous)."""

    prefix: str
    router: APIRouter
    service: ContentService
    importer: ContentImporter
    module: CliModule
    #: Coarse permission per route (a protected server): the longest path wins; the service checks the finer ones.
    route_permissions: list[QdRoutePermission] = field(default_factory=list)
    permissions: list[dict[str, str]] = field(default_factory=list)
    console_pages: list[Any] = field(default_factory=list)
    #: ``(prefix, router)`` pairs mounted next to the admin API: the public API.
    extra_routers: list[tuple[str, APIRouter]] = field(default_factory=list)
    #: CLI paths served without sign-in (a signed-in reader is still recognized).
    public_qd_routes: list[str] = field(default_factory=list)
    _scheduler: Any = field(default=None, repr=False)
    _server: Any = field(default=None, repr=False)
    #: The server's cache, the namespace ``content`` (``set_cache``), and the bus (``set_event_bus``).
    cache: Any = field(default=None, repr=False)
    event_bus: Any = field(default=None, repr=False)
    #: The plugin's own events (the server's catalog gets them when it is mounted).
    events: list[Any] = field(default_factory=lambda: list(CONTENT_EVENTS), repr=False)

    def set_event_bus(self, bus: Any) -> None:
        self.event_bus = bus

    def set_cache(self, cache: Any) -> None:
        """Public answers are kept in the cache and dropped when ``content:changed`` arrives (any copy's change)."""
        self.cache = cache
        # Any change drops every cached public answer (they all carry the tag ``content:articles``)
        cache.invalidate_on(CONTENT_CHANGED_EVENT, lambda _e: ["content:articles"], title="Drops the cached public answers")

    @property
    def mcp_providers(self) -> list[Any]:
        """The ``content_*`` MCP tools, served when the server's MCP endpoint is on."""
        try:
            from .mcp_tools import ContentMcpToolProvider
        except ImportError:  # without the server package
            return []
        return [ContentMcpToolProvider(self.service)]

    @property
    def scheduler(self) -> Any:
        return None  # the jobs plugin's scheduler is not this plugin's to stop

    def on_mount(self, server: Any) -> None:
        """Hook called by ``QdServerResult.mount_plugin``: finds the jobs plugin's scheduler (mount it first) and
        registers ``content-publish-scheduled`` and a ``content-import:<id>`` job per source."""
        self._server = server
        self._install_response_cache(server)
        services = getattr(getattr(server, "builder", None), "plugin_services", None)
        if services is not None and not services.has("content"):
            services.set("content", self)
        if services is not None and not services.has(CONTENT_SITE_SOURCE_SERVICE):
            services.set(CONTENT_SITE_SOURCE_SERVICE, create_content_site_source(self.service))
        self.find_scheduler()
        self.start_in_background()

    def _install_response_cache(self, server: Any) -> None:
        """The public GET answers are cached (never for a request with credentials: the middleware's rule); the comments of a site that identifies its
        readers through a hook differ per reader, so they are left out then."""
        app = getattr(server, "app", None)
        max_age = self.service.cache_max_age
        if app is None or not max_age > 0:
            return
        from starlette.middleware import Middleware

        from qodalis_server_abstractions import QdResponseCacheMiddleware

        def match(scope: dict) -> bool:
            path = scope.get("path", "")
            if not path.startswith(CONTENT_PUBLIC_PREFIX + "/"):
                return False
            return not (self.service.commenter is not None and path.rstrip("/").endswith("/comments"))

        def tags(scope: dict) -> list:
            import re
            from urllib.parse import unquote

            found = re.match(rf"^{re.escape(CONTENT_PUBLIC_PREFIX)}/articles/([^/]+)", scope.get("path", ""))
            return ["content:articles", *([f"content:article:{unquote(found.group(1))}"] if found else [])]

        # Not ``add_middleware``: a plugin installed from the marketplace is mounted after the app started, which Starlette refuses
        # Innermost (appended: index 0 is the outermost), so a hit still passes the host guard, CORS and the sign-in middleware, and sees the caller
        app.user_middleware.append(Middleware(QdResponseCacheMiddleware, cache=lambda: self.cache, ttl=max_age, tags=tags, match=match))
        app.middleware_stack = None

    def find_scheduler(self) -> bool:
        """Binds the jobs plugin's scheduler when there is one (it may be mounted after this plugin: the startup looks again)."""
        if self.importer.scheduler is not None:
            return True
        services = getattr(getattr(self._server, "builder", None), "plugin_services", None)
        scheduler = self._scheduler or (services.get("jobs.scheduler") if services is not None and services.has("jobs.scheduler") else None)
        if scheduler is None:
            return False
        self.bind_scheduler(scheduler)
        return True

    def bind_scheduler(self, scheduler: Any) -> None:
        self._scheduler = scheduler
        self.importer.bind(scheduler)
        if not self.importer.background:
            return
        register_publish_job(scheduler, self.service)
        if self.service.is_ready:
            self._spawn(self.importer.sync_all())

    def start_in_background(self) -> None:
        """Prepares the store and registers the jobs now when an event loop is running; otherwise the first request (or
        ``await plugin.start()``) does."""
        self._spawn(self.service.ready())

    @staticmethod
    def _spawn(coro: Any) -> None:
        try:
            asyncio.get_running_loop().create_task(coro)
        except RuntimeError:
            coro.close()

    async def start(self) -> None:
        """Prepares the store (creates the schema), adds the sources given in code and registers the jobs.  Await it
        before the server serves requests (e.g. in the app's lifespan) to fail early; otherwise the first request does."""
        await self.service.ready()


class QdContentBuilder:
    """The content plugin: articles and news links, feed importers, comments and a public API.

    Example::

        plugin = (
            QdContentBuilder()
            .use_database(databases, "main")                      # or no database: in memory
            .public_base_url("https://example.com/blog")
            .add_source(id="ecb", name="ECB", feed_url="https://...", require_approval=True, terms={"currencies": ["EUR"]})
            .build()
        )
        result.mount_plugin(jobs)      # first: the importer and the scheduled publishing are jobs
        result.mount_plugin(plugin)
    """

    def __init__(self) -> None:
        self._store: Optional[ContentStore] = None
        self._public_base_url: Optional[str] = None
        self._cache_max_age = 60
        self._public_api_base_url: Optional[str] = None
        self._feed_title = "Articles"
        self._feed_description: Optional[str] = None
        self._sources: list[dict[str, Any]] = []
        self._audit: Any = None
        self._notifications: Any = None
        self._fetcher: Optional[Fetcher] = None
        self._allow_private_feed_hosts = False
        self._scheduler: Any = None
        self._on_import: Optional[ImportHook] = None
        self._background = True
        self._import_on_start = False
        self._commenter: Any = None
        self._author_avatars: Any = None
        self._console_dir: str | bool | None = None
        self._now: Callable[[], datetime] = utcnow
        self._log: Optional[logging.Logger] = None

    # -- store ------------------------------------------------------------------------------------------------------

    def use_store(self, store: ContentStore) -> "QdContentBuilder":
        """Keeps the content in ``store`` (a :class:`~.store.ContentStore`)."""
        self._store = store
        return self

    def use_database(self, databases: Any, name: str = "main") -> "QdContentBuilder":
        """Keeps the content in a database of the databases plugin (``databases``: its ``QdDatabases``, or the plugin
        result); the tables are the migration source ``qd-content`` of that database."""
        from .sql_store import SqlContentStore

        registry = databases if hasattr(databases, "require") else databases.databases
        runner = registry.require(name)
        store = SqlContentStore(runner.options.connection, table_prefix=runner.options.table_prefix,
                                schema=runner.options.schema, tables=dict(runner.options.tables or {}))
        if store.migration_source.name not in runner.source_names:
            runner.add_source(store.migration_source)
        self._store = store
        return self

    def use_connection(self, connection: Any, *, table_prefix: Optional[str] = None, schema: Optional[str] = None,
                       tables: Optional[dict[str, str]] = None) -> "QdContentBuilder":
        """Keeps the content in the database a ``QdSqlConnection`` (``sqlite_connection(...)``, ``postgres_connection(...)``)
        opens, creating the tables itself."""
        from .sql_store import SqlContentStore

        self._store = SqlContentStore(connection, table_prefix=table_prefix, schema=schema, tables=tables)
        return self

    # -- options ----------------------------------------------------------------------------------------------------

    def public_base_url(self, url: str) -> "QdContentBuilder":
        """Where the articles live on the host's site (``https://ratebell.app/blog``): the links of the feeds and the sitemap
        are ``<url>/<slug>``."""
        self._public_base_url = url
        return self

    def public_api_base_url(self, url: str) -> "QdContentBuilder":
        """The public API's address from outside (``https://api.example.com/api/qd/content/public``'s origin): the feeds' self links."""
        self._public_api_base_url = url
        return self

    def feed_title(self, title: str, description: Optional[str] = None) -> "QdContentBuilder":
        """The feeds' title (default ``Articles``) and the RSS channel description (default the title)."""
        self._feed_title = title
        self._feed_description = description
        return self

    def cache_seconds(self, seconds: int) -> "QdContentBuilder":
        """``max-age`` of the public API's ``Cache-Control`` (default 60); same as :meth:`cache_max_age`."""
        return self.cache_max_age(seconds)

    def cache_max_age(self, seconds: int) -> "QdContentBuilder":
        """``max-age`` of the public API's ``Cache-Control`` (default 60)."""
        self._cache_max_age = int(seconds)
        return self

    def add_source(self, **fields: Any) -> "QdContentBuilder":
        """A feed source given in code (``id`` and ``feed_url`` required), upserted at startup: the fields set here win over
        the stored ones, ``last_fetched_at`` is kept.  Sources made in the Console live only in the store."""
        source: dict[str, Any] = {}
        for key, value in fields.items():
            if key not in _SOURCE_FIELDS:
                raise ValueError(f"unknown source field: {key}")
            source[_SOURCE_FIELDS[key]] = value
        if not source.get("id") or not source.get("feedUrl"):
            raise ValueError("a source needs an id and a feed_url")
        source.setdefault("name", source["id"])
        if any(s["id"] == source["id"] for s in self._sources):
            raise ValueError(f"source already added: {source['id']}")
        self._sources.append(source)
        return self

    def set_audit(self, audit: Any) -> "QdContentBuilder":
        """Where changes are audited: ``async def audit(entry: dict)`` (``context.audit`` of the plugin entry), or an
        ``IAuditStore`` (its ``log`` gets an ``AuditEntry``)."""
        if hasattr(audit, "log") and not callable(audit):
            store = audit

            async def to_store(entry: dict[str, Any]) -> None:
                from qodalis_server_abstractions import AuditEntry

                await store.log(AuditEntry(**entry))

            audit = to_store
        self._audit = audit
        return self

    def set_notifications(self, notifications: Any) -> "QdContentBuilder":
        """The server's notifications (``context.notifications``): moderators are told of every pending comment."""
        self._notifications = notifications
        return self

    def set_fetcher(self, fetcher: Fetcher) -> "QdContentBuilder":
        """How feeds are read (``async def fetcher(url, timeout) -> bytes``); by default ``urllib``."""
        self._fetcher = fetcher
        return self

    def allow_private_feed_hosts(self, allow: bool = True) -> "QdContentBuilder":
        """Lets the default fetcher read feeds on loopback and private addresses (off by default: a feed URL is a
        request the server makes; meant for tests and intranets)."""
        self._allow_private_feed_hosts = allow
        return self

    def on_import(self, hook: ImportHook) -> "QdContentBuilder":
        """One callback for every new imported item, before it is saved: ``def hook(ctx: ContentImportContext)`` (sync or
        async).  Change ``ctx.terms`` / ``ctx.categories`` or set ``ctx.skip = True``; an exception fails that item only."""
        self._on_import = hook
        return self

    def background(self, enabled: bool = True) -> "QdContentBuilder":
        """``False``: this process registers no ``content-import:*`` / ``content-publish-scheduled`` jobs (another process
        with the same store runs them).  "Fetch now" still imports inline; code sources are still upserted at startup."""
        self._background = bool(enabled)
        return self

    def import_on_start(self, enabled: bool = True) -> "QdContentBuilder":
        """``True``: the background process runs each enabled source's import once shortly after start (the
        ``content-import:<id>`` jobs are registered with run-on-start) instead of waiting a full interval.  Default ``False``;
        only where :meth:`background` is on.  Dedupe by URL makes a repeated run harmless."""
        self._import_on_start = bool(enabled)
        return self

    def commenter(self, hook: Callable[[Any], Any]) -> "QdContentBuilder":
        """Who comments on the public routes, for a host whose site users are not CLI users: ``def hook(request) ->
        ContentCommenter | None`` (sync or async; ``None`` means signed out).  When set, the public comment routes use only
        this (the CLI principal is not consulted); an exception answers 500."""
        self._commenter = hook
        return self

    def author_avatars(self, hook: Callable[[list[str]], Any]) -> "QdContentBuilder":
        """Resolves the authors' pictures: ``def hook(user_ids: list[str]) -> Mapping[str, str | None]`` (sync or async) of user id
        to avatar URL (absolute, or relative to the API host; ``None`` or missing: none).  Called once per list of comments (public,
        admin) with the page's distinct author ids, and not when there are none.  Comments carry ``authorAvatarUrl``; an exception
        is logged and the comments are answered without pictures."""
        self._author_avatars = hook
        return self

    def set_scheduler(self, scheduler: Any) -> "QdContentBuilder":
        """The jobs plugin's scheduler, when it is not mounted before this plugin."""
        self._scheduler = scheduler
        return self

    def set_console_dir(self, directory: str | bool) -> "QdContentBuilder":
        """Where the Console's Content page is (``@qodalis/console-module-content``'s build); by default the copy inside
        the package (``console/``).  ``False`` leaves the page out."""
        self._console_dir = directory
        return self

    def set_clock(self, now: Callable[[], datetime]) -> "QdContentBuilder":
        """The clock (tests)."""
        self._now = now
        return self

    def set_logger(self, log: logging.Logger) -> "QdContentBuilder":
        self._log = log
        return self

    # -- build ------------------------------------------------------------------------------------------------------

    def build(self) -> QdContentPlugin:
        write_hook: list[Callable[[str], Awaitable[None]]] = []
        store = _NotifyingStore(self._store or MemoryContentStore(), write_hook)
        service = ContentService(
            store, audit=self._audit, notifications=self._notifications, now=self._now, log=self._log,
            public_base_url=self._public_base_url, cache_max_age=self._cache_max_age,
            public_api_base_url=self._public_api_base_url, feed_title=self._feed_title, feed_description=self._feed_description,
            commenter=self._commenter, author_avatars=self._author_avatars,
        )
        importer = ContentImporter(service, self._fetcher, self._allow_private_feed_hosts, self._on_import, self._background, self._import_on_start)
        service.importer = importer
        sources = [dict(s) for s in self._sources]

        async def startup() -> None:
            for given in sources:
                existing = await store.get_source(given["id"])
                merged: dict[str, Any] = {**(existing or {}), **given}
                # Validated like a source made in the Console; code wins for the fields it sets
                fields = {k: v for k, v in merged.items() if k not in ("lastFetchedAt", "lastError", "id")}
                checked = await service._source_fields(fields, existing)
                checked["id"] = given["id"]
                checked["lastFetchedAt"] = (existing or {}).get("lastFetchedAt")
                checked["lastError"] = (existing or {}).get("lastError")
                await store.save_source(checked)
            await importer.sync_all()

        service.startup = startup
        plugin: QdContentPlugin
        plugin = QdContentPlugin(
            prefix=CONTENT_PREFIX,
            router=create_content_router(service),
            service=service,
            importer=importer,
            module=_ContentModule(CliContentCommandProcessor(service)),
            route_permissions=[
                QdRoutePermission(CONTENT_PREFIX, CONTENT_READ, CONTENT_WRITE),
                QdRoutePermission(f"{CONTENT_PREFIX}/sources", CONTENT_SOURCES),
                QdRoutePermission(f"{CONTENT_PREFIX}/comments", COMMENTS_MODERATE),
                QdRoutePermission(f"{CONTENT_PREFIX}/settings", CONTENT_ADMIN),
            ],
            permissions=[dict(p) for p in CONTENT_PERMISSION_ENTRIES],
            console_pages=[page] if (page := content_page(self._console_dir)) else [],
            extra_routers=[(CONTENT_PUBLIC_PREFIX, create_public_router(service))],
            public_qd_routes=[f"{CONTENT_PUBLIC_PREFIX}/*"],
            _scheduler=self._scheduler,
        )

        async def start_with_jobs() -> None:
            plugin.find_scheduler()  # the jobs plugin may have been mounted after this one
            await startup()

        service.startup = start_with_jobs

        async def changed(event: str, properties: dict) -> None:
            parts = event.split(".")
            kind = parts[1] if len(parts) > 1 else "content"
            action = parts[2] if len(parts) > 2 else event
            # This copy drops its answers before the change is reported done; the event tells the other copies
            cache = plugin.cache
            if cache is not None:
                try:
                    await cache.delete_by_tag("content:articles")
                except Exception:  # noqa: BLE001
                    pass
            bus = plugin.event_bus
            if bus is not None:
                data = {"kind": kind, "action": action, **({"slug": properties["slug"]} if isinstance(properties.get("slug"), str) else {})}
                try:
                    await bus.publish(CONTENT_CHANGED_EVENT, data)
                except Exception:  # noqa: BLE001
                    pass
                # Sites that show articles drop the rows they kept (the site plugin declares this event)
                await _publish_site_data_changed(bus)

        service.changed = changed

        async def written(method: str) -> None:
            """Cached public answers are dropped where the content changes, in the store's write path (imports and comments write no audit entry): this
            copy drops them before the write is reported done, and the event tells the other copies (contract 22)."""
            if plugin.cache is not None:
                try:
                    await plugin.cache.delete_by_tag("content:articles")
                except Exception:  # noqa: BLE001
                    pass
            if plugin.event_bus is not None:
                try:
                    await plugin.event_bus.publish(CONTENT_CHANGED_EVENT, {"kind": "content", "action": method})
                except Exception:  # noqa: BLE001
                    pass
                await _publish_site_data_changed(plugin.event_bus)

        write_hook.append(written)
        return plugin
