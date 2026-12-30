"""Fluent builder for configuring and creating the admin plugin."""

from __future__ import annotations

import json
import logging
import os
import time
import dataclasses
from dataclasses import dataclass, field
from collections.abc import Mapping
from typing import Any, Callable, Awaitable, Optional

from fastapi import APIRouter
from qodalis_server_abstractions import LOGS_STORE_SERVICE, QdRoutePermission, redact_url
from qodalis_server_abstractions.config import QD_CONFIG_CHANGED_EVENT, QdChoiceRegistration, QdConfigChoice, QdConfigPermissions
from .framing import FramingHeaders, checked_framing_origins
from .root_redirect import RootRedirect
from .controllers.error_pages_controller import create_error_pages_router

#: The setting (section ``errorPages`` of the ``console`` provider) that holds the page of each status.
ERROR_PAGE_SETTINGS = {404: "notFound", 403: "noAccess", 500: "serverError", 503: "maintenancePage"}
from .spa_static_files import SPAStaticFiles

from .auth.jwt_service import JwtService
from .auth.auth_middleware import create_auth_dependency, create_users_auth_dependency
from .auth.auth_controller import create_auth_router
from .commands.admin_command import AdminCommandDeps, AdminModule, CliAdminCommandProcessor
from .commands.admin_error_pages_command import ErrorPagesCommandDeps
from .controllers.status_controller import create_status_router, status_snapshot
from .controllers.plugins_controller import create_plugins_router, plugin_states
from .services.plugin_dependency_graph import plugin_dependency_graph
from .controllers.config_controller import create_config_router
from .controllers.logs_controller import create_logs_router
from .controllers.ws_clients_controller import create_ws_clients_router
from .controllers.console_marketplace_controller import create_console_marketplace_router
from .controllers.server_marketplace_controller import create_server_marketplace_router
from .controllers.updates_controller import create_updates_router
from .services.console_marketplace import (
    CONSOLE_INSTALL_PERMISSION,
    ConsoleMarketplace,
    ConsoleMarketplaceActor,
    ConsoleMarketplaceAssetRoute,
    ConsoleMarketplaceDeps,
    ConsoleMarketplaceOptions,
    resolve_console_plugins_dir,
)
from .services.plugin_setup_service import PluginSetupDeps, PluginSetupService
from .services.server_plugin_marketplace import (
    DEFAULT_PYPI_URL,
    PLUGINS_INSTALL_PERMISSION,
    SERVER_CORE_PACKAGE,
    ServerPluginMarketplace,
    ServerPluginMarketplaceDeps,
    ServerPluginMarketplaceOptions,
    default_wheel_fetch,
    uninstall_from,
)
from .services.update_checker import UPDATES_FILE, UpdateChecker, UpdateCheckerDeps, UpdateCheckOptions
from .services.plugins_mcp import PluginsMcpToolProvider, anonymous_refusal_of
from .services.updates_mcp import UpdatesMcpToolProvider
from .services.admin_config import AdminConfig
from .services.plugins_folder import DATA_DIR_HINT, QD_DATA_DIR_ENV, unwritable_folders_warning
from .services.admin_config_providers import (
    AdminAuthConfigProvider,
    create_console_config_provider,
    create_logs_config_provider,
)
from .services.admin_branding import validate_admin_branding
from .services.admin_theme import validate_admin_theme
from .services.log_ring_buffer import LogRingBuffer
from .services.module_registry import ModuleRegistry
from .services.status_history import StatusHistory
from .console_resolver import resolve_console_dir
from .events import ADMIN_EVENTS

logger = logging.getLogger("qd-admin")


def _package_version() -> str:
    try:
        from importlib.metadata import version

        return version("qodalis-server-plugin-admin")
    except Exception:  # pragma: no cover - not installed as a package
        return "1.0.0"


BroadcastFn = Callable[[str], Awaitable[None]]


def _described_url(url: Any) -> Optional[str]:
    """A configured URL as the health list shows it: scheme, host, port and path (no user info, query or fragment); nothing when none is set."""
    return redact_url(url) if url else None


@dataclass
class AdminBuildDeps:
    """Dependencies required to build the admin plugin."""

    registry: Any  # CliCommandRegistry
    event_socket_manager: Any  # QdEventSocketManager
    builder: Any  # QdBuilder
    #: Where the wire message of every log entry (``log:entry``) goes; by
    #: default they are published on ``event_bus`` with the audience ``logs:read``.
    broadcast_fn: BroadcastFn | None = None
    #: The server's event bus (``result.event_bus``); taken from the server
    #: by ``mount_plugin`` when neither it nor ``broadcast_fn`` is given.
    event_bus: Any = None
    enabled_features: list[str] | None = None
    #: When set, the Console authenticates through the users plugin
    #: (``admin:access`` permission); static credentials are not used.
    users_plugin: Any = None
    #: The server's ``QdServerOptions`` (``result.options``): its
    #: ``external_authentication`` selects the Console's sign-in mode.
    #: Taken from the server by ``mount_plugin`` when not given.
    server_options: Any = None


