"""Fluent builder of the reports plugin."""

from __future__ import annotations

import logging
import os
import secrets
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Callable, Dict, List, Optional, Sequence

from fastapi import APIRouter

from qodalis_cli_server_abstractions import CliModule, CliRoutePermission, ICliCommandProcessor

from .choices import create_reports_choices
from .console_page import reports_page
from .definition_sources import (
    ConfigurationSource, DirectorySource, FilesSource, PackageSource, UrlSource, ATTENTION_SOURCE,
)
from .controller import REPORTS_FILES_PREFIX, REPORTS_PERMISSION_ENTRIES, REPORTS_PREFIX, create_files_router, create_reports_router
from .link_secret import read_secret_file, stored_secret
from .memory_store import MemoryReportsStore
from .model import IReportExporter
from .providers import IReportDataProvider, Services
from .records import ICliReportDelivery, ReportsPermissions as P
from .service import DEFAULT_SETTINGS, ReportsService, ReportsSettings
from .store import ReportsStore
from .events import REPORTS_EVENTS

REPORTS_DEFINITIONS_PREFIX = "reports.definitions:"
REPORTS_PROVIDERS_PREFIX = "reports.providers:"
REPORTS_SOURCES_PREFIX = "reports.definitionSources:"


class ReportsAttentionProvider:
    """One ``warning`` per definition source whose last load failed (cleared by the next successful load)."""

    source = ATTENTION_SOURCE

    def __init__(self, service: ReportsService) -> None:
        self.service = service

    async def get(self) -> List[Any]:
        from qodalis_cli_server_abstractions import CliAttentionItem

        return [
            CliAttentionItem(id=f"reports.source:{sid}", level="error", title=f'Report source "{title}" failed to load', detail=message, time=at, source=ATTENTION_SOURCE)
            for sid, title, message, at in self.service.definition_sources.errors()
        ]


class _ReportsModule(CliModule):
    def __init__(self, processor: ICliCommandProcessor) -> None:
        self._processors = [processor]

    @property
    def name(self) -> str:
        return "reports"

    @property
    def version(self) -> str:
        return "1.0.0"

    @property
    def description(self) -> str:
        return "Reports: run, export and schedule reports"

    @property
    def icon(self) -> str:
        return "📊"

    @property
    def processors(self) -> Sequence[ICliCommandProcessor]:
        return self._processors


