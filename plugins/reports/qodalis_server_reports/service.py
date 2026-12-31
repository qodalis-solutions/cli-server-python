"""The reports service: code and UI report definitions, data providers, runs (stored per contract section 6), exports and
signed links (section 8), schedules and their delivery (section 10), favorites, and the ``IQdReports`` face other plugins use."""

from __future__ import annotations

import asyncio
from contextlib import contextmanager
import base64
import hashlib
import hmac
import inspect
import logging
import os
import re
import time
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Awaitable, Callable, Dict, Iterator, List, Optional

from qodalis_server_abstractions.events import QdEventSubscribeOptions

from .definition_sources import DefinitionSourceManager
from .exporters import BUILTIN_EXPORTERS, export_file_name
from .formatting import format_stat
from .link_secret import LINK_SECRET_KEY
from .model import IReportExporter, ReportError
from .origin import current_origin
from .providers import (
    CodeProvider,
    DataExplorerProvider,
    IReportDataProvider,
    ReportDataRequest,
    Services,
    maybe,
    overrides,
    validate_provider,
)
from .records import (
    SYSTEM_CALLER,
    DeliveredFile,
    IQdReportDelivery,
    ReportsCaller,
    ReportsPermissions as P,
    from_stored_run,
    to_stored_run,
)
from .run_engine import run_report
from .store import Record, ReportsStore
from .times import is_valid_time_zone, iso as iso_ms
from .validation import resolve_params, validate_definition

Json = Dict[str, Any]

#: Fired when a handed-off export is ready / failed (audience: the user who asked; contract section 18).
EXPORT_READY_EVENT = "reports:export-ready"
EXPORT_FAILED_EVENT = "reports:export-failed"
#: A worker's heartbeat younger than this is alive.
WORKER_ALIVE_MS = 180_000
_HEARTBEAT_S = 60.0
_WORKERS_REFRESH_S = 30.0
#: A run handed to a worker that nobody took in this time failed.
QUEUE_TIMEOUT_MS = 600_000


def no_worker_message(fmt: str) -> str:
    return f'the format "{fmt}" is not available here and no worker that can make it is running'


class QueuedWork(dict):
    """The answer of an export or run-now handed to a worker (HTTP 202): ``runId``, ``reportId``, ``status: 'queued'``, ``format``
    (an export), ``job`` (run now: the schedule's job the worker triggers)."""


SCHEDULES_CHANGED_EVENT = "reports.schedules.changed"
DELIVERY_TEMPLATE = "reports.run.delivered"
PROVIDERS_PREFIX = "reports.providers:"
DEFINITIONS_PREFIX = "reports.definitions:"
RESERVED = ("categories", "preview", "compile", "sources", "providers", "import", "files")

_CONTENT_TYPES = {
    "csv": "text/csv; charset=utf-8", "zip": "application/zip", "json": "application/json; charset=utf-8",
    "html": "text/html; charset=utf-8", "svg": "image/svg+xml; charset=utf-8",
    "xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet", "pdf": "application/pdf", "png": "image/png",
}
_SAFE_ID = re.compile(r"^[A-Za-z0-9._-]+$")


def content_type_of_file(name: str) -> str:
    return _CONTENT_TYPES.get(name.rsplit(".", 1)[-1].lower(), "application/octet-stream")


def upgrade_definition(d: Any) -> Any:
    """A definition in the old dataset shape (``source: {kind: 'query'|'builder'|'handler', ...}``) as the current one (decision 28)."""
    if not isinstance(d, dict) or not isinstance(d.get("datasets"), list):
        return d
    out = []
    for ds in d["datasets"]:
        src = ds.get("source") if isinstance(ds, dict) else None
        if isinstance(src, dict) and "kind" in src and "provider" not in src:
            if src["kind"] == "handler":
                new: Json = {"provider": "code", "source": src.get("handler")}
            else:
                new = {"provider": "data-explorer", "source": src.get("source")}
                if src["kind"] == "query":
                    new["query"] = src.get("query")
                elif src["kind"] == "builder":
                    new["model"] = src.get("model")
            ds = {**ds, "source": {k: v for k, v in new.items() if v is not None}}
        out.append(ds)
    return {**d, "datasets": out}


def _ms(iso_text: str) -> float:
    """The epoch milliseconds of an ISO time of the store."""
    return datetime.fromisoformat(str(iso_text).replace("Z", "+00:00")).timestamp() * 1000


def schedule_job_id(id_: str) -> str:
    return f"reports:schedule:{id_}"


@dataclass
class ReportsSettings:
    max_rows: int = 50_000
    timeout_seconds: int = 60
    run_retention_days: int = 30


DEFAULT_SETTINGS = ReportsSettings()


@dataclass
class ExportedFile:
    name: str
    content_type: str
    bytes: bytes
    run: Json


def _b64u(data: Any) -> str:
    raw = data.encode() if isinstance(data, str) else data
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


