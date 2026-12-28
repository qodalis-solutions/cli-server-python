"""Fluent builder of the messaging plugin."""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Callable, Optional, Sequence

import httpx
from fastapi import APIRouter

from qodalis_cli_server_abstractions import CliModule, CliRoutePermission, ICliCommandProcessor

from .choices import create_messaging_choices
from .console_page import messaging_page
from .controller import create_messaging_router
from .memory_store import MemoryMessagingStore
from .model import (MESSAGING_ADMIN, MESSAGING_MANAGE, MESSAGING_PREFIX, MESSAGING_PUBLIC_PREFIX, MESSAGING_READ, MESSAGING_SEND,
                    ProviderType, utcnow)
from .public_controller import create_public_messaging_router
from .service import MessagingService, TemplateDefault
from .store import MessagingStore
from .events import MESSAGING_EVENTS

CLEANUP_JOB_ID = "messaging-cleanup"

MESSAGING_PERMISSION_ENTRIES: list[dict[str, str]] = [
    {"name": MESSAGING_SEND, "description": "Send messages (email, SMS, push, chat)", "group": "Messaging"},
    {"name": MESSAGING_READ, "description": "See the delivery log (addresses masked), stats and the capture inbox", "group": "Messaging"},
    {"name": MESSAGING_MANAGE, "description": "See addresses and bodies, edit templates, retry and cancel messages", "group": "Messaging"},
    {"name": MESSAGING_ADMIN, "description": "Providers and the suppression list", "group": "Messaging"},
]


class _MessagingModule(CliModule):
    def __init__(self, processor: ICliCommandProcessor) -> None:
        self._processors = [processor]

    @property
    def name(self) -> str:
        return "messaging"

    @property
    def version(self) -> str:
        return "1.0.0"

    @property
    def description(self) -> str:
        return "Messaging: send email, SMS, push and chat, the delivery log, templates, providers and suppressions"

    @property
    def icon(self) -> str:
        return "✉️"

    @property
    def processors(self) -> Sequence[ICliCommandProcessor]:
        return self._processors


def _job_base() -> Any:
    from qodalis_cli_server_abstractions.jobs import ICliJob

    return ICliJob


class _CleanupJob(_job_base()):  # type: ignore[misc]
    """``messaging-cleanup``: daily, the finished messages and capture items older than the retention are deleted."""

    def __init__(self, service: MessagingService) -> None:
        self._service = service

    async def execute_async(self, context: Any, cancellation_event: asyncio.Event) -> None:
        removed = await self._service.cleanup()
        context.properties["removed"] = removed
        if removed == 0 and hasattr(context, "discard"):
            context.discard()