@dataclass
class CliReportsPlugin:
    """The built plugin: mount it with ``result.mount_plugin(plugin)``. The admin API is at ``prefix``
    (``/api/v1/qcli/reports``); the signed file links at ``/api/qcli/reports/files`` (``extra_routers``, anonymous)."""

    #: The event types the plugin publishes, added to the event catalog when mounted.
    events = REPORTS_EVENTS

    prefix: str
    router: APIRouter
    service: ReportsService
    module: CliModule
    route_permissions: List[Any] = field(default_factory=list)
    permissions: List[Dict[str, str]] = field(default_factory=list)
    console_pages: List[Any] = field(default_factory=list)
    #: The choice providers ``reports`` and ``reports.formats`` (registered by ``mount_plugin``).
    choices: List[Any] = field(default_factory=list)
    extra_routers: List[Any] = field(default_factory=list)
    public_cli_routes: List[str] = field(default_factory=list)
    _server: Any = field(default=None, repr=False)

    @property
    def store(self) -> ReportsStore:
        return self.service.store

    @property
    def flow_steps(self) -> Any:
        """The flow steps of this plugin for the flows plugin (shared as ``flows.steps:reports`` when mounted)."""
        from .flow_steps import create_reports_flow_steps

        return {"plugin": "reports", "steps": create_reports_flow_steps(lambda: self.service)}

    @property
    def mcp_providers(self) -> List[Any]:
        """The ``reports_*`` MCP tools, served when the server's MCP endpoint is on."""
        try:
            from .mcp_tools import ReportsMcpToolProvider
        except ImportError:  # without the server package
            return []
        return [ReportsMcpToolProvider(self.service)]

    def capabilities(self) -> Dict[str, Any]:
        """Fields of ``GET /capabilities``."""
        return self.service.capabilities()

    def on_mount(self, server: Any) -> None:
        self._server = server
        services = getattr(getattr(server, "builder", None), "plugin_services", None)
        if services is not None and not services.has("reports"):
            services.set("reports", self.service)
        perms = getattr(getattr(server, "builder", None), "permissions", None)
        if perms is not None and getattr(self.service, "permission_catalog", None) is None:
            self.service.permission_catalog = lambda: [  # type: ignore[attr-defined]
                {"name": p.name, "description": getattr(p, "description", "") or "", "group": getattr(p, "group", "") or ""} for p in perms.all()
            ]
        if getattr(self.service, "file_storage", None) is None:
            srv_builder = getattr(server, "builder", None)
            self.service.file_storage = lambda: getattr(srv_builder, "file_storage_provider", None)  # type: ignore[attr-defined]
        attention = getattr(getattr(server, "builder", None), "attention", None)
        if attention is not None and not any(isinstance(p, ReportsAttentionProvider) for p in attention.providers):
            attention.register(ReportsAttentionProvider(self.service))
        bus = getattr(server, "event_bus", None)
        if bus is not None:
            self.service.attach_event_bus(bus)
        self.start_in_background()

    def start_in_background(self) -> None:
        import asyncio

        try:
            asyncio.get_running_loop().create_task(self.service.start())
        except RuntimeError:  # no loop yet: the first request (or ``await plugin.start()``) does
            pass

    async def start(self) -> None:
        """Prepares the store (creates the schema) and starts the background work. Await it before the server serves requests
        to fail early; otherwise the first request does."""
        await self.service.start()

    def dispose(self) -> None:
        self.service.dispose()


