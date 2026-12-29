"""Fluent builder of the flows plugin: flows, runs, triggers and steps, kept in memory or in a database of the databases plugin."""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta, timezone
from typing import Any, Awaitable, Callable, Dict, List, Optional, Sequence

from fastapi import APIRouter

from qodalis_cli_server_abstractions import CliAttentionItem, CliModule, CliRoutePermission, FlowStepType, ICliCommandProcessor, has_cli_permission
from qodalis_cli_server_abstractions.cache import CliLocalCacheRegistration
from qodalis_cli_server_abstractions.events import CliEventSubscribeOptions, check_event_trigger
from qodalis_cli_server_abstractions.expressions import clear_expression_caches, expression_cache_stats

from .actions.service import FlowActionsService
from .actions.step import ActionStepDeps
from .compile import CompiledCache
from .choices import create_flows_choices
from .console_page import flows_page
from .controller import FLOWS_PERMISSION_ENTRIES, FLOWS_PREFIX, create_flows_router
from .engine import FlowEngine
from .events import FLOWS_EVENTS
from .memory_store import MemoryFlowsStore
from .plugin_steps import PluginSteps, step_name_problem
from .secrets import call_with_flow, create_secret_resolver
from .service import FlowsPermissions as P
from .service import FlowsService
from .sources import FlowSources, flow_directory, flow_files, package_flows, plugin_sources_from_services
from .steps.registry import BuiltInStepDeps, FlowStepRegistry, register_built_in_steps
from .steps.step_cache import STEP_CACHE_NAMESPACE, step_cache_tag
from .steps.step_cache_key import STEP_KEY_NAMESPACE, StepCacheKey
from .store import FlowsStore
from .subflow import SubflowService
from .tasks.service import FlowTasksService, TaskDirectory, users_directory
from .tasks.step import create_task_step
from .guards import FlowGuardSet, guards_from_services
from .my_work import approvals_provider
from .subscribers import register_flow_subscribers
from .wait_for_event import EventWaiters
from .webhooks import HOOKS_PREFIX, FlowWebhooks, create_hooks_router
from .triggers import FlowTriggers
from .worker import FlowWorker

__all__ = ["CliFlowsBuilder", "CliFlowsPlugin", "DEFAULT_FLOWS_SETTINGS", "FLOWS_PREFIX", "PRUNE_JOB_ID", "check_step_name"]

DEFAULT_FLOWS_SETTINGS: dict[str, Any] = {"maxRunSeconds": 86_400, "maxRunDays": 30, "maxRunSteps": 10_000, "runRetentionDays": 30, "workerIntervalMs": 2000, "maxParallelRuns": 10, "httpAllowedHosts": [], "cacheNamespaces": []}
PRUNE_JOB_ID = "flows:prune-runs"
DAY_MS = 86_400_000
SettingsFn = Callable[[], Dict[str, Any]]


def check_step_name(step_type: str) -> Optional[str]:
    """The problem of a host step type name (``<prefix>.<name>``, the prefix not one of the built-in groups), or ``None``."""
    return step_name_problem(step_type)


class _LiveSettings(dict):
    """A dict that reads the plugin's settings when asked, so a change in the Console acts without a restart."""

    def __init__(self, read: SettingsFn) -> None:
        super().__init__()
        self._read = read

    def __getitem__(self, key: str) -> Any:
        return self._read()[key]

    def get(self, key: str, default: Any = None) -> Any:
        return self._read().get(key, default)


class _LazyBus:
    """What the engine, service and triggers hold: it follows the server's bus once the server hands it over."""

    def __init__(self, bus: Any = None) -> None:
        self.bus = bus
        self._subscriptions: list[tuple[str, Any, Any, bool, list[Any]]] = []

    async def publish(self, type: str, data: Any = None, audience: Any = None, *, options: Any = None) -> None:  # noqa: A002
        if self.bus is not None:
            await self.bus.publish(type, data, audience, options=options)

    def subscribe(self, pattern: str, handler: Any, options: Any = None) -> Callable[[], None]:
        return self._add(pattern, handler, options, False)

    def subscribe_batch(self, pattern: str, handler: Any, options: Any) -> Callable[[], None]:
        """A batch group (``options.group`` and ``max_batch``): the handler takes a list of events."""
        return self._add(pattern, handler, options, True)

    def _add(self, pattern: str, handler: Any, options: Any, batch: bool) -> Callable[[], None]:
        # A subscription made before the bus is known is attached when it arrives
        slot: list[Any] = [None]
        self._subscriptions.append((pattern, handler, options, batch, slot))
        if self.bus is not None:
            slot[0] = self._attach_one(self.bus, pattern, handler, options, batch)

        def unsubscribe() -> None:
            if slot[0] is not None:
                slot[0]()
                slot[0] = None
            self._subscriptions[:] = [s for s in self._subscriptions if s[4] is not slot]

        return unsubscribe

    @staticmethod
    def _attach_one(bus: Any, pattern: str, handler: Any, options: Any, batch: bool) -> Callable[[], None]:
        if batch:
            return bus.subscribe_batch(pattern, handler, options)
        return bus.subscribe(pattern, handler, options) if options is not None else bus.subscribe(pattern, handler)

    def attach(self, bus: Any) -> None:
        if self.bus is bus:
            return
        self.bus = bus
        for pattern, handler, options, batch, slot in self._subscriptions:
            if slot[0] is None:
                slot[0] = self._attach_one(bus, pattern, handler, options, batch)


