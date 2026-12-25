"""Flow definition sources (contract section 12 on top of ``2026-12-20-report-definition-sources-design.md``): flows from code, files, a
directory, a package or a source another plugin shares.  The loading, diffing, watching and error handling is the shared
:class:`DefinitionSourceSync` of the abstractions; this file reads flows from the items (``read_flow_yaml``) and applies them to the store
through the service.

A source is anything with ``id``, ``async load(ctx)`` answering items (``{"text"| "definition", "detail"}``, or a :class:`FileItem`), and
optionally ``title``, ``mode`` (``code`` | ``seed``), ``kind``, ``fail_on_error`` and ``watch(on_change) -> unsubscribe``."""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
from typing import Any, Awaitable, Callable, Optional

from qodalis_cli_server_abstractions import (
    CliAttentionItem,
    DefinitionReloadError,
    DefinitionSourceError,
    DefinitionSourceNotFoundError,
    DefinitionSourceSync,
    ResolvedDefinition,
    directory_source,
    files_source,
    package_source,
    sanitize_source_id,
)

from .clock import spawn
from .errors import FlowsError
from .service import FlowsService, stable
from .store import FlowsStore

__all__ = [
    "CODE_SOURCE", "FLOW_FILE_EXTENSIONS", "FlowSources", "SOURCE_ATTENTION_KIND", "SOURCE_ERROR_EVENT", "SOURCE_NOTIFICATION_PREFIX",
    "flow_directory", "flow_files", "package_flows", "plugin_sources_from_services", "sanitize_source_id",
]

FLOW_FILE_EXTENSIONS = (".flow.yaml", ".flow.yml", ".flow.json")
SOURCE_ATTENTION_KIND = "flows.source"
SOURCE_NOTIFICATION_PREFIX = "flows:source:"
SOURCE_ERROR_EVENT = "flow:source-error"
#: The source id of flows added with ``add_flow``.
CODE_SOURCE = "code"
SOURCES_SERVICE_PREFIX = "flows.definitionSources:"

Publish = Callable[[str, dict, Any], Awaitable[Any]]


def _get(item: Any, name: str) -> Any:
    return item.get(name) if isinstance(item, dict) else getattr(item, name, None)


