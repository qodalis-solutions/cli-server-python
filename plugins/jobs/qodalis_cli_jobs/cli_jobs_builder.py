"""Fluent builder for configuring and creating the jobs plugin."""

from __future__ import annotations

import asyncio
import os
from dataclasses import dataclass, field
from typing import Any, Callable, Awaitable

from fastapi import APIRouter

from qodalis_cli_server_abstractions.console_modules import CONSOLE_MODULES_PREFIX, module_page_of
from qodalis_cli_server_abstractions.events import ICliEventBus
from qodalis_cli_server_abstractions.jobs import (
    CliJobOptions,
    ICliJob,
    ICliJobStorageProvider,
    JobHistoryRetention,
)

from .jobs_attention import JobsAttentionProvider
from .cli_job_scheduler import JOB_FILTERS, CliJobScheduler, BroadcastFn
from .jobs_config_provider import create_jobs_config_provider
from .cli_jobs_controller import create_cli_jobs_router
from .in_memory_job_storage_provider import InMemoryJobStorageProvider
from .choices import create_jobs_choices
from .events import JOBS_EVENTS, JOB_DEFINITION_EVENTS


#: The Console's Jobs page (``@qodalis/console-module-jobs``, formerly ``@qodalis/cli-dashboard-module-jobs``): its
#: registration, served at
#: ``/qcli/modules/jobs`` with cards on the Overview, entries in the command palette (jump to a job) and a search.
JOBS_CONSOLE_PAGE = {
    "id": "jobs",
    "title": "Jobs",
    "titles": {
        "es": "Tareas", "fr": "Tâches", "de": "Jobs", "pt": "Tarefas", "it": "Job",
        "ja": "ジョブ", "ko": "작업", "zh": "任务", "ru": "Задания", "ro": "Joburi",
    },
    "icon": "⏱",
    "group": "operations",
    "order": 10,
    "permission": "jobs:read",
    "widgets": ["overview", "palette"],
    "search": "/?q=",
}


#: The permission of the plugin (catalog group "Jobs"): ``jobs:read`` and ``jobs:manage`` are the server's own.
JOBS_EDIT_PERMISSION = {"name": "jobs:edit", "description": "Create, edit and delete jobs defined at runtime", "group": "Jobs"}


class _Impl:
    """What the result's methods share: the store, the services the server hands over, the start."""

    def __init__(self) -> None:
        self.store: Any = None
        self.definitions: Any = None
        self.sources: Any = None
        self.services: Any = None
        self.notifications: Any = None
        self._start: asyncio.Task[None] | None = None

    def start(self) -> Any:
        if self._start is None:
            self._start = asyncio.ensure_future(self._run())
        return self._start

    async def _run(self) -> None:
        await self.definitions.start()
        await self.sources.start()