class _Permissions:
    def __init__(self) -> None:
        self.catalog: Optional[Callable[[], List[Any]]] = None

    def has(self, name: str) -> bool:
        return True if self.catalog is None else any(getattr(p, "name", None) == name or (isinstance(p, dict) and p.get("name") == name) for p in self.catalog())


class _FlowsModule(CliModule):
    def __init__(self, processor: ICliCommandProcessor) -> None:
        self._processors = [processor]

    @property
    def name(self) -> str:
        return "flows"

    @property
    def version(self) -> str:
        return "1.0.0"

    @property
    def description(self) -> str:
        return "Flows: automations, their versions and runs"

    @property
    def icon(self) -> str:
        return "🔀"

    @property
    def processors(self) -> Sequence[ICliCommandProcessor]:
        return self._processors


class FlowsAttentionProvider:
    """The memory store notice, the triggers' drops and unusable triggers."""

    source = "flows"

    def __init__(self, store: FlowsStore, triggers: FlowTriggers, sources: Optional[FlowSources] = None) -> None:
        self.store = store
        self.triggers = triggers
        self.sources = sources

    async def get(self) -> List[Any]:
        items: List[Any] = []
        if self.store.kind == "memory":
            items.append(CliAttentionItem(id="flows.memory", level="warning", title="Flows are kept in memory and are lost on restart",
                                          detail="Set the database setting of the flows plugin to keep flows and their runs.", source="flows"))
        for item in self.triggers.attention_items():
            if not item.source:
                item.source = "flows"
            items.append(item)
        if self.sources is not None:
            items.extend(self.sources.attention())
        return items


@dataclass
class CliFlowsPlugin:
    """The built plugin: mount it with ``result.mount_plugin(plugin)``.  The API is at ``prefix`` (``/api/v1/qcli/flows``)."""

    #: The event types the plugin publishes, added to the event catalog when mounted.
    events = FLOWS_EVENTS

    prefix: str
    router: APIRouter
    service: FlowsService
    actions: FlowActionsService
    tasks: FlowTasksService
    webhooks: FlowWebhooks
    registry: FlowStepRegistry
    store: FlowsStore
    worker: FlowWorker
    triggers: FlowTriggers
    module: CliModule
    #: The definition sources (code, files, directory, packages, other plugins').
    sources: FlowSources = None  # type: ignore[assignment]
    #: Any signed-in caller with ``flows:read`` reaches the API; the service checks ``edit``, ``publish``, ``run`` and ``admin`` per action.
    route_permissions: List[Any] = field(default_factory=list)
    permissions: List[Dict[str, str]] = field(default_factory=list)
    #: The signed link of a webhook (public, outside the versioned API): ``(prefix, router)``.
    extra_routers: List[Any] = field(default_factory=list)
    public_cli_routes: List[str] = field(default_factory=list)
    console_pages: List[Any] = field(default_factory=list)
    #: The choice providers ``flows`` and ``flows.cache-namespaces`` (registered by ``mount_plugin``).
    choices: List[Any] = field(default_factory=list)
    attention_providers: List[Any] = field(default_factory=list)
    _impl: Any = field(default=None, repr=False)

    @property
    def mcp_providers(self) -> List[Any]:
        """The ``flows_*`` MCP tools, served when the server's MCP endpoint is on."""
        try:
            from .mcp_tools import FlowsMcpToolProvider
        except ImportError:  # without the server package
            return []
        return [FlowsMcpToolProvider(self.service, self.actions, self.tasks)]

    @property
    def copy_runs(self) -> Dict[str, Any]:
        """What this copy runs of the plugin's background work, for its heartbeat (contract 29.1): the flows worker."""
        return {"flows": lambda: self.worker.is_started}

    def set_event_bus(self, bus: Any) -> None:
        self._impl.set_event_bus(bus)

    def set_cache(self, cache: Any) -> None:
        """The server's cache, the namespace ``flows``, given when the plugin is mounted: ``GET /flows/stats`` is kept in it (contract 35.5)."""
        self.service.cache = cache
        self._impl.register_caches(cache)

    def set_event_subscribers(self, registrar: Any) -> None:
        """The server's handle on the subscribers registry (``GET /events/subscribers``): registers what the groups ``flows.triggers`` and
        ``flows.waits`` do.  The server calls it when it mounts the plugin."""
        self._impl.set_event_subscribers(registrar)

    def set_permission_catalog(self, catalog: Callable[[], List[Any]]) -> None:
        self._impl.permissions.catalog = catalog

    def use_services(self, services: Any) -> None:
        """The server's plugin services: the steps other plugins share (``flows.steps:<pluginId>``) are read from them."""
        self._impl.plugin_steps.use_services(services)
        self._impl.use_shared_services(services)
        if services.has("cache"):
            self._impl.cache_service[0] = services.get("cache")
        sources = self.sources
        if sources is not None and not sources.has_plugin_sources:
            # a host that mounts the plugin itself: the sources other plugins share are read from the same services
            sources.use_plugin_sources(plugin_sources_from_services(services))

    def plugins_changed(self) -> None:
        self._impl.plugin_steps.plugins_changed()
        self._impl.plugins_changed()

    def on_mount(self, server: Any) -> None:
        builder = getattr(server, "builder", None)
        services = getattr(builder, "plugin_services", None)
        if services is not None:
            if not services.has("flows"):
                services.set("flows", self.service)
            self.use_services(services)
            self._impl.use_users_directory(services)
        perms = getattr(builder, "permissions", None)
        if perms is not None and self._impl.permissions.catalog is None:
            self.set_permission_catalog(perms.all)
        attention = getattr(builder, "attention", None)
        if attention is not None and not any(isinstance(p, FlowsAttentionProvider) for p in attention.providers):
            for provider in self.attention_providers:
                attention.register(provider)
        bus = getattr(server, "event_bus", None)
        if bus is not None:
            self.set_event_bus(bus)

    async def start(self) -> None:
        """Prepares the store (creates the schema) and starts the triggers, the worker and the prune job; await it to fail early."""
        await self._impl.start()

    #: Run by the server's lifespan before it serves: the worker and the triggers start without waiting for a request.
    async def lifespan_start(self) -> None:
        try:
            await self._impl.start()
        except Exception as err:  # noqa: BLE001
            # Never silent: the worker and the triggers did not start, whatever logger the host set
            logging.getLogger("qodalis_cli_flows").error("flows: startup failed, the worker and the triggers are not running: %s", err)

    async def prune(self, older_than_ms: float) -> int:
        """Deletes finished runs older than ``older_than_ms`` (the daily prune; ``flows runs prune``)."""
        return await self._impl.prune(older_than_ms)

    async def drain(self) -> None:
        """Running steps get the abort signal, claims are released, the triggers and timers stop, the store closes (the server calls it
        on every shutdown, and :meth:`dispose` is the same)."""
        await self._impl.dispose()

    async def dispose(self) -> None:
        await self._impl.dispose()