@dataclass
class CliMessagingPlugin:
    """The built plugin: mount it with ``result.mount_plugin(plugin)``.  The admin API is at ``prefix``
    (``/api/v1/qcli/messaging``); webhooks and the unsubscribe link at ``/api/qcli/messaging`` (``extra_routers``, anonymous)."""

    #: The event types the plugin publishes, added to the event catalog when mounted.
    events = MESSAGING_EVENTS

    prefix: str
    router: APIRouter
    service: MessagingService
    module: CliModule
    route_permissions: list[CliRoutePermission] = field(default_factory=list)
    permissions: list[dict[str, str]] = field(default_factory=list)
    console_pages: list[Any] = field(default_factory=list)
    #: The choice providers ``messaging.templates`` and ``messaging.channels`` (registered by ``mount_plugin``).
    choices: list[Any] = field(default_factory=list)
    extra_routers: list[tuple[str, APIRouter]] = field(default_factory=list)
    public_cli_routes: list[str] = field(default_factory=list)
    startup: Optional[Callable[[], Any]] = field(default=None, repr=False)
    _scheduler: Any = field(default=None, repr=False)
    _server: Any = field(default=None, repr=False)
    _starting: Any = field(default=None, repr=False)
    _started: bool = field(default=False, repr=False)
    _unsubscribe_providers: Any = field(default=None, repr=False)
    #: Set by :meth:`CliMessagingBuilder.dev_provider` (``console`` or ``capture``).
    dev_provider: Optional[str] = None

    @property
    def flow_steps(self) -> Any:
        """The flow steps of this plugin for the flows plugin (shared as ``flows.steps:messaging`` when mounted)."""
        from .flow_steps import create_messaging_flow_steps

        return {"plugin": "messaging", "steps": create_messaging_flow_steps(self.service)}

    @property
    def dashboard_pages(self) -> list[Any]:
        return self.console_pages

    @property
    def mcp_providers(self) -> list[Any]:
        """The ``messaging_*`` MCP tools, served when the server's MCP endpoint is on."""
        try:
            from .mcp_tools import MessagingMcpToolProvider
        except ImportError:  # without the server package
            return []
        return [MessagingMcpToolProvider(self.service)]

    async def drain(self) -> None:
        """Stops claiming and lets the sends in flight finish (up to 30 s); called on every shutdown (the host's lifespan)."""
        await self.service.stop_worker()

    def on_mount(self, server: Any) -> None:
        """Hook of ``CliServerResult.mount_plugin``: connects the event bus and the jobs plugin's scheduler, publishes the
        service as ``messaging`` and starts in the background when an event loop is running."""
        self._server = server
        services = getattr(getattr(server, "builder", None), "plugin_services", None)
        if services is not None and not services.has("messaging"):
            services.set("messaging", self.service)
        if services is not None:
            # The providers are listed in the health list (``messaging:<provider id>``, contract 37)
            self.service.set_health_services(services)
        bus = getattr(server, "event_bus", None) or getattr(getattr(server, "builder", None), "event_bus", None)
        if bus is not None and self.service.event_bus is None:
            self.service.event_bus = bus
        if bus is not None and self._unsubscribe_providers is None:
            from qodalis_cli_server_abstractions import CliEventSubscribeOptions

            # A provider changed on another copy: read the providers again now (contract 35.7); the one-minute reload stays as the safety net
            async def reload(_event: Any) -> None:
                try:
                    await self.service.reload_providers()
                except Exception:  # noqa: BLE001
                    pass

            self._unsubscribe_providers = bus.subscribe(
                "messaging:providers-changed", reload,
                CliEventSubscribeOptions(title="Reloads the stored providers", system=True, source="qodalis-cli-server-plugin-messaging"),
            )
        self.find_scheduler()
        self._spawn(self.ready())

    def find_scheduler(self) -> bool:
        if self._scheduler is not None:
            return True
        services = getattr(getattr(self._server, "builder", None), "plugin_services", None)
        scheduler = services.get("jobs.scheduler") if services is not None and services.has("jobs.scheduler") else None
        if scheduler is None:
            return False
        self.bind_scheduler(scheduler)
        return True

    def bind_scheduler(self, scheduler: Any) -> None:
        """The jobs plugin's scheduler: job ``messaging-cleanup``, daily."""
        self._scheduler = scheduler
        if CLEANUP_JOB_ID in scheduler.registrations:
            return
        from qodalis_cli_server_abstractions.jobs import CliJobOptions

        scheduler.register(_CleanupJob(self.service), CliJobOptions(
            id=CLEANUP_JOB_ID, name="Messaging: clean up the log",
            description="Deletes the finished messages and capture items older than the retention", group="messaging", tags=["messaging"],
            interval="24h", max_retries=0))

    @staticmethod
    def _spawn(coro: Any) -> None:
        try:
            asyncio.get_running_loop().create_task(coro)
        except RuntimeError:
            coro.close()

    async def ready(self) -> None:
        """Prepares the store, starts the providers and the delivery worker, once (concurrent callers wait for the same run)."""
        if self._started:
            return
        if self._starting is None:
            async def run() -> None:
                self.find_scheduler()
                await self.service.start()
                if self.dev_provider in ("console", "capture") and self.dev_provider not in self.service.providers:
                    self.service.add_builtin_provider(self.dev_provider, self.dev_provider, 1000)
                self.service.start_worker()
                self._started = True

            self._starting = asyncio.ensure_future(run())
        try:
            await asyncio.shield(self._starting)
        except BaseException:
            self._starting = None
            raise

    async def start(self) -> None:
        await self.ready()

    async def dispose(self) -> None:
        if self._unsubscribe_providers is not None:
            self._unsubscribe_providers()
            self._unsubscribe_providers = None
        self.service.clear_health()
        await self.service.close()


