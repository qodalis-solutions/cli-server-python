"""Builds the tasks plugin: projects, tasks, a board and My work, kept in memory or in a database of the databases plugin.

Example::

    plugin = CliTasksBuilder().use_database(databases, "main").build()
    server.mount_plugin(plugin)
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Awaitable, Callable, Optional, Sequence

from fastapi import APIRouter

from qodalis_cli_server_abstractions import CliAttentionItem, CliModule, ICliCommandProcessor

from .choices import create_tasks_choices
from .console_page import tasks_page
from .controller import TASKS_PERMISSION_ENTRIES, create_tasks_router
from .directory import TasksDirectory, users_directory
from .events import TASKS_EVENTS
from .memory_store import MemoryTasksStore
from .model import TASKS_PREFIX
from .service import DEFAULT_TASKS_SETTINGS, DIRECTORY_TAG, TasksService
from .store import TasksStore
from .when import server_time_zone

__all__ = ["CLEANUP_JOB_ID", "REMINDERS_JOB_ID", "REMINDERS_SCHEDULE", "CliTasksBuilder", "CliTasksPlugin"]

#: The job that removes the tasks deleted more than ``deletedTaskDays`` ago (registered with the jobs plugin when it is mounted).
CLEANUP_JOB_ID = "tasks.cleanup"
#: The job that tells people their tasks are due tomorrow or overdue, every day at 08:00 in the tasks time zone (registered when the jobs plugin is
#: mounted; without it there are no reminders).
REMINDERS_JOB_ID = "tasks.reminders"
#: Its schedule: 08:00 every day, in the tasks time zone (the job is registered with it).
REMINDERS_SCHEDULE = "0 8 * * *"
DAY_SECONDS = 86_400


class _TasksModule(CliModule):
    """The ``todo`` command tree."""

    def __init__(self, processors: Sequence[ICliCommandProcessor], version: str) -> None:
        self._processors = list(processors)
        self._version = version

    @property
    def name(self) -> str:
        return "tasks"

    @property
    def version(self) -> str:
        return self._version

    @property
    def description(self) -> str:
        return "Tasks: projects, a board, My work and the todo commands"

    @property
    def icon(self) -> str:
        return "✅"

    @property
    def processors(self) -> Sequence[ICliCommandProcessor]:
        return self._processors


class TasksAttentionProvider:
    """The notice of a store kept in memory."""

    source = "tasks"

    def __init__(self, store: TasksStore) -> None:
        self.store = store

    async def get(self) -> list[Any]:
        if self.store.kind == "memory":
            return [CliAttentionItem(id="tasks.memory", level="warning", title="Tasks are kept in memory and are lost on restart",
                                     detail="Set the database setting of the tasks plugin to keep projects and tasks.", source="tasks")]
        return []


@dataclass
class CliTasksPlugin:
    """The built plugin: mount it with ``result.mount_plugin(plugin)``.  The API is at ``prefix`` (``/api/v1/qcli/tasks``)."""

    #: The event types the plugin publishes, added to the event catalog when mounted.
    events = TASKS_EVENTS

    prefix: str
    router: APIRouter
    service: TasksService
    store: TasksStore
    permissions: list[dict[str, str]] = field(default_factory=lambda: [dict(p) for p in TASKS_PERMISSION_ENTRIES])
    console_pages: list[Any] = field(default_factory=list)
    #: The choice providers ``tasks.projects``, ``tasks.statuses``, ``tasks.people``, ``tasks.labels`` and ``tasks.tasks`` (registered by ``mount_plugin``).
    choices: list[Any] = field(default_factory=list)
    attention_providers: list[Any] = field(default_factory=list)
    #: The ``todo`` command tree (None while the commands module cannot be imported).
    module: Optional[CliModule] = None
    #: What other plugins use: the service ``tasks`` and the guards flows asks (``flows.guards:tasks``) (``[(name, value)]``).
    shared: list[tuple[str, Any]] = field(default_factory=list)
    #: The steps ``tasks.*`` and the trigger ``trigger.task``, for the flows plugin (the server shares them as ``flows.steps:tasks``).
    flow_steps: Optional[dict[str, Any]] = None
    _impl: Any = field(default=None, repr=False)

    @property
    def mcp_providers(self) -> list[Any]:
        """The ``tasks_*`` MCP tools, served when the server's MCP endpoint is on."""
        return self._impl.mcp_providers()

    def set_event_bus(self, bus: Any) -> None:
        self.service.set_event_bus(bus)

    def set_cache(self, cache: Any) -> None:
        """The server's cache, the namespace ``tasks``, given when the plugin is mounted."""
        self._impl.set_cache(cache)

    def set_services(self, services: Any) -> None:
        """The server's plugin services: the users plugin's directory is read from them (unless one was set)."""
        self._impl.set_services(services)

    def set_notifications(self, notifications: Any) -> None:
        """The server's notifications (set when mounted; a builder given its own with :meth:`CliTasksBuilder.set_notifications` keeps that one)."""
        self._impl.set_notifications(notifications)

    async def ready(self) -> None:
        """Resolves when the store is ready (its schema created)."""
        await self._impl.ready()

    async def start(self) -> None:
        """Prepares the store and registers the cleanup and reminders jobs; await it to fail early (idempotent)."""
        await self._impl.start()

    async def lifespan_start(self) -> None:
        try:
            await self._impl.start()
        except Exception as err:  # noqa: BLE001
            self._impl.warn("starting")(err)

    async def send_reminders(self) -> dict[str, Any]:
        """Tells the people their tasks are due tomorrow or overdue, one digest each (what the daily job runs, once a day per deployment); returns the counts."""
        return await self.service.send_due_reminders()

    async def when_notified(self) -> None:
        """Resolves when the notifications of the writes so far were sent (they are sent after the answer)."""
        await self.service.when_notified()

    async def cleanup(self) -> int:
        """Removes the tasks deleted more than the retention ago; returns how many."""
        return await self.service.cleanup()

    def on_mount(self, server: Any) -> None:
        builder = getattr(server, "builder", None)
        services = getattr(builder, "plugin_services", None)
        if services is not None:
            if not services.has("tasks"):
                services.set("tasks", self.service)
            self.set_services(services)
        notifications = getattr(builder, "notifications", None)
        if notifications is not None:
            self.set_notifications(notifications)
        attention = getattr(builder, "attention", None)
        if attention is not None and not any(isinstance(p, TasksAttentionProvider) for p in attention.providers):
            for provider in self.attention_providers:
                attention.register(provider)
        bus = getattr(server, "event_bus", None)
        if bus is not None:
            self.set_event_bus(bus)

    async def drain(self) -> None:
        await self._impl.dispose()

    async def dispose(self) -> None:
        await self._impl.dispose()