def _on_run_end(holder: dict[str, Any], logger: Any, run: dict[str, Any], flags: dict[str, bool]) -> Any:
    """A run ended: its open tasks are cancelled, the run that waits for it is told and the runs it waits for are cancelled."""

    async def go() -> None:
        # Everything a run's end owes others, awaited before the final save and idempotent: a failure stops the end (the run is claimed again and ends again)
        if flags.get("task") and holder.get("tasks") is not None:
            await holder["tasks"].cancel_for_run(run["id"])
        if holder.get("subflows") is not None:
            await holder["subflows"].on_run_end(run, flags)
        # The waits of an ended run go, by its id, whichever process ends it
        if flags.get("eventWait") and holder.get("waiters") is not None:
            await holder["waiters"].run_ended(run["id"])

    return go()


class _ActionFlows:
    """What a custom action of kind ``flow`` uses of the flows service: start a run as the step's caller, follow it, cancel it."""

    def __init__(self, service: FlowsService) -> None:
        self.service = service

    async def start(self, flow: str, input: Any, caller: Any, options: Optional[dict[str, Any]] = None) -> dict[str, Any]:  # noqa: A002
        """``options``: ``templatedName`` (the name came from a template) and ``manual`` (check the caller as a person starting it: a test of the action)."""
        from .service import FlowsCaller
        from qodalis_cli_server_abstractions import has_cli_permission

        who = FlowsCaller(can=lambda p: has_cli_permission(caller.permissions, p), user_id=caller.user_id, user_name=caller.user_name, permissions=list(caller.permissions or []))
        options = options or {}
        origin: dict[str, Any] = {"kind": "manual"} if options.get("manual") else {"kind": "manual", "checkedAtSave": True, **({"templatedName": True} if options.get("templatedName") else {})}
        return await self.service.start_run(flow, {"input": input}, who, origin)

    async def wait(self, run_id: str, abort: Any) -> dict[str, Any]:
        from .service import SYSTEM_CALLER

        run = await self.service.wait_for_run(SYSTEM_CALLER, run_id, abort=abort, poll_ms=100)
        return {"status": run["status"], "output": run.get("output"), "error": run.get("error")}

    async def cancel(self, run_id: str) -> None:
        from .service import SYSTEM_CALLER

        await self.service.cancel(SYSTEM_CALLER, run_id)


