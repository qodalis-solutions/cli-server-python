"""Fluent builder of the Docker plugin: containers, images, compose stacks, volumes and networks through the Docker Engine
API, in the Console's Docker page, the terminal (``docker``), over MCP, at ``/api/v1/qcli/docker`` and with an interactive
exec WebSocket (``/ws/v1/qcli/docker/exec``)."""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Awaitable, Callable, Optional

from fastapi import APIRouter

from qodalis_cli_server_abstractions import CliEventAudience, CliRoutePermission

from .choices import create_docker_choices
from .commands import DockerModule
from .console_page import docker_page
from .controller import (
    DOCKER_ADMIN, DOCKER_EXEC, DOCKER_MANAGE, DOCKER_PREFIX, DOCKER_READ, create_docker_router,
)
from .exec_socket import EXEC_SOCKET_PATH, EXEC_SOCKET_PATH_UNVERSIONED, create_exec_handler
from .service import DockerService
from .settings import DockerSettings
from .events import DOCKER_EVENTS

#: The permissions the plugin adds to the server's catalog.
DOCKER_PERMISSION_ENTRIES: list[dict[str, str]] = [
    {"name": DOCKER_READ, "description": "See Docker containers, images, stacks, volumes, networks, logs and stats", "group": "Docker"},
    {"name": DOCKER_MANAGE, "description": "Start, stop and restart containers and stacks, pull images", "group": "Docker"},
    {"name": DOCKER_EXEC, "description": "Run commands inside containers", "group": "Docker"},
    {"name": DOCKER_ADMIN, "description": "Remove containers and images, prune, create and remove volumes and networks", "group": "Docker"},
]


@dataclass
class CliDockerPlugin:
    """The built plugin: mount it with ``CliServerResult.mount_plugin`` (its ``module`` is the commands)."""

    #: The event types the plugin publishes, added to the event catalog when mounted.
    events = DOCKER_EVENTS

    prefix: str
    router: APIRouter
    #: ``docker:read`` / ``docker:manage`` on the prefix, ``docker:exec`` on ``/exec``, ``docker:admin`` on ``/admin``.
    route_permissions: list[CliRoutePermission]
    #: The ``docker`` terminal commands.
    module: DockerModule
    permissions: list[dict[str, str]]
    #: The service the routes, commands, socket and MCP tools share.
    service: DockerService
    #: The Console's Docker page and Overview card (``/qcli/modules/docker``), when a build is found.
    console_pages: list[Any] = field(default_factory=list)
    #: The choice providers ``docker.hosts`` and ``docker.containers`` (registered by ``mount_plugin``).
    choices: list[Any] = field(default_factory=list)
    event_bus: Any = None
    #: Seconds between the session / ``docker:exec`` re-checks of an open exec socket (tests; default: the auth plugin's, 30).
    exec_check_interval: Optional[float] = None

    @property
    def event_personalizers(self) -> list[Any]:
        """Per-socket reduction of ``docker:operation``: a socket without ``docker:admin`` gets no log and no message of a
        ``stack-up`` (compose output can quote values)."""
        service = self.service

        def personalize(message: dict[str, Any], can: Callable[[str], bool], principal: Any = None) -> Optional[dict[str, Any]]:
            # a socket without a principal sees the log only when the server allows unprotected callers
            if principal is None:
                allowed = service.settings.allow_unprotected is True
            else:
                allowed = bool(can(DOCKER_ADMIN))
            return message if allowed else service.operation_for_readers(message)

        return [("docker:operation", personalize)]

    @property
    def flow_steps(self) -> Any:
        """The flow steps of this plugin for the flows plugin (shared as ``flows.steps:docker`` when mounted)."""
        from .flow_steps import create_docker_flow_steps

        return {"plugin": "docker", "steps": create_docker_flow_steps(lambda: self.service)}

    @property
    def mcp_providers(self) -> list[Any]:
        """The ``docker_*`` MCP tools, served when the server's MCP endpoint is on."""
        try:
            from .mcp_tools import DockerMcpToolProvider
        except ImportError:  # without the server package
            return []
        return [DockerMcpToolProvider(self.service)]

    def dispose(self) -> None:
        """Called when the server stops: stops the stats sampler and kills the compose processes that still run."""
        self.service.dispose()

    def on_server_start(self) -> None:
        """The app's lifespan starts: the stats sampler starts on the serving loop, without waiting for a request."""
        self.service.start_sampler()

    def drain(self) -> None:
        """Every shutdown of the server: the stats sampler stops."""
        self.service.stop_sampler()

    def set_event_bus(self, bus: Any) -> None:
        self.event_bus = bus

    def set_cache(self, cache: Any) -> None:
        """The server's cache, the namespace ``docker``, given when the plugin is mounted: the compose-version check is kept in its ``local`` side (contract 35.5)."""
        self.service.cache = cache
        self.service.register_caches(cache)

    def on_mount(self, server: Any) -> None:
        """Hook called by ``CliServerResult.mount_plugin``: operations publish ``docker:operation`` on the server's event bus,
        and the exec WebSocket joins the server's own sockets (the versioned and the unversioned path)."""
        if self.event_bus is None:
            self.event_bus = getattr(server, "event_bus", None)
        services = getattr(getattr(server, "builder", None), "plugin_services", None)
        if services is not None:
            # Each Docker host is listed in the health list (``docker:<host>``, contract 37)
            self.service.set_health_services(services)
        self.service.start_sampler()  # a no-op without a running loop: the first request starts it
        app = getattr(server, "app", None)
        options = getattr(server, "options", None)
        if app is None or getattr(options, "cli_routes", True) is False:
            return
        def users() -> Any:
            services = getattr(getattr(server, "builder", None), "plugin_services", None)
            return services.get("users") if services is not None else None

        handler = create_exec_handler(self.service, users, self.exec_check_interval)
        routes = app.router.routes
        before = len(routes)
        for path in (EXEC_SOCKET_PATH, EXEC_SOCKET_PATH_UNVERSIONED):
            app.add_api_websocket_route(path, handler)
        added = routes[before:]
        # ahead of anything a host added before (a catch-all)
        routes[:] = added + routes[:before]