class _Impl:
    """What the result keeps to itself: the wiring of the cache, the directory, the notifications and the background jobs."""

    def __init__(self, builder: "CliTasksBuilder", service: TasksService, store: TasksStore) -> None:
        self.builder = builder
        self.service = service
        self.store = store
        self.mounted_notifications: Any = None
        self.directory: Optional[Callable[[], Any]] = builder._directory_fn
        self.scheduler: Any = builder._scheduler
        self.unregister_cache: list[Callable[[], None]] = []
        self.jobs_registered: list[str] = []
        self._ready: Optional[Awaitable[None]] = None
        self._start: Optional["asyncio.Future[None]"] = None
        self._timer: Optional[asyncio.Task] = None
        self._prune: Optional["asyncio.Future[int]"] = None
        self.disposed = False
        self.actions: Any = None
        #: The flows plugin's shared service (names of flows), once the server's services are known.
        self.flows: Callable[[], Any] = lambda: None

    def warn(self, what: str) -> Callable[[Any], None]:
        def log(err: Any) -> None:
            if self.builder._logger is not None:
                self.builder._logger.warning("tasks: %s: %s", what, err)

        return log

    async def ready(self) -> None:
        if self._ready is None:
            self._ready = asyncio.ensure_future(self.store.ready())
        await self._ready

    def mcp_providers(self) -> list[Any]:
        try:
            from .mcp import TasksMcpToolProvider
        except ImportError:  # without the server package
            return []
        return [TasksMcpToolProvider(self._actions())]

    def _actions(self) -> Any:
        if self.actions is None:
            from .actions import TasksActions

            self.actions = TasksActions(self.service, self.builder._clock, lambda: self.service.time_zone)
        return self.actions

    def module(self) -> Optional[CliModule]:
        try:
            from .commands import CliTasksCommandProcessor
        except ImportError:
            return None
        return _TasksModule([CliTasksCommandProcessor(self._actions())], "1.0.0")

    def set_cache(self, cache: Any) -> None:
        self.service.cache = cache
        # The cached lists and boards hold titles of private projects: the Cache page shows their keys and sizes, never their values
        declare_private = getattr(cache, "declare_private", None)
        if callable(declare_private):
            declare_private()
        for off in self.unregister_cache:
            off()
        self.unregister_cache.clear()
        # The cached boards and lists go when a task event arrives, on every copy: the tags are the project's and the cross-project lists'
        # The cached user directory goes when the users plugin publishes that an account or a group changed
        for pattern in ("user:*", "group:*"):
            self.unregister_cache.append(cache.local.invalidate_on(pattern, lambda _e: [DIRECTORY_TAG], title="Drops the cached user directory of the tasks plugin"))

        def tags(event: Any) -> list[str]:
            data = getattr(event, "data", None)
            data = data if isinstance(data, dict) else {}
            # A project's events drop its boards and lists and every cross-project list (and the counts); a person's reading of mentions, their counts
            if getattr(event, "type", None) == "task:mentions-read":
                actor = data.get("actor")
                return ["lists", f"mywork:{actor.get('id', '') if isinstance(actor, dict) else ''}"]
            return [f"project:{data.get('projectId', '')}", "lists"]

        self.unregister_cache.append(cache.invalidate_on("task:*", tags, title="Drops the cached boards and task lists of the project"))
        self.service.watch_providers()

    def set_services(self, services: Any) -> None:
        self.flows = lambda: services.get("flows") if services.has("flows") else None
        if not self.builder._directory_explicit:
            self.directory = lambda: users_directory(services)
        if self.scheduler is None and services is not None and services.has("jobs.scheduler"):
            self.scheduler = services.get("jobs.scheduler")

    def set_notifications(self, notifications: Any) -> None:
        if not self.builder._notifications_explicit:
            self.mounted_notifications = notifications

    async def start(self) -> None:
        if self._start is None:
            self._start = asyncio.ensure_future(self._do_start())
        await asyncio.shield(self._start)

    async def _do_start(self) -> None:
        await self.ready()
        # Once after start-up, as soon as the flows plugin is ready (it waits for that, so this does not hold the start back)
        if not self.disposed:
            self._prune = asyncio.ensure_future(self.service.prune_stale_flow_members())
        if not self.builder._background or self.disposed:
            return
        scheduler = self.scheduler
        if scheduler is None:
            self._timer = asyncio.get_running_loop().create_task(self._cleanup_daily())
            return
        from qodalis_cli_server_abstractions import CliJobOptions, ICliJob

        service = self.service

        class _CleanupJob(ICliJob):
            async def execute_async(self, context: Any, cancellation_event: Any) -> None:
                context.properties["removed"] = await service.cleanup()

        class _RemindersJob(ICliJob):
            async def execute_async(self, context: Any, cancellation_event: Any) -> None:
                context.properties.update(await service.send_due_reminders())

        try:
            scheduler.register(_CleanupJob(), CliJobOptions(
                id=CLEANUP_JOB_ID, name="Tasks: remove deleted tasks", description="Removes for good the tasks deleted more than the retention ago", group="tasks",
                tags=["tasks"], schedule="30 3 * * *", max_retries=0, overlap_policy="skip", enabled=True))
            self.jobs_registered.append(CLEANUP_JOB_ID)
        except Exception as err:  # noqa: BLE001
            self.warn("registering the cleanup job")(err)
        try:
            scheduler.register(_RemindersJob(), CliJobOptions(
                id=REMINDERS_JOB_ID, name="Tasks: due and overdue reminders", description="Tells the assignees of the tasks due tomorrow and of those that became overdue",
                group="tasks", tags=["tasks"], schedule=REMINDERS_SCHEDULE, time_zone=service.time_zone, max_retries=0, overlap_policy="skip", enabled=True))
            self.jobs_registered.append(REMINDERS_JOB_ID)
        except Exception as err:  # noqa: BLE001
            self.warn("registering the reminders job")(err)

    async def _cleanup_daily(self) -> None:
        while True:
            await asyncio.sleep(DAY_SECONDS)
            try:
                await self.service.cleanup()
            except Exception as err:  # noqa: BLE001
                self.warn("removing deleted tasks")(err)

    async def dispose(self) -> None:
        if self.disposed:
            return
        self.disposed = True
        if self._timer is not None:
            self._timer.cancel()
        if self._start is not None:
            await asyncio.gather(self._start, return_exceptions=True)
        await self.service.when_notified()
        for job_id in self.jobs_registered:
            try:
                result = self.scheduler.unregister(job_id)
                if hasattr(result, "__await__"):
                    await result
            except Exception:  # noqa: BLE001
                pass
        self.jobs_registered.clear()
        if self._prune is not None and not self._prune.done():
            self._prune.cancel()
        self.service.dispose()
        for off in self.unregister_cache:
            off()
        self.unregister_cache.clear()
        await self.store.close()