class _Impl:
    """What the result's methods share: start, prune, dispose."""

    def __init__(self) -> None:
        self.bus = _LazyBus()
        self.permissions = _Permissions()
        self.plugin_steps: PluginSteps
        self.store: FlowsStore
        self.service: FlowsService
        self.worker: FlowWorker
        self.triggers: FlowTriggers
        self.settings: SettingsFn
        self.scheduler: Any = None
        self.logger: Any = None
        self.clock: Callable[[], datetime]
        self.background = True
        self._start: Optional["asyncio.Task[None]"] = None
        self._dispose: Optional["asyncio.Task[None]"] = None
        self._unregister_subscribers: Optional[Callable[[], None]] = None
        self._disposing = False
        self._unsubscribe: Optional[Callable[[], None]] = None
        self._prune_job = False
        self.sources: FlowSources
        self.actions: FlowActionsService
        self.tasks: FlowTasksService
        self.waiters: EventWaiters
        self.subflows: SubflowService
        self.task_sweep: float = 30.0
        self.task_directory_get: Callable[[], Optional[TaskDirectory]] = lambda: None
        self.task_directory_explicit = False
        self._users_directory: Optional[Callable[[], Optional[TaskDirectory]]] = None
        self.action_refresh: float = 30.0
        self.compiled: CompiledCache
        #: The server's cache service as plugins get it (``[service]``, set when the plugin is mounted): step results live in its namespace ``flows.steps``.
        self.cache_service: list[Any] = [None]
        self._unregister_caches: list[Callable[[], None]] = []
        #: The guards other plugins share (``flows.guards:<id>``): who may read what runs hold, who may put a version live.
        self.guards_fn: Callable[[], list[Any]] = lambda: []
        self.latest_services: Any = None
        self._unregister_my_work: Optional[Callable[[], None]] = None
        self._my_work_with: Any = None
        #: Unsubscribes the handler that drops the kept key of the step cache (contract 39).
        self.unsubscribe_step_key: Optional[Callable[[], None]] = None

    def register_caches(self, cache: Any) -> None:
        """The caches this plugin keeps in its own process (contract 35.4): visible and clearable, never their content."""
        self.unregister_caches()
        compiled = self.compiled
        self._unregister_caches.extend([
            cache.register_local(CliLocalCacheRegistration("flows.compiled-graphs", "Compiled flow graphs", lambda: {"entries": compiled.size, "hits": compiled.hits, "misses": compiled.misses}, compiled.clear)),
            cache.register_local(CliLocalCacheRegistration("flows.expressions", "Parsed expressions and templates", expression_cache_stats, clear_expression_caches)),
        ])

    def unregister_caches(self) -> None:
        for off in self._unregister_caches:
            off()
        self._unregister_caches.clear()

    def task_directory(self) -> Optional[TaskDirectory]:
        """The directory tasks use: the host's own, else the users plugin's (found in the server's services)."""
        if self.task_directory_explicit or self._users_directory is None:
            return self.task_directory_get()
        return self._users_directory()

    def use_users_directory(self, services: Any) -> None:
        if not self.task_directory_explicit:
            self._users_directory = lambda: users_directory(services)

    def register_my_work(self, services: Any) -> None:
        """The My work provider (spec section 19), registered with the service ``tasks`` whenever it is there: at mount, or when the tasks plugin mounts later."""
        port = services.get("tasks") if services is not None and services.has("tasks") else None
        my_work = getattr(port, "my_work", None)
        if my_work is None or not callable(getattr(my_work, "register", None)) or self._my_work_with is port:
            return
        if self._unregister_my_work is not None:
            self._unregister_my_work()
        try:
            self._unregister_my_work = my_work.register(approvals_provider(self.tasks))
            self._my_work_with = port
        except Exception as err:  # noqa: BLE001
            if self.logger is not None:
                self.logger.warning("flows: registering My work: %s", err)

    def use_shared_services(self, services: Any) -> None:
        self.latest_services = services
        self.guards_fn = guards_from_services(services)
        self.register_my_work(services)

    def plugins_changed(self) -> None:
        """The steps and the definition sources other plugins share are read again (the sources load in the background)."""
        if self.latest_services is not None:
            self.register_my_work(self.latest_services)
        if self.background and self._start is not None and self._start.done() and not self._start.cancelled() and self._start.exception() is None:
            from .clock import spawn as _spawn

            # A trigger type may have appeared or gone: the flows that use it are indexed again now, not at the next reconcile
            _spawn(self.triggers.sync(), lambda err: self.logger and self.logger.warning("flows: re-indexing the triggers: %s", err))
        if self._start is None or not self._start.done() or self._start.cancelled() or self._start.exception() is not None:
            return
        from .clock import spawn

        spawn(self.sources.collect_plugin_sources(), lambda err: self.logger and self.logger.warning("flows: collecting definition sources: %s", err))

    def set_event_bus(self, bus: Any) -> None:
        self.bus.attach(bus)

    def set_event_subscribers(self, registrar: Any) -> None:
        if self._unregister_subscribers is not None:
            self._unregister_subscribers()
        self._unregister_subscribers = register_flow_subscribers(registrar, lambda: self.store, lambda: self.triggers.index.plugin_triggers())
        self._registrar = registrar

    def count(self, flow_id: str, outcome: str) -> None:
        """What an event did to a flow (contract 27.1), told to the events subscribers service; nothing until the server gave this plugin its handle."""
        registrar = getattr(self, "_registrar", None)
        if registrar is not None and hasattr(registrar, "count"):
            registrar.count(flow_id, outcome, "flow")

    async def prune(self, older_than_ms: float) -> int:
        before = (self.clock() - timedelta(milliseconds=older_than_ms)).astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"
        return await self.store.prune_runs(before)

    async def start(self) -> None:
        if self._start is None:
            self._start = asyncio.ensure_future(self._do_start())
        await asyncio.shield(self._start)

    async def _do_start(self) -> None:
        await self.store.ready()
        if self._disposing:
            return
        # The custom actions are registered before the sources load: a flow in a file may use one
        self.tasks.start(self.task_sweep)
        await self.actions.start(self.action_refresh)
        await self.waiters.start()
        # The definition sources load once the store is ready; a fault of a source with fail_on_error fails the start (nothing runs then)
        await self.sources.start()
        if not self.background:
            return
        await self.triggers.start()
        self.worker.start()
        self.subflows.start()
        # A custom action changed on another copy: read the actions again now, the periodic check stays as the safety net (contract 35.7)
        self._unsubscribe_actions = self.bus.subscribe("flows:actions-changed", self._reload_actions, CliEventSubscribeOptions(title="Reloads the custom actions", system=True))
        self._unsubscribe = self.bus.subscribe("server:plugins-changed", lambda _e: (self.plugin_steps.plugins_changed(), self.plugins_changed()),
                                              CliEventSubscribeOptions(title="Collects the steps and definition sources other plugins share", system=True))
        if self.scheduler is not None:
            await self._register_prune_job()
        else:
            self._timer = asyncio.get_running_loop().create_task(self._prune_daily())

    async def _reload_actions(self, _event: Any) -> None:
        try:
            await self.actions.refresh()
        except Exception as err:  # noqa: BLE001
            if self.logger is not None:
                self.logger.warning("flows: refreshing actions: %s", err)

    async def _prune_daily(self) -> None:
        while True:
            await asyncio.sleep(DAY_MS / 1000)
            try:
                await self.prune(self.settings()["runRetentionDays"] * DAY_MS)
            except Exception as err:  # noqa: BLE001
                if self.logger:
                    self.logger.warning("flows: pruning runs: %s", err)

    async def _register_prune_job(self) -> None:
        from qodalis_cli_server_abstractions import CliJobOptions, ICliJob

        impl = self

        class _PruneJob(ICliJob):
            async def execute_async(self, context: Any, cancellation_event: Any) -> None:
                context.properties["removed"] = await impl.prune(impl.settings()["runRetentionDays"] * DAY_MS)

        try:
            self.scheduler.register(_PruneJob(), CliJobOptions(
                id=PRUNE_JOB_ID, name="Flows: prune runs", description="Deletes finished flow runs older than the retention", group="flows",
                tags=["flows"], schedule="0 3 * * *", max_retries=0, overlap_policy="skip", enabled=True))
            self._prune_job = True
        except Exception as err:  # noqa: BLE001
            if self.logger:
                self.logger.warning("flows: registering the prune job: %s", err)

    async def dispose(self) -> None:
        if self._dispose is None:
            self._dispose = asyncio.ensure_future(self._do_dispose())
        await asyncio.shield(self._dispose)

    async def _do_dispose(self) -> None:
        self._disposing = True
        self.unregister_caches()
        if self._unregister_my_work is not None:
            self._unregister_my_work()
            self._unregister_my_work = None
        self.actions.dispose()
        self.tasks.dispose()
        self.waiters.dispose()
        self.subflows.dispose()
        if self._start is not None:
            await asyncio.gather(self._start, return_exceptions=True)
            # A start that was past the store's readiness created its loops after the disposals above
            self.actions.dispose()
            self.tasks.dispose()
            self.waiters.dispose()
            self.subflows.dispose()
        if self._unsubscribe:
            self._unsubscribe()
        if getattr(self, "_unsubscribe_actions", None):
            self._unsubscribe_actions()
            self._unsubscribe_actions = None
        if self.unsubscribe_step_key is not None:
            self.unsubscribe_step_key()
            self.unsubscribe_step_key = None
        if self._unregister_subscribers is not None:
            self._unregister_subscribers()
            self._unregister_subscribers = None
        timer = getattr(self, "_timer", None)
        if timer is not None:
            timer.cancel()
        if self._prune_job and self.scheduler is not None:
            try:
                result = self.scheduler.unregister(PRUNE_JOB_ID)
                if hasattr(result, "__await__"):
                    await result
            except Exception:  # noqa: BLE001
                pass
        self.sources.dispose()
        await self.triggers.dispose()
        await self.worker.drain()
        await self.store.close()