def _unb64u(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def _job_base() -> Any:
    from qodalis_server_abstractions.jobs import IQdJob

    return IQdJob


def valid_list(what: str, values: List[str]) -> str:
    """The valid values after an error, ``; providers: a, b, c`` (at most 20, then ``…``); nothing when there are none."""
    if not values:
        return ""
    shown = ", ".join(sorted(values)[:20])
    return f"; {what}: {shown}{', …' if len(values) > 20 else ''}"


class ReportsService:
    """``add``, ``add_data_provider``, ``add_data_source``, ``add_exporter`` and ``run`` are what other plugins use (``IQdReports``)."""

    def __init__(
        self, store: ReportsStore, files_dir: str, link_secret: str, *,
        settings: Optional[Callable[[], ReportsSettings]] = None, now: Optional[Callable[[], datetime]] = None,
        logger: Optional[logging.Logger] = None, audit: Optional[Callable[[Json], Awaitable[None]]] = None,
        data_explorer: Optional[Callable[[], Any]] = None, messaging: Optional[Callable[[], Any]] = None,
        services: Optional[Callable[[], Any]] = None, event_bus: Optional[Callable[[], Any]] = None,
        scheduler: Optional[Callable[[], Any]] = None, background: bool = True, delivery: Optional[IQdReportDelivery] = None,
        public_base_url: Optional[str] = None, state_dir: Optional[str] = None,
        work_poll_ms: Optional[float] = None, wait_poll_ms: Optional[float] = None, worker_id: Optional[str] = None,
        shared_secret: bool = False, secret_seed: Optional[Callable[[], Optional[str]]] = None,
    ) -> None:
        self.store = store
        self.files_dir = files_dir
        self.link_secret = link_secret
        #: No configured secret: ``start`` takes the one every process on a shared store agrees on (seeded by ``secret_seed``, the older file).
        self._shared_secret = shared_secret
        self._secret_seed = secret_seed
        self._settings = settings
        self._now = now or (lambda: datetime.now(timezone.utc))
        self.log = logger or logging.getLogger("qd.plugin.reports")
        self._audit_fn = audit
        self._data_explorer = data_explorer or (lambda: None)
        self._messaging = messaging or (lambda: None)
        self._services_fn = services or (lambda: None)
        self._event_bus = event_bus or (lambda: None)
        self._scheduler_fn = scheduler or (lambda: None)
        self.background = background
        self.delivery = delivery
        self.public_base_url = public_base_url
        self.code_reports: Dict[str, Json] = {}
        #: Who defined each code report: ``("code", None)`` for ``add`` or ``(source id, detail)``.
        self.owners: Dict[str, "tuple[str, Optional[str]]"] = {}
        self._adding_source = "code"
        #: ``originSource`` / ``originDetail`` of the reports that came from a definition source (code or seeded).
        self.origins: Dict[str, Json] = {}
        self.definition_sources = DefinitionSourceManager(
            self, state_dir or os.path.join(os.getcwd(), "qd-data", "reports", "state"))
        self.exporters: Dict[str, IReportExporter] = {e.format: e for e in BUILTIN_EXPORTERS}
        self.providers: Dict[str, IReportDataProvider] = {}
        self.code = CodeProvider()
        self.add_data_provider(DataExplorerProvider(self._data_explorer, lambda: self.settings.max_rows))
        self.add_data_provider(self.code)
        self._jobs: Dict[str, str] = {}
        self._templates_for: Any = None
        self._warned: set = set()
        self._tasks: List[asyncio.Task] = []
        self._unsubscribe: Optional[Callable[[], None]] = None
        self._started = False
        #: Milliseconds between looks at the work handed to this process (default 5000; 0: no loop, ``process_work()`` by hand).
        self.work_poll_ms = 5000 if work_poll_ms is None else work_poll_ms
        #: Milliseconds between looks at a run handed to a worker, for a caller that waits for it (default 1000).
        self.wait_poll_ms = 1000 if wait_poll_ms is None else wait_poll_ms
        #: This process's id in the workers' heartbeat.
        self.worker_id = worker_id or str(uuid.uuid4())
        self._last_beat = 0.0
        self._processing = False
        #: Formats of the live workers other than this process (a cache for ``capabilities()``).
        self._worker_formats: set = set()
        #: Run ids handed to this worker for a schedule, taken by the schedule's job when it starts.
        self._handed_runs: Dict[str, str] = {}
        self._loose: set = set()
        #: The loops of the work handed over: the workers' heartbeat and the queue poll.
        self._work_tasks: List[asyncio.Task] = []

    # ------------------------------------------------------------ helpers

    @property
    def settings(self) -> ReportsSettings:
        return self._settings() if self._settings else DEFAULT_SETTINGS

    def now(self) -> datetime:
        return self._now()

    def _iso(self, dt: Optional[datetime] = None) -> str:
        return iso_ms(int((dt or self.now()).timestamp() * 1000))

    @property
    def scheduler(self) -> Any:
        return self._scheduler_fn()

    @property
    def has_scheduler(self) -> bool:
        return self.scheduler is not None

    @property
    def has_delivery(self) -> bool:
        return self.delivery is not None

    def services(self) -> Any:
        return self._services_fn()

    def warn(self, message: str, err: Any = None) -> None:
        self.log.warning("reports: %s%s", message, f": {err}" if err else "")

    def _warn_once(self, key: str, message: str) -> None:
        if key not in self._warned:
            self._warned.add(key)
            self.warn(message)

    # ------------------------------------------------------------ IQdReports

    def add(self, definition: Json) -> None:
        d = validate_definition({**definition, "origin": "code", "version": definition.get("version", 1)})
        owner = self.owners.get(d["id"])
        if owner and owner[0] not in ("code", "plugins"):
            raise ValueError(f'the report "{d["id"]}" is already defined by the definition source {owner[0]}')
        self.code_reports[d["id"]] = {**d, "origin": "code"}
        self.owners[d["id"]] = (self._adding_source, None)
        self.origins[d["id"]] = {"source": self._adding_source}

    @contextmanager
    def adding_source(self, source: str) -> Iterator[None]:
        """The reports ``add`` takes meanwhile are marked as coming from ``source`` (``plugins`` for the ones other plugins ship)."""
        before = self._adding_source
        self._adding_source = source
        try:
            yield
        finally:
            self._adding_source = before

    def add_definition_source(self, source: Any, fail_on_error: Optional[bool] = None) -> None:
        """A report definition source (:class:`~.definition_sources.ReportDefinitionSource`): loaded when the service starts (a
        failing one stops the start unless ``fail_on_error`` is false), watched when it can be."""
        self.definition_sources.add(source, fail_on_error)

    async def add_definition_source_now(self, source: Any, fail_on_error: Optional[bool] = None) -> None:
        """As :meth:`add_definition_source`, after the service started: loaded right away."""
        await self.definition_sources.add_now(source, fail_on_error)

    def add_data_provider(self, provider: IReportDataProvider) -> None:
        validate_provider(provider)
        if provider.id in self.providers:
            self.warn(f'the data provider "{provider.id}" is replaced')
        self.providers[provider.id] = provider

    def add_data_source(self, id_: str, handler: Callable[..., Any], info: Optional[Json] = None) -> None:
        """A source of the built-in ``code`` provider: ``handler(params, context)`` answers rows or ``{ columns, rows }``."""
        self.code.add(id_, handler, info)

    def add_exporter(self, exporter: IReportExporter) -> None:
        if not getattr(exporter, "format", None) or not callable(getattr(exporter, "export", None)):
            raise ValueError("an exporter needs a format and export()")
        self.exporters[exporter.format] = exporter

    async def run(self, id_: str, params: Optional[Json] = None, user: Optional[str] = None) -> Json:
        d = await self._require_definition(id_)
        return await self._execute(d, params or {}, "UTC", SYSTEM_CALLER.renamed(user), trigger="api", store=True, keep_rows=False)

    def use_delivery(self, delivery: Optional[IQdReportDelivery]) -> None:
        self.delivery = delivery

    def exporters_list(self) -> List[IReportExporter]:
        return list(self.exporters.values())

    # ------------------------------------------------------------ audit and access

    async def _audit(self, event: str, caller: ReportsCaller, target: str, details: str, properties: Optional[Json] = None) -> None:
        if self._audit_fn is None:
            return
        try:
            username = caller.name or "system"
            entry: Json = {"event": event, "username": username, "actor": username, "target": target, "details": details}
            if properties:
                entry["properties"] = properties
            await self._audit_fn(entry)
        except Exception as e:  # noqa: BLE001
            self.warn("audit failed", e)

    @staticmethod
    def require(caller: ReportsCaller, permission: str) -> None:
        if not caller.can(permission):
            raise ReportError(403, "forbidden", f"forbidden: missing permission {permission}")

    def _require_access(self, d: Json, caller: ReportsCaller, permission: str) -> None:
        self.require(caller, permission)
        rp = d.get("requiredPermission")
        if rp and not caller.can(rp):
            raise ReportError(403, "forbidden", f"forbidden: missing permission {rp}")

    # ------------------------------------------------------------ providers

    def provider(self, id_: str) -> IReportDataProvider:
        p = self.providers.get(id_)
        if p is None:
            raise ReportError.of("unknown_source", f'unknown data provider "{id_}"{valid_list("providers", list(self.providers))}')
        return p

    def provider_list(self, caller: ReportsCaller) -> List[Json]:
        self.require(caller, P.WRITE)
        return [{"id": p.id, "title": p.title or p.id} for p in self.providers.values()]

    async def list_sources(self, provider: Optional[str], caller: ReportsCaller) -> List[Json]:
        self.require(caller, P.WRITE)
        out: List[Json] = []
        for p in ([self.provider(provider)] if provider else list(self.providers.values())):
            for s in await maybe(p.sources(caller)):
                out.append({"provider": p.id, **s})
        return out

    async def _unknown_source(self, provider: IReportDataProvider, source: str, caller: ReportsCaller, details: Optional[Json] = None) -> ReportError:
        """The error of a source that does not exist, with the sources the caller may use."""
        usable = [x["id"] for x in await maybe(provider.sources(None)) if provider.can_use(caller, x["id"])]
        message = f'unknown source "{source}" of the provider "{provider.id}"{valid_list("sources", usable)}'
        return ReportError.of("unknown_source", message, details) if details else ReportError.of("unknown_source", message)

    async def _source_info(self, provider: IReportDataProvider, source: str) -> Optional[Json]:
        return next((s for s in await maybe(provider.sources(None)) if s["id"] == source), None)

    def _require_use(self, provider: IReportDataProvider, source: str, caller: ReportsCaller) -> None:
        if not provider.can_use(caller, source):
            raise ReportError.of("source_forbidden", f'you may not use the source "{source}"', {"provider": provider.id, "source": source})

    async def source_schema(self, provider_id: str, source: str, caller: ReportsCaller) -> Json:
        self.require(caller, P.WRITE)
        p = self.provider(provider_id)
        self._require_use(p, source, caller)
        info = await self._source_info(p, source)
        if info is None:
            raise await self._unknown_source(p, source, caller)
        if not overrides(p, "schema") or not (info.get("capabilities") or {}).get("schema", True):
            raise ReportError.of("schema_unsupported", f'the source "{source}" has no schema')
        return await maybe(p.schema(source, caller))

    async def compile(self, body: Optional[Json], caller: ReportsCaller) -> Json:
        self.require(caller, P.WRITE)
        body = body or {}
        p = self.provider(str(body.get("provider") or ""))
        source = str(body.get("source") or "")
        self._require_use(p, source, caller)
        if await self._source_info(p, source) is None:
            raise await self._unknown_source(p, source, caller)
        if not overrides(p, "compile"):
            raise ReportError.of("builder_unsupported", f'the provider "{p.id}" has no visual builder')
        if not isinstance(body.get("model"), dict):
            raise ReportError.of("invalid_definition", "model is required", {"path": "model"})
        compiled = await maybe(p.compile(source, body["model"], {}, lenient=True))
        return {"query": compiled["query"], "language": compiled.get("language", "text"), "parameters": compiled.get("parameters") or {}}

    async def _check_datasets(self, d: Json, caller: ReportsCaller) -> None:
        """Writing a UI report (save, preview, compile): the providers and sources exist, the caller may use them, and
        a query or a model is something the source accepts."""
        for i, ds in enumerate(d["datasets"]):
            src = ds["source"]
            path = f"datasets[{i}].source"
            p = self.provider(src["provider"])
            self._require_use(p, src["source"], caller)
            info = await self._source_info(p, src["source"])
            if info is None:
                raise await self._unknown_source(p, src["source"], caller, {"path": path})
            caps = info.get("capabilities") or {}
            if src.get("model") is not None and (not caps.get("builder") or not overrides(p, "compile")):
                raise ReportError.of("builder_unsupported", f'the source "{src["source"]}" has no visual builder', {"path": f"{path}.model"})
            if src.get("query") is not None and not caps.get("query"):
                raise ReportError.of("query_unsupported", f'the source "{src["source"]}" does not take queries', {"path": f"{path}.query"})
            if overrides(p, "validate"):
                await maybe(p.validate(ds, caller))

    # ------------------------------------------------------------ definitions

    async def find_definition(self, id_: str) -> Optional[Json]:
        found = self.code_reports.get(id_) or await self.store.get_definition(id_)
        return upgrade_definition(found) if found else None

    async def _require_definition(self, id_: str) -> Json:
        d = await self.find_definition(id_)
        if d is None:
            raise ReportError.of("not_found", f'the report "{id_}" does not exist')
        return d

    async def _all_definitions(self) -> List[Json]:
        ui = await self.store.list_definitions()
        return [*self.code_reports.values(), *[upgrade_definition(d) for d in ui if d["id"] not in self.code_reports]]

    @staticmethod
    def _favorite_key(caller: ReportsCaller) -> Optional[str]:
        return caller.user_id or caller.name or (None if caller.signed_in else "_")

    async def list_reports(self, query: Json, caller: ReportsCaller) -> Json:
        self.require(caller, P.READ)
        key = self._favorite_key(caller)
        favorites = set(await self.store.list_favorites(key) if key else [])
        q = (query.get("q") or "").strip().lower()
        items = [
            d for d in await self._all_definitions()
            if (not d.get("requiredPermission") or caller.can(d["requiredPermission"]))
            and (not q or q in f"{d['id']} {d['title']} {d.get('description') or ''} {d.get('category') or ''}".lower())
            and (not query.get("category") or d.get("category") == query["category"])
            and (not query.get("origin") or d["origin"] == query["origin"] or self.origins.get(d["id"], {}).get("source") == query["origin"])
            and (not query.get("favorite") or d["id"] in favorites)
        ]
        items.sort(key=lambda d: (d["title"].casefold(), d["id"]))
        size = min(100, max(1, int(query.get("size") or 25)))
        page = max(1, int(query.get("page") or 1))
        out = []
        for d in items[(page - 1) * size: page * size]:
            item: Json = {"id": d["id"], "title": d["title"]}
            for k in ("description", "category", "icon"):
                if d.get(k):
                    item[k] = d[k]
            item.update({"origin": d["origin"], "version": d["version"]})
            item.update(self._origin_fields(d["id"]))
            for k in ("requiredPermission", "updatedAt"):
                if d.get(k):
                    item[k] = d[k]
            item.update({"favorite": d["id"] in favorites, "parameters": len(d["parameters"]), "datasets": len(d["datasets"]), "blocks": len(d["blocks"])})
            out.append(item)
        return {"items": out, "total": len(items)}

    async def categories(self, caller: ReportsCaller) -> List[str]:
        self.require(caller, P.READ)
        return sorted({d["category"] for d in await self._all_definitions() if d.get("category") and (not d.get("requiredPermission") or caller.can(d["requiredPermission"]))})

    def _origin_fields(self, id_: str) -> Json:
        info = self.origins.get(id_)
        if not info:
            return {}
        out: Json = {"originSource": info["source"], "originTitle": self.definition_sources.title_of(info["source"])}
        if info.get("detail"):
            out["originDetail"] = info["detail"]
        return out

    async def get_report(self, id_: str, caller: ReportsCaller) -> Json:
        d = await self._require_definition(id_)
        self._require_access(d, caller, P.READ)
        return {**d, **self._origin_fields(id_)}

    def _stamp(self, d: Json, caller: ReportsCaller, version: int, created_at: Optional[str] = None) -> Json:
        now = self._iso()
        out = {**d, "origin": "ui", "version": version, "createdAt": created_at or now, "updatedAt": now}
        if caller.name:
            out["updatedBy"] = caller.name
        return out

    async def check_create(self, body: Any, caller: ReportsCaller) -> Json:
        """What ``create_report`` checks before it writes: the permission, the definition, the sources the caller may use and a free id.  Writes nothing."""
        self.require(caller, P.WRITE)
        d = validate_definition(upgrade_definition(body))
        await self._check_datasets(d, caller)
        if await self.find_definition(d["id"]):
            raise ReportError.of("id_taken", f'the id "{d["id"]}" is taken')
        return d

    async def create_report(self, body: Any, caller: ReportsCaller) -> Json:
        d = await self.check_create(body, caller)
        saved = self._stamp(d, caller, 1)
        if not await self.store.save_definition(saved):
            raise ReportError.of("id_taken", f'the id "{d["id"]}" is taken')
        await self._audit("reports.report.create", caller, f"reports:report/{d['id']}", f"Report created: {d['title']}", {"id": d["id"]})
        return saved

    async def check_update(self, id_: str, body: Any, caller: ReportsCaller) -> tuple[Json, Json]:
        """What ``update_report`` checks before it writes (a code report, a missing one, the definition, a stale version, the sources): the definition and the
        saved one.  Writes nothing."""
        self.require(caller, P.WRITE)
        if id_ in self.code_reports:
            raise ReportError.of("code_report", f'"{id_}" comes from code and cannot be changed here')
        current = await self.store.get_definition(id_)
        if current is None:
            raise ReportError.of("not_found", f'the report "{id_}" does not exist')
        d = validate_definition(upgrade_definition({**(body if isinstance(body, dict) else {}), "id": id_}))
        version = body.get("version") if isinstance(body, dict) else None
        if isinstance(version, bool) or not isinstance(version, int) or version != current["version"]:
            raise ReportError.of("stale_version", "the report was changed by someone else; reload it and apply your change again", {"version": current["version"]})
        await self._check_datasets(d, caller)
        return d, current

    async def update_report(self, id_: str, body: Any, caller: ReportsCaller) -> Json:
        d, current = await self.check_update(id_, body, caller)
        saved = self._stamp(d, caller, current["version"] + 1, current.get("createdAt"))
        if not await self.store.save_definition(saved, current["version"]):
            raise ReportError.of("stale_version", "the report was changed by someone else; reload it and apply your change again")
        await self._audit("reports.report.update", caller, f"reports:report/{id_}", f"Report updated: {d['title']}", {"id": id_, "version": saved["version"]})
        return saved

    async def delete_report(self, id_: str, caller: ReportsCaller) -> None:
        self.require(caller, P.WRITE)
        if id_ in self.code_reports:
            raise ReportError.of("code_report", f'"{id_}" comes from code and cannot be deleted')
        d = await self.store.get_definition(id_)
        if d is None:
            raise ReportError.of("not_found", f'the report "{id_}" does not exist')
        for s in await self.store.list_schedules(id_):
            await self._unregister_job(s["id"])
            await self.store.delete_schedule(s["id"])
        await self._remove_run_files(await self.store.delete_runs(report_id=id_))
        await self.store.delete_favorites(id_)
        await self.store.delete_definition(id_)
        self.origins.pop(id_, None)
        await self._audit("reports.report.delete", caller, f"reports:report/{id_}", f"Report deleted: {d['title']}", {"id": id_})
        await self._publish_changed()

    async def duplicate_report(self, id_: str, body: Optional[Json], caller: ReportsCaller) -> Json:
        self.require(caller, P.WRITE)
        source = await self._require_definition(id_)
        new_id = (body or {}).get("id")
        if not new_id:
            new_id = f"{id_}-copy"[:64]
            n = 2
            while await self.find_definition(new_id):
                new_id = f"{id_[:58]}-copy{n}"
                n += 1
        d = validate_definition({**source, "id": new_id, "title": (body or {}).get("title") or f"{source['title']} (copy)", "origin": "ui", "version": 1})
        await self._check_datasets(d, caller)
        if await self.find_definition(d["id"]):
            raise ReportError.of("id_taken", f'the id "{d["id"]}" is taken')
        saved = self._stamp(d, caller, 1)
        await self.store.save_definition(saved)
        await self._audit("reports.report.duplicate", caller, f"reports:report/{d['id']}", f"Report duplicated from {id_}", {"id": d["id"], "from": id_})
        return saved

    async def import_report(self, body: Optional[Json], caller: ReportsCaller) -> Json:
        self.require(caller, P.WRITE)
        d = validate_definition(upgrade_definition((body or {}).get("definition")))
        await self._check_datasets(d, caller)
        if d["id"] in self.code_reports:
            raise ReportError.of("code_report", f'"{d["id"]}" comes from code and cannot be replaced')
        current = await self.store.get_definition(d["id"])
        if current and not (body or {}).get("overwrite"):
            raise ReportError.of("id_taken", f'the id "{d["id"]}" is taken')
        saved = self._stamp(d, caller, current["version"] + 1 if current else 1, current.get("createdAt") if current else None)
        if not await self.store.save_definition(saved, current["version"] if current else None):
            raise ReportError.of("id_taken", f'the id "{d["id"]}" is taken')
        await self._audit("reports.report.import", caller, f"reports:report/{d['id']}", f"Report imported: {d['title']}", {"id": d["id"], "overwrite": bool(current)})
        return saved

    async def definition_json(self, id_: str, caller: ReportsCaller) -> Json:
        d = await self._require_definition(id_)
        self._require_access(d, caller, P.READ)
        return d

    async def preview(self, body: Optional[Json], caller: ReportsCaller) -> Json:
        self.require(caller, P.WRITE)
        body = body or {}
        d = validate_definition(upgrade_definition(body.get("definition")))
        await self._check_datasets(d, caller)
        try:
            max_rows = int(body.get("maxRows") or 200)
        except (TypeError, ValueError):
            max_rows = 200
        max_rows = min(200, max(1, max_rows))
        return await self._execute(d, body.get("params") or {}, body.get("timeZone") or "UTC", caller, trigger="manual", store=False, keep_rows=False, max_rows=max_rows)

    # ------------------------------------------------------------ runs

    async def _execute(self, d: Json, params: Json, time_zone: str, caller: ReportsCaller, *, trigger: str, store: bool, keep_rows: bool, max_rows: Optional[int] = None,
                       run_id: Optional[str] = None, replace: bool = False) -> Json:
        if not isinstance(params, dict):
            raise ReportError.of("invalid_parameter", "params must be an object", {"parameter": "params"})
        s = self.settings
        timeout_ms = s.timeout_seconds * 1000
        started = time.monotonic()
        services = self.services()

        async def execute_dataset(dataset: Json, bound: Json, signal: Any, context: Any) -> Json:
            src = dataset["source"]
            provider = self.provider(src["provider"])
            left = max(1.0, timeout_ms - (time.monotonic() - started) * 1000)
            request = ReportDataRequest(
                source=src["source"], query=src.get("query"), model=src.get("model"), options=dict(src.get("options") or {}),
                parameters=bound, resolved=context.resolved, max_rows=context.max_rows, timeout_ms=left, signal=signal,
                time_zone=context.time_zone, user=context.user, caller=None, services=services,
            )
            result = await maybe(provider.execute(request))
            if isinstance(result, list):
                return {"rows": result}
            return {"columns": result.get("columns"), "rows": result.get("rows") or [], "truncated": bool(result.get("truncated"))}

        run = await run_report(
            definition=d, params=params, time_zone=time_zone, user=caller.name, trigger=trigger, now=self.now(),
            max_rows=max_rows or s.max_rows, timeout_ms=timeout_ms, execute_dataset=execute_dataset, run_id=run_id,
        )
        run.setdefault("files", [])
        if store:
            stored = to_stored_run(run, keep_rows)
            if replace:
                # The finished run keeps the request it was handed over with (the status view says what kind of work it was)
                row = await self.store.get_run(run["id"])
                work = ((row or {}).get("summary") or {}).get("work")
                held = {**stored, "status": "running"} if stored["status"] != "failed" else stored
                await self.store.replace_run({**held, "summary": {**stored["summary"], "work": work}} if work else held)
            else:
                await self.store.save_run(stored)
        return run

    async def run_report_by_id(self, id_: str, body: Optional[Json], caller: ReportsCaller) -> Json:
        d = await self._require_definition(id_)
        self._require_access(d, caller, P.RUN)
        body = body or {}
        return await self._execute(d, body.get("params") or {}, body.get("timeZone") or "UTC", caller, trigger="manual", store=True, keep_rows=False)

    async def list_runs(self, report_id: str, query: Json, caller: ReportsCaller) -> Json:
        d = await self._require_definition(report_id)
        self._require_access(d, caller, P.READ)
        size = min(100, max(1, int(query.get("size") or 25)))
        page = max(1, int(query.get("page") or 1))
        items, total = await self.store.list_runs(report_id, (page - 1) * size, size)
        out = []
        for s in items:
            r = from_stored_run(s)
            for k in ("datasets", "charts", "texts"):
                r.pop(k, None)
            r["stats"] = s["summary"]["stats"]
            out.append(r)
        return {"items": out, "total": total}

    async def get_run(self, report_id: str, run_id: str, caller: ReportsCaller) -> Json:
        d = await self._require_definition(report_id)
        self._require_access(d, caller, P.READ)
        return from_stored_run(await self._require_stored_run(report_id, run_id))

    async def _require_stored_run(self, report_id: str, run_id: str) -> Json:
        stored = await self.store.get_run(run_id) if _SAFE_ID.match(run_id or "") else None
        if not stored or stored["reportId"] != report_id:
            raise ReportError.of("not_found", f'the run "{run_id}" does not exist')
        return stored

    # ------------------------------------------------------------ files and exports

    def _file_dir(self, run_id: str) -> str:
        return os.path.join(self.files_dir, run_id)

    async def _write_file(self, run_id: str, name: str, data: bytes) -> None:
        def write() -> None:
            os.makedirs(self._file_dir(run_id), exist_ok=True)
            with open(os.path.join(self._file_dir(run_id), name), "wb") as f:
                f.write(data)

        await asyncio.to_thread(write)

    async def _read_file(self, run_id: str, name: str) -> Optional[bytes]:
        if not _SAFE_ID.match(name) or name.startswith("."):
            return None

        def read() -> Optional[bytes]:
            try:
                with open(os.path.join(self._file_dir(run_id), name), "rb") as f:
                    return f.read()
            except OSError:
                return None

        return await asyncio.to_thread(read)

    async def _remove_run_files(self, ids: List[str]) -> None:
        import shutil

        for i in ids:
            if _SAFE_ID.match(i):
                await asyncio.to_thread(shutil.rmtree, self._file_dir(i), True)

    def _describe(self, exporter: IReportExporter, run: Json, options: Json) -> Json:
        return exporter.describe(run, options)

    @staticmethod
    def _part(options: Json) -> Optional[str]:
        part = options.get("dataset") or options.get("block")
        return str(part) if part and _SAFE_ID.match(str(part)) else None

    async def _make_file(self, run: Json, d: Json, fmt: str, options: Json, persist: bool) -> ExportedFile:
        exporter = self.exporters.get(fmt)
        if exporter is None:
            raise ReportError.of("format_unavailable", f'the format "{fmt}" is not available', {"format": fmt})
        data = await maybe(exporter.export(run, d, options))
        desc = self._describe(exporter, run, options)
        name = export_file_name(run, desc["extension"], self._part(options))
        if persist:
            await self._write_file(run["id"], name, data)
            entry = {"format": fmt, "name": name, "size": len(data), "createdAt": self._iso()}
            run["files"] = [*[f for f in run.get("files", []) if f["name"] != name], entry]
            await self.store.update_run(run["id"], files=run["files"])
        return ExportedFile(name, desc["contentType"], data, run)

    async def export_report(self, id_: str, q: Json, caller: ReportsCaller) -> ExportedFile:
        d = await self._require_definition(id_)
        self._require_access(d, caller, P.RUN)
        fmt = str(q.get("format") or "")
        if fmt not in self.exporters:
            raise ReportError.of("format_unavailable", f'the format "{fmt}" is not available', {"format": fmt})
        run = await self._execute(d, q.get("params") or {}, q.get("timeZone") or "UTC", caller, trigger="export", store=True, keep_rows=True)
        options = {k: q[k] for k in ("dataset", "block", "separator", "pageSize", "landscape") if q.get(k) is not None}
        file = await self._make_file(run, d, fmt, options, True)
        await self._audit("reports.export", caller, f"reports:report/{id_}", f"Report exported as {fmt}", {"format": fmt, "runId": run["id"]})
        return file

    async def export_report_or_queue(self, id_: str, q: Json, caller: ReportsCaller) -> "ExportedFile | QueuedWork":
        """``GET|POST /reports/{id}/export``: the file, or, when this process lacks the format and a live worker has it, the run
        handed to the worker (HTTP 202, contract section 18)."""
        fmt = str(q.get("format") or "")
        if fmt not in self.exporters:
            d = await self._require_definition(id_)
            self._require_access(d, caller, P.RUN)
            return await self._queue_export(d, fmt, {"params": q.get("params") or {}, "timeZone": q.get("timeZone") or "UTC", **self._work_options(q)}, caller)
        return await self.export_report(id_, q, caller)

    async def export_stored_run_or_queue(self, report_id: str, run_id: str, q: Json, caller: ReportsCaller) -> "ExportedFile | QueuedWork":
        """``GET /reports/{id}/runs/{runId}/export``: the file, or the export handed to a worker (the stored run's rows are reused)."""
        fmt = str(q.get("format") or "")
        d = await self._require_definition(report_id)
        self._require_access(d, caller, P.RUN)
        stored = await self._require_stored_run(report_id, run_id)
        if fmt not in self.exporters and self._cached_file_of(stored, fmt, q) is None:
            await self._require_worker_for(fmt)
            if stored.get("data") is None:
                raise ReportError.of("not_found", "the rows of this run were not kept, so it cannot be exported; run the report again")
            return await self._queue_export(d, fmt, {"params": stored["params"], "timeZone": stored["timeZone"], "sourceRunId": run_id, **self._work_options(q)}, caller)
        return await self.export_stored_run(report_id, run_id, q, caller)

    @staticmethod
    def _work_options(q: Json) -> Json:
        return {k: q[k] for k in ("dataset", "block", "separator", "pageSize", "landscape") if q.get(k) is not None}

    @staticmethod
    def _cached_file_of(stored: Json, fmt: str, q: Json) -> Optional[Json]:
        """The file of a stored run in ``fmt`` that is already made (a worker may have made it in a format this process lacks)."""
        if q.get("dataset") or q.get("block"):
            return None
        return next((f for f in stored["files"] if f["format"] == fmt), None)

    async def export_stored_run(self, report_id: str, run_id: str, q: Json, caller: ReportsCaller) -> ExportedFile:
        d = await self._require_definition(report_id)
        self._require_access(d, caller, P.RUN)
        stored = await self._require_stored_run(report_id, run_id)
        fmt = str(q.get("format") or "")
        exporter = self.exporters.get(fmt)
        if exporter is None:
            # A format only a worker has: serve the file the worker already made for this run
            made = self._cached_file_of(stored, fmt, q)
            data = await self._read_file(stored["id"], made["name"]) if made else None
            if made and data is not None:
                return ExportedFile(made["name"], content_type_of_file(made["name"]), data, from_stored_run(stored))
            raise ReportError.of("format_unavailable", f'the format "{fmt}" is not available', {"format": fmt})
        run = from_stored_run(stored)
        options = {k: q[k] for k in ("dataset", "block", "separator", "pageSize", "landscape") if q.get(k) is not None}
        desc = self._describe(exporter, run, options)
        cached_name = export_file_name(run, desc["extension"], self._part(options))
        cached = await self._read_file(run["id"], cached_name)
        if cached is not None and any(f["name"] == cached_name for f in run["files"]):
            return ExportedFile(cached_name, desc["contentType"], cached, run)
        if not run["rowsKept"]:
            raise ReportError.of("not_found", "the rows of this run were not kept, so it cannot be exported; run the report again")
        file = await self._make_file(run, d, fmt, options, True)
        await self._audit("reports.export", caller, f"reports:report/{report_id}", f"Run exported as {fmt}", {"format": fmt, "runId": run_id})
        return file

    # ------------------------------------------------------------ signed links

    def _sign(self, payload: str) -> str:
        return _b64u(hmac.new(self.link_secret.encode(), payload.encode(), hashlib.sha256).digest())

    def make_token(self, run_id: str, fmt: str, expires_at_seconds: int) -> str:
        payload = _b64u(f"{run_id}.{fmt}.{expires_at_seconds}")
        return f"{payload}.{self._sign(payload)}"

    def _link_base(self) -> str:
        return (self.public_base_url or current_origin() or "").rstrip("/")

    def link_url(self, token: str) -> str:
        return f"{self._link_base()}/api/qd/reports/files/{token}"

    async def create_link(self, report_id: str, run_id: str, body: Optional[Json], caller: ReportsCaller) -> Json:
        d = await self._require_definition(report_id)
        self._require_access(d, caller, P.RUN)
        stored = await self._require_stored_run(report_id, run_id)
        fmt = str((body or {}).get("format") or "")
        file = await self._file_of_run(stored, d, fmt)
        max_hours = self.settings.run_retention_days * 24
        raw = (body or {}).get("expiresInHours")
        try:
            hours = min(24, max_hours) if raw is None else float(raw)
        except (TypeError, ValueError):
            hours = -1
        if isinstance(raw, bool) or not hours > 0 or hours > max_hours:
            raise ReportError.of("invalid_parameter", f"expiresInHours is from 1 to {max_hours}", {"parameter": "expiresInHours"})
        expiry = int(self.now().timestamp() + hours * 3600)
        token = self.make_token(run_id, fmt, expiry)
        expires_at = self._iso(datetime.fromtimestamp(expiry, timezone.utc))
        await self._audit("reports.link.create", caller, f"reports:report/{report_id}", f"Download link made for {file[0]}", {"runId": run_id, "format": fmt, "expiresAt": expires_at})
        return {"url": self.link_url(token), "token": token, "expiresAt": expires_at, "name": file[0]}

    async def _file_of_run(self, stored: Json, d: Json, fmt: str) -> "tuple[str, bytes]":
        existing = next((f for f in stored["files"] if f["format"] == fmt), None)
        if existing:
            data = await self._read_file(stored["id"], existing["name"])
            if data is not None:
                return existing["name"], data
        if fmt not in self.exporters:
            raise ReportError.of("format_unavailable", f'the format "{fmt}" is not available', {"format": fmt})
        if stored.get("data") is None:
            raise ReportError.of("not_found", "the rows of this run were not kept, so no file can be made; run the report again")
        file = await self._make_file(from_stored_run(stored), d, fmt, {}, True)
        return file.name, file.bytes

    async def file_by_token(self, token: str) -> ExportedFile:
        def bad() -> ReportError:
            return ReportError.of("not_found", "this link is not valid")

        parts = str(token).split(".")
        if len(parts) != 2:
            raise bad()
        if not hmac.compare_digest(self._sign(parts[0]).encode(), parts[1].encode()):
            raise bad()
        try:
            run_id, fmt, expiry = _unb64u(parts[0]).decode().split(".")
        except (ValueError, UnicodeDecodeError):
            raise bad() from None
        if not run_id or not fmt or not expiry.isdigit() or not _SAFE_ID.match(run_id):
            raise bad()
        if int(expiry) < self.now().timestamp():
            raise ReportError(410, "link_expired", "this link has expired")
        stored = await self.store.get_run(run_id)
        d = await self.find_definition(stored["reportId"]) if stored else None
        if not stored or not d:
            raise bad()
        name, data = await self._file_of_run(stored, d, fmt)
        return ExportedFile(name, content_type_of_file(name), data, from_stored_run(stored))

    # ------------------------------------------------------------ favorites

    async def set_favorite(self, id_: str, favorite: bool, caller: ReportsCaller) -> None:
        d = await self._require_definition(id_)
        self._require_access(d, caller, P.READ)
        key = self._favorite_key(caller)
        if not key:
            raise ReportError(403, "forbidden", "favorites need a signed-in user")
        await self.store.set_favorite(key, id_, favorite)

    # ------------------------------------------------------------ schedules

    def _require_jobs(self) -> Any:
        s = self.scheduler
        if s is None:
            raise ReportError.of("jobs_unavailable", "schedules need the jobs plugin")
        return s

    async def _validate_schedule(self, d: Json, body: Json, current: Optional[Json] = None) -> Json:
        def bad(message: str, field: str) -> ReportError:
            return ReportError.of("invalid_definition", message, {"path": field})

        name = str(body.get("name", (current or {}).get("name", "")) or "").strip()
        if not name or len(name) > 200:
            raise bad("name is required (up to 200 characters)", "name")
        cron = str(body.get("cron", (current or {}).get("cron", "")) or "").strip()
        if len(cron.split()) != 5:
            raise bad("cron needs five fields (minute hour day month weekday)", "cron")
        from croniter import croniter

        if not croniter.is_valid(cron):
            raise bad("cron is not a valid expression", "cron")
        time_zone = str(body.get("timeZone", (current or {}).get("timeZone", "UTC")) or "UTC")
        if not is_valid_time_zone(time_zone):
            raise bad(f'unknown time zone "{time_zone}"', "timeZone")
        params = body.get("params", (current or {}).get("params", {}))
        params = {} if params is None else params
        if not isinstance(params, dict):
            raise bad("params must be an object", "params")
        resolve_params(d, params, time_zone, self.now())
        formats = body.get("formats", (current or {}).get("formats", ["html"]))
        if not isinstance(formats, list) or not formats or any(not isinstance(f, str) for f in formats):
            raise bad("formats must be a list of format names", "formats")
        workers = await self.live_worker_formats() if any(f not in self.exporters for f in formats) else set()
        # A format only a worker has is allowed: the worker makes the schedule's files
        for f in formats:
            if f not in self.exporters and f not in workers:
                raise ReportError.of("format_unavailable", no_worker_message(f) if self.scheduler is not None else f'the format "{f}" is not available', {"format": f})
        raw = body["delivery"] if "delivery" in body else (current or {}).get("delivery")
        delivery: Optional[Json] = None
        if raw is not None:
            kind = raw.get("kind") if isinstance(raw, dict) else None
            if kind == "hook":
                delivery = {"kind": "hook"}
            elif kind == "messaging":
                if raw.get("channel") not in ("email", "sms", "push", "chat"):
                    raise bad("channel is email, sms, push or chat", "delivery.channel")
                to = raw.get("to")
                if not isinstance(to, list) or not 1 <= len(to) <= 100 or any(not isinstance(t, str) or not t.strip() for t in to):
                    raise bad("to needs one to 100 recipients (addresses or user:<id>)", "delivery.to")
                delivery = {"kind": "messaging", "channel": raw["channel"], "to": [t.strip() for t in to], "attach": raw.get("attach") is True}
            else:
                raise bad("delivery.kind is messaging or hook", "delivery.kind")
        enabled = (current or {}).get("enabled", True) if "enabled" not in body else body["enabled"] is True
        return {"name": name, "cron": cron, "timeZone": time_zone, "params": params, "formats": list(formats), "delivery": delivery, "enabled": enabled}

    async def list_schedules(self, report_id: str, caller: ReportsCaller) -> List[Json]:
        d = await self._require_definition(report_id)
        self._require_access(d, caller, P.SCHEDULE)
        self._require_jobs()
        return await self.store.list_schedules(report_id)

    async def create_schedule(self, report_id: str, body: Optional[Json], caller: ReportsCaller) -> Json:
        d = await self._require_definition(report_id)
        self._require_access(d, caller, P.SCHEDULE)
        self._require_jobs()
        fields = await self._validate_schedule(d, body or {})
        now = self._iso()
        schedule = {"id": str(uuid.uuid4()), "reportId": report_id, **fields, "lastRunAt": None, "lastRunId": None, "lastStatus": None, "createdAt": now, "updatedAt": now}
        await self.store.save_schedule(schedule)
        await self._sync_job(schedule)
        await self._audit("reports.schedule.create", caller, f"reports:schedule/{schedule['id']}", f"Schedule created: {schedule['name']}", {"reportId": report_id, "cron": schedule["cron"]})
        await self._publish_changed()
        return schedule

    async def update_schedule(self, report_id: str, schedule_id: str, body: Optional[Json], caller: ReportsCaller) -> Json:
        d = await self._require_definition(report_id)
        self._require_access(d, caller, P.SCHEDULE)
        self._require_jobs()
        current = await self._require_schedule(report_id, schedule_id)
        fields = await self._validate_schedule(d, body or {}, current)
        schedule = {**current, **fields, "updatedAt": self._iso()}
        await self.store.save_schedule(schedule)
        await self._sync_job(schedule)
        await self._audit("reports.schedule.update", caller, f"reports:schedule/{schedule_id}", f"Schedule updated: {schedule['name']}", {"reportId": report_id})
        await self._publish_changed()
        return schedule

    async def delete_schedule(self, report_id: str, schedule_id: str, caller: ReportsCaller) -> None:
        d = await self._require_definition(report_id)
        self._require_access(d, caller, P.SCHEDULE)
        self._require_jobs()
        current = await self._require_schedule(report_id, schedule_id)
        await self.store.delete_schedule(schedule_id)
        await self._unregister_job(schedule_id)
        await self._audit("reports.schedule.delete", caller, f"reports:schedule/{schedule_id}", f"Schedule deleted: {current['name']}", {"reportId": report_id})
        await self._publish_changed()

    async def run_schedule_now(self, report_id: str, schedule_id: str, caller: ReportsCaller) -> "Json | QueuedWork":
        """Runs a schedule now. A process that does not run the background work, or lacks a format of the schedule that a live
        worker has, hands the run to the worker (a ``queued`` run, contract section 18) and answers a :class:`QueuedWork`."""
        d = await self._require_definition(report_id)
        self._require_access(d, caller, P.SCHEDULE)
        self._require_jobs()
        schedule = await self._require_schedule(report_id, schedule_id)
        missing = [f for f in schedule["formats"] if f not in self.exporters]
        hand_off = not self.background
        if not hand_off and missing:
            workers = await self.live_worker_formats()
            lacking = [f for f in missing if f not in workers]
            if lacking:
                raise ReportError.of("format_unavailable", no_worker_message(lacking[0]), {"format": lacking[0]})
            hand_off = True
        await self._audit("reports.schedule.run", caller, f"reports:schedule/{schedule_id}", "Schedule run now (handed to the worker)" if hand_off else "Schedule run now",
                          {"reportId": report_id, **({"queued": True} if hand_off else {})})
        if not hand_off:
            return await self.run_schedule(schedule_id)
        queued = await self._queue_run(d, "schedule", {"kind": "schedule", "scheduleId": schedule_id, "params": schedule["params"], "timeZone": schedule["timeZone"]}, caller)
        return QueuedWork({**queued, "job": schedule_job_id(schedule_id)})

    async def _require_schedule(self, report_id: str, schedule_id: str) -> Json:
        s = await self.store.get_schedule(schedule_id)
        if not s or s["reportId"] != report_id:
            raise ReportError.of("not_found", f'the schedule "{schedule_id}" does not exist')
        return s

    async def run_schedule(self, schedule_id: str, handed_run_id: Optional[str] = None) -> Json:
        """Runs a schedule: the report with the schedule's parameters (presets resolved now in its time zone), its files, then the
        delivery. ``handed_run_id``: the queued run a worker took for it, which becomes this run."""
        try:
            return await self._run_schedule_core(schedule_id, handed_run_id)
        except Exception as err:
            if handed_run_id:
                await self._fail_work(handed_run_id, err)
            raise

    async def _run_schedule_core(self, schedule_id: str, handed_run_id: Optional[str] = None) -> Json:
        s = await self.store.get_schedule(schedule_id)
        if s is None:
            raise ReportError.of("not_found", f'the schedule "{schedule_id}" does not exist')
        d = await self.find_definition(s["reportId"])

        async def finish(run: Optional[Json], status: str) -> None:
            await self.store.save_schedule({**s, "lastRunAt": run["startedAt"] if run else self._iso(), "lastRunId": run["id"] if run else None, "lastStatus": status})

        if d is None:
            await finish(None, "failed")
            raise ReportError.of("not_found", f'the report "{s["reportId"]}" of the schedule does not exist')
        caller = SYSTEM_CALLER.renamed(f"schedule:{s['name']}")
        run = await self._execute(d, s["params"], s["timeZone"], caller, trigger="schedule", store=True, keep_rows=True,
                                  **({"run_id": handed_run_id, "replace": True} if handed_run_id else {}))
        if run["status"] == "failed":
            await finish(run, "failed")
            first = next((x["error"]["message"] for x in run["datasets"].values() if x.get("error")), "no dataset ran")
            raise ReportError(500, "run_failed", f"the run failed: {first}")
        files: List[DeliveredFile] = []
        for fmt in s["formats"]:
            file = await self._make_file(run, d, fmt, {}, True)
            token = self.make_token(run["id"], fmt, int(self.now().timestamp() + self.settings.run_retention_days * 86400))
            files.append(DeliveredFile(fmt, file.name, len(file.bytes), file.content_type, file.bytes, self.link_url(token)))
        try:
            await self._deliver(run, files, s, d)
        except Exception as e:
            await finish(run, "delivery_failed")
            if isinstance(e, ReportError):
                raise
            raise ReportError(502, "delivery_failed", f"the delivery failed: {e}") from e
        await self._settle_work(run)
        await finish(run, run["status"])
        return run

    async def _deliver(self, run: Json, files: List[DeliveredFile], schedule: Json, d: Json) -> None:
        dv = schedule.get("delivery")
        if not dv:
            return
        if dv["kind"] == "hook":
            if self.delivery is None:
                raise RuntimeError("no delivery hook is registered (use_delivery)")
            await maybe(self.delivery.deliver(run, files, schedule))
            return
        messaging = self._messaging()
        if messaging is None:
            raise RuntimeError("the messaging plugin is not loaded")
        self._ensure_templates(messaging)
        attach = bool(dv.get("attach")) and bool(messaging.supports_attachments(dv["channel"]))
        # Without a request, links need publicBaseUrl: files are attached when possible, else the text has no links
        linkable = bool(self._link_base())
        if not attach and not linkable:
            self._warn_once("links", "scheduled deliveries need publicBaseUrl to link files: the messages are sent without download links")
        stats = []
        for b in d["blocks"]:
            if b["type"] != "stat":
                continue
            st = run["stats"].get(b["id"])
            value = "–" if st is None or st.get("value") is None else format_stat(st["value"], b, run, d)
            stats.append({"label": b.get("label") or b.get("title") or b["id"], "value": value})
        data = {
            "report": {"id": d["id"], "title": d["title"]},
            "run": {"id": run["id"], "date": run["startedAt"][:10], "startedAt": run["startedAt"], "status": run["status"], "timeZone": run["timeZone"]},
            "stats": stats,
            "files": [{"format": f.format, "name": f.name, "size": f.size, "url": "" if attach or not linkable else f.url} for f in files],
            "attached": attach,
        }
        base: Json = {"channel": dv["channel"], "template": DELIVERY_TEMPLATE, "data": data, "timeZone": run["timeZone"]}
        if attach:
            base["attachments"] = [{"name": f.name, "contentType": f.content_type.split(";")[0], "content": f.bytes} for f in files]
        addresses = [t for t in dv["to"] if not t.startswith("user:")]
        users = [t[5:] for t in dv["to"] if t.startswith("user:")]
        if addresses:
            await messaging.send({**base, "to": addresses})
        for uid in users:
            await messaging.send({**base, "userId": uid})

    def _ensure_templates(self, messaging: Any) -> None:
        """The default templates of ``reports.run.delivered`` (an admin's override wins), added once per messaging service."""
        if self._templates_for is messaging:
            return
        from qodalis_server_messaging.service import TemplateDefault

        lst = "{{#each stats}}- {{ this.label }}: {{ this.value }}\n{{/each}}"
        files = "{{#each files}}- {{ this.name }}{{#if this.url}}: {{ this.url }}{{/if}}\n{{/each}}"
        text = f"{{{{ report.title }}}} — {{{{ run.date }}}}\n\n{lst}\n{files}"
        html = ("<h2>{{ report.title }}</h2><p>{{ run.date }}</p><ul>{{#each stats}}<li>{{ this.label }}: <b>{{ this.value }}</b></li>{{/each}}</ul>"
                "<ul>{{#each files}}<li>{{ this.name }}{{#if this.url}}: {{ this.url }}{{/if}}</li>{{/each}}</ul>")
        messaging.register_template(TemplateDefault(key=DELIVERY_TEMPLATE, channel="email", subject="{{ report.title }} — {{ run.date }}", text=text, html=html))
        messaging.register_template(TemplateDefault(key=DELIVERY_TEMPLATE, channel="chat", text=text))
        self._templates_for = messaging

    # ------------------------------------------------------------ schedule jobs

    def _make_job(self, schedule_id: str) -> Any:
        service = self

        class _ScheduleJob(_job_base()):  # type: ignore[misc]
            async def execute_async(self, context: Any, cancellation_event: Any) -> None:
                handed = service._handed_runs.pop(schedule_id, None)
                run = await service.run_schedule(schedule_id, handed)
                context.properties["runId"] = run["id"]
                context.properties["status"] = run["status"]
                context.logger.info(f"Report {run['reportId']} ran: {run['status']}")

        return _ScheduleJob()

    async def _sync_job(self, s: Json) -> None:
        scheduler = self.scheduler
        if scheduler is None or not self.background:
            return
        from qodalis_server_abstractions.jobs import QdJobOptions

        job_id = schedule_job_id(s["id"])
        known = self._jobs.get(s["id"])
        state = f"{s['cron']}|{s['enabled']}|{s['timeZone']}"
        if known == state:
            return
        try:
            if known is None:
                scheduler.register(self._make_job(s["id"]), QdJobOptions(
                    id=job_id, name=f"Reports: {s['name']}", description=f"Runs the report {s['reportId']} ({s['cron']})", group="reports",
                    tags=["reports", f"report:{s['reportId']}"], schedule=s["cron"], time_zone=s["timeZone"], max_retries=0, overlap_policy="skip",
                ))
                if not s["enabled"]:
                    # Registered active, then paused: a job registered with enabled=False is "stopped" and cannot be resumed
                    await scheduler.pause(job_id)
            else:
                old_cron, old_enabled, old_zone = known.split("|")
                if old_cron != s["cron"] or old_zone != s["timeZone"]:
                    await scheduler.update_options(job_id, schedule=s["cron"], time_zone=s["timeZone"])
                if old_enabled != str(s["enabled"]):
                    try:
                        await (scheduler.resume(job_id) if s["enabled"] else scheduler.pause(job_id))
                    except Exception as e:  # noqa: BLE001 - already paused or running
                        if not re.search("already|not.paused|not paused", str(e), re.I):
                            self.warn(f"toggling job {job_id}", e)
            self._jobs[s["id"]] = state
        except Exception as e:  # noqa: BLE001
            self.warn(f"registering job {job_id}", e)

    async def _unregister_job(self, schedule_id: str) -> None:
        if self._jobs.pop(schedule_id, None) is not None:
            scheduler = self.scheduler
            if scheduler is not None:
                try:
                    await scheduler.unregister(schedule_job_id(schedule_id))
                except Exception as e:  # noqa: BLE001
                    self.warn("removing a schedule job", e)

    async def sync_jobs(self) -> None:
        """Registers the jobs of the stored schedules and removes those of schedules that are gone (start, every 5 minutes, on
        ``reports.schedules.changed``)."""
        if self.scheduler is None or not self.background:
            return
        schedules = await self.store.list_schedules()
        ids = {s["id"] for s in schedules}
        for i in list(self._jobs):
            if i not in ids:
                await self._unregister_job(i)
        for s in schedules:
            await self._sync_job(s)

    async def _publish_changed(self) -> None:
        bus = self._event_bus()
        if bus is not None:
            try:
                await bus.publish(SCHEDULES_CHANGED_EVENT, {})
            except Exception:  # noqa: BLE001
                pass

    # ------------------------------------------------------------ work handed to workers (contract section 18)

    @property
    def is_worker(self) -> bool:
        """Whether this process takes the work handed over: it runs the background work and has the jobs plugin."""
        return self.scheduler is not None and self.background

    async def live_worker_formats(self) -> set:
        """Reads the heartbeats: the formats of the live workers other than this process (also kept for ``capabilities()``)."""
        if self.scheduler is None:
            return set()
        alive = self.now().timestamp() * 1000 - WORKER_ALIVE_MS
        formats: set = set()
        for w in await self.store.list_workers():
            if w["id"] == self.worker_id or _ms(w["at"]) < alive:
                continue
            formats.update(w["formats"])
        self._worker_formats = formats
        return formats

    async def heartbeat(self) -> None:
        """Writes this process's heartbeat (its exporter formats and the time) when it is a worker."""
        if not self.is_worker:
            return
        self._last_beat = time.time()
        await self.store.save_worker({"id": self.worker_id, "formats": list(self.exporters), "at": self._iso()})

    async def _queue_run(self, d: Json, trigger: str, work: Json, caller: ReportsCaller) -> QueuedWork:
        resolve_params(d, work["params"], work["timeZone"], self.now())
        run_id = str(uuid.uuid4())
        queued_at = self._iso()
        entry: Json = {**work, "queuedAt": queued_at}
        if caller.name:
            entry["user"] = caller.name
        if caller.user_id:
            entry["userId"] = caller.user_id
        await self.store.save_run({
            "id": run_id, "reportId": d["id"], "reportVersion": d["version"], "status": "queued", "trigger": trigger, "user": caller.name,
            "params": work["params"], "timeZone": work["timeZone"], "startedAt": queued_at, "duration": 0,
            "summary": {"reportTitle": d["title"], "datasets": {}, "stats": {}, "charts": {}, "texts": {}, "work": entry},
            "data": None, "files": [],
        })
        queued = QueuedWork({"runId": run_id, "reportId": d["id"], "status": "queued"})
        if work.get("format"):
            queued["format"] = work["format"]
        return queued

    async def _require_worker_for(self, fmt: str) -> None:
        """400 ``format_unavailable`` unless a live worker has ``fmt`` (the plain message without the jobs plugin)."""
        if self.scheduler is None:
            raise ReportError.of("format_unavailable", f'the format "{fmt}" is not available', {"format": fmt})
        if fmt not in await self.live_worker_formats():
            raise ReportError.of("format_unavailable", no_worker_message(fmt), {"format": fmt})

    async def _queue_export(self, d: Json, fmt: str, o: Json, caller: ReportsCaller) -> QueuedWork:
        await self._require_worker_for(fmt)
        queued = await self._queue_run(d, "export", {"kind": "export", "format": fmt, **o}, caller)
        await self._audit("reports.export", caller, f"reports:report/{d['id']}", f"Report export handed to the worker as {fmt}", {"format": fmt, "runId": queued["runId"], "queued": True})
        return queued

    async def _publish(self, event_type: str, data: Json, user_id: Optional[str] = None) -> None:
        bus = self._event_bus()
        if bus is None:
            return
        try:
            from qodalis_server_abstractions import QdEventAudience

            await bus.publish(event_type, data, QdEventAudience(user_id=user_id) if user_id else None)
        except Exception:  # noqa: BLE001
            pass

    async def _fail_work(self, run_id: str, err: BaseException) -> None:
        """Ends a handed-off run as ``failed`` with the reason (the row keeps what it has) and tells the user."""
        try:
            stored = await self.store.get_run(run_id)
            if stored is None:
                return
            code = err.code if isinstance(err, ReportError) else "run_failed"
            message = err.message if isinstance(err, ReportError) else str(err)
            previous = stored["summary"].get("work") or {"kind": "export", "params": stored["params"], "timeZone": stored["timeZone"], "queuedAt": stored["startedAt"]}
            work = {**previous, "error": {"code": code, "message": message}}
            await self.store.replace_run({**stored, "status": "failed", "summary": {**stored["summary"], "work": work}})
            if work["kind"] == "export":
                await self._publish(EXPORT_FAILED_EVENT, {"runId": run_id, "reportId": stored["reportId"], "format": work.get("format"), "user": work.get("user"), "error": message}, work.get("userId"))
        except Exception as e:  # noqa: BLE001
            self.warn(f"marking run {run_id} failed", e)

    async def process_work(self) -> int:
        """One look at the work handed to this process: takes the queued runs it can do (one at a time), and ends the ones nobody
        can finish (``running`` of a worker that stopped, ``queued`` for too long). Returns how many it did. The poll loop calls it."""
        if not self.is_worker or self._processing:
            return 0
        self._processing = True
        done = 0
        try:
            now = self.now().timestamp() * 1000
            stale_running = (self.settings.timeout_seconds + 60) * 1000
            for item in await self.store.list_work(["queued", "running"], 50):
                work = item["summary"].get("work")
                if not work:
                    continue
                age = now - _ms(item["startedAt"])
                if item["status"] == "running":
                    if age > stale_running + QUEUE_TIMEOUT_MS:
                        await self._fail_work(item["id"], ReportError.of("interrupted", "the worker stopped before the run finished"))
                    continue
                if age > QUEUE_TIMEOUT_MS:
                    await self._fail_work(item["id"], ReportError.of("no_worker", "no worker took the run in time"))
                    continue
                if not await self._can_do(work):
                    continue
                if not await self.store.claim_run(item["id"], self.worker_id):
                    continue
                try:
                    await self._run_work(item["id"], work)
                except Exception as e:  # noqa: BLE001
                    self.warn(f"run {item['id']} handed to the worker", e)
                done += 1
        except Exception as e:  # noqa: BLE001
            self.warn("looking for handed-off work failed", e)
        finally:
            self._processing = False
        return done

    async def _settle_work(self, run: Json) -> None:
        """A handed-off run stays ``running`` while its files are made; this gives it its final status (the status view says done
        only then, so a caller never sees the run before its file)."""
        row = await self.store.get_run(run["id"])
        if row is not None and row["status"] == "running" and row["summary"].get("work"):
            await self.store.replace_run({**row, "status": run["status"]})

    async def _can_do(self, work: Json) -> bool:
        if work["kind"] == "export":
            return bool(work.get("format")) and work["format"] in self.exporters
        schedule = await self.store.get_schedule(work["scheduleId"]) if work.get("scheduleId") else None
        return schedule is None or all(f in self.exporters for f in schedule["formats"])

    async def _run_work(self, run_id: str, work: Json) -> None:
        stored = await self.store.get_run(run_id)
        try:
            if work["kind"] == "schedule":
                await self._run_handed_schedule(run_id, work)
                return
            d = await self.find_definition(stored["reportId"])
            if d is None:
                raise ReportError.of("not_found", f'the report "{stored["reportId"]}" does not exist')
            fmt = work["format"]
            caller = SYSTEM_CALLER.renamed(work.get("user"))
            if work.get("sourceRunId"):
                # An export of a stored run: its rows, not another query
                source = await self.store.get_run(work["sourceRunId"])
                if source is None or source.get("data") is None:
                    raise ReportError.of("not_found", "the rows of the run to export were not kept")
                run = {**from_stored_run(source), "id": run_id, "trigger": "export", "files": []}
                kept = to_stored_run(run, True)
                await self.store.replace_run({**kept, "status": "running", "summary": {**kept["summary"], "work": work}})
            else:
                run = await self._execute(d, work["params"], work["timeZone"], caller, trigger="export", store=False, keep_rows=True, run_id=run_id)
                kept = to_stored_run(run, True)
                await self.store.replace_run({**kept, "status": "running" if run["status"] != "failed" else "failed", "summary": {**kept["summary"], "work": work}})
                if run["status"] == "failed":
                    first = next((x["error"]["message"] for x in run["datasets"].values() if x.get("error")), "no dataset ran")
                    raise ReportError(500, "run_failed", f"the run failed: {first}")
            file = await self._make_file(run, d, fmt, self._work_options(work), True)
            await self._settle_work(run)
            await self._audit("reports.export", caller, f"reports:report/{d['id']}", f"Report exported as {fmt} by the worker", {"format": fmt, "runId": run_id})
            await self._publish(EXPORT_READY_EVENT, {"runId": run_id, "reportId": d["id"], "format": fmt, "user": work.get("user"), "name": file.name}, work.get("userId"))
        except Exception as err:  # noqa: BLE001
            await self._fail_work(run_id, err)

    async def _run_handed_schedule(self, run_id: str, work: Json) -> None:
        """Triggers the schedule's job so its history and logs are the job's; the job takes the handed run id."""
        schedule_id = work["scheduleId"]
        scheduler = self.scheduler
        trigger = getattr(scheduler, "trigger", None)
        if trigger is not None and schedule_id in self._jobs:
            self._handed_runs[schedule_id] = run_id
            try:
                await trigger(schedule_job_id(schedule_id))
                return
            except Exception as err:  # noqa: BLE001
                self._handed_runs.pop(schedule_id, None)
                if isinstance(err, KeyError):
                    pass  # the job is not registered here (yet): run inline below
                elif type(err).__name__ == "InvalidOperationError" or "already running" in str(err).lower():
                    raise ReportError.of("schedule_running", "the schedule is already running") from err
                else:
                    raise
        # No job here (the schedule is new and not loaded yet): run it inline with the handed run id
        await self.run_schedule(schedule_id, run_id)

    @staticmethod
    def _status_of(stored: Json) -> Json:
        work = stored["summary"].get("work")
        kind = (work or {}).get("kind", "run")
        view: Json = {"runId": stored["id"], "reportId": stored["reportId"], "kind": kind}
        if work and work.get("format"):
            view["format"] = work["format"]
        view["queuedAt"] = work["queuedAt"] if work else stored["startedAt"]
        status = stored["status"]
        if status in ("queued", "running"):
            return {**view, "status": status}
        if status == "failed":
            first = next((x["error"]["message"] for x in stored["summary"]["datasets"].values() if x.get("error")), "no dataset ran")
            return {**view, "status": "failed", "error": (work or {}).get("error") or {"code": "run_failed", "message": f"the run failed: {first}"}}
        return {**view, "status": "done"}

    async def run_status(self, run_id: str, caller: ReportsCaller) -> Json:
        """``GET /reports/runs/{runId}``: a run's progress; a finished export carries its signed link once the file is in this
        process's ``files_dir``."""
        stored = await self.store.get_run(run_id) if _SAFE_ID.match(run_id or "") else None
        d = await self.find_definition(stored["reportId"]) if stored else None
        if not stored or not d:
            raise ReportError.of("not_found", f'the run "{run_id}" does not exist')
        self._require_access(d, caller, P.READ)
        return await self._with_file(self._status_of(stored), stored)

    async def _with_file(self, view: Json, stored: Json) -> Json:
        if view["status"] != "done" or view["kind"] != "export" or not view.get("format"):
            return view
        made = next((f for f in stored["files"] if f["format"] == view["format"]), None)
        if made is None or await self._read_file(stored["id"], made["name"]) is None:
            return {**view, "status": "failed", "error": {"code": "file_unavailable", "message": "the worker made the file, but it is not in this server's files directory (the API and the worker must share the same filesDir)"}}
        hours = min(24, self.settings.run_retention_days * 24)
        expiry = int(self.now().timestamp() + hours * 3600)
        return {**view, "file": {"format": view["format"], "name": made["name"], "size": made["size"], "url": self.link_url(self.make_token(stored["id"], view["format"], expiry)),
                                  "expiresAt": self._iso(datetime.fromtimestamp(expiry, timezone.utc))}}

    async def wait_for_run(self, run_id: str, caller: ReportsCaller, timeout_ms: float, on_tick: Optional[Callable[[Json], Any]] = None) -> Json:
        """Waits for a run handed to a worker to end (polling its row), up to ``timeout_ms``; the last status when it did not end."""
        until = time.monotonic() + timeout_ms / 1000
        while True:
            view = await self.run_status(run_id, caller)
            if on_tick is not None:
                on_tick(view)
            if view["status"] in ("done", "failed") or time.monotonic() >= until:
                return view
            await asyncio.sleep(self.wait_poll_ms / 1000)

    @property
    def handoff_wait_ms(self) -> float:
        """How long a caller waits for an export handed to a worker: the run's time limit and 30 seconds for the pick-up and the file."""
        return self.settings.timeout_seconds * 1000 + 30_000

    # ------------------------------------------------------------ lifecycle

    async def cleanup(self) -> int:
        """Deletes the runs (and their files) older than the retention."""
        cutoff = self._iso(datetime.fromtimestamp(self.now().timestamp() - self.settings.run_retention_days * 86400, timezone.utc))
        ids = await self.store.delete_runs(before=cutoff)
        await self._remove_run_files(ids)
        return len(ids)

    async def start(self) -> None:
        """Starts the background work: retention cleanup (now and hourly), the schedule jobs and their reload (event and every
        5 minutes). Idempotent."""
        if self._started:
            return
        await self.store.ready()
        if self._shared_secret:
            shared = await self.store.shared_setting(LINK_SECRET_KEY, (self._secret_seed and self._secret_seed()) or self.link_secret)
            if shared:
                self.link_secret = shared
        await self.definition_sources.start()
        self._started = True
        if self.scheduler is not None:
            await self._guard(self.heartbeat(), "heartbeat failed")
            await self._guard(self.live_worker_formats(), "reading the workers failed")

            async def workers() -> None:
                while True:
                    await asyncio.sleep(_WORKERS_REFRESH_S)
                    await self._guard(self.live_worker_formats(), "reading the workers failed")
                    if time.time() - self._last_beat >= _HEARTBEAT_S - 1:
                        await self._guard(self.heartbeat(), "heartbeat failed")

            self._work_tasks.append(asyncio.ensure_future(workers()))
            if self.is_worker and self.work_poll_ms > 0:
                async def poll() -> None:
                    while True:
                        await asyncio.sleep(self.work_poll_ms / 1000)
                        await self.process_work()

                self._work_tasks.append(asyncio.ensure_future(poll()))
        if not self.background:
            return

        async def hourly() -> None:
            while True:
                try:
                    await self.cleanup()
                except Exception as e:  # noqa: BLE001
                    self.warn("cleanup failed", e)
                await asyncio.sleep(3600)

        async def reload() -> None:
            while True:
                try:
                    await self.sync_jobs()
                except Exception as e:  # noqa: BLE001
                    self.warn("reloading schedules failed", e)
                await asyncio.sleep(300)

        self._tasks.append(asyncio.ensure_future(hourly()))
        self._tasks.append(asyncio.ensure_future(reload()))

    def attach_event_bus(self, bus: Any) -> None:
        """Reloads the schedule jobs when another process (the API) publishes ``reports.schedules.changed``."""
        if self._unsubscribe:
            self._unsubscribe()
            self._unsubscribe = None
        if not self.background or bus is None:
            return

        async def on_event(_event: Any) -> None:
            try:
                await self.sync_jobs()
            except Exception as e:  # noqa: BLE001
                self.warn("reloading schedules failed", e)

        self._unsubscribe = bus.subscribe(SCHEDULES_CHANGED_EVENT, on_event, QdEventSubscribeOptions(title="Reloads the report schedules", system=True))

    async def _guard(self, coro: Any, message: str) -> None:
        try:
            await coro
        except Exception as e:  # noqa: BLE001
            self.warn(message, e)

    def dispose(self) -> None:
        for t in self._tasks:
            t.cancel()
        self._tasks.clear()
        for t in self._work_tasks:
            t.cancel()
        self._work_tasks.clear()
        if self.is_worker:
            try:
                task = asyncio.get_running_loop().create_task(self._guard(self.store.delete_worker(self.worker_id), "removing the worker failed"))
                self._loose.add(task)
                task.add_done_callback(self._loose.discard)
            except RuntimeError:  # no running loop: the heartbeat ages out
                pass
        self.definition_sources.dispose()
        if self._unsubscribe:
            self._unsubscribe()
            self._unsubscribe = None

    # ------------------------------------------------------------ definition sources

    async def list_definition_sources(self, caller: ReportsCaller) -> List[Json]:
        self.require(caller, P.ADMIN)
        await self.start()
        return self.definition_sources.list()

    async def reload_definition_source(self, id_: str, caller: ReportsCaller) -> Json:
        """Reloads one source now; answers its row (with ``error`` when the load failed: the previous reports stay)."""
        self.require(caller, P.ADMIN)
        await self.start()
        row = await self.definition_sources.reload(id_)
        await self._audit("reports.definition-source.reload", caller, f"reports:definition-source/{id_}", f"Definition source reloaded: {id_}",
                          {"id": id_, "error": row.get("error")})
        return row

    # ------------------------------------------------------------ capabilities

    def capabilities(self) -> Json:
        messaging = self._messaging()
        delivery = []
        if self.delivery is not None:
            delivery.append("hook")
        if messaging is not None:
            delivery.append("messaging")
        de = self._data_explorer()
        return {"reports": {
            "formats": [{"format": e.format, "title": e.title, "contentType": e.content_type} for e in self.exporters.values()],
            #: Formats only a live worker can make: exports in them are queued (202)
            "queuedFormats": [f for f in sorted(self._worker_formats) if f not in self.exporters],
            #: The time limit of a run in seconds (a client waiting for a handed-off export waits this long and 30 seconds more)
            "timeoutSeconds": self.settings.timeout_seconds,
            "schedules": self.scheduler is not None,
            "delivery": delivery,
            "builder": de is not None and len(de.sources()) > 0,
            "attachments": messaging is not None and bool(messaging.supports_attachments("email") or messaging.supports_attachments("chat")),
        }}