@dataclass
class CliJobsPlugin:
    """Result of building the jobs plugin — contains the router and scheduler."""

    #: The event types the plugin publishes, added to the event catalog when mounted.
    events = [*JOBS_EVENTS, *JOB_DEFINITION_EVENTS]

    prefix: str
    router: APIRouter
    scheduler: CliJobScheduler
    #: The Console's Jobs page, when the package carries its build (mounted with the plugin).
    console_pages: list[Any] = field(default_factory=list)
    #: The choice provider ``jobs`` (registered by ``mount_plugin``).
    choices: list[Any] = field(default_factory=list)
    #: The ``jobs`` config provider (history retention defaults), registered by ``mount_plugin``.
    config_providers: list[Any] = field(default_factory=list)
    #: The filters of ``/stats`` and ``/executions``, announced in ``/capabilities`` as ``jobs.filters`` when mounted.
    job_filters: list[str] = field(default_factory=lambda: list(JOB_FILTERS))
    #: Jobs defined at runtime (the Console, API, terminal and files): ``/api/v1/qcli/jobs/definitions``.
    definitions: Any = None
    #: The sources of job files (``add_job_files``, ``add_job_directory``, the settings).
    sources: Any = None
    #: The ``jobs`` terminal command (``jobs list``, ``jobs definitions ...``).
    module: Any = None
    #: The step ``jobs.trigger`` for the flows plugin (the server shares it as ``flows.steps:jobs``).
    flow_steps: Any = None
    route_permissions: list[Any] = field(default_factory=list)
    permissions: list[dict[str, str]] = field(default_factory=list)
    _impl: Any = field(default=None, repr=False)

    @property
    def mcp_providers(self) -> list[Any]:
        """The ``jobs_definitions_*`` MCP tools, served when the server's MCP endpoint is on."""
        try:
            from .definitions.mcp import JobDefinitionsMcpToolProvider
        except ImportError:  # without the server package
            return []
        return [JobDefinitionsMcpToolProvider(self.definitions)] if self.definitions is not None else []

    @property
    def copy_runs(self) -> dict[str, Any]:
        """What this copy runs of the plugin's background work, for its heartbeat (contract 29.1): the jobs scheduler."""
        return {"jobs": lambda: self.scheduler.is_running}

    def use_services(self, services: Any) -> None:
        """The server's plugin services (``commands.executor``, ``flows``), looked up when a runtime job runs."""
        self._impl.services = services

    def set_notifications(self, notifications: Any) -> None:
        """The server's notifications (a failing job with ``notify_on_failure``, a broken job file)."""
        self._impl.notifications = notifications

    def set_event_bus_for_definitions(self, bus: Any) -> None:
        self.definitions.set_event_bus(bus)

    def set_event_subscribers(self, registrar: Any) -> None:
        """The server's handle on the subscribers registry (``GET /events/subscribers``): registers what the group ``jobs.events`` does.  The server
        calls it when it mounts the plugin."""
        off = getattr(self, "_unregister_subscribers", None)
        if off is not None:
            off()
        self._unregister_subscribers = registrar.register("jobs.events", lambda: self.definitions.event_subscribers())
        self.definitions.count = lambda job_id, outcome: registrar.count(job_id, outcome, "job")

    async def start(self) -> None:
        """Registers the stored jobs and loads the job files; await it to fail early (a source with ``fail_on_error`` that fails, a store that cannot be read)."""
        await self._impl.start()

    #: Run by the server's lifespan before it serves.
    async def lifespan_start(self) -> None:
        await self._impl.start()

    async def dispose(self) -> None:
        """Stops watching job files and listening to events."""
        off = getattr(self, "_unregister_subscribers", None)
        if off is not None:
            off()
            self._unregister_subscribers = None
        self.sources.dispose()
        self.definitions.dispose()
        await self._impl.store.close()

    @property
    def dashboard_pages(self) -> list[Any]:
        """Deprecated: use ``console_pages`` (the same list; servers built before the rename read this name)."""
        return self.console_pages

    @dashboard_pages.setter
    def dashboard_pages(self, value: list[Any]) -> None:
        self.console_pages = value

    def on_mount(self, server: object) -> None:
        """Hook called by ``CliServerResult.mount_plugin``: publishes the
        ``job:*`` events on the server's event bus (unless built with one) and
        registers the ``jobs_*`` MCP tools on the server's MCP tool registry."""
        bus = getattr(server, "event_bus", None)
        if self.scheduler.event_bus is None and bus is not None:
            self.scheduler.event_bus = bus
        attention = getattr(getattr(server, "builder", None), "attention", None)
        if attention is not None and not any(isinstance(p, JobsAttentionProvider) for p in attention.providers):
            attention.register(JobsAttentionProvider(self.scheduler))
        builder = getattr(server, "builder", None)
        services = getattr(builder, "plugin_services", None)
        if services is not None and self._impl.services is None:
            self._impl.services = services
        # The step jobs.trigger for the flows plugin (read when it mounts and on server:plugins-changed)
        if services is not None and not services.has("flows.steps:jobs"):
            services.set("flows.steps:jobs", self.flow_steps["steps"])
        if self._impl.notifications is None and builder is not None:
            self._impl.notifications = getattr(builder, "notifications", None)
        if bus is not None:
            self.definitions.set_event_bus(bus)
        mcp = getattr(server, "mcp", None)
        if mcp is not None and hasattr(mcp, "add_provider"):
            from .mcp_tools import JobsMcpToolProvider

            mcp.add_provider(JobsMcpToolProvider(self.scheduler), builtin=True)