class CliMessagingBuilder:
    """The messaging plugin: ``ICliMessaging.send`` with queued, retried delivery and failover, templates, a delivery log,
    suppressions, provider webhooks, the admin API, terminal commands, MCP tools and the Console page.

    Example::

        plugin = (
            CliMessagingBuilder()
            .use_database(databases, "main")                      # or no database: in memory
            .secret("...").public_url("https://api.example.com")
            .add_provider(my_provider)
            .add_template(TemplateDefault("welcome", "email", "Hi {{ name }}", subject="Welcome"))
            .build()
        )
        result.mount_plugin(plugin)
        await plugin.service.send({"channel": "email", "to": ["a@b.c"], "template": "welcome", "data": {"name": "Ana"}})
    """

    def __init__(self) -> None:
        self._store: Optional[MessagingStore] = None
        self._options: dict[str, Any] = {}
        self._providers: list[tuple[Any, int]] = []
        self._types: list[ProviderType] = []
        self._templates: list[TemplateDefault] = []
        self._console_dir: "str | bool | None" = None
        self._dev_provider: Optional[str] = None
        self._scheduler: Any = None
        self._discover_providers = True

    # -- storage ----------------------------------------------------------------------------------------------------

    def use_memory(self) -> "CliMessagingBuilder":
        self._store = MemoryMessagingStore()
        return self

    def use_database(self, databases: Any, name: str = "main") -> "CliMessagingBuilder":
        """Keeps the data in a database of the databases plugin (``QcliMessage*`` tables, migration source ``qcli-messaging``)."""
        from .sql_store import SqlMessagingStore

        registry = databases if hasattr(databases, "require") else databases.databases
        runner = registry.require(name)
        store = SqlMessagingStore(runner.options.connection, table_prefix=runner.options.table_prefix, schema=runner.options.schema,
                                  tables=dict(runner.options.tables or {}))
        if store.migration_source.name not in runner.source_names:
            runner.add_source(store.migration_source)
        self._store = store
        return self

    def use_connection(self, connection: Any, *, table_prefix: Optional[str] = None, schema: Optional[str] = None,
                       tables: Optional[dict[str, str]] = None) -> "CliMessagingBuilder":
        from .sql_store import SqlMessagingStore

        self._store = SqlMessagingStore(connection, table_prefix=table_prefix, schema=schema, tables=tables)
        return self

    def use_store(self, store: MessagingStore) -> "CliMessagingBuilder":
        self._store = store
        return self

    # -- providers and templates ------------------------------------------------------------------------------------

    def add_provider(self, provider: Any, priority: int = 100) -> "CliMessagingBuilder":
        """A provider made in code (read-only in the Console); ``priority`` orders the failover, lower first (default 100)."""
        self._providers.append((provider, priority))
        return self

    def register_provider_type(self, type_: ProviderType) -> "CliMessagingBuilder":
        """A kind of provider the Console can create (``smtp``, ``resend``, ...); installed provider packages are found
        by themselves (entry point group ``qodalis_cli.messaging.providers``)."""
        self._types.append(type_)
        return self

    def discover_provider_packages(self, enabled: bool = True) -> "CliMessagingBuilder":
        self._discover_providers = enabled
        return self

    def add_template(self, template: TemplateDefault) -> "CliMessagingBuilder":
        """A default template (an admin override wins)."""
        self._templates.append(template)
        return self

    def dev_provider(self, kind: Optional[str]) -> "CliMessagingBuilder":
        """``console`` (log every message) or ``capture`` (keep it in the capture inbox): a code provider of last resort."""
        self._dev_provider = kind
        return self

    # -- options ----------------------------------------------------------------------------------------------------

    def set_recipient_resolver(self, resolver: Callable[[str, str], Any]) -> "CliMessagingBuilder":
        """Maps ``userId`` to addresses when a message has no ``to`` (a host with its own users); may be async."""
        self._options["recipient_resolver"] = resolver
        return self

    def set_http_client(self, client: httpx.AsyncClient) -> "CliMessagingBuilder":
        """The HTTP client of the providers (tests: ``httpx.MockTransport``)."""
        self._options["http"] = client
        return self

    def set_audit(self, audit: Any) -> "CliMessagingBuilder":
        self._options["audit"] = audit
        return self

    def set_logger(self, logger: logging.Logger) -> "CliMessagingBuilder":
        self._options["logger"] = logger
        return self

    def set_clock(self, now: Callable[[], datetime]) -> "CliMessagingBuilder":
        self._options["now"] = now
        return self

    def secret(self, secret: str) -> "CliMessagingBuilder":
        """Encrypts stored provider secrets (AES-256-GCM) and signs the unsubscribe links (without one a random key per
        process is used: links stop working and stored secrets are readable as given)."""
        self._options["secret"] = secret
        return self

    def allow_private_webhook_hosts(self, allow: bool = True) -> "CliMessagingBuilder":
        """Lets the ``webhook`` provider call loopback and private addresses (off by default; for tests and intranets)."""
        self._options["allow_private_webhook_hosts"] = allow
        return self

    def send_deadline(self, seconds: float) -> "CliMessagingBuilder":
        """The overall time limit of one send, every protocol step included (default 120 s; kept below the 5-minute lease)."""
        self._options["send_deadline"] = seconds
        return self

    def concurrency(self, n: int) -> "CliMessagingBuilder":
        """Sends in parallel per process (default 4)."""
        self._options["concurrency"] = n
        return self

    def provider_timeout(self, seconds: float) -> "CliMessagingBuilder":
        self._options["provider_timeout"] = seconds
        return self

    def public_url(self, url: str) -> "CliMessagingBuilder":
        """The server's public base URL (``https://api.example.com``): the unsubscribe links of marketing email."""
        self._options["public_url"] = url
        return self

    def per_recipient_per_hour(self, n: int) -> "CliMessagingBuilder":
        self._options["per_recipient_per_hour"] = n
        return self

    def max_attachment_bytes(self, size: int) -> "CliMessagingBuilder":
        """The most decoded bytes of attachments one message takes (default 10 MB)."""
        self._options["max_attachment_bytes"] = size
        return self

    def retention_days(self, days: int) -> "CliMessagingBuilder":
        self._options["retention_days"] = days
        return self

    def tick_seconds(self, seconds: float) -> "CliMessagingBuilder":
        """Seconds between ticks of the delivery worker (default 2; 0 turns the worker off: tests call ``service.tick()``)."""
        self._options["tick_seconds"] = seconds
        return self

    def use_jobs(self, scheduler: Any) -> "CliMessagingBuilder":
        self._scheduler = scheduler
        return self

    def set_console_dir(self, directory: "str | bool") -> "CliMessagingBuilder":
        self._console_dir = directory
        return self

    # -- build ------------------------------------------------------------------------------------------------------

    def build(self) -> CliMessagingPlugin:
        from .commands import CliMessagingCommandProcessor

        store = self._store or MemoryMessagingStore()
        service = MessagingService(store, **self._options)
        for type_ in self._types:
            service.register_provider_type(type_)
        if self._discover_providers:
            for type_ in discover_provider_types():
                if type_.type not in service.provider_types:
                    service.register_provider_type(type_)
        for provider, priority in self._providers:
            service.add_provider(provider, priority)
        for template in self._templates:
            service.register_template(template)

        plugin = CliMessagingPlugin(
            prefix=MESSAGING_PREFIX,
            router=APIRouter(),
            service=service,
            module=_MessagingModule(CliMessagingCommandProcessor(service)),
            route_permissions=[
                CliRoutePermission(MESSAGING_PREFIX, MESSAGING_READ, MESSAGING_READ),
                CliRoutePermission(f"{MESSAGING_PREFIX}/send", MESSAGING_SEND, MESSAGING_SEND),
                CliRoutePermission(f"{MESSAGING_PREFIX}/templates", MESSAGING_MANAGE, MESSAGING_MANAGE),
                CliRoutePermission(f"{MESSAGING_PREFIX}/messages", MESSAGING_READ, MESSAGING_MANAGE),
                CliRoutePermission(f"{MESSAGING_PREFIX}/providers", MESSAGING_ADMIN, MESSAGING_ADMIN),
                CliRoutePermission(f"{MESSAGING_PREFIX}/suppressions", MESSAGING_ADMIN, MESSAGING_ADMIN),
                CliRoutePermission(f"{MESSAGING_PREFIX}/capture", MESSAGING_READ, MESSAGING_MANAGE),
            ],
            permissions=[dict(p) for p in MESSAGING_PERMISSION_ENTRIES],
            console_pages=[page] if (page := messaging_page(self._console_dir)) else [],
            public_cli_routes=[f"{MESSAGING_PUBLIC_PREFIX}/*"],
            choices=create_messaging_choices(lambda: service),
            _scheduler=None,
            dev_provider=self._dev_provider,
        )

        async def ready() -> None:
            await plugin.ready()

        plugin.router = create_messaging_router(service, ready)
        plugin.extra_routers = [(MESSAGING_PUBLIC_PREFIX, create_public_messaging_router(service, ready))]
        if self._scheduler is not None:
            plugin.bind_scheduler(self._scheduler)
        return plugin


def discover_provider_types() -> list[ProviderType]:
    """The provider types of the installed provider packages (entry point group ``qodalis_cli.messaging.providers``)."""
    from importlib.metadata import entry_points

    found: list[ProviderType] = []
    for entry in entry_points(group="qodalis_cli.messaging.providers"):
        try:
            value = entry.load()
        except Exception as exc:  # noqa: BLE001 - a broken package never stops the others
            logging.getLogger("qcli.messaging").warning("messaging: provider package %s did not load: %s", entry.name, exc)
            continue
        found.extend(value if isinstance(value, (list, tuple)) else [value])
    return found