class CliDockerBuilder:
    """Fluent builder for the Docker plugin.

    Example::

        result.mount_plugin(CliDockerBuilder().set_settings(lambda: DockerSettings(endpoint="unix:///var/run/docker.sock")).build())
    """

    def __init__(self) -> None:
        self._settings: Callable[[], DockerSettings] = lambda: DockerSettings()
        self._audit: Optional[Callable[[dict[str, Any]], Awaitable[None]]] = None
        self._console_dir: str | bool | None = None
        self._stats_gap: Optional[float] = None
        self._now: Optional[Callable[[], datetime]] = None
        self._new_id: Optional[Callable[[], str]] = None
        self._suffix: Optional[Callable[[], str]] = None
        self._progress_tick: Optional[float] = None
        self._data_dir: Optional[str] = None
        self._server_data_dir: Optional[str] = None
        self._pull_silence: Optional[float] = None
        self._compose_timeout: Optional[float] = None
        self._compose_down_timeout: Optional[float] = None
        self._exec_check_interval: Optional[float] = None
        self._logger: Optional[logging.Logger] = None
        self._event_bus: Any = None
        self._sampler: Optional[bool] = None

    def set_settings(self, settings: "DockerSettings | Callable[[], DockerSettings]") -> "CliDockerBuilder":
        """The settings, read on every call (a function reading the plugin's config provider)."""
        self._settings = settings if callable(settings) else (lambda: settings)  # type: ignore[assignment,return-value]
        return self

    def set_audit(self, audit: Callable[[dict[str, Any]], Awaitable[None]]) -> "CliDockerBuilder":
        """Where the changes are audited (``context.audit`` of the plugin entry); none by default."""
        self._audit = audit
        return self

    def set_console_dir(self, directory: "str | bool") -> "CliDockerBuilder":
        """Where the Console's Docker page is (``@qodalis/console-module-docker``'s build); by default the copy in this package
        (``console/``, ``scripts/copy_console.py``).  ``False`` leaves the page out."""
        self._console_dir = directory
        return self

    def set_logger(self, logger: logging.Logger) -> "CliDockerBuilder":
        self._logger = logger
        return self

    def set_event_bus(self, bus: Any) -> "CliDockerBuilder":
        self._event_bus = bus
        return self

    def set_testing(
        self, *, stats_gap_seconds: Optional[float] = None, now: Optional[Callable[[], datetime]] = None,
        new_id: Optional[Callable[[], str]] = None, pull_silence_seconds: Optional[float] = None,
        compose_timeout_seconds: Optional[float] = None, compose_down_timeout_seconds: Optional[float] = None,
        exec_check_interval_seconds: Optional[float] = None, suffix: Optional[Callable[[], str]] = None,
        progress_tick_seconds: Optional[float] = None, sampler: Optional[bool] = None,
    ) -> "CliDockerBuilder":
        """Tests: the pause between the two stats samples, the clock, the operation ids, the hex of the temporary names of a recreate, how a compose file is read and whether the stats sampler starts (``False``: tests call ``sample_tick``)."""
        self._sampler = sampler
        self._stats_gap, self._now, self._new_id, self._pull_silence = stats_gap_seconds, now, new_id, pull_silence_seconds
        self._compose_timeout, self._compose_down_timeout = compose_timeout_seconds, compose_down_timeout_seconds
        self._exec_check_interval = exec_check_interval_seconds
        self._suffix = suffix
        self._progress_tick = progress_tick_seconds
        return self

    def set_data_dirs(self, data_dir: str, server_data_dir: Optional[str] = None) -> "CliDockerBuilder":
        """The plugin's own data folder (``context.data_dir``: the private compose files live under ``tmp/``) and the server's
        (``context.server_data_dir``: a ``bindMounts`` entry that covers it is ignored)."""
        self._data_dir = data_dir
        self._server_data_dir = server_data_dir
        return self

    def build(self) -> CliDockerPlugin:
        holder: dict[str, CliDockerPlugin] = {}

        async def publish(event_type: str, data: dict[str, Any], permission: str) -> None:
            bus = holder["plugin"].event_bus if "plugin" in holder else self._event_bus
            if bus is not None:
                await bus.publish(event_type, data, CliEventAudience(permission=permission))

        service = DockerService(
            self._settings, audit=self._audit, publish=publish, log=self._logger, now=self._now, new_id=self._new_id,
            stats_gap_seconds=self._stats_gap, pull_silence_seconds=self._pull_silence,
            compose_timeout_seconds=self._compose_timeout, compose_down_timeout_seconds=self._compose_down_timeout, suffix=self._suffix,
            progress_tick_seconds=self._progress_tick, data_dir=self._data_dir, server_data_dir=self._server_data_dir,
            sampler=self._sampler is not False,
        )
        service.start_sampler()
        page = docker_page(self._console_dir)
        plugin = CliDockerPlugin(
            prefix=DOCKER_PREFIX,
            router=create_docker_router(service),
            route_permissions=[
                CliRoutePermission(DOCKER_PREFIX, DOCKER_READ, DOCKER_MANAGE),
                CliRoutePermission(f"{DOCKER_PREFIX}/exec", DOCKER_EXEC, DOCKER_EXEC),
                CliRoutePermission(f"{DOCKER_PREFIX}/admin", DOCKER_ADMIN, DOCKER_ADMIN),
            ],
            module=DockerModule(service),
            permissions=[dict(p) for p in DOCKER_PERMISSION_ENTRIES],
            service=service,
            console_pages=[page] if page else [],
            choices=create_docker_choices(service),
            event_bus=self._event_bus,
            exec_check_interval=self._exec_check_interval,
        )
        holder["plugin"] = plugin
        return plugin