@dataclass
class QdAdminPlugin:
    """Result of building the admin plugin."""

    #: The event types the plugin publishes, added to the event catalog when mounted.
    events = ADMIN_EVENTS

    prefix: str
    #: Where the Qodalis Console is served (``/qd/admin``).
    console_prefix: str
    router: APIRouter
    auth_dependency: Any
    log_buffer: LogRingBuffer
    #: The Console's files (an ASGI app with the SPA fallback), or ``None`` when its build was not found.
    console_app: Any
    module_registry: ModuleRegistry | None = None
    #: The health list and the entries this plugin put in it (``plugin-store``, ``pypi-registry``): they leave it when the plugin stops (contract 38).
    health_entries: tuple[Any, list[str]] | None = None

    def dispose(self) -> None:
        """The plugin stops: the Plugin store and the PyPI registry leave the health list."""
        if self.health_entries is not None:
            health, ids = self.health_entries
            for service_id in ids:
                health.unregister(service_id)
            self.health_entries = None

    @property
    def shared(self) -> list[tuple[str, Any]]:
        """Services the plugin shares with the others: ``logs.remote`` takes a warning or error forwarded from another copy (contract 29.1), ``plugin-store`` is the Plugin store client (``PluginStoreApi``; absent when the server marketplace is off)."""
        shared: list[tuple[str, Any]] = [("logs.remote", self.log_buffer.add_remote)]
        # ``plugin-store``: the Plugin store client for other plugins (the site plugin installs themes from the store with it)
        if self.server_marketplace is not None:
            shared.append(("plugin-store", self.server_marketplace.store_api()))
        return shared

    #: Status samples of ``GET /status/history``; sampling runs with the
    #: app's lifespan once the plugin is mounted.
    status_history: StatusHistory | None = None
    #: ``config:read`` for ``GET /config``, ``config:write`` for ``PATCH``
    #: (enforced on a server protected by the users plugin).
    route_permissions: list[Any] = field(default_factory=list)
    #: The ``admin`` terminal command (``status``, ``plugins``, ``clients``,
    #: ``logs``), registered by ``mount_plugin``; needs ``admin:access`` on a
    #: protected server (``admin logs`` also ``logs:read``).
    module: Any = None
    #: The ``auth`` (read-only), ``logs`` and ``console-plugins`` (with the
    #: marketplace) config providers, registered with the server's (also by
    #: ``build`` when the builder takes them).
    config_providers: list[Any] = field(default_factory=list)
    #: Choice providers the plugin brings (``console-pages``), registered when it is mounted.
    choices: list[Any] = field(default_factory=list)
    #: Console plugins from the marketplace (``set_marketplace``), served at ``/api/v1/qd/console/marketplace``
    #: ``None`` when turned off
    #: (``set_marketplace(False)``) or the builder cannot add pages at runtime.
    marketplace: ConsoleMarketplace | None = None
    #: Server plugins from the marketplace (``/api/v1/qd/server/marketplace``); ``None`` when the marketplace is
    #: off or the server has no runtime plugins (``builder.server_plugins``).
    server_marketplace: ServerPluginMarketplace | None = None
    #: Serves the marketplace plugins' files at ``/qd/modules/<id>/`` (mounted by ``mount_plugin``).
    asset_routes: list[Any] = field(default_factory=list)
    #: The update checker (``GET /api/v1/qd/updates``, ``POST /updates/check``): every 6 hours, a job of the jobs
    #: plugin when one is mounted; started with the app once the plugins are loaded.  ``None`` when the marketplace
    #: is off.
    updates: UpdateChecker | None = None
    #: The ``updates_list`` MCP tool (registered by ``mount_plugin``).
    mcp_providers: list[Any] = field(default_factory=list)
    #: Origins that may frame the Console, besides itself (``set_allow_framing``); none by default.
    allow_framing: list[str] = field(default_factory=list)
    #: Whether the server's root address redirects to the Console now (the ``console`` config provider's ``address.redirectRoot``).
    redirect_root: Callable[[], bool] | None = None
    #: The plugin service ``server.root`` (who answers ``/``): a live site at the root wins over the redirect.
    root_service: Any = None
    #: Holds the server options read by ``GET /auth/mode`` (see on_mount).
    _server: dict = field(default_factory=dict, repr=False)

    def set_cache(self, cache: Any) -> None:
        """The server's cache, the namespace ``admin``: the Plugin store's lists and details are kept in it for 300 seconds (``?refresh=1`` asks the store again)."""
        for marketplace in (self.marketplace, self.server_marketplace):
            if marketplace is not None:
                marketplace.lists.cache = cache
        # The update check keeps its last result in the same namespace (key ``updates``): one copy checks, the others read (contract 35.5)
        if self.updates is not None:
            self.updates.deps.cache = lambda: cache

    def on_mount(self, server: Any) -> None:
        """Hook called by ``QdServerResult.mount_plugin``: the sign-in mode
        follows the server's ``options.external_authentication`` and the log
        entries go to the server's event bus."""
        if self._server.get("options") is None:
            self._server["options"] = getattr(server, "options", None)
        # ``console:extensions-changed`` goes to the server's bus unless
        # the plugin was built with one
        if self._server.get("event_bus") is None:
            self._server["event_bus"] = getattr(server, "event_bus", None)
        subscribe_reload = self._server.get("subscribe_reload")
        if callable(subscribe_reload):
            subscribe_reload()
        # Log entries are published on the server's bus (``log:entry``, audience ``logs:read``)
        # unless the plugin was built with a bus or a broadcast function
        if self.log_buffer.event_bus is None and self.log_buffer.broadcast_fn is None:
            self.log_buffer.event_bus = getattr(server, "event_bus", None)
        # A module disabled from the Console or ``admin plugins disable`` is refused by the executor
        executor = getattr(server, "executor", None)
        if self.module_registry is not None and executor is not None and hasattr(executor, "add_filter"):
            executor.add_filter(self.module_registry)
        app = getattr(server, "app", None)
        router = getattr(app, "router", None)
        if hasattr(app, "user_middleware") and not self._server.get("framing"):
            # The Console is framed by itself only (or by ``allow_framing``): clickjacking
            from starlette.middleware import Middleware

            app.user_middleware.append(Middleware(
                FramingHeaders, prefix=self.console_prefix, allow_framing=list(self.allow_framing),
            ))
            app.middleware_stack = None
            self._server["framing"] = True
        if self.redirect_root is not None and hasattr(app, "user_middleware") and not self._server.get("redirect_root"):
            # Outermost, so a server protected by the users plugin still sends a visitor of ``/`` to the Console's sign-in
            from starlette.middleware import Middleware

            app.user_middleware.insert(0, Middleware(RootRedirect, enabled=self.redirect_root, prefix=self.console_prefix,
                                                   owners=lambda: list(getattr(self.root_service, "owners", None) or [])))
            app.middleware_stack = None
            self._server["redirect_root"] = True
        if self.status_history is not None and router is not None and not self._server.get("sampling"):
            # Sample while the app runs; cancelled on shutdown.
            router.lifespan_context = self.status_history.wrap_lifespan(router.lifespan_context)
            self._server["sampling"] = True
        if self.updates is not None and router is not None and not self._server.get("updates"):
            # The periodic update check, once the app started (the plugins loaded, the jobs plugin mounted)
            router.lifespan_context = _with_update_checks(self.updates, router.lifespan_context)
            self._server["updates"] = True