class CliReportsBuilder:
    """The reports plugin for code: reports, data providers, data sources, exporters and a delivery hook, kept in memory or in a
    database of the databases plugin.

    Example::

        plugin = (
            CliReportsBuilder()
            .use_database(databases, "main")
            .add_data_source("app.stats", lambda params, ctx: [{"day": "2026-12-01", "users": 3}])
            .add_report({"id": "app.users", "title": "Users", "parameters": [],
                         "datasets": [{"id": "d", "source": {"provider": "code", "source": "app.stats"}}], "blocks": []})
            .build()
        )
        result.mount_plugin(jobs)      # first: schedules are jobs
        result.mount_plugin(plugin)
    """

    def __init__(self) -> None:
        self._store: Optional[ReportsStore] = None
        self._reports: List[Dict[str, Any]] = []
        self._sources: List[tuple] = []
        self._providers: List[IReportDataProvider] = []
        self._exporters: List[IReportExporter] = []
        self._delivery: Optional[ICliReportDelivery] = None
        self._settings: Callable[[], ReportsSettings] = lambda: DEFAULT_SETTINGS
        self._files_dir: Optional[str] = None
        self._secret: Optional[str] = None
        self._secret_dir: Optional[str] = None
        self._base_url: Optional[str] = None
        self._scheduler: Callable[[], Any] = lambda: None
        self._de: Callable[[], Any] = lambda: None
        self._messaging: Callable[[], Any] = lambda: None
        self._services: Callable[[], Any] = lambda: None
        self._audit: Any = None
        self._logger: Optional[logging.Logger] = None
        self._clock: Optional[Callable[[], datetime]] = None
        self._console_dir: "str | bool | None" = None
        self._background = True
        self._bus: Callable[[], Any] = lambda: None
        self._startups: List[Callable[[ReportsService], None]] = []
        self._def_sources: List[tuple] = []
        self._state_dir: Optional[str] = None
        self._settings_sources: Optional[Callable[[], Dict[str, Any]]] = None
        self._work_poll_ms: Optional[float] = None
        self._wait_poll_ms: Optional[float] = None

    def use_memory(self) -> "CliReportsBuilder":
        self._store = MemoryReportsStore()
        return self

    def use_database(self, databases: Any, name: str = "main", *, table_prefix: Optional[str] = None) -> "CliReportsBuilder":
        """Keeps definitions, runs, schedules and favorites in the tables of a database of the databases plugin (``QcliReport*``,
        migration source ``qcli-reports``); ``databases``: its ``CliDatabases`` or the plugin result."""
        from .sql_store import SqlReportsStore

        registry = databases if hasattr(databases, "require") else databases.databases
        runner = registry.require(name)
        store = SqlReportsStore(runner.options.connection, table_prefix=table_prefix if table_prefix is not None else runner.options.table_prefix,
                                schema=runner.options.schema, tables=dict(runner.options.tables or {}))
        if store.migration_source.name not in runner.source_names:
            runner.add_source(store.migration_source)
        self._store = store
        return self

    def use_connection(self, connection: Any, *, table_prefix: Optional[str] = None, schema: Optional[str] = None,
                       tables: Optional[Dict[str, str]] = None) -> "CliReportsBuilder":
        """Keeps the data in the database a ``CliSqlConnection`` opens, creating the tables itself."""
        from .sql_store import SqlReportsStore

        self._store = SqlReportsStore(connection, table_prefix=table_prefix, schema=schema, tables=tables)
        return self

    def use_store(self, store: ReportsStore) -> "CliReportsBuilder":
        self._store = store
        return self

    def add_report(self, definition: Dict[str, Any]) -> "CliReportsBuilder":
        """A code report (saved nowhere; shown with origin ``code``)."""
        self._reports.append(definition)
        return self

    def add_definition_source(self, source: Any, *, fail_on_error: Optional[bool] = None) -> "CliReportsBuilder":
        """A report definition source (``id``, ``title``, ``mode``, ``async load(ctx)``, optional ``watch(on_change)``): its reports
        are code reports (``mode="code"``) or are imported once as UI reports (``mode="seed"``). A failing source stops the start
        unless ``fail_on_error=False``."""
        self._def_sources.append((source, fail_on_error))
        return self

    def definitions_from_config(self, definitions: Any, *, id: str = "configuration", mode: str = "code",  # noqa: A002
                                fail_on_error: Optional[bool] = None) -> "CliReportsBuilder":
        """Definitions given as data: ``{key: definition}`` (a value may be a JSON string), a list or one definition."""
        return self.add_definition_source(ConfigurationSource(definitions, id=id, mode=mode), fail_on_error=fail_on_error)

    def add_definition_files(self, patterns: Any, *, base_dir: Optional[str] = None, id: str = "files", mode: str = "code",  # noqa: A002
                             fail_on_error: Optional[bool] = None) -> "CliReportsBuilder":
        """JSON files by path or glob (``*``, ``**``), relative to ``base_dir`` (default: the current directory); watched."""
        return self.add_definition_source(FilesSource(patterns, base_dir=base_dir, id=id, mode=mode), fail_on_error=fail_on_error)

    def add_definition_directory(self, directory: str, *, recursive: bool = False, base_dir: Optional[str] = None, id: str = "directory",  # noqa: A002
                                 mode: str = "code", fail_on_error: Optional[bool] = None) -> "CliReportsBuilder":
        """Every ``*.json`` of a directory; watched."""
        return self.add_definition_source(DirectorySource(directory, recursive=recursive, base_dir=base_dir, id=id, mode=mode), fail_on_error=fail_on_error)

    def add_package_definitions(self, package: str, folder: str = "reports", *, id: Optional[str] = None, mode: str = "code",  # noqa: A002
                                fail_on_error: Optional[bool] = None) -> "CliReportsBuilder":
        """The ``*.json`` files of a folder of an installed package (``importlib.resources``)."""
        return self.add_definition_source(PackageSource(package, folder, id=id, mode=mode), fail_on_error=fail_on_error)

    def add_definition_url(self, url: str, *, refresh_minutes: float = 15, headers: Optional[Dict[str, str]] = None, id: Optional[str] = None,  # noqa: A002
                           mode: str = "code", fail_on_error: Optional[bool] = False, fetcher: Any = None) -> "CliReportsBuilder":
        """An https address of a definition or a list (the limits of ``reports import --url``); refreshed every ``refresh_minutes``;
        the last good copy is kept. Failing does not stop the start unless ``fail_on_error=True``."""
        return self.add_definition_source(UrlSource(url, refresh_minutes=refresh_minutes, headers=headers, id=id, mode=mode,
                                                    fail_on_error=fail_on_error, fetcher=fetcher), fail_on_error=fail_on_error)

    def state_dir(self, directory: str) -> "CliReportsBuilder":
        """Where the plugin keeps the seeded ids and the last good copies of URL sources (default ``./qcli-data/reports/state``)."""
        self._state_dir = directory
        return self

    def use_definition_settings(self, spec: Callable[[], Dict[str, Any]]) -> "CliReportsBuilder":
        """Sources made of settings: ``spec()`` answers ``{files, directory, urls, token, mode, base_dir}``; rebuilt when it changes."""
        self._settings_sources = spec
        return self

    def add_data_provider(self, provider: IReportDataProvider) -> "CliReportsBuilder":
        """A data provider (section 5a); the same id twice: the later wins."""
        self._providers.append(provider)
        return self

    def add_data_source(self, id: str, handler: Callable[..., Any], info: Optional[Dict[str, Any]] = None) -> "CliReportsBuilder":  # noqa: A002
        """A source of the ``code`` provider: ``handler(params, context)`` answers rows or ``{ columns, rows }`` (sync or async);
        ``info``: ``title``, ``description``, ``params`` (declared report parameters)."""
        self._sources.append((id, handler, info))
        return self

    def add_exporter(self, exporter: IReportExporter) -> "CliReportsBuilder":
        self._exporters.append(exporter)
        return self

    def use_delivery(self, delivery: Optional[ICliReportDelivery]) -> "CliReportsBuilder":
        """The host's own delivery for schedules with ``delivery: { kind: 'hook' }``."""
        self._delivery = delivery
        return self

    def use_settings(self, settings: Callable[[], ReportsSettings]) -> "CliReportsBuilder":
        """Reads ``max_rows``, ``timeout_seconds`` and ``run_retention_days`` when needed (the plugin's settings)."""
        self._settings = settings
        return self

    def files_dir(self, directory: str) -> "CliReportsBuilder":
        self._files_dir = directory
        return self

    def link_secret(self, secret: str) -> "CliReportsBuilder":
        """The HMAC key of download links (default: random per process, so links stop working at a restart)."""
        self._secret = secret
        return self

    def link_secret_state_dir(self, directory: str) -> "CliReportsBuilder":
        """No configured link secret: a database store keeps one shared by every process (seeded from ``<directory>/link-secret`` of an
        older version when it exists); the in-memory store keeps it in ``directory``."""
        self._secret_dir = directory
        return self

    def public_base_url(self, url: str) -> "CliReportsBuilder":
        """``https://example.com``: links in messages are this + the files path."""
        self._base_url = url
        return self

    def use_jobs(self, scheduler: Any) -> "CliReportsBuilder":
        """The jobs plugin's scheduler (or a function returning it): each enabled schedule is the job ``reports:schedule:<id>``."""
        self._scheduler = scheduler if callable(scheduler) and not hasattr(scheduler, "register") else (lambda s=scheduler: s)
        return self

    def use_data_explorer(self, service: Any) -> "CliReportsBuilder":
        self._de = service if callable(service) and not hasattr(service, "sources") else (lambda s=service: s)
        return self

    def use_messaging(self, service: Any) -> "CliReportsBuilder":
        self._messaging = service if callable(service) and not hasattr(service, "send") else (lambda s=service: s)
        return self

    def use_services(self, services: Callable[[], Any]) -> "CliReportsBuilder":
        """The services handed to data sources (``context.services``): a function returning an object with ``get`` and ``has``."""
        self._services = services
        return self

    def set_audit(self, audit: Any) -> "CliReportsBuilder":
        """``async def audit(entry: dict)`` (``context.audit`` of the plugin entry), or an ``IAuditStore``."""
        if hasattr(audit, "log") and not callable(audit):
            store = audit

            async def to_store(entry: Dict[str, Any]) -> None:
                from qodalis_cli_server_abstractions import AuditEntry

                await store.log(AuditEntry(**entry))

            audit = to_store
        self._audit = audit
        return self

    def set_logger(self, logger: Optional[logging.Logger]) -> "CliReportsBuilder":
        self._logger = logger
        return self

    def set_clock(self, now: Callable[[], datetime]) -> "CliReportsBuilder":
        self._clock = now
        return self

    def set_event_bus(self, bus: Any) -> "CliReportsBuilder":
        self._bus = bus if callable(bus) and not hasattr(bus, "publish") else (lambda b=bus: b)
        return self

    def on_start(self, fn: Callable[[ReportsService], None]) -> "CliReportsBuilder":
        """Runs a function with the service right after it is built (plugins that ship reports)."""
        self._startups.append(fn)
        return self

    def work_poll(self, ms: float) -> "CliReportsBuilder":
        """Milliseconds between looks at the work handed to this process (default 5000; 0: no loop, ``service.process_work()`` by hand)."""
        self._work_poll_ms = ms
        return self

    def wait_poll(self, ms: float) -> "CliReportsBuilder":
        """Milliseconds a waiting caller looks at a run handed to a worker (default 1000)."""
        self._wait_poll_ms = ms
        return self

    def background(self, enabled: bool = True) -> "CliReportsBuilder":
        """Whether this process runs the background work: schedule jobs and the retention cleanup (default true). Split API and
        worker: ``False`` in the API."""
        self._background = bool(enabled)
        return self

    def set_console_dir(self, directory: "str | bool") -> "CliReportsBuilder":
        self._console_dir = directory
        return self

    def build(self) -> CliReportsPlugin:
        from .commands import CliReportsCommandProcessor

        store = self._store or MemoryReportsStore()
        secret, seed = self._secret, None
        if not secret and self._secret_dir:
            if store.kind == "memory":
                secret = stored_secret(self._secret_dir)
            else:
                directory = self._secret_dir
                seed = lambda: read_secret_file(directory)  # noqa: E731
        service = ReportsService(
            store, self._files_dir or os.path.join(os.getcwd(), "qcli-data", "reports", "files"), secret or secrets.token_hex(32),
            shared_secret=not secret or seed is not None, secret_seed=seed,
            settings=self._settings, now=self._clock, logger=self._logger, audit=self._audit, data_explorer=self._de,
            messaging=self._messaging, services=self._services, event_bus=self._bus, scheduler=self._scheduler,
            background=self._background, delivery=self._delivery, public_base_url=self._base_url, state_dir=self._state_dir,
            work_poll_ms=self._work_poll_ms, wait_poll_ms=self._wait_poll_ms,
        )
        for provider in self._providers:
            service.add_data_provider(provider)
        for id_, handler, info in self._sources:
            service.add_data_source(id_, handler, info)
        for e in self._exporters:
            service.add_exporter(e)
        for r in self._reports:
            service.add(r)
        for src, fail in self._def_sources:
            service.add_definition_source(src, fail)
        if self._settings_sources is not None:
            service.definition_sources.configure_settings(self._settings_sources)
        with service.adding_source("plugins"):
            for fn in self._startups:
                fn(service)
        page = reports_page(self._console_dir)
        return CliReportsPlugin(
            prefix=REPORTS_PREFIX, router=create_reports_router(service), service=service,
            module=_ReportsModule(CliReportsCommandProcessor(service)),
            route_permissions=[CliRoutePermission(REPORTS_PREFIX, P.READ, P.READ)],
            permissions=[dict(p) for p in REPORTS_PERMISSION_ENTRIES],
            console_pages=[page] if page else [],
            choices=create_reports_choices(lambda: service),
            extra_routers=[(REPORTS_FILES_PREFIX, create_files_router(service))],
            public_cli_routes=[f"{REPORTS_FILES_PREFIX}/*"],
        )