class FlowSources:
    def __init__(self, service: FlowsService, store: FlowsStore, publish: Optional[Publish] = None, notifications: Optional[Callable[[], Any]] = None,
                 logger: Any = None, clock: Optional[Callable[[], Any]] = None, state_dir: Optional[str] = None, watch_debounce_ms: Optional[float] = None,
                 timer: Any = None) -> None:
        self.service = service
        self.store = store
        self._publish = publish
        self._notifications = notifications or (lambda: None)
        self.logger = logger
        self.state_dir = state_dir
        self._code_items: list[dict[str, Any]] = []
        self._seeded: Optional[dict[str, set[str]]] = None
        self._seeded_lock = asyncio.Lock()
        self._warned: set[str] = set()
        self._started = False
        self._settings_factory: Optional[Callable[[], dict[str, Any]]] = None
        self._settings_signature: Optional[str] = None
        self._plugin_source_fn: Optional[Callable[[], list[dict[str, Any]]]] = None
        self._plugin_groups: dict[str, set[str]] = {}
        self.sync: DefinitionSourceSync[Any, dict[str, Any]] = DefinitionSourceSync(
            "Flows", self._resolve, self._apply, on_error=self._raise, on_recovered=self._recovered, on_removed=self._removed, logger=logger, now=clock,
            state_dir=state_dir, watch_debounce_ms=watch_debounce_ms, timer=timer)
        owner = self

        class _CodeSource:
            id = CODE_SOURCE
            title = CODE_SOURCE
            kind = "code"
            mode = "code"

            async def load(self, ctx: Any) -> list[dict[str, Any]]:
                return list(owner._code_items)

        self.sync.add(_CodeSource())

    # -- registration ----------------------------------------------------------------------------------------------------

    def add_code(self, yaml_or_object: Any) -> None:
        """A flow written in code: YAML text or an object in the document form."""
        detail = f"code[{len(self._code_items)}]"
        self._code_items.append({"text": yaml_or_object, "detail": detail} if isinstance(yaml_or_object, str) else {"definition": yaml_or_object, "detail": detail})

    @staticmethod
    def check_id(source: Any) -> None:
        sid = getattr(source, "id", None)
        if sid in (CODE_SOURCE, "ui"):
            raise ValueError(f'the definition source id "{sid}" is reserved')

    def add(self, source: Any, group: Optional[str] = None) -> None:
        """Adds a source before the start; it loads with the others."""
        self.check_id(source)
        self.sync.add(source, group)

    async def add_late(self, source: Any, group: Optional[str] = None) -> None:
        """Adds a source after the start: loaded at once with reload semantics (a fault is reported, not raised)."""
        self.check_id(source)
        if self._started:
            await self.sync.add_late(source, group)
        else:
            self.sync.add(source, group)

    async def remove_group(self, group: str) -> None:
        """Removes the sources of a group (a plugin that went away); their flows are marked missing."""
        await self.sync.remove_group(group)

    def has_source(self, source_id: str) -> bool:
        return self.sync.has(source_id)

    def use_settings_sources(self, factory: Callable[[], dict[str, Any]]) -> None:
        """The sources the plugin settings describe (files, directory): ``factory()`` answers ``{"signature", "sources"}``; rebuilt by
        :meth:`refresh_settings_sources` when a setting changes."""
        self._settings_factory = factory
        current = factory()
        self._settings_signature = current["signature"]
        for source in current["sources"]:
            self.sync.add(source, "settings")

    async def refresh_settings_sources(self) -> None:
        """Rebuilds the settings-made sources when their settings changed (a no-op when they did not)."""
        if self._settings_factory is None:
            return
        nxt = self._settings_factory()
        if nxt["signature"] == self._settings_signature:
            return
        self._settings_signature = nxt["signature"]
        await self.sync.remove_group("settings")
        for source in nxt["sources"]:
            if self._started:
                try:
                    await self.sync.add_late(source, "settings")
                except Exception as err:  # noqa: BLE001
                    self._warn(f"flows: definition source {source.id}: {err}")
            else:
                self.sync.add(source, "settings")

    def use_plugin_sources(self, get: Callable[[], list[dict[str, Any]]]) -> None:
        """The sources other plugins share (``flows.definitionSources:<id>``), collected at start and on ``server:plugins-changed``."""
        self._plugin_source_fn = get
        self._diff_plugin_sources(False)

    @property
    def has_plugin_sources(self) -> bool:
        return self._plugin_source_fn is not None

    def _diff_plugin_sources(self, late: bool) -> tuple[list[str], list[tuple[str, Any]]]:
        """Registers the new sources at once before the start; after it they are answered to be added late.  Also answers the plugins that went."""
        if self._plugin_source_fn is None:
            return [], []
        found = self._plugin_source_fn()
        present = {f["plugin"] for f in found}
        gone = [p for p in self._plugin_groups if p not in present]
        added: list[tuple[str, Any]] = []
        for entry in found:
            have = self._plugin_groups.setdefault(entry["plugin"], set())
            for source in entry["sources"]:
                if source.id in have:
                    continue
                if late and self._started:
                    added.append((entry["plugin"], source))
                    continue
                try:
                    self.sync.add(source, f"plugin:{entry['plugin']}")
                    have.add(source.id)
                except Exception as err:  # noqa: BLE001
                    self._warn(f"flows: the plugin {entry['plugin']} shares a wrong definition source: {err}")
        return gone, added

    async def collect_plugin_sources(self, late: bool = True) -> None:
        """Adds the sources of plugins that came, removes those of plugins that went; a clash or a bad id is logged."""
        if self._plugin_source_fn is None:
            return
        gone, added = self._diff_plugin_sources(late)
        for plugin in gone:
            self._plugin_groups.pop(plugin, None)
            await self.sync.remove_group(f"plugin:{plugin}")
        for plugin, source in added:
            try:
                await self.sync.add_late(source, f"plugin:{plugin}")
                self._plugin_groups[plugin].add(source.id)
            except Exception as err:  # noqa: BLE001
                self._warn(f"flows: the plugin {plugin} shares a wrong definition source: {err}")

    # -- lifecycle -------------------------------------------------------------------------------------------------------

    async def start(self) -> None:
        """Loads every source; a fault in one with ``fail_on_error`` raises (the plugin then fails to start)."""
        await self.store.ready()
        await self.sync.start()
        self._started = True
        # flows of a source that is no longer configured: disabled and marked missing
        orphaned = await self.service.orphaned_source_flows(self.sync.has)
        by_source: dict[str, list[str]] = {}
        for o in orphaned:
            by_source.setdefault(o["originSource"], []).append(o["name"])
        for source, names in by_source.items():
            await self.service.mark_source_flows_missing(source, names)
        notifications = self._notifications()
        if notifications is not None:
            notifications.resolve_missing(SOURCE_NOTIFICATION_PREFIX, [f"{SOURCE_NOTIFICATION_PREFIX}{e['source']}" for e in self.sync.errors()])

    def dispose(self) -> None:
        self.sync.dispose()

    def _warn(self, message: str) -> None:
        if self.logger is not None:
            self.logger.warning(message)

    # -- reads -----------------------------------------------------------------------------------------------------------

    def list(self) -> list[dict[str, Any]]:
        return [self._row(s) for s in self.sync.list()]

    @staticmethod
    def _row(s: Any) -> dict[str, Any]:
        row: dict[str, Any] = {"id": s.id, "title": s.title, "kind": s.kind, "mode": s.mode, "flows": s.count}
        if s.last_loaded_at:
            row["lastLoadedAt"] = s.last_loaded_at
        if s.error:
            row["error"] = s.error
        if s.faults:
            row["faults"] = s.faults
        row["reloadable"] = s.kind != "code"
        return row

    def title_of(self, source: str) -> Optional[str]:
        state = self.sync.get(source)
        return state.title if state else None

    def attention(self) -> list[CliAttentionItem]:
        return [CliAttentionItem(id=f"{SOURCE_ATTENTION_KIND}:{e['source']}", level="error", title=f'Flow source "{e["title"]}" failed to load', detail=e["message"],
                                 time=e["at"], source=SOURCE_ATTENTION_KIND) for e in self.sync.errors()]

    async def reload(self, source_id: str) -> dict[str, Any]:
        """Reloads a source now: 404 unknown, 409 ``not_reloadable`` for code, 422 ``source_error`` when the load fails (the previous flows stay)."""
        if source_id == CODE_SOURCE:
            raise FlowsError(409, "not_reloadable", "flows added in code are not reloadable")
        try:
            return self._row(await self.sync.reload(source_id))
        except DefinitionSourceNotFoundError:
            raise FlowsError.not_found("source") from None
        except DefinitionReloadError as err:
            raise FlowsError(422, "source_error", str(err), None, {"source": source_id}) from None

    # -- errors ----------------------------------------------------------------------------------------------------------

    def _raise(self, event: dict[str, Any]) -> None:
        source, message, startup = event["source"], event["message"], event["startup"]
        title = self.title_of(source) or source
        try:
            notifications = self._notifications()
            if notifications is not None:
                notifications.notify({
                    "key": f"{SOURCE_NOTIFICATION_PREFIX}{source}", "kind": SOURCE_ATTENTION_KIND, "severity": "error", "title": f'Flow source "{title}" failed to load'[:200],
                    "message": message[:2000], "requiredPermission": "flows:admin", "data": {"source": source}})
        except Exception as err:  # noqa: BLE001
            self._warn(f"flows: raising the notification of source {source}: {err}")
        if self._publish is not None:
            from qodalis_cli_server_abstractions.events import CliEventAudience

            spawn(self._publish(SOURCE_ERROR_EVENT, {"source": source, "message": message, "startup": startup}, CliEventAudience(permission="flows:admin")), lambda _e: None)

    def _recovered(self, event: dict[str, Any]) -> None:
        notifications = self._notifications()
        if notifications is not None:
            notifications.resolve(f"{SOURCE_NOTIFICATION_PREFIX}{event['source']}")

    async def _removed(self, event: dict[str, Any]) -> None:
        await self.service.mark_source_flows_missing(event["source"], [d.key for d in event["removed"]])

    # -- reading and applying --------------------------------------------------------------------------------------------

    async def _resolve(self, context: dict[str, Any]) -> tuple:
        source, owner_of = context["source"], context["owner_of"]
        out: list[ResolvedDefinition] = []
        # A file that cannot be read or does not validate is that file's fault: the others load
        faults: list[DefinitionSourceError] = []
        for item in context["items"]:
            detail = _get(item, "detail") or ""
            mine: list[ResolvedDefinition] = []
            try:
                text = _get(item, "text")
                definition = _get(item, "definition")
                if text is None and definition is not None:
                    text = json.dumps(definition, ensure_ascii=False)
                if not isinstance(text, str):
                    raise DefinitionSourceError(detail, "", "the item has neither text nor definition")
                read = self.service.read_source_text(text)
                if read["errors"]:
                    first = read["errors"][0]
                    raise DefinitionSourceError(detail, f"line {first['line']}, column {first['column']}", first["message"])
                for doc in read["flows"]:
                    if source.mode == "code":
                        await self._check_conflict(source.id, doc["name"], detail, owner_of)
                    description = doc.get("description") or ""
                    digest = hashlib.sha256(stable({"definition": doc["definition"], "title": doc["title"], "description": description,
                                                    "enabled": doc.get("enabled")}).encode("utf-8")).hexdigest()
                    value = {"name": doc["name"], "title": doc["title"], "description": description, "definition": doc["definition"],
                             "detail": None if source.id == CODE_SOURCE else detail}
                    if "enabled" in doc:
                        value["enabled"] = doc["enabled"]
                    mine.append(ResolvedDefinition(doc["name"], digest, value, detail))
            except DefinitionSourceError as err:
                faults.append(err)
                continue
            out.extend(mine)
        return out, faults

    async def _check_conflict(self, source_id: str, name: str, detail: str, owner_of: Callable[[str], Optional[dict[str, str]]]) -> None:
        """Another code source, or a flow of the Console, already has the name."""
        other = owner_of(name)
        if other:
            who = "code" if other["source"] == CODE_SOURCE else f"source {other['source']}{' (' + other['detail'] + ')' if other.get('detail') else ''}"
            raise DefinitionSourceError(detail, "", f'the name "{name}" is also defined by {who}')
        existing = await self.service.find_for_source(name)
        if existing is None:
            return
        if existing["origin"] == "ui":
            raise DefinitionSourceError(detail, "", f'the name "{name}" is also used by a flow of the Console')
        # a code flow another source still owns (it has not loaded yet); one whose source is gone is taken over
        owner = existing["originSource"]
        if owner and owner != source_id and self.sync.has(owner) and not existing["missing"]:
            raise DefinitionSourceError(detail, "", f'the name "{name}" is also defined by source {owner}')

    async def _apply(self, context: dict[str, Any]) -> None:
        source, diff = context["source"], context["diff"]
        service = self.service
        if source.mode == "code":
            for d in [*diff.added, *diff.changed]:
                f = d.value
                await service.apply_source_flow(f["name"], f["title"], f["description"], f["definition"], d.hash, source.id, f["detail"], f.get("enabled"))
            # also flows stored from an earlier run that the source no longer lists (a file deleted while the server was down)
            listed = {d.key for d in diff.all}
            gone = [n for n in await service.source_flow_names(source.id) if n not in listed]
            await service.mark_source_flows_missing(source.id, gone)
            return
        seeded = await self._seeded_names(source.id)
        created = 0
        for d in diff.all:
            if d.key in seeded:
                continue
            owner = self.sync.owner_of(d.key)
            if owner:
                self._warn_once(f"{source.id}:{d.key}", f'flows: source {source.id}: "{d.key}" is skipped, it is a code flow (source {owner["source"]})')
                continue
            f = d.value
            if not await service.seed_flow(f["name"], f["title"], f["description"], f["definition"], source.id, f["detail"], f.get("enabled")):
                continue
            seeded.add(d.key)
            created += 1
            await self._persist_seeded()
        if created and self.logger is not None:
            self.logger.info("flows: source %s: %d flow(s) seeded", source.id, created)

    def _warn_once(self, key: str, message: str) -> None:
        if key in self._warned:
            return
        self._warned.add(key)
        self._warn(message)

    # -- seeded names (``seeded:<source>``) --------------------------------------------------------------------------------

    @property
    def _persist_names(self) -> bool:
        return bool(self.state_dir) and getattr(self.store, "kind", None) == "sql"

    async def _seeded_names(self, source: str) -> set[str]:
        if self._seeded is None:
            self._seeded = {}
            if self._persist_names:
                path = os.path.join(self.state_dir or "", "seeded.json")

                def read() -> Any:
                    try:
                        with open(path, "r", encoding="utf-8") as f:
                            return json.load(f)
                    except (OSError, ValueError):
                        return {}

                parsed = await asyncio.to_thread(read)
                if isinstance(parsed, dict):
                    for k, v in parsed.items():
                        if isinstance(v, list):
                            self._seeded[k[len("seeded:"):] if k.startswith("seeded:") else k] = {x for x in v if isinstance(x, str)}
        return self._seeded.setdefault(source, set())

    async def _persist_seeded(self) -> None:
        if not self._persist_names or self._seeded is None:
            return
        body = {f"seeded:{k}": sorted(v) for k, v in self._seeded.items()}
        path = os.path.join(self.state_dir or "", "seeded.json")

        def write() -> None:
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "w", encoding="utf-8") as f:
                json.dump(body, f, indent=2)

        async with self._seeded_lock:
            try:
                await asyncio.to_thread(write)
            except OSError as err:
                self._warn(f"flows: the seeded names could not be kept: {err}")