class QdAdminBuilder:
    """Fluent builder for the admin plugin, which hosts the Qodalis Console."""

    def __init__(self) -> None:
        self._username: str = ""
        self._password: str = ""
        self._jwt_secret: str = ""
        self._console_path: str | None = None
        self._allow_framing: list[str] = []
        self._redirect_root = False
        self._error_pages: dict[int, str] = {}
        self._trust_proxy = False
        self._users_plugin: Any = None
        self._theme: dict[str, Any] = validate_admin_theme(None)
        self._branding: dict[str, Any] | None = None
        self._sign_in_url: str | None = None
        self._config_store: Any = None
        self._marketplace: ConsoleMarketplaceOptions | None = ConsoleMarketplaceOptions()
        self._updates = UpdateCheckOptions()

    def set_update_checks(self, options: UpdateCheckOptions | Mapping[str, Any] | bool) -> QdAdminBuilder:
        """The periodic check for updates (marketplace plugins, plugins added in code, the server package):
        ``enabled`` (default true), ``interval`` (seconds, default 6 hours), ``initial_delay`` (seconds after a start,
        default 60).  ``False`` turns the periodic check off; "Check now" (``POST /api/v1/qd/updates/check``) still
        works.  An :class:`UpdateCheckOptions` or a dict of its fields."""
        if options is False:
            self._updates = UpdateCheckOptions(enabled=False)
        elif options is True:
            self._updates = UpdateCheckOptions()
        elif isinstance(options, UpdateCheckOptions):
            self._updates = options
        else:
            self._updates = UpdateCheckOptions(**dict(options))
        return self

    def set_marketplace(self, options: ConsoleMarketplaceOptions | Mapping[str, Any] | bool) -> QdAdminBuilder:
        """Console plugins from the marketplace: ``url`` (default ``https://plugins.qodalis.com``), ``install``
        (``verified``, the default: listed versions of verified publishers only; ``listed``: any listed version;
        ``off``: browse only), ``dir`` (default ``<data_dir>/console-plugins``: the server's ``data_dir``, else
        ``QD_DATA_DIR``, else ``./qd-data``; a ``dir`` given is used as given),
        and ``fetch`` / ``cdns`` / ``timeout`` for the HTTP client.  A :class:`ConsoleMarketplaceOptions` or a
        dict of its fields; ``False`` turns the marketplace off (no routes, installed plugins not loaded),
        ``True`` restores the defaults.  An invalid url or policy raises :class:`ValueError` in :meth:`build`."""
        if options is False:
            self._marketplace = None
        elif options is True:
            self._marketplace = ConsoleMarketplaceOptions()
        elif isinstance(options, ConsoleMarketplaceOptions):
            self._marketplace = options
        else:
            self._marketplace = ConsoleMarketplaceOptions(**dict(options))
        return self

    def set_config_store(self, store: Any) -> QdAdminBuilder:
        """Keeps the ``logs`` config provider's (log buffer size and level) changes in ``store`` (its own
        store) instead of the server's default one; the host's store for the
        provider's id (``config stores={...}``,
        ``builder.set_config_store(store, id)``) still wins."""
        self._config_store = store
        return self

    def set_credentials(self, username: str, password: str) -> QdAdminBuilder:
        """Set admin login credentials (overrides env vars)."""
        self._username = username
        self._password = password
        return self

    def set_jwt_secret(self, secret: str) -> QdAdminBuilder:
        """Set the JWT signing secret (overrides env var)."""
        self._jwt_secret = secret
        return self

    def set_console_path(self, path: str) -> QdAdminBuilder:
        """Set an explicit path to the Qodalis Console's build directory."""
        self._console_path = path
        return self

    def set_allow_framing(self, origins: Any) -> QdAdminBuilder:
        """Origins that may put the Console in a frame, besides itself (default none): the Console answers
        ``Content-Security-Policy: frame-ancestors 'self' <origins>`` and no ``X-Frame-Options``.  Without origins:
        ``frame-ancestors 'self'`` and ``X-Frame-Options: SAMEORIGIN``.  Each is an origin (``https://host[:port]``)."""
        self._allow_framing = checked_framing_origins(origins)
        return self

    def set_redirect_root(self, value: bool) -> QdAdminBuilder:
        """For an app that serves only the Console: ``GET`` and ``HEAD`` of the server's root address (``/``) answer ``302`` to the Console (default
        off).  This is the default of the Console setting ``address.redirectRoot``; a value stored from the Console wins and applies without a restart."""
        self._redirect_root = bool(value)
        return self

    def set_error_page(self, status: int, html: str | None) -> QdAdminBuilder:
        """The default HTML of a page the server answers itself (404, 403, 500 or 503; setting ``console`` / ``errorPages``): a value stored from the
        Console wins over it.  The tokens ``{{path}}``, ``{{status}}``, ``{{serverName}}`` and ``{{homeUrl}}`` are filled in escaped; at most 256 KB; no script,
        iframe, object, embed, base, http-equiv or on... attributes (``build()`` raises on such a page).  ``html=None`` takes the default back."""
        if status not in (404, 403, 500, 503):
            raise ValueError(f"no error page for status {status}")
        if html is None:
            self._error_pages.pop(status, None)
        else:
            self._error_pages[status] = html
        return self

    def set_trust_proxy(self, trust: bool | int = True) -> QdAdminBuilder:
        """Trust ``X-Forwarded-For`` for login rate limiting (behind a proxy only).

        ``False``/``0`` uses the socket peer, ``True`` = 1 trusted hop, an int
        ``n`` = ``n`` hops: the client is the entry at ``len - n`` (the
        rightmost for one proxy), the leftmost if there are fewer entries.
        """
        self._trust_proxy = trust
        return self

    def set_theme(self, theme: Mapping[str, Any]) -> QdAdminBuilder:
        """Set the Console's color scheme.

        ``{"mode": "dark" | "light" | "system", "dark": {...}, "light": {...}}``
        with color overrides per scheme; tokens left out keep the Console's
        defaults. Token keys are camelCase (``primaryHover``) or snake_case
        (``primary_hover``). Values must be plain CSS colors (hex,
        ``rgb()``/``hsl()``/``oklch()``... or a named color); anything else
        raises :class:`ValueError` here.

        Example::

            builder.set_theme({
                "mode": "system",
                "light": {"primary": "#2a6bba", "background": "#f1f6fa"},
                "dark": {"primary": "#4f9be0", "background": "#0d1823"},
            })
        """
        self._theme = validate_admin_theme(theme)
        return self

    def set_branding(self, branding: Mapping[str, Any]) -> QdAdminBuilder:
        """Ship the Console under your own name and icon, and name its terminal.

        ``{"name": "RateBell", "icon_url": "/favicon.svg", "qd_name": "RateBell CLI"}``:
        the name and icon of the browser tab, sidebar and sign-in page, and the
        terminal's name in its welcome banner. The icon is an absolute http(s)
        URL, a root-relative path or a base64 ``data:image`` URL. Unset values
        keep the Qodalis defaults (Qodalis Cli Admin, the Qodalis Solutions
        logo, Web CLI); a bad value raises :class:`ValueError` here.
        """
        self._branding = validate_admin_branding(branding)
        return self

    def _theme_json(self) -> bytes:
        """The ``theme.json`` body: the color scheme, plus ``branding`` when set."""
        doc = {**self._theme, "branding": self._branding} if self._branding else self._theme
        return json.dumps(doc, separators=(",", ":")).encode()

    def set_sign_in_url(self, url: str | None) -> QdAdminBuilder:
        """Where the host application signs users in, shown by the Console
        in external sign-in mode (users plugin with an external auth adapter)
        and returned by ``GET /api/v1/qd/auth/mode``.  An absolute
        ``http(s)`` URL or a root-relative path (``/sign-in``); anything else
        raises :class:`ValueError` in :meth:`build`.  The Console fills
        ``{returnTo}`` in it, or appends ``returnTo=``, with the Console page
        to come back to; the host opens that URL with ``#token=`` after
        signing the user in."""
        self._sign_in_url = url
        return self

    def set_users_plugin(self, users_plugin: Any) -> QdAdminBuilder:
        """Authenticate the Console through the users plugin."""
        self._users_plugin = users_plugin
        return self

    def build(self, deps: AdminBuildDeps) -> QdAdminPlugin:
        """Build the plugin, returning the router, auth dependency, and log buffer."""
        start_time = time.time()

        users_plugin = self._users_plugin or deps.users_plugin
        root_service = (getattr(deps.builder, "plugin_services", None) or _NoServices()).get("server.root")
        config = AdminConfig(
            username=self._username,
            password=self._password,
            jwt_secret=self._jwt_secret,
            warn_default=users_plugin is None,
            sign_in_url=self._sign_in_url,
        )
        config.validate()
        server: dict = {"options": deps.server_options}

        def is_external() -> bool:
            return bool(getattr(server["options"], "external_authentication", False))
        jwt_service = JwtService(secret=config.jwt_secret)
        log_buffer = LogRingBuffer(broadcast_fn=deps.broadcast_fn, event_bus=deps.event_bus)
        log_buffer.install_handler()

        def log_store() -> Any:
            """The log store a plugin published (logs-seq), looked up at each request so the order the plugins load in does not matter."""
            services = getattr(deps.builder, "plugin_services", None)
            return services.get(LOGS_STORE_SERVICE) if services is not None and services.has(LOGS_STORE_SERVICE) else None

        module_registry = ModuleRegistry(deps.builder)

        def anonymous_admin_allowed() -> bool:
            """The server's ``allow_anonymous_admin`` (or a protected server); false for a builder without it."""
            check = getattr(deps.builder, "anonymous_admin_allowed", None)
            return bool(check()) if callable(check) else False
        if users_plugin is not None:
            auth_dep = create_users_auth_dependency(users_plugin)
            me_dep = create_users_auth_dependency(users_plugin, for_me=True)
            allow = getattr(users_plugin, "allow_anonymous", None)
            if callable(allow):
                allow("/api/v1/qd/auth/login", ["POST"])
        else:
            auth_dep = create_auth_dependency(jwt_service)
            me_dep = None

        router = APIRouter()

        auth_router = create_auth_router(
            config, jwt_service, auth_dependency=auth_dep, me_dependency=me_dep,
            trust_proxy=self._trust_proxy, users_plugin=users_plugin,
            is_external=is_external,
        )
        router.include_router(auth_router, prefix="/auth")

        enabled_features: list[str] = list(deps.enabled_features or [])

        if "filesystem" not in enabled_features and (
            getattr(deps.builder, "file_storage_provider", None) is not None
            or getattr(deps.builder, "filesystem_options", None) is not None
        ):
            enabled_features.append("filesystem")

        if "jobs" not in enabled_features:
            for mod in getattr(deps.builder, "modules", []):
                mod_name = type(mod).__name__.lower()
                if "job" in mod_name:
                    enabled_features.append("jobs")
                    break

        status_history = StatusHistory(deps.event_socket_manager)
        status_router = create_status_router(
            start_time, deps.event_socket_manager, auth_dep, enabled_features,
            registry=deps.registry, builder=deps.builder,
            status_history=status_history,
        )
        router.include_router(status_router)

        # Console plugins from the marketplace: pages added and removed at runtime, served from this server
        server["event_bus"] = deps.event_bus
        updates_ref: list[UpdateChecker] = []

        def refresh_updates() -> None:
            """After an install, update or removal: the updates that no longer apply are dropped."""
            for checker in updates_ref:
                try:
                    checker.refresh_installed()
                except Exception as exc:  # noqa: BLE001
                    logger.error("refreshing the updates failed: %s", exc)
        marketplace: ConsoleMarketplace | None = None
        # Kept in the server's data directory unless the marketplace names its own folder
        server_plugins = getattr(deps.builder, "server_plugins", None)
        data_dir = getattr(server_plugins, "data_dir", None) or os.path.abspath(
            os.environ.get(QD_DATA_DIR_ENV) or "qd-data"
        )
        explicit_console_dir = self._marketplace.dir if self._marketplace is not None else None
        console_folder_hint = "Set the plugin store's dir to a writable folder" if explicit_console_dir else DATA_DIR_HINT
        add_extension = getattr(deps.builder, "add_console_extension", None)
        remove_extension = getattr(deps.builder, "remove_console_extension", None)

        def registered_extensions() -> list[Any]:
            return list(getattr(deps.builder, "console_extensions", None) or [])

        if self._marketplace is not None and callable(add_extension) and callable(remove_extension):

            async def publish(event_type: str, data: dict[str, Any]) -> None:
                bus = server.get("event_bus")
                if bus is not None:
                    from qodalis_server_abstractions import QdEventAudience

                    await bus.publish(event_type, data, QdEventAudience(permission="admin:access"))
                refresh_updates()

            async def publish_config_changed(data: dict[str, Any]) -> None:
                bus = server.get("event_bus")
                if bus is not None:
                    from qodalis_server_abstractions import QdEventAudience

                    # ``origin``: the copies that did not save it read the section again (contract 35.2)
                    origin = getattr(deps.builder, "instance_id", "")
                    await bus.publish(
                        QD_CONFIG_CHANGED_EVENT, {**data, "origin": origin} if origin else data,
                        QdEventAudience(permission=QdConfigPermissions.READ),
                    )

            async def config_ready() -> None:
                service = getattr(deps.builder, "config", None)
                ready = getattr(service, "ready", None)
                if callable(ready):
                    await ready()

            # An explicit dir is used as given; the default one is moved from its old name on the first start
            marketplace_options = dataclasses.replace(
                self._marketplace, dir=explicit_console_dir or resolve_console_plugins_dir(data_dir),
            )
            marketplace = ConsoleMarketplace(marketplace_options, ConsoleMarketplaceDeps(
                folder_hint=console_folder_hint,
                extension_ids=lambda: [e.id for e in registered_extensions()],
                extensions=lambda: [
                    e.to_dict() if hasattr(e, "to_dict") else dict(e)
                    for e in registered_extensions()
                ],
                add_extension=add_extension,
                remove_extension=remove_extension,
                server_plugins=lambda: [p.id for p in getattr(deps.builder, "installed_plugins", None) or []],
                audit=lambda: getattr(deps.builder, "audit_sink", None),
                publish=publish,
                publish_config_changed=publish_config_changed,
                config_ready=config_ready,
                anonymous_allowed=anonymous_admin_allowed,
            ))
            marketplace.load()
            # The Console plugins' settings saved on another copy are read again here (contract 35.2): once there is a bus (the build's,
            # else the server's at mount) and the core's reloader
            reload_subscribed: list[bool] = []

            def subscribe_reload() -> None:
                reloader = getattr(deps.builder, "config_reloader", None)
                reload_bus = server.get("event_bus")
                if reload_subscribed or reloader is None or reload_bus is None or marketplace is None:
                    return
                from qodalis_server_abstractions import QdEventSubscribeOptions

                reload_subscribed.append(True)
                reload_bus.subscribe(
                    QD_CONFIG_CHANGED_EVENT, reloader.handler(marketplace.config.reload_source),
                    QdEventSubscribeOptions(title="Reloads changed settings", system=True, source="qodalis-server-plugin-admin"),
                )

            server["subscribe_reload"] = subscribe_reload
            subscribe_reload()
            marketplace_router = create_console_marketplace_router(marketplace, auth_dep)
            router.include_router(marketplace_router, prefix="/console/marketplace")

        # Server plugins from the marketplace: Python packages installed into <data dir>/server-plugins, loaded at the
        # next start (the same marketplace options)
        server_marketplace: ServerPluginMarketplace | None = None
        server_folder_hint = DATA_DIR_HINT
        if self._marketplace is not None and server_plugins is not None and hasattr(server_plugins, "records"):
            plugins_dir = os.path.abspath(server_plugins.dir)
            if not plugins_dir.startswith(os.path.abspath(server_plugins.data_dir) + os.sep):
                server_folder_hint = "Set server_plugins.dir to a writable folder"

            async def publish_server(event_type: str, data: dict[str, Any]) -> None:
                bus = server.get("event_bus")
                if bus is not None:
                    from qodalis_server_abstractions import QdEventAudience

                    await bus.publish(event_type, data, QdEventAudience(permission="admin:access"))
                refresh_updates()

            m = self._marketplace
            server_marketplace = ServerPluginMarketplace(ServerPluginMarketplaceOptions(
                url=m.url, install=m.install, fetch=m.fetch, download=m.download, timeout=m.timeout,
                pypi_url=m.pypi_url, pip=m.pip, server_version=m.server_version,
                trusted_dependencies=m.trusted_dependencies, npm_registry=m.npm_registry, download_hosts=m.download_hosts,
            ), ServerPluginMarketplaceDeps(
                plugins=server_plugins,
                installed_plugins=lambda: list(getattr(deps.builder, "installed_plugins", None) or []),
                restart=getattr(deps.builder, "restart", None),
                audit=lambda: getattr(deps.builder, "audit_sink", None),
                publish=publish_server,
                anonymous_allowed=anonymous_admin_allowed,
                folder_hint=server_folder_hint,
                secrets=lambda: getattr(deps.builder, "secrets", None),
            ))
            # The setup wizard of an installed plugin: its settings, vault, connections and the users plugin's groups, read when asked (they start after this plugin)
            setup_service = PluginSetupService(PluginSetupDeps(
                marketplace=server_marketplace,
                config=lambda: getattr(deps.builder, "config", None),
                secrets=lambda: getattr(deps.builder, "secrets", None),
                connections=lambda: getattr(deps.builder, "connections", None),
                users=lambda: (lambda services: services.get("users") if services is not None else None)(getattr(deps.builder, "plugin_services", None)),
            ))
            server_plugins.upgrade_install = lambda name: server_marketplace.install_plugin(name, None, ConsoleMarketplaceActor(user_name="upgrade"))
            server_plugins.upgrade_uninstall = lambda package: uninstall_from(server_plugins.dir, package)
            router.include_router(
                create_server_marketplace_router(server_marketplace, auth_dep, setup_service), prefix="/server/marketplace",
            )

        # Updates: the marketplace's newer versions and the server package's, checked every 6 hours and on demand
        updates: UpdateChecker | None = None
        health_entries: tuple[Any, list[str]] | None = None
        if self._marketplace is not None and (marketplace is not None or server_marketplace is not None):
            m = self._marketplace

            def server_version() -> str | None:
                if server_marketplace is not None:
                    return server_marketplace.server_version
                if m.server_version:
                    return m.server_version
                core = next(
                    (p for p in getattr(deps.builder, "installed_plugins", None) or [] if p.id == SERVER_CORE_PACKAGE),
                    None,
                )
                return getattr(core, "version", None)

            def job_scheduler() -> Any:
                services = getattr(deps.builder, "plugin_services", None)
                return services.get("jobs.scheduler") if services is not None and services.has("jobs.scheduler") else None

            # The Plugin store and the PyPI registry are read by the update check: listed from the start (contract 37), ok after the first check that read them
            service_health = getattr(deps.builder, "service_health", None)
            pypi_url = (m.pypi_url or DEFAULT_PYPI_URL).strip().rstrip("/")
            if service_health is not None:
                service_health.register(
                    "plugin-store", "Plugin store",
                    _described_url(getattr(server_marketplace, "url", None) or getattr(marketplace, "url", None) or m.url),
                )
                service_health.register("pypi-registry", "PyPI registry", redact_url(pypi_url))
                health_entries = (service_health, ["plugin-store", "pypi-registry"])
            updates = UpdateChecker(UpdateCheckerDeps(
                server_version=server_version,
                fetch=m.download or m.fetch or default_wheel_fetch,
                console=marketplace,
                server=server_marketplace,
                pypi_url=pypi_url,
                timeout=m.timeout,
                notifications=lambda: getattr(deps.builder, "notifications", None),
                health=lambda: getattr(deps.builder, "service_health", None),
                scheduler=job_scheduler,
                file=os.path.join(data_dir, UPDATES_FILE),
            ), self._updates)
            updates_ref.append(updates)
            router.include_router(create_updates_router(updates, auth_dep), prefix="/updates")

        # One WARNING at startup when installing would fail: a folder that cannot be created or written
        writable_folders: list[tuple[str, str]] = []
        if marketplace is not None and marketplace.install != "off":
            writable_folders.append((marketplace.dir, console_folder_hint))
        if server_marketplace is not None and server_marketplace.install != "off" and getattr(server_plugins, "enabled", False):
            writable_folders.append((server_plugins.dir, server_folder_hint))
        folder_warning = unwritable_folders_warning(writable_folders)
        if folder_warning:
            logger.warning(folder_warning)

        # The ``console`` config provider (settings of the Console for every user): ``navigation.hiddenPages`` marks
        # pages ``menu: false`` in the extensions list
        services = getattr(deps.builder, "plugin_services", None) or _NoServices()
        error_pages = services.get("server.errorPages")
        console_config = create_console_config_provider(
            self._redirect_root, error_pages.refusal if error_pages is not None else None,
        ).set_store(self._config_store)
        if root_service is not None:
            root_service.console_redirect = console_config.redirect_root
        for status, html in self._error_pages.items():
            refusal = error_pages.refusal(html) if error_pages is not None else None
            if refusal:
                raise ValueError(f"the {status} page {refusal}")
            console_config.set_runtime_default("errorPages", ERROR_PAGE_SETTINGS[status], html)
        if error_pages is not None:
            error_pages.custom = lambda status: console_config.error_page(ERROR_PAGE_SETTINGS[status])
            error_pages.maintenance = console_config.maintenance
            error_pages.server_name = lambda: (self._branding or {}).get("name") if isinstance(self._branding, dict) else None

            async def home_url(request: Any) -> str:
                """The start address: ``/`` while a site or the Console redirect answers it, else the Console."""
                base = request.scope.get("root_path") or ""
                if root_service is not None:
                    if root_service.redirects_to_console():
                        return f"{base}/"
                    for owns in list(root_service.owners):
                        try:
                            if await owns(request.scope):
                                return f"{base}/"
                        except Exception:  # noqa: BLE001
                            continue
                return f"{base}/qd/admin/"

            error_pages.home_url = home_url
        router.include_router(create_error_pages_router(lambda: error_pages, auth_dep))

        plugins_router = create_plugins_router(
            module_registry, auth_dep, deps.builder, marketplace, hidden_pages=console_config.hidden_pages,
        )
        router.include_router(plugins_router)

        # Config: the server's config providers (builder.config), with the plugin's own
        def auth_mode() -> str:
            if is_external():
                return "external"
            return "users" if users_plugin is not None else "password"

        config_providers: list[Any] = [
            AdminAuthConfigProvider(config, auth_mode),
            create_logs_config_provider(log_buffer).set_store(self._config_store),
            console_config,
        ]
        if marketplace is not None:
            # The Console plugins' settings: the host's store for ``console-plugins``, else the default store
            config_providers.append(marketplace.config)
        add_config_provider = getattr(deps.builder, "add_config_provider", None)
        registry = getattr(deps.builder, "config_registry", None)
        if callable(add_config_provider):
            for provider in config_providers:
                if registry is None or not registry.has(provider.id):
                    add_config_provider(provider)
        config_router = create_config_router(lambda: getattr(deps.builder, "config", None), auth_dep)
        router.include_router(config_router)

        logs_router = create_logs_router(log_buffer, auth_dep, log_store)
        router.include_router(logs_router)

        ws_clients_router = create_ws_clients_router(deps.event_socket_manager, auth_dep)
        router.include_router(ws_clients_router)

        console_dir = resolve_console_dir(self._console_path)
        console_app = None

        if console_dir:
            console_app = SPAStaticFiles(
                directory=console_dir, html=True, theme_json=self._theme_json(),
            )

        admin_command = CliAdminCommandProcessor(AdminCommandDeps(
            status=lambda: status_snapshot(
                start_time, deps.event_socket_manager, enabled_features,
                deps.registry, deps.builder, status_history,
            ),
            status_history=status_history,
            module_registry=module_registry,
            log_buffer=log_buffer,
            log_store=log_store,
            event_socket_manager=deps.event_socket_manager,
            installed_plugins=lambda: list(getattr(deps.builder, "installed_plugins", None) or []),
            marketplace=marketplace,
            restart=getattr(deps.builder, "restart", None),
            server_marketplace=server_marketplace,
            dependency_graph=lambda: plugin_dependency_graph(
                plugin_states(deps.builder), list(getattr(deps.builder, "installed_plugins", None) or []),
            ),
            plugin_states=lambda: plugin_states(deps.builder),
            updates=updates,
            error_pages=ErrorPagesCommandDeps(
                config=lambda: getattr(deps.builder, "config", None),
                error_pages=lambda: error_pages,
                files=lambda: services.get("filesystem.files"),
            ),
        ))

        return QdAdminPlugin(
            module=AdminModule(admin_command, _package_version()),
            prefix="/api/v1/qd",
            console_prefix="/qd/admin",
            router=router,
            auth_dependency=auth_dep,
            log_buffer=log_buffer,
            console_app=console_app,
            module_registry=module_registry,
            health_entries=health_entries,
            status_history=status_history,
            allow_framing=list(self._allow_framing),
            redirect_root=console_config.redirect_root,
            root_service=root_service,
            route_permissions=[
                QdRoutePermission(path="/api/v1/qd/status/services", read="admin:access", write="admin:access"),
                QdRoutePermission(path="/api/v1/qd/attention", read="admin:access", write="admin:access"),
                QdRoutePermission(
                    path="/api/v1/qd/config", read=QdConfigPermissions.READ, write=QdConfigPermissions.WRITE,
                ),
                QdRoutePermission(
                    path="/api/v1/qd/console/marketplace", read="admin:access", write=CONSOLE_INSTALL_PERMISSION,
                ),
                QdRoutePermission(
                    path="/api/v1/qd/server/marketplace", read="admin:access", write=PLUGINS_INSTALL_PERMISSION,
                ),
            ],
            config_providers=config_providers,
            # The pages of the Console's menu, for the setting that hides some of them
            choices=[QdChoiceRegistration(id="console-pages", provider=lambda request: [
                QdConfigChoice(value=e.id, label=e.title or e.id, **({"group": e.group} if getattr(e, "group", None) else {}))
                for e in (getattr(deps.builder, "console_extensions", None) or [])
            ])],
            marketplace=marketplace,
            server_marketplace=server_marketplace,
            asset_routes=[ConsoleMarketplaceAssetRoute(marketplace)] if marketplace is not None else [],
            updates=updates,
            mcp_providers=[
                *([UpdatesMcpToolProvider(updates)] if updates is not None else []),
                *([PluginsMcpToolProvider(server_marketplace, getattr(deps.builder, "config", None), anonymous_refusal_of(deps.builder))] if server_marketplace is not None else []),
            ],
            _server=server,
        )


def _with_update_checks(checker: UpdateChecker, lifespan: Callable[[Any], Any]) -> Callable[[Any], Any]:
    """The app's lifespan with the periodic update check running inside it (started once the server's own startup,
    which loads the plugins, is done)."""
    from contextlib import asynccontextmanager

    @asynccontextmanager
    async def wrapped(app: Any) -> Any:
        async with lifespan(app) as state:
            checker.start()
            try:
                yield state
            finally:
                await checker.stop()

    return wrapped


class _NoServices:
    def get(self, name: str) -> Any:
        return None