class CliFlowsBuilder:
    """The flows plugin for code.

    Example::

        plugin = CliFlowsBuilder().use_database(databases, "main").set_scheduler(jobs.scheduler).add_step(my_step).build()
        result.mount_plugin(plugin)
    """

    def __init__(self) -> None:
        self._store: Optional[FlowsStore] = None
        self._settings: SettingsFn = lambda: dict(DEFAULT_FLOWS_SETTINGS)
        self._host_steps: list[tuple[FlowStepType, str]] = []
        self._secret_host: Any = None
        self._scheduler: Any = None
        self._executor: Callable[[], Any] = lambda: None
        self._notifications: Callable[[], Any] = lambda: None
        self._catalog: Callable[[], Any] = lambda: None
        self._secret_service: Callable[[], Any] = lambda: None
        self._secret_use: Callable[[], Any] = lambda: None
        self._plugin_steps: Optional[Callable[[], list[dict[str, Any]]]] = None
        self._audit: Optional[Callable[[dict[str, Any]], Awaitable[None]]] = None
        self._logger: Any = None
        self._clock: Callable[[], datetime] = lambda: datetime.now(timezone.utc)
        self._console_dir: "str | bool | None" = None
        self._background = True
        self._fetch: Any = None
        self._event_bus: Any = None
        self._code_flows: list[Any] = []
        self._code_actions: list[Any] = []
        self._action_refresh_seconds: float = 30.0
        self._task_directory: Callable[[], Optional[TaskDirectory]] = lambda: None
        self._task_directory_explicit = False
        self._task_sweep_seconds: float = 30.0
        self._definition_sources: list[Any] = []
        self._state_dir: Optional[str] = None
        self._settings_sources: Optional[Callable[[], dict[str, Any]]] = None
        self._plugin_definition_sources: Optional[Callable[[], list[dict[str, Any]]]] = None
        self._source_debounce_ms: Optional[float] = None
        self._source_timer: Any = None

    def use_memory(self) -> "CliFlowsBuilder":
        """Keeps flows and runs in memory (the default; lost on a restart)."""
        self._store = MemoryFlowsStore()
        return self

    def use_database(self, databases: Any, name: str = "main", *, table_prefix: Optional[str] = None) -> "CliFlowsBuilder":
        """Keeps them in the tables of a database of the databases plugin (``QcliFlow*``, migration source ``qcli-flows``);
        ``databases``: its ``CliDatabases`` or the plugin result."""
        from .sql_store import SqlFlowsStore

        registry = databases if hasattr(databases, "require") else databases.databases
        runner = registry.require(name)
        store = SqlFlowsStore(runner.options.connection, table_prefix=table_prefix if table_prefix is not None else runner.options.table_prefix,
                              schema=runner.options.schema, tables=dict(runner.options.tables or {}), runner=runner)
        if store.migration_source.name not in runner.source_names:
            runner.add_source(store.migration_source)
        self._store = store
        return self

    def use_connection(self, connection: Any, *, table_prefix: Optional[str] = None, schema: Optional[str] = None,
                       tables: Optional[Dict[str, str]] = None) -> "CliFlowsBuilder":
        """Keeps the data in the database a ``CliSqlConnection`` opens, creating the tables itself."""
        from .sql_store import SqlFlowsStore

        self._store = SqlFlowsStore(connection, table_prefix=table_prefix, schema=schema, tables=tables)
        return self

    def use_store(self, store: FlowsStore) -> "CliFlowsBuilder":
        self._store = store
        return self

    def set_settings(self, settings: SettingsFn) -> "CliFlowsBuilder":
        """The runtime settings, read when they are used (the plugin entry passes the live settings)."""
        self._settings = lambda: {**DEFAULT_FLOWS_SETTINGS, **settings()}
        return self

    def add_step(self, step: FlowStepType, plugin: str = "host") -> "CliFlowsBuilder":
        """A step type of the host's own (``demo.roll_dice``): any prefix except ``trigger.``, ``control.`` and ``action.``."""
        problem = check_step_name(step.type)
        if problem:
            raise ValueError(problem)
        self._host_steps.append((step, plugin))
        return self

    def set_secrets(self, host: Any) -> "CliFlowsBuilder":
        """``secrets.<NAME>`` for the flows: a map or a function (then the environment, then the ``flows.secrets`` service)."""
        self._secret_host = host
        return self

    def set_scheduler(self, scheduler: Any) -> "CliFlowsBuilder":
        self._scheduler = scheduler
        return self

    def set_executor(self, get: Callable[[], Any]) -> "CliFlowsBuilder":
        self._executor = get
        return self

    def set_notifications(self, get: Callable[[], Any]) -> "CliFlowsBuilder":
        self._notifications = get
        return self

    def set_event_catalog(self, get: Callable[[], Any]) -> "CliFlowsBuilder":
        """``get()`` answers the event catalog (an object with ``find(type)``), or ``None``."""
        self._catalog = get
        return self

    def set_secret_use(self, get: Callable[[], Any]) -> "CliFlowsBuilder":
        """The check of the vault for a person who saves a flow that reads a secret (the plugin service ``flows.secretUse``)."""
        self._secret_use = get
        return self

    def set_secret_service(self, get: Callable[[], Any]) -> "CliFlowsBuilder":
        self._secret_service = get
        return self

    def set_plugin_steps(self, get: Callable[[], list[dict[str, Any]]]) -> "CliFlowsBuilder":
        """Where the steps other plugins share (``flows.steps:<pluginId>``) are read: at start and on ``server:plugins-changed``."""
        self._plugin_steps = get
        return self

    def set_audit(self, fn: Callable[[dict[str, Any]], Awaitable[None]]) -> "CliFlowsBuilder":
        self._audit = fn
        return self

    def set_logger(self, logger: Any) -> "CliFlowsBuilder":
        self._logger = logger
        return self

    def set_clock(self, clock: Callable[[], datetime]) -> "CliFlowsBuilder":
        self._clock = clock
        return self

    def set_http_client(self, fetch: Any) -> "CliFlowsBuilder":
        """The guarded HTTP client of ``action.http`` (tests reach a local server through one)."""
        self._fetch = fetch
        return self

    def set_event_bus(self, bus: Any) -> "CliFlowsBuilder":
        self._event_bus = bus
        return self

    def add_flow(self, yaml_or_object: Any) -> "CliFlowsBuilder":
        """A flow written in code: YAML text or an object in the document form (``name``, ``title``, ``steps``, ...).  Read-only in the
        Console (origin ``code``, source ``code``)."""
        self._code_flows.append(yaml_or_object)
        return self

    def set_task_directory(self, directory: Callable[[], Optional[TaskDirectory]]) -> "CliFlowsBuilder":
        """What the users plugin knows that tasks need (the groups of an account, the people of users and groups); without it tasks match by user and permission only."""
        self._task_directory = directory
        self._task_directory_explicit = True
        return self

    def set_task_sweep(self, seconds: float) -> "CliFlowsBuilder":
        """How often tasks are looked at for expiry and reminders (30 s by default; tests).  0 turns the timer off."""
        self._task_sweep_seconds = seconds
        return self

    def add_action(self, definition: Any) -> "CliFlowsBuilder":
        """A custom action written in code (contract section 7a): the step type ``custom.<name>``; read-only in the API."""
        self._code_actions.append(definition)
        return self

    def set_action_refresh(self, seconds: float) -> "CliFlowsBuilder":
        """How often the custom actions are looked at for another instance's change (30 s by default; tests).  0 turns the timer off."""
        self._action_refresh_seconds = seconds
        return self

    def add_flow_files(self, patterns: Sequence[str], **options: Any) -> "CliFlowsBuilder":
        """Flow files (``*.flow.yaml``, ``*.flow.yml``, ``*.flow.json``) by path or glob (``*``, ``**``), relative to ``base_dir`` (default the
        working directory).  Options: ``base_dir``, ``id``, ``title``, ``mode`` (``code`` | ``seed``), ``fail_on_error``.  Watched."""
        return self.add_definition_source(flow_files(list(patterns), **options))

    def add_flow_directory(self, directory: str, **options: Any) -> "CliFlowsBuilder":
        """Every flow file of a directory (and its sub-directories with ``recursive=True``).  Watched."""
        return self.add_definition_source(flow_directory(directory, **options))

    def add_package_flows(self, package_or_dir: str, folder: str = "flows", **options: Any) -> "CliFlowsBuilder":
        """The ``flows/`` folder of an installed Python package (``add_package_flows("pkg", "flows")``) or of a directory."""
        return self.add_definition_source(package_flows(package_or_dir, folder, **options))

    def add_definition_source(self, source: Any) -> "CliFlowsBuilder":
        """Your own source: ``id``, optional ``title``, ``mode`` (``code`` | ``seed``), ``async load(ctx)`` answering ``{"text" | "definition",
        "detail"}`` items, optional ``watch(on_change)`` returning the unsubscribe."""
        if source is None or not isinstance(getattr(source, "id", None), str):
            raise ValueError("a definition source needs an id")
        FlowSources.check_id(source)
        self._definition_sources.append(source)
        return self

    def state_dir(self, directory: str) -> "CliFlowsBuilder":
        """Where the plugin keeps its state (the seeded names): a directory of its own."""
        self._state_dir = directory
        return self

    def set_settings_sources(self, factory: Callable[[], dict[str, Any]]) -> "CliFlowsBuilder":
        """The sources the plugin settings describe (``{"signature", "sources"}``); rebuilt by ``result.sources.refresh_settings_sources()``."""
        self._settings_sources = factory
        return self

    def set_plugin_definition_sources(self, get: Callable[[], list[dict[str, Any]]]) -> "CliFlowsBuilder":
        """Where the sources other plugins share (``flows.definitionSources:<pluginId>``) are read."""
        self._plugin_definition_sources = get
        return self

    def set_source_debounce(self, ms: float) -> "CliFlowsBuilder":
        """The debounce of file watching (500 ms by default; tests)."""
        self._source_debounce_ms = ms
        return self

    def set_source_timer(self, timer: Any) -> "CliFlowsBuilder":
        """The timers the debounce uses (a test passes a fake clock)."""
        self._source_timer = timer
        return self

    def set_console_dir(self, directory: "str | bool") -> "CliFlowsBuilder":
        """The Console page's build (default: the copy next to the package); ``False`` leaves the page out."""
        self._console_dir = directory
        return self

    def background(self, enabled: bool) -> "CliFlowsBuilder":
        """``False``: no worker, triggers or prune timer start (tests and tooling)."""
        self._background = enabled
        return self

    def build(self) -> CliFlowsPlugin:
        from .commands import CliFlowsCommandProcessor

        impl = _Impl()
        store = self._store or MemoryFlowsStore()
        settings = self._settings
        live = _LiveSettings(settings)
        if self._event_bus is not None:
            impl.bus.attach(self._event_bus)
        bus = impl.bus
        registry = FlowStepRegistry()
        scheduler = self._scheduler
        executor_get = self._executor
        catalog_get = self._catalog

        def catalog_entry(event_type: str) -> Any:
            catalog = catalog_get()
            return catalog.find(event_type) if catalog is not None else None

        def reserved_event_type(event_type: str) -> bool:
            declared = catalog_entry(event_type)
            return declared is not None and getattr(declared, "publishable", False) is not True

        class _Executor:
            """The server's command executor, read when a command runs."""

            def required_permissions(self, command: str) -> list[str]:
                found = executor_get()
                return list(found.required_permissions(command)) if found is not None else []

            def __getattr__(self, name: str) -> Any:
                found = executor_get()
                if found is None:
                    raise AttributeError(name)
                return getattr(found, name)

        executor = _Executor() if executor_get() is not None else None
        cache_service: list[Any] = [None]
        impl.cache_service = cache_service
        # The key the step results' entry keys are keyed with (contract 39): read once per process from the private namespace, dropped by a cache:invalidated that covers it
        step_key = StepCacheKey(lambda: cache_service[0].namespace(STEP_KEY_NAMESPACE, private=True) if cache_service[0] is not None else None)
        impl.unsubscribe_step_key = bus.subscribe("cache:invalidated", lambda event: step_key.invalidated(event.data), CliEventSubscribeOptions(title="Drops the kept key of the flows step cache", system=True))
        register_built_in_steps(
            registry, schedule_available=lambda: scheduler is not None,
            deps=BuiltInStepDeps(executor=executor, http={"fetch": self._fetch, "allowed_hosts": lambda: list(settings()["httpAllowedHosts"])},
                                 event_bus=bus, catalog=catalog_entry, notifications=self._notifications,
                                 # The cache service as plugins get it (set when the plugin is mounted): step results live in its namespace flows.steps
                                 step_cache=lambda: cache_service[0].namespace(STEP_CACHE_NAMESPACE, private=True) if cache_service[0] is not None else None,
                                 step_cache_key=step_key.get,
                                 cache_service=lambda: cache_service[0], cache_namespaces=lambda: list(settings().get("cacheNamespaces") or [])))
        for step, plugin in self._host_steps:
            registry.register(step, plugin)
        plugin_steps = PluginSteps(registry, self._plugin_steps or (lambda: []), self._logger)
        if self._plugin_steps is not None:
            plugin_steps.set_source(self._plugin_steps)
        plugin_steps.collect()

        compiled = CompiledCache(registry)
        secrets = create_secret_resolver(self._secret_host, service=lambda name, flow=None: (lambda s: (s.get(name) if flow is None else call_with_flow(s.get, name, flow)) if s is not None else None)(self._secret_service()))
        holder: dict[str, Any] = {}
        engine = FlowEngine(store, registry, compiled, self._clock, bus, {}, logger=self._logger, secrets=secrets, wake=lambda ms: holder["worker"].wake(ms))
        engine.settings = live
        engine.on_run_end = lambda run, flags: _on_run_end(holder, self._logger, run, flags)
        guards = FlowGuardSet(lambda: impl.guards_fn(), self._logger)
        engine.restricts = guards.restricts
        engine.event_waits = lambda *a: holder["waiters"].events_for(*a)
        worker = FlowWorker(store, engine, self._clock, {}, lambda flow_id: holder["triggers"].index.limits(flow_id) or compiled.max_concurrent_runs(flow_id), logger=self._logger)
        worker.settings = live
        async def permissions_of(flow_id: str, version: int) -> list:
            found = await store.get_version(flow_id, version)
            return list((found or {}).get("definition", {}).get("permissions") or [])

        triggers = FlowTriggers(store, bus, self._clock, scheduler=scheduler, logger=self._logger, audit=self._audit, wake=lambda: worker.wake(),
                                events=catalog_entry, permissions_of=permissions_of, count=lambda flow_id, outcome: impl.count(flow_id, outcome),
                                step_type=registry.get)
        holder["worker"], holder["triggers"] = worker, triggers
        service = FlowsService(
            store, registry, bus, impl.permissions, audit=self._audit, clock=self._clock, logger=self._logger,
            command_permissions=lambda command: list(executor_get().required_permissions(command)) if executor_get() is not None else [],
            reserved_event_type=reserved_event_type,
            event_trigger=lambda event_type, permissions: check_event_trigger(catalog_entry(event_type), lambda p: has_cli_permission(permissions, p)),
            close_run_tasks=lambda run_id: holder["tasks"].cancel_for_run(run_id) if holder.get("tasks") is not None else asyncio.sleep(0), settings=live, on_run_queued=lambda: worker.wake(), origin_title=lambda source: holder["sources"].title_of(source), secrets=secrets,
            guards=guards, secret_use=lambda caller, name: (lambda fn: True if fn is None else bool(fn(caller, name)))(self._secret_use()))
        service.step_cache = lambda: cache_service[0].namespace(STEP_CACHE_NAMESPACE, private=True) if cache_service[0] is not None else None
        flows_port = _ActionFlows(service)
        actions = FlowActionsService(store, registry, bus, ActionStepDeps(executor=executor_get, http_fetch=self._fetch, http_hosts=lambda: list(settings()["httpAllowedHosts"]), flows=lambda: flows_port),
                                     audit=self._audit, secrets=secrets, logger=self._logger, clock=self._clock, may_run=service.may_run)
        for action in self._code_actions:
            actions.add_code(action)
        impl.actions, impl.action_refresh = actions, self._action_refresh_seconds
        tasks = FlowTasksService(store, service.signal, bus, audit=self._audit, notifications=self._notifications, directory=lambda: impl.task_directory(), logger=self._logger, clock=self._clock)
        holder["tasks"] = tasks
        impl.task_directory_get = self._task_directory
        impl.task_directory_explicit = self._task_directory_explicit
        webhooks = FlowWebhooks(store, self._clock, secrets=secrets, wake=lambda: worker.wake(0), logger=self._logger)
        subflows = SubflowService(lambda: service, store, self._logger)
        holder["subflows"] = subflows
        subflow_type = registry.get("control.subflow")
        if subflow_type is not None:
            registry.register(replace(subflow_type, execute=subflows.execute), "flows")
        waiters = EventWaiters(lambda: service, store, bus, self._clock, self._logger, events=catalog_entry, count=lambda flow_id, outcome: impl.count(flow_id, outcome), registry=registry)
        holder["waiters"] = waiters
        wait_type = registry.get("control.waitForEvent")
        if wait_type is not None:
            registry.register(replace(wait_type, execute=waiters.execute), "flows")
        service.set_actor_matcher(tasks.matches)
        registry.register(create_task_step(tasks), "flows")
        impl.tasks, impl.waiters, impl.task_sweep, impl.subflows = tasks, waiters, self._task_sweep_seconds, subflows
        sources = FlowSources(service, store, publish=lambda t, d, a: service.bus.publish(t, d, a), notifications=self._notifications, logger=self._logger, clock=self._clock,
                              state_dir=self._state_dir, watch_debounce_ms=self._source_debounce_ms, timer=self._source_timer)
        holder["sources"] = sources
        service.set_sources(sources)
        for flow in self._code_flows:
            sources.add_code(flow)
        for source in self._definition_sources:
            sources.add(source)
        if self._settings_sources is not None:
            sources.use_settings_sources(self._settings_sources)
        if self._plugin_definition_sources is not None:
            sources.use_plugin_sources(self._plugin_definition_sources)
        impl.sources = sources
        impl.compiled = compiled

        engine.versions = service.version_cache
        impl.plugin_steps, impl.store, impl.service, impl.worker, impl.triggers = plugin_steps, store, service, worker, triggers
        impl.settings, impl.scheduler, impl.logger, impl.clock, impl.background = settings, scheduler, self._logger, self._clock, self._background

        page = flows_page(self._console_dir)
        return CliFlowsPlugin(
            prefix=FLOWS_PREFIX, router=create_flows_router(service, registry, store.ready, actions, tasks, webhooks), service=service, actions=actions, tasks=tasks, webhooks=webhooks, registry=registry, store=store,
            worker=worker, triggers=triggers, sources=sources, module=_FlowsModule(CliFlowsCommandProcessor(service, actions, tasks)),
            route_permissions=[CliRoutePermission(FLOWS_PREFIX, P.read, P.read), CliRoutePermission(f"{FLOWS_PREFIX}/tasks", P.tasks, P.tasks)],
            extra_routers=[(HOOKS_PREFIX, create_hooks_router(webhooks))], public_cli_routes=[f"{HOOKS_PREFIX}/*"],
            permissions=[dict(p) for p in FLOWS_PERMISSION_ENTRIES], console_pages=[page] if page else [],
            choices=create_flows_choices(lambda: service, lambda: list(settings().get("cacheNamespaces") or [])),
            attention_providers=[FlowsAttentionProvider(store, triggers, sources)], _impl=impl,
        )