# -- built-in sources of flow files ------------------------------------------------------------------------------------------

def flow_files(patterns: list[str], *, base_dir: Optional[str] = None, id: Optional[str] = None, title: Optional[str] = None, mode: Optional[str] = None,  # noqa: A002
               fail_on_error: Optional[bool] = None, **extra: Any) -> Any:
    """Flow files by path or glob (``*``, ``**``): ``*.flow.yaml``, ``*.flow.yml`` and ``*.flow.json``.  Watched."""
    return files_source(patterns, FLOW_FILE_EXTENSIONS, base_dir=base_dir, id=id, title=title, mode=mode, fail_on_error=fail_on_error, **extra)


def flow_directory(directory: str, *, recursive: bool = False, base_dir: Optional[str] = None, id: Optional[str] = None, title: Optional[str] = None,  # noqa: A002
                   mode: Optional[str] = None, fail_on_error: Optional[bool] = None, **extra: Any) -> Any:
    """Every flow file of a directory (and its sub-directories with ``recursive``).  Watched."""
    return directory_source(directory, FLOW_FILE_EXTENSIONS, recursive=recursive, base_dir=base_dir, id=id, title=title, mode=mode, fail_on_error=fail_on_error, **extra)


def package_flows(package_or_dir: str, folder: str = "flows", *, resolve_from: Optional[str] = None, id: Optional[str] = None, title: Optional[str] = None,  # noqa: A002
                  mode: Optional[str] = None, fail_on_error: Optional[bool] = None) -> Any:
    """The ``flows/`` folder of an installed Python package (a package name), or of a directory (its ``flows/`` folder when there is one)."""
    return package_source(package_or_dir, folder, FLOW_FILE_EXTENSIONS, resolve_from=resolve_from, id=id, title=title, mode=mode, fail_on_error=fail_on_error)


def plugin_sources_from_services(services: Any) -> Callable[[], list[dict[str, Any]]]:
    """The sources other plugins share: the services ``flows.definitionSources:<pluginId>`` (a source, a list, or a function returning either)."""

    def read() -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for name in services.names(SOURCES_SERVICE_PREFIX) if hasattr(services, "names") else []:
            value = services.get(name)
            if callable(value):
                value = value()
            if value is None:
                continue
            out.append({"plugin": name[len(SOURCES_SERVICE_PREFIX):], "sources": list(value) if isinstance(value, (list, tuple)) else [value]})
        return out

    return read