class CliTasksBuilder:
    """The tasks plugin for code."""

    def __init__(self) -> None:
        self._store: Optional[TasksStore] = None
        self._settings_fn: Callable[[], dict[str, Any]] = lambda: DEFAULT_TASKS_SETTINGS
        self._directory_fn: Optional[Callable[[], Any]] = None
        self._directory_explicit = False
        self._scheduler: Any = None
        self._audit: Optional[Callable[[Any], Any]] = None
        self._logger: Any = None
        self._clock: Callable[[], datetime] = lambda: datetime.now(timezone.utc)
        self._background = True
        self._my_work_timeout_ms: float = 2000
        self._notifications_fn: Callable[[], Any] = lambda: None
        self._notifications_explicit = False
        self._time_zone: Optional[str] = None
        self._console_dir: "str | bool | None" = None

    def use_memory(self) -> "CliTasksBuilder":
        """Keeps projects and tasks in memory (lost on a restart): development and tests."""
        self._store = MemoryTasksStore()
        return self

    def use_database(self, databases: Any, name: str = "main", *, table_prefix: Optional[str] = None) -> "CliTasksBuilder":
        """Keeps them in a database of the databases plugin (its tables are created by the migration source ``qcli-tasks``); ``databases``: its
        ``CliDatabases`` or the plugin result."""
        from .sql_store import SqlTasksStore

        registry = databases if hasattr(databases, "require") else databases.databases
        runner = registry.require(name)
        store = SqlTasksStore(runner.options.connection, table_prefix=table_prefix if table_prefix is not None else runner.options.table_prefix,
                              schema=runner.options.schema, tables=dict(runner.options.tables or {}), runner=runner)
        if store.migration_source.name not in runner.source_names:
            runner.add_source(store.migration_source)
        self._store = store
        return self

    def use_connection(self, connection: Any, *, table_prefix: Optional[str] = None, schema: Optional[str] = None, tables: Optional[dict[str, str]] = None) -> "CliTasksBuilder":
        """Keeps the data in the database a ``CliSqlConnection`` opens, creating the tables itself."""
        from .sql_store import SqlTasksStore

        self._store = SqlTasksStore(connection, table_prefix=table_prefix, schema=schema, tables=tables)
        return self

    def use_store(self, store: TasksStore) -> "CliTasksBuilder":
        self._store = store
        return self

    def set_settings(self, fn: Callable[[], dict[str, Any]]) -> "CliTasksBuilder":
        """The settings, read when they are used (the plugin entry passes the live settings)."""
        self._settings_fn = fn
        return self

    def set_directory(self, directory: "TasksDirectory | Callable[[], Optional[TasksDirectory]] | None") -> "CliTasksBuilder":
        """Who the accounts are (the users plugin's directory by default, taken from the plugin services when mounted)."""
        if directory is None:
            self._directory_fn = None
        elif callable(directory) and not hasattr(directory, "groups_of"):
            self._directory_fn = directory
        else:
            self._directory_fn = lambda: directory
        self._directory_explicit = True
        return self

    def set_scheduler(self, scheduler: Any) -> "CliTasksBuilder":
        self._scheduler = scheduler
        return self

    def set_audit(self, fn: Callable[[Any], Any]) -> "CliTasksBuilder":
        self._audit = fn
        return self

    def set_logger(self, logger: Any) -> "CliTasksBuilder":
        self._logger = logger
        return self

    def set_notifications(self, notifications: Any) -> "CliTasksBuilder":
        """The server's notifications (the Console's bell), read when something is sent: without them nobody is notified.  A getter or the service."""
        self._notifications_fn = notifications if callable(notifications) and not hasattr(notifications, "notify") else (lambda: notifications)
        self._notifications_explicit = True
        return self

    def set_time_zone(self, time_zone: Optional[str]) -> "CliTasksBuilder":
        """The tasks time zone (IANA): the calendar day for overdue, the due filters, My work and the reminders, whose job is registered with it (default: the server's)."""
        self._time_zone = time_zone
        return self

    def set_clock(self, clock: Callable[[], datetime]) -> "CliTasksBuilder":
        self._clock = clock
        return self

    def background(self, on: bool) -> "CliTasksBuilder":
        """``False``: no timer or job removes deleted tasks (tests call ``cleanup()``)."""
        self._background = on
        return self

    def set_my_work_timeout(self, ms: float) -> "CliTasksBuilder":
        """How long a My work provider may take before it is left out (default 2000 ms)."""
        self._my_work_timeout_ms = ms
        return self

    def set_console_dir(self, directory: "str | bool | None") -> "CliTasksBuilder":
        """The Console page's build (default: the copy next to the package); ``False`` leaves the page out."""
        self._console_dir = directory
        return self

    def build(self) -> CliTasksPlugin:
        if self._time_zone is None and self._logger is not None:
            # Without the option the days follow the zone of the server: say which, once
            try:
                self._logger.info("tasks: time zone %s (the server's)", server_time_zone())
            except Exception:  # noqa: BLE001 - a logger never stops the plugin
                pass
        page = tasks_page(self._console_dir)
        store = self._store or MemoryTasksStore()
        holder: dict[str, Any] = {}
        service = TasksService(
            store=store,
            directory=lambda: holder["impl"].directory() if holder["impl"].directory else None,
            settings=lambda: self._settings_fn(),
            clock=self._clock,
            logger=self._logger,
            audit=self._audit,
            my_work_timeout_ms=self._my_work_timeout_ms,
            notifications=lambda: holder["impl"].mounted_notifications or self._notifications_fn(),
            time_zone=self._time_zone,
            flows=lambda: holder["impl"].flows(),
        )
        impl = _Impl(self, service, store)
        holder["impl"] = impl
        plugin = CliTasksPlugin(
            prefix=TASKS_PREFIX, router=create_tasks_router(service, impl.ready), service=service, store=store,
            console_pages=[page] if page else [], attention_providers=[TasksAttentionProvider(store)], module=impl.module(), choices=create_tasks_choices(lambda: service),
            shared=[("tasks", service), ("flows.guards:tasks", service.flow_guards())], _impl=impl,
        )
        from .flow_steps import create_tasks_flow_steps

        plugin.flow_steps = {"plugin": "tasks", "steps": create_tasks_flow_steps(service, impl._actions())}
        return plugin