class CliJobsBuilder:
    """Fluent builder for configuring and creating the jobs plugin."""

    def __init__(self) -> None:
        self._registrations: list[tuple[ICliJob, CliJobOptions]] = []
        self._storage_provider: ICliJobStorageProvider | None = None
        self._history_retention: JobHistoryRetention | None = None
        self._console_dir: str | bool | None = None
        self._config_store: Any = None
        self._definition_store: Any = None
        self._data_dir: str | None = None
        self._file_sources: list[Any] = []
        self._settings_sources: Callable[[], dict[str, Any]] | None = None
        self._executor: Callable[[], Any] | None = None
        self._flows: Callable[[], Any] | None = None
        self._notifications: Callable[[], Any] | None = None
        self._http_allowed_hosts: Callable[[], list[str]] = lambda: []
        self._fetch: Any = None
        self._audit: Callable[[dict[str, Any]], Awaitable[None]] | None = None
        self._logger: Any = None
        self._source_debounce_ms: float | None = None
        self._source_timer: Any = None

    def set_config_store(self, store: Any) -> CliJobsBuilder:
        """Keeps the ``jobs`` config provider's changes in ``store`` (its own
        store) instead of the server's default one; the host's store for the
        provider's id (``config stores={...}``,
        ``builder.set_config_store(store, id)``) still wins."""
        self._config_store = store
        return self

    def set_console_dir(self, directory: str | bool) -> CliJobsBuilder:
        """Where the Console's Jobs page is (``@qodalis/console-module-jobs``'s build); by default the copy in this
        package (``console/``, ``scripts/copy_console.py``). ``False`` leaves the page out."""
        self._console_dir = directory
        return self

    def set_dashboard_dir(self, directory: str | bool) -> CliJobsBuilder:
        """Deprecated: use :meth:`set_console_dir`."""
        return self.set_console_dir(directory)

    def set_data_dir(self, directory: str) -> CliJobsBuilder:
        """Keeps the definitions of runtime jobs in ``<dir>/jobs/definitions.json`` (without a data directory or a database: in memory)."""
        self._data_dir = directory
        return self

    def use_database(self, databases: Any, name: str = "main", *, table_prefix: str | None = None) -> CliJobsBuilder:
        """Keeps them in the tables ``QcliJobDefinitions`` and ``QcliJobDefinitionVersions`` of a database of the databases plugin (migration source ``qcli-jobs``)."""
        from .definitions.sql_store import SqlJobDefinitionStore

        registry = databases if hasattr(databases, "require") else databases.databases
        runner = registry.require(name)
        store = SqlJobDefinitionStore(runner.options.connection, table_prefix=table_prefix if table_prefix is not None else runner.options.table_prefix,
                                      schema=runner.options.schema, tables=dict(runner.options.tables or {}), runner=runner)
        if store.migration_source.name not in runner.source_names:
            runner.add_source(store.migration_source)
        self._definition_store = store
        return self

    def use_connection(self, connection: Any, *, table_prefix: str | None = None, schema: str | None = None, tables: dict[str, str] | None = None) -> CliJobsBuilder:
        """Keeps the definitions in the database a ``CliSqlConnection`` opens, creating the tables itself."""
        from .definitions.sql_store import SqlJobDefinitionStore

        self._definition_store = SqlJobDefinitionStore(connection, table_prefix=table_prefix, schema=schema, tables=tables)
        return self

    def set_definition_store(self, store: Any) -> CliJobsBuilder:
        self._definition_store = store
        return self

    def add_job_files(self, patterns: list[str], **options: Any) -> CliJobsBuilder:
        """Job files (``*.job.yaml``, ``*.job.yml``, ``*.job.json``) by path or glob (``*``, ``**``).  Read-only jobs that follow their files."""
        from .definitions.files import job_files

        self._file_sources.append(job_files(patterns, **options))
        return self

    def add_job_directory(self, directory: str, **options: Any) -> CliJobsBuilder:
        """Every job file of a directory (and its sub-directories with ``recursive=True``)."""
        from .definitions.files import job_directory

        self._file_sources.append(job_directory(directory, **options))
        return self

    def add_package_jobs(self, package_or_dir: str, **options: Any) -> CliJobsBuilder:
        """The ``jobs/`` folder of an installed package (a package name) or of a directory."""
        from .definitions.files import package_jobs

        self._file_sources.append(package_jobs(package_or_dir, **options))
        return self

    def set_settings_sources(self, factory: Callable[[], dict[str, Any]]) -> CliJobsBuilder:
        """The sources the plugin settings describe (``{"signature", "sources"}``); rebuilt by ``result.sources.refresh_settings_sources()`` when a setting changes."""
        self._settings_sources = factory
        return self

    def set_command_executor(self, get: Callable[[], Any]) -> CliJobsBuilder:
        """The command executor (default: the plugin service ``commands.executor``, once the server hands the services over)."""
        self._executor = get
        return self

    def set_flows_service(self, get: Callable[[], Any]) -> CliJobsBuilder:
        """The flows service (default: the plugin service ``flows``), looked up when a job runs: the flows plugin mounts after this one."""
        self._flows = get
        return self

    def set_notifications(self, get: Callable[[], Any]) -> CliJobsBuilder:
        self._notifications = get
        return self

    def set_http_allowed_hosts(self, get: Callable[[], list[str]]) -> CliJobsBuilder:
        """Host names an HTTP job may call (entries may start with ``*.``); empty: any public host."""
        self._http_allowed_hosts = get
        return self

    def set_http_client(self, fetch: Any) -> CliJobsBuilder:
        """The guarded HTTP client of HTTP jobs (tests reach a local server through one)."""
        self._fetch = fetch
        return self

    def set_audit(self, fn: Callable[[dict[str, Any]], Awaitable[None]]) -> CliJobsBuilder:
        self._audit = fn
        return self

    def set_logger(self, logger: Any) -> CliJobsBuilder:
        self._logger = logger
        return self

    def set_source_debounce(self, ms: float) -> CliJobsBuilder:
        """The debounce of file watching (tests)."""
        self._source_debounce_ms = ms
        return self

    def set_source_timer(self, timer: Any) -> CliJobsBuilder:
        """The timer that polls files (tests inject a fake one)."""
        self._source_timer = timer
        return self

    def add_job(self, job: ICliJob, options: CliJobOptions) -> CliJobsBuilder:
        """Register a background job with the given options."""
        self._registrations.append((job, options))
        return self

    def set_storage_provider(self, provider: ICliJobStorageProvider) -> CliJobsBuilder:
        """Set a custom storage provider for job execution history."""
        self._storage_provider = provider
        return self

    def set_history_retention(self, retention: JobHistoryRetention) -> CliJobsBuilder:
        """Keep the job history bounded (off by default): runs older than
        ``max_age`` or beyond the newest ``max_runs_per_job`` of their job are
        deleted every ``prune_interval`` by the system job
        ``jobs:prune-history`` (also registered when only a job's
        ``CliJobOptions.history`` sets limits).  A job's ``history`` overrides
        these limits for that job; runs of jobs no longer registered follow
        them."""
        retention.validate()
        self._history_retention = retention
        return self

    def build(
        self,
        broadcast_fn: BroadcastFn | None = None,
        event_bus: ICliEventBus | None = None,
    ) -> CliJobsPlugin:
        """Build the plugin, returning the router and scheduler.

        ``job:*`` events go to ``event_bus`` (default: the server's, set when
        mounted); ``broadcast_fn`` (JSON strings to every socket) is only used
        without a bus."""
        storage = self._storage_provider or InMemoryJobStorageProvider()
        scheduler = CliJobScheduler(
            storage,
            broadcast_fn=broadcast_fn,
            event_bus=event_bus,
            history_retention=self._history_retention,
        )

        for job, opts in self._registrations:
            scheduler.register(job, opts)
        scheduler.ensure_prune_history_job()

        from qodalis_cli_server_abstractions import COMMANDS_EXECUTOR_SERVICE, CliRoutePermission  # noqa: F401

        from .definitions.commands import CliJobsCommandProcessor, JobsModule
        from .definitions.controller import create_job_definitions_router
        from .definitions.files import JobFileSources
        from .definitions.runtime_job import RuntimeJobDeps
        from .definitions.service import JobDefinitionsService
        from .definitions.store import JsonJobDefinitionStore, MemoryJobDefinitionStore
        from .flow_steps import create_jobs_flow_steps

        impl = _Impl()
        impl.store = self._definition_store or (JsonJobDefinitionStore(self._data_dir) if self._data_dir else MemoryJobDefinitionStore())

        def service(name: str) -> Any:
            services = impl.services
            return services.get(name) if services is not None and services.has(name) else None

        deps = RuntimeJobDeps(
            executor=lambda: self._executor() if self._executor else service(COMMANDS_EXECUTOR_SERVICE),
            flows=lambda: self._flows() if self._flows else service("flows"),
            notifications=lambda: self._notifications() if self._notifications else impl.notifications,
            http_allowed_hosts=self._http_allowed_hosts, fetch=self._fetch)
        definitions = JobDefinitionsService(scheduler, impl.store, deps, lambda: scheduler.event_bus, audit=self._audit, events=lambda: service("events.catalog"),
                                       secret_use=lambda caller, name: (lambda fn: True if fn is None else bool(fn(caller, name)))(service("flows.secretUse")))
        sources = JobFileSources(definitions, notifications=deps.notifications, event_bus=lambda: scheduler.event_bus, logger=self._logger,
                                 watch_debounce_ms=self._source_debounce_ms, timer=self._source_timer)
        for source in self._file_sources:
            sources.add(source)
        if self._settings_sources is not None:
            sources.use_settings_sources(self._settings_sources)
        impl.definitions, impl.sources = definitions, sources
        if event_bus is not None:
            definitions.set_event_bus(event_bus)

        async def ready() -> None:
            await impl.start()

        # The definitions routes come first: ``/definitions`` would otherwise be a job id
        router = create_cli_jobs_router(scheduler, storage, create_job_definitions_router(definitions, ready))

        page = module_page_of(
            os.path.dirname(os.path.abspath(__file__)), self._console_dir,
            f"{CONSOLE_MODULES_PREFIX}/jobs", JOBS_CONSOLE_PAGE,
        )
        return CliJobsPlugin(
            prefix="/api/v1/qcli/jobs", router=router, scheduler=scheduler,
            console_pages=[page] if page else [],
            choices=create_jobs_choices(lambda: scheduler),
            config_providers=[create_jobs_config_provider(scheduler).set_store(self._config_store)],
            definitions=definitions, sources=sources, flow_steps={"plugin": "jobs", "steps": create_jobs_flow_steps(scheduler)},
            module=JobsModule(CliJobsCommandProcessor(scheduler, definitions)),
            permissions=[dict(JOBS_EDIT_PERMISSION)], _impl=impl,
        )


#: Deprecated: use :data:`JOBS_CONSOLE_PAGE`.
JOBS_DASHBOARD_PAGE = JOBS_CONSOLE_PAGE
