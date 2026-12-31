from __future__ import annotations

import asyncio
import logging
import os
import re
import sys
import uuid
from collections.abc import AsyncIterator

from .upgrade import pre_start_upgrade, reinstall_official_plugins

logger = logging.getLogger(__name__)

ANONYMOUS_ADMIN_WARNING = (
    "WARNING: allow_anonymous_admin is on: on a server without sign-in, anyone who can reach it can install "
    "plugins (code that runs in the server), change its configuration and restart it."
)


def _has_console_handler(target: logging.Logger, level: int) -> bool:
    """Whether a stream handler (console or file) up ``target``'s hierarchy would write a record of ``level``.

    The server's own handlers (log socket, admin log buffer) are not streams, so they do not count."""
    if not target.isEnabledFor(level):
        return False
    current: logging.Logger | None = target
    while current is not None:
        if any(isinstance(h, logging.StreamHandler) and h.level <= level for h in current.handlers):
            return True
        current = current.parent if current.propagate else None
    return False


def log_startup_warning(message: str, target: logging.Logger | None = None) -> None:
    """Log a startup WARNING and, when logging is not configured to write it anywhere, print it to stderr.

    As Node's ``console.warn``: a host that never configures logging still sees it, and the record still
    reaches the server's log socket and the admin plugin's log buffer."""
    target = target or logger
    target.warning(message)
    if not _has_console_handler(target, logging.WARNING):
        print(message, file=sys.stderr, flush=True)
from contextlib import asynccontextmanager
from dataclasses import dataclass, field, replace
from typing import Any, Callable, Optional

from fastapi import FastAPI, WebSocket
from starlette.routing import Match, Mount

from qodalis_server_abstractions import (
    is_valid_secret_name,
    QD_CONNECTIONS_CHANGED_EVENT,
    QD_CONNECTIONS_SERVICE,
    QD_SECRETS_CHANGED_EVENT,
    QD_SECRETS_SERVICE,
    QD_SECRET_MOUNTS_SERVICE,
    register_secret_redaction,
    QD_NOTIFICATION_CHANGED_EVENT,
    QD_SERVER_RESTART_REQUIRED_EVENT,
    QdAppInfo,
    COMMANDS_EXECUTOR_SERVICE,
    QdAttentionItem,
    QdAttentionService,
    QdRoutePermission,
    IQdAttentionProvider,
    qd_event_bus_with_source,
    QdServiceHealth,
    HEALTH_SERVICE,
    DATA_EXPLORER_SERVICE,
)
from qodalis_server_abstractions.events import EVENTS_SUBSCRIBERS_SERVICE, QdEventPublishOptions, QdEventSubscribeOptions
from qodalis_server_abstractions.config import create_custom_config_provider, describe_qd_config_store, describe_qd_config_store_name
from qodalis_server_filesystem.providers.os_provider import OsFileStorageProvider, OsProviderOptions

from .controllers import create_qd_router, create_qd_version_router
from .cache import QdCache, QdCachePluginService
from .services.cli_command_executor_service import get_qd_caller
from .controllers.cache_controller import create_cache_router
from .controllers.events_controller import create_events_router
from .controllers.copies_controller import create_copies_router
from .events.copies import CopiesService, CopiesSource, iso_ms
from .events.remote_logs import LOGS_REMOTE_SERVICE, RemoteLogs
from .process_metrics import CpuMeter, cpu_cores, memory_usage_mb
from qodalis_server_abstractions.cache import CACHE_SERVICE, DEFAULT_CACHE_MAX_BYTES, DEFAULT_CACHE_MAX_ENTRIES, DEFAULT_CACHE_MAX_ENTRY_BYTES, DEFAULT_CACHE_TTL_SECONDS, MemoryCacheStore
from .events import CORE_EVENT_DECLARATIONS, EVENTS_CATALOG_SERVICE, QdEventCatalog, QdEventCatalogReader, QdEventSubscribersRegistry
from .events.custom_types import CustomEventTypes
from .hosts import AllowedHostsMiddleware, HostPolicy, ServerRootService, parse_allowed_hosts
from .models.qd_installed_plugin import distribution_of
from .processors.cache_processor import CliCacheCommandProcessor
from .processors.events_processor import CliEventsCommandProcessor
from .services.cli_plugin_command_executor import CliPluginCommandExecutorService
from .console_modules import data_explorer_page, filesystem_page
from .controllers.filesystem_controller import create_filesystem_router
from .extensions import QdBuilder
from .extensions.qd_builder import DATA_EXPLORER_FACADE_SERVICE, DATA_EXPLORER_POLICY_SERVICE, DATA_EXPLORER_SAVED_QUERIES_SERVICE
from .filesystem import FileSystemPathValidator
from .filesystem.event_publishing_provider import EventPublishingFileStorageProvider
from .filesystem.download_tickets import DownloadTickets
from .filesystem.file_service import FileService
from .filesystem.filesystem_options import DEFAULT_MAX_UPLOAD_BYTES
from .mcp import (
    QdMcpOptions,
    CommandsMcpToolProvider,
    FilesystemMcpToolProvider,
    McpGateMiddleware,
    McpToolRegistry,
    ServerInfoMcpToolProvider,
    create_mcp_router,
    resolve_mcp_options,
)
from .health_descriptions import describe_cache_store, describe_event_transport
from .config.config_reloader import CONFIG_RELOAD_HEALTH_ID, CONFIG_RELOAD_TITLE, ConfigReloader, ConfigReloaderOptions
from .config import (
    CliConfigCommandProcessor,
    QdHostConfigProvider,
    QdHostEnvironmentOptions,
    QdHostOption,
    QdServerConfigProvider,
    FileSystemApiLimits,
    create_cors_config_provider,
    create_filesystem_config_provider,
    create_mcp_config_provider,
)
from .mcp import ConfigMcpToolProvider
from .mcp.core import McpCallContext
from qodalis_server_abstractions.config import QdConfigChoice
from qodalis_server_abstractions.secrets import QdSecretFilter
from .mcp.endpoint import MCP_PATH
from .tools import QD_TOOLS_SERVICE, QdTools
from .mcp.shell_tools import ShellMcpToolProvider
from .services.qd_shell_runner import QdShellRunner
from qodalis_server_abstractions.qd_caller import with_tool_origin
from .restart import (
    QdRestartRequestTracker,
    QdServerRestart,
    QdServerRestartOptions,
    QdServerRestartServices,
    create_restart_router,
)
from qodalis_server_abstractions.plugin_entry import QD_SERVER_PLUGIN_LOADED
from .server_plugins import QdServerPlugins, QdServerPluginsHost, QdServerPluginsOptions, resolve_data_dir
from .notifications import (
    ANONYMOUS_NOTIFICATION_VIEWER,
    NOTIFICATIONS_FILE,
    CliNotificationsCommandProcessor,
    QdNotificationsOptions,
    QdNotificationViewer,
    NotificationsMcpToolProvider,
    create_notifications_router,
    sync_anonymous_admin_notification,
    sync_plugin_notifications,
    sync_restart_notification,
)
from .server_health import CliAttentionCommandProcessor
from .secrets import (
    QdSecretCodeKeys, QdSecrets, QdSecretsApiOptions, CliSecretsCommandProcessor, ConfigStoreSecretStore, JsonFileSecretStore,
    ConfigStoreSecretMountStore, JsonFileSecretMountStore, SecretMounts, create_config_secret_resolver, create_secrets_router, find_plain_text_settings, generate_secret_key, load_secret_keys,
    migrate_plain_text_settings, secret_audit_entry, settings_rename_rewriter, settings_using,
    SecretPerson, parse_known_environments, resolve_secret_environment,
    DEFAULT_SECRET_SETTINGS, SECRET_EXPIRING_EVENT, SECRET_EXPIRY_HEALTH_ID, SecretExpiryMonitor, SecretSettings, SecretUsageStore, create_secrets_config_provider,
)
from .connections import (
    QdConnections, QdConnectionsApiOptions, CliConnectionsCommandProcessor, ConfigStoreConnectionStore, JsonFileConnectionStore,
    create_connection_hook, create_connections_router, settings_using_connection,
)
from .secrets.log_redaction import install_log_redaction
from .security import ANONYMOUS_ADMIN_PERMISSIONS, LiveCorsMiddleware, anonymous_may, WebSocketOriginMiddleware, auth_can, get_auth_context, origin_allowed
from .config.choices_controller import create_choices_router
from qodalis_server_abstractions.config import QdConfigCaller, qd_config_context
from .shell_security import QdShellOptions, ShellAccessProvider, remote_address
from .shell_ticket_route import create_shell_ticket_route
from .services.cli_prompt_streams import DEFAULT_PROMPT_TIMEOUT_SECONDS, CliPromptStreams
from .services.cli_command_executor_service import command_auth, set_trust_proxy
from .services import (
    CliCommandExecutorService,
    QdEventBus,
    CliCommandRegistry,
    QdEventSocketManager,
    QdLogSocketManager,
    QdShellSessionManager,
    DEFAULT_MAX_TABLE_ROWS,
    WebSocketLogHandler,
)


@dataclass
class QdServerConfigOptions:
    """The ``config`` option of :class:`QdServerOptions`: config providers."""

    #: The default store: where the writable settings of every provider
    #: without its own store are kept (default in memory); same as
    #: ``builder.set_config_store(store)``.
    store: Any = None
    #: A store per provider id, winning over the provider's own and the
    #: default store: ``{"jobs": redis_store, "users": database_store}``; same
    #: as ``builder.set_config_store(store, id)``.  A store may be given to
    #: several providers.
    stores: dict[str, Any] = field(default_factory=dict)
    #: Which environment variables the ``host`` provider lists (default every one), secrets masked.
    environment: QdHostEnvironmentOptions | None = None
    #: Register the ``config`` command (default true).
    command: bool = True
    #: How a copy keeps up with the settings other copies save (contract 36): a failed reload is tried again after ``retry_base_ms``
    #: (default 5 s), doubling up to ``retry_max_ms`` (5 min); every ``check_interval_ms`` (5 min) the versions it holds are compared
    #: with the store's.  ``{"retry_base_ms": ..., "retry_max_ms": ..., "check_interval_ms": ...}``; for tests.
    catch_up: dict[str, float] | None = None


@dataclass
class QdServerOptions:
    """Configuration options for creating a CLI server instance."""

    base_path: str = "/api/qd"
    #: ``True`` forces CORS on, ``False`` off; ``None`` (default) enables it
    #: only when ``allowed_origins`` or ``cors_origins`` is given.
    cors: bool | None = None
    #: Explicit CORS origins (defaults to ``allowed_origins``).
    cors_origins: list[str] | None = None
    #: Origins accepted for CORS and every WebSocket upgrade (``*`` globs
    #: allowed, e.g. ``http://127.0.0.1:*``).  ``None`` = no Origin check.
    #: Same-origin requests (the server's own origin) are always accepted.
    allowed_origins: list[str] | None = None
    #: Interactive PTY shell WebSocket (``/ws/qd/shell``) — opt-in.  Once
    #: enabled, access needs the users plugin, ``shell.token``,
    #: ``shell.authorize`` or ``shell.allow_anonymous``; otherwise the shell
    #: is locked (every connection closed with 4401).
    enable_shell: bool = False
    #: Remote shell security and runtime options (access, limits, env).
    shell: QdShellOptions = field(default_factory=QdShellOptions)
    #: MCP endpoint (``POST /api/qd/mcp``) — opt-in.  ``True`` or a
    #: :class:`QdMcpOptions` (or an equivalent ``dict``) enables it.
    mcp: bool | QdMcpOptions | dict[str, Any] | None = None
    #: The most rows a table may return without paging (0 = no limit).  A
    #: larger table from a command that does not page (``write_paged_table``)
    #: is cut to this many rows and marked ``truncated``, so a terminal never
    #: receives thousands of rows at once.
    max_table_rows: int = DEFAULT_MAX_TABLE_ROWS
    #: Seconds a command's prompt (output v2, ``event: prompt`` on an
    #: interactive ``/execute/stream``) waits for its answer before it is
    #: cancelled.  Prompts are in-process state: behind a load balancer, use
    #: sticky sessions so the answer reaches the instance running the command.
    prompt_timeout_seconds: float = DEFAULT_PROMPT_TIMEOUT_SECONDS
    #: ``True`` when requests are authenticated by the host application rather
    #: than by the CLI's own sign-in.  Set by an authentication plugin (the
    #: users plugin with an external auth adapter) when mounted; the admin
    #: Console then signs in through the host (``GET /api/v1/qd/auth/mode``).
    external_authentication: bool = False
    #: ``False`` serves none of the CLI's HTTP routes and sockets
    #: (``/api/qd/*``, ``/api/v1/qd/*``, ``/ws/*``, MCP, filesystem, data
    #: explorer), e.g. for a service that only guards a public API with the
    #: users plugin in guard-only mode.  :meth:`QdServerResult.mount_plugin`
    #: then mounts only plugins that serve host routes (``qd_routes =
    #: False``).  The permission catalog, events and services stay.
    qd_routes: bool = True
    #: The host names a server without sign-in answers (env ``QD_ALLOWED_HOSTS``, comma separated; ``*.example.com`` allowed).  A request or
    #: socket upgrade whose ``Host`` is a domain name that is not listed (nor the host of an ``allowed_origins`` entry) is refused with 403
    #: ``host_not_allowed``, because DNS rebinding could otherwise reach a server that treats every caller as its administrator.  Loopback names
    #: and IP addresses are always accepted; a server with sign-in is not affected.
    allowed_hosts: list[str] | None = None
    #: Limits of the events sockets: ``{"perUser": 20, "total": 1000, "queueEvents": 1000, "queueBytes": 4 MB}`` by default.
    sockets: dict[str, int] | None = None
    #: ``{"transport": "memory" | "database" | "rabbitmq"}``: the transport events travel over (env ``QD_EVENTS_TRANSPORT``); the last two need
    #: their plugin mounted.
    events: dict[str, Any] | None = None
    #: Keep the event numbers behind ``GET /events/stats`` (per type and per subscriber, a history; default true; env ``QD_EVENT_STATS=0`` turns them off).
    event_stats: bool | None = None
    #: The cache (contract section 11): ``{"backend": "memory" | "redis" | "hybrid", "max_entries", "max_bytes", "default_ttl", "max_entry_bytes"}``.  The backend
    #: is the mounted store plugin (``cache-redis``) when unset, else memory (env ``QD_CACHE_BACKEND``, ``QD_CACHE_MAX_ENTRIES``,
    #: ``QD_CACHE_MAX_BYTES``, ``QD_CACHE_DEFAULT_TTL``).
    cache: dict[str, Any] | None = None
    #: The id of this server copy (default: env ``QD_INSTANCE_ID``, else a new UUID per start); sent in the v2 events ``hello``.
    instance_id: str | None = None
    #: The secrets vault (``/api/v1/qd/secrets``, the ``secrets`` command, ``context.secrets``).  The master key comes from ``QD_SECRETS_KEY``,
    #: ``QD_SECRETS_KEY_FILE``, ``key`` here, else a key generated into ``<data_dir>/secrets.key`` on the first secret that is stored (a shared
    #: settings store needs one of the first three: its copies must use the same key).  ``previous_keys`` (and ``QD_SECRETS_KEY_PREVIOUS``) are
    #: older keys that still open records until ``secrets rekey``.  Records go to ``file`` (``QD_SECRETS_FILE``, default ``<data_dir>/secrets.json``),
    #: or into the default settings store when that one is shared (Redis, database), or into the host's ``store``.
    #: A dict: ``{"key", "previous_keys", "store", "file", "reveal_rate_limit", "mount_store", "mount_timeout_ms", "mount_test_rate_limit"}`` (``reveal_rate_limit``:
    #: ``{"max": n, "window_ms": ms}``, default 30 a minute per caller; ``mount_store``: where the mounts of external backends are kept (an ``IQdSecretMountStore``, default
    #: ``<data_dir>/secret-mounts.json`` or the shared settings store); ``mount_timeout_ms``: a call to a backend that takes longer fails (default 10000);
    #: ``mount_test_rate_limit``: the limit of the mount tests per caller, default 10 a minute).
    secrets: dict[str, Any] | None = None
    #: The environment this server runs in (``dev``, ``staging``, ``prod``: lower case letters, digits and ``-``; default ``QD_ENVIRONMENT``, else none).
    #: A secret can have a value of its own per environment; this server reads its own environment's value, else the base value.
    environment: str | None = None
    #: Connections (named, typed ways to reach a database, Redis or a broker; one default per kind).  Records go to ``file`` (``QD_CONNECTIONS_FILE``,
    #: default ``<data_dir>/connections.json``) or, when the default settings store is a shared one, into it; ``store`` is a host's own.  Secret fields
    #: live in the vault.  A dict: ``{"store", "file", "test_timeout_ms", "rate_limit"}``
    #: (``rate_limit``: ``{"max", "window_ms"}``, the limit of the test routes per caller, default 10 per minute).
    connections: dict[str, Any] | None = None
    #: Data explorer sources made at run time (the Console, ``data sources add``).  Records go to ``file`` (default
    #: ``<data_dir>/data-explorer/sources.json``) or, when the default settings store is a shared one, into it; ``store`` is a host's own.  A record names a
    #: connection and holds no credential.  A dict: ``{"store", "file"}``.
    data_explorer_sources: dict[str, Any] | None = None
    #: Names one deployment where copies share a Redis or a broker (letters, digits, ``-``, ``_``, at most 32; env ``QD_DEPLOYMENT_ID``).
    deployment_id: str | None = None
    #: ``False`` turns off FastAPI's own ``/docs``, ``/redoc`` and
    #: ``/openapi.json`` for the whole app.
    app_docs: bool = True
    #: The Console pages the core serves (``filesystem``, ``data-explorer``, see
    #: :mod:`qodalis_server.console_modules`): by id, another build's directory or ``False`` to leave the page out.
    #: By default each is served from the copy in its package when the feature is on.
    console_pages: dict[str, str | bool] = field(default_factory=dict)
    #: Config providers: the stores of writable settings (default and per provider), what the ``host``
    #: provider shows, the ``config`` command (:class:`QdServerConfigOptions`).
    config: QdServerConfigOptions | None = None
    #: Restarting the server from the Console, ``admin restart`` or ``POST /api/v1/qd/server/restart``
    #: (:class:`QdServerRestartOptions` or a dict of its fields): ``mode`` ``auto`` (default: ``exit`` under a
    #: detected supervisor, else not supported), ``exit`` (graceful shutdown, then exit with ``exit_code``, default
    #: 75, for Docker, systemd, PM2 or Kubernetes to start it again), ``self`` (graceful shutdown, then the same
    #: command runs again in this process: bare runs and development) or ``handler`` (the host's function).
    restart: QdServerRestartOptions | dict[str, Any] | None = None
    #: The server's data directory (default: the ``QD_DATA_DIR`` environment variable, else ``./qd-data``, from
    #: the working directory): runtime-installed server plugins (``server-plugins/``), their own data
    #: (``plugin-data/<id>/``) and the admin plugin's Console plugins (``console-plugins/``).  It must be writable.
    data_dir: Optional[str] = None
    #: Server plugins installed at runtime from the marketplace (the admin plugin installs them): loaded at the app's
    #: startup from ``<data_dir>/server-plugins`` (``dir`` to keep them elsewhere); ``False`` loads none.
    server_plugins: QdServerPluginsOptions | dict[str, Any] | bool | None = None
    #: Let callers who are not signed in install, update and remove plugins (``plugins:install``: ``admin plugins
    #: install|update|remove``; ``console:install``: ``admin console install|update|remove``), change settings
    #: (``config:write``: ``config set|reset``, the ``config_set`` MCP tool) and restart (``server:restart``) a server
    #: no auth provider protects.  Default false: refused with "sign-in required: protect the server (users plugin)
    #: or set allow_anonymous_admin=True", since anyone who reaches the server could run code on it.  Reads stay
    #: open, secrets masked.  Only for a server nobody else can reach; a WARNING is logged at startup when set.
    allow_anonymous_admin: bool = False
    #: System notifications (``/api/v1/qd/notifications``, the ``notifications`` command, the Console's bell):
    #: kept in ``<data_dir>/notifications.json`` (``file``; ``False`` keeps them in memory), at most ``max_items_per_user``
    #: (200) for each recipient and ``max_items`` (500) addressed to everyone, ``max_age_days`` (30) after their last
    #: change; the file is written 250 ms after a change and when the server shuts down.  A :class:`QdNotificationsOptions` or a dict of its fields.
    notifications: QdNotificationsOptions | dict[str, Any] | None = None
    #: The host application's name, version and build time, shown as ``app`` on ``GET /status`` and by ``admin status``:
    #: a :class:`QdAppInfo` (or a dict of its fields).  Without it name is null; version and build time fall back to
    #: the ``QD_APP_VERSION`` and ``QD_APP_BUILT_AT`` (ISO 8601) environment variables, read once at start.
    app: QdAppInfo | dict[str, Any] | None = None
    configure: Callable[[QdBuilder], None] | None = None


#: The core's own API and socket prefixes (see ``QdServerResult.qd_route_prefixes``).
CORE_QD_ROUTE_PREFIXES: tuple[str, ...] = (
    "/api/qd", "/api/v1/qd", "/api/cli", "/api/v1/cli", "/ws/qd", "/ws/v1/qd", "/ws/v2/qd",
)


#: The plugin service holding the filters of the jobs API (set when the jobs plugin is mounted).
JOB_FILTERS_SERVICE = "jobs.filters"


#: The plugin service holding the ``capabilities`` callables of the mounted plugins.
PLUGIN_CAPABILITIES_SERVICE = "server.capabilities"

#: The plugin service ``server.mounts``: the first path segments the server answers itself (for plugins that give the root of the host to
#: content, as the site plugin does).
SERVER_MOUNTS_SERVICE = "server.mounts"


class ServerMounts:
    """``segments()``: the lower-cased first path segments of the CLI's route prefixes (the API and socket prefixes, every mounted plugin, the
    Console's prefix), the public paths and the plugins' extra claims, without the duplicates; a first segment that is a parameter
    or a wildcard is left out.  Read on every use: plugins mounted later (installed at run time) are included."""

    def __init__(self, result: "QdServerResult") -> None:
        self._result = result

    def segments(self) -> list[str]:
        r = self._result
        out: list[str] = []
        for path in [*r.qd_route_prefixes, *r.public_paths, *r.public_qd_routes, *getattr(r, "_extra_claims", [])]:
            parts = [x for x in str(path).split("/") if x]
            first = parts[0].lower() if parts else ""
            if first and not any(c in first for c in "{}*:") and first not in out:
                out.append(first)
        return out


def _plugin_capabilities(builder: Any) -> dict[str, Any]:
    """Fields plugins add to ``/capabilities``: ``jobs: {filters: [...]}`` when the jobs plugin is mounted, and
    what each mounted plugin's ``capabilities`` callable returns (a plugin's own block, read per request)."""
    # The protocol versions of the events socket: a client reads this before it connects (without it, an older server: v1 only)
    fields: dict[str, Any] = {"sockets": {"events": [1, 2]}}
    filters = builder.plugin_services.get(JOB_FILTERS_SERVICE)
    if filters:
        fields["jobs"] = {"filters": list(filters)}
    for fn in builder.plugin_services.get(PLUGIN_CAPABILITIES_SERVICE) or []:
        extra = fn()
        if isinstance(extra, dict):
            fields.update(extra)
    return fields


class _FlowSecrets:
    """``flows.secrets``: ``{{ secrets.NAME }}`` in a flow reads the vault (``None`` when there is none by that name); ``NAME#field`` reads one field of a typed secret."""

    def __init__(self, secrets: QdSecrets) -> None:
        self._secrets = secrets

    def get(self, name: str, flow: Optional[dict[str, Any]] = None) -> Optional[str]:
        flow_id = flow.get("id") if flow else None
        return self._secrets.use(f"flow:{flow_id}" if flow_id else "flow").resolve_sync(f"secret://{name}")


@dataclass
class QdServerResult:
    """Return value from ``create_qd_server`` containing the app and services."""

    app: FastAPI
    registry: CliCommandRegistry
    builder: QdBuilder
    event_socket_manager: QdEventSocketManager
    log_socket_manager: QdLogSocketManager
    executor: CliCommandExecutorService | None = None
    options: QdServerOptions = field(default_factory=QdServerOptions)
    shell_session_manager: QdShellSessionManager | None = None
    #: MCP tool providers — ``result.mcp.add_provider(provider)`` (plugins
    #: register theirs when mounted).  Present even when MCP is disabled.
    mcp: McpToolRegistry = field(default_factory=McpToolRegistry)
    #: The server's event bus: ``await result.event_bus.publish("ns:name",
    #: {...}, QdEventAudience(permission=...))`` reaches the events
    #: WebSocket (``/ws/v1/qd/events``) and in-process subscribers
    #: (``result.event_bus.subscribe("job:*", handler)``).  Plugins mounted
    #: with ``mount_plugin`` publish through it.
    event_bus: QdEventBus = field(default_factory=QdEventBus)
    #: The plugin that set the event transport (at most one).
    event_transport_owner: list = field(default_factory=list)
    #: The sets of databases added in code that were mounted before the connections service existed (they announce themselves to it when it starts).
    code_database_sets: list = field(default_factory=list)
    #: The event catalog the host declares types in (plugins get a read-only view as the service ``events.catalog``).
    event_catalog: Any = None
    #: Who reacts to events (the plugin service ``events.subscribers``): plugins register what their catch-all groups do; ``GET /events/subscribers``.
    event_subscribers: Any = None
    #: The server's cache (the plugin service ``cache``): JSON values, namespaces, tags, single-flight ``get_or_create``.
    cache: Any = None
    #: The download tickets of the filesystem API: a sign-in provider (the users plugin) attaches ``identity_of`` and ``resolve_identity``
    #: when it is mounted, and the protection middleware accepts a ticket on ``GET /api/qd/fs/download``.
    download_tickets: Any = None
    #: The plugin that set the cache store (at most one) and the backend the options or ``QD_CACHE_BACKEND`` name.
    cache_store_owner: list = field(default_factory=list)
    wanted_cache_backend: str = ""
    #: Path prefixes of the CLI's own routes: the core's API and sockets, the
    #: custom ``base_path`` and the prefixes (API and Console) of every
    #: plugin mounted with :meth:`mount_plugin`.  Anything else the app
    #: serves is the host application's.  Kept up to date as plugins mount.
    qd_route_prefixes: list[str] = field(default_factory=lambda: list(CORE_QD_ROUTE_PREFIXES))
    #: Host paths served without sign-in (GET and HEAD), also under ``/api/``
    #: on a server protected by the users plugin: the ``public_paths`` of
    #: mounted plugins (portal, docs, the public-api plugin's document).  An
    #: entry ending in ``/*`` covers everything under it.  Never a CLI route.
    public_paths: list[str] = field(default_factory=list)
    #: CLI-API paths served without sign-in, any method: the ``public_qd_routes`` of mounted plugins (the content
    #: plugin's public API at ``/api/qd/content/public``).  An entry ending in ``/*`` covers everything under it.
    #: A caller who is signed in is still recognized (the route may use it); the plugin decides what anonymous
    #: callers may do.
    public_qd_routes: list[str] = field(default_factory=list)
    #: Routes a signed-in caller may use even without the users plugin's ``server_access_permission`` (their own
    #: account's, e.g. the identity plugin's link routes): ``"METHOD /path"``, a path ending in ``/*`` covers
    #: everything under it.  They still need a sign-in.  Register with :meth:`add_self_service_route`; a plugin
    #: declares them in its own ``self_service_routes``.
    self_service_routes: list[str] = field(default_factory=list)
    #: The paths other plugins' extra routers and public CLI routes occupy: a plugin mounted later may not take them (the check
    #: must not depend on the mount order).
    _extra_claims: list[str] = field(default_factory=list, repr=False)
    #: Plugin ``drain`` hooks: run on EVERY shutdown (a restart or a plain stop / SIGTERM), before the sockets close, so in-flight
    #: work (the messaging plugin's sends) can finish.
    stop_hooks: list = field(default_factory=list, repr=False)
    #: The plugins mounted so far, told with ``plugins_changed()`` when another one is mounted after them (whatever the mounting order).
    mounted_plugins: list = field(default_factory=list, repr=False)
    #: Plugin ``on_server_start`` hooks (sync or async): run once when the app's lifespan starts, on the serving event loop, so a
    #: plugin can start background tasks without waiting for a first request.  A failing hook is logged and never stops the server.
    start_hooks: list = field(default_factory=list, repr=False)
    #: What each mounted plugin says it runs (``copy_runs``), read on every heartbeat (contract 29.1).
    copy_runs: list = field(default_factory=list, repr=False)
    #: The copies of this server and what each says (contract 29.1): heartbeats, ``copies()``, ``problems()``.
    copies: Any = None
    #: Permissions mounted plugins declared for their routes
    #: (``route_permissions``: :class:`QdRoutePermission`), enforced by the
    #: users plugin on a protected server: ``read`` for GET and HEAD,
    #: ``write`` otherwise; the longest path wins.
    route_permissions: list[Any] = field(default_factory=list)
    #: The live list of allowed origins (CORS, WebSocket upgrades, MCP, the
    #: users plugin's CSRF check): the ``cors`` config provider changes its
    #: items at runtime.
    allowed_origins: list[str] = field(default_factory=list)

    @property
    def restart(self) -> QdServerRestart:
        """Restarting the server and the changes waiting for it (same as ``builder.restart``): ``mark_required``,
        ``clear_required``, ``status()``, ``on_shutdown(name, fn)`` for the host's own clean-up (pools, stores),
        ``attach_server(uvicorn_server)`` when uvicorn runs outside the main thread."""
        return self.builder.restart

    @property
    def service_health(self) -> QdServiceHealth:
        """The outside services the host depends on (same as ``builder.service_health``): ``register(id, name,
        description?)``, ``report_ok(id)``, ``report_failure(id, error)``; ``GET /api/v1/qd/status/services``."""
        return self.builder.service_health

    @property
    def attention(self) -> QdAttentionService:
        """What needs attention (same as ``builder.attention``): ``register(provider)``; ``GET /api/v1/qd/attention``."""
        return self.builder.attention

    @property
    def notifications(self) -> Any:
        """The server's system notifications (same as ``builder.notifications``): ``notify({...})`` adds or updates the
        notification of a key, ``resolve(key)`` removes it."""
        return self.builder.notifications

    @property
    def server_plugins(self) -> QdServerPlugins:
        """Server plugins installed at runtime (same as ``builder.server_plugins``): loaded at the app's startup;
        ``await result.server_plugins.ready()`` loads them before (tests, a host serving without the lifespan)."""
        return self.builder.server_plugins

    @property
    def config(self) -> Any:
        """The server's configuration (same as ``builder.config``): ``await
        result.config.ready()`` applies every provider's stored settings (the
        app's startup does it too)."""
        return self.builder.config

    def add_qd_route_prefix(self, prefix: str | None) -> None:
        """Count ``prefix`` among the CLI's routes (see
        :attr:`qd_route_prefixes`).  :meth:`mount_plugin` does it for every
        plugin it mounts; a plugin whose router the host includes by hand
        (``app.include_router``) is not counted unless the host calls this."""
        if not isinstance(prefix, str) or not prefix.strip("/"):
            return
        normalized = "/" + prefix.strip().strip("/")
        if normalized not in self.qd_route_prefixes:
            self.qd_route_prefixes.append(normalized)

    def add_self_service_route(self, method: str, path: str) -> None:
        """Registers a self-service route (see :attr:`self_service_routes`): the exact upper-case ``method`` and
        ``path`` of the CLI API, or a prefix ending in ``/*`` (the path itself and everything below it).  Next to
        ``public_qd_routes``, which needs no sign-in."""
        if not isinstance(method, str) or method.upper() not in ("GET", "HEAD", "POST", "PUT", "PATCH", "DELETE"):
            raise ValueError(f"invalid self-service route: {method} {path}")
        if not isinstance(path, str) or not path.startswith("/") or ".." in path or "*" in path.removesuffix("/*"):
            raise ValueError(f"invalid self-service route: {method} {path}")
        entry = f"{method.upper()} {path}"
        if entry not in self.self_service_routes:
            self.self_service_routes.append(entry)

    def _add_plugin_self_service_route(self, entry: object, prefix: object, extra_prefixes: list[str]) -> None:
        """A route a plugin declares as self-service (``"METHOD /path"``): it must lie under the plugin's own mount."""
        method, _, path = entry.strip().partition(" ") if isinstance(entry, str) else ("", "", "")
        path = path.strip()
        base = "/" + (path[:-2] if path.endswith("/*") else path).strip("/")
        own = [p for p in [prefix, *extra_prefixes] if isinstance(p, str) and p.strip("/")]
        if not any(base.lower() == "/" + p.strip("/").lower() or base.lower().startswith("/" + p.strip("/").lower() + "/") for p in own):
            raise ValueError(f"invalid self-service route: {entry}")
        self.add_self_service_route(method, path)

    def add_console_page(self, page: Any) -> None:
        """Serve a Console module page (:class:`ConsoleModulePage`: files at its prefix, outside the API) and
        list its extension in the Qodalis Console.  A second page with the same id is skipped with a warning;
        without CLI routes nothing is served."""
        if not self.options.qd_routes:
            return
        page_id = page.extension.get("id")
        if any(e.id == page_id for e in self.builder.console_extensions):
            logger.warning("[qd] the Console page %s is already served; %s is not mounted", page_id, page.prefix)
            return
        self.add_qd_route_prefix(page.prefix)
        self.builder.add_console_extension(page.extension)
        self.app.mount(page.prefix, page.app)

    def set_shell_access_provider(self, provider: ShellAccessProvider | None) -> None:
        """Let an auth plugin own shell access (the users plugin calls this
        when mounted, selecting the ``users`` shell mode)."""
        if self.shell_session_manager is not None:
            self.shell_session_manager.set_access_provider(provider)

    def options_events_transport(self) -> str:
        """The transport the options or ``QD_EVENTS_TRANSPORT`` name (empty: whichever plugin is mounted, else memory)."""
        return ((self.options.events or {}).get("transport") or os.environ.get("QD_EVENTS_TRANSPORT", "")).strip().lower()

    def mount_plugin(self, plugin: object, source: Optional[str] = None, owner: Optional[str] = None) -> None:
        """Mount a plugin using its built-in prefix.

        Reads ``prefix`` and ``router`` from the plugin result, and optionally
        ``console_prefix`` / ``console_app`` for plugins that serve a UI and
        ``console_pages`` (Console module pages, see :meth:`add_console_page`).
        A plugin with ``qd_routes = False`` serves host routes (public API,
        docs, portal): its prefix is not counted among the CLI's routes, and
        it is the only kind mounted on a server without CLI routes.

        Example::

            result = create_qd_server()
            result.mount_plugin(jobs_plugin)
            result.mount_plugin(admin_plugin)
        """
        # Listed among the installed plugins (the Console), once, in the
        # order mounted; a plugin object of the host's own code is not listed.
        self.builder.add_installed_plugin(plugin)

        # A plugin may decline to be mounted again, e.g. the audit plugin when
        # the server already serves an audit log (``before_mount`` -> False).
        before_mount = getattr(plugin, "before_mount", None)
        if callable(before_mount) and before_mount(self) is False:
            return

        # The event types the plugin publishes, under its id; one type from two sources fails the mount (``ValueError``
        # naming both) before anything of the plugin is mounted
        # The identity the loader assigned (the distribution it loaded) wins over the one a plugin states about itself (contract 23)
        plugin_source = source or _plugin_source(plugin)
        declared_events = getattr(plugin, "events", None)
        catalog = self.event_catalog
        if declared_events and catalog is not None:
            catalog.add(plugin_source, declared_events)

        # A plugin that brings the event transport (``event_transport``: events-database, events-rabbitmq); one transport per server, ``memory`` ignores them
        transport = getattr(plugin, "event_transport", None)
        if transport is not None and self.options_events_transport() != "memory":
            if self.event_transport_owner:
                raise ValueError(f"the event transport is set by {plugin_source} and by {self.event_transport_owner[0]}: only one plugin may provide it")
            self.event_transport_owner.append(plugin_source)
            self.event_bus.use_transport(transport)

        # A plugin that brings the cache store (``cache_store``: cache-redis); one store per server, ``QD_CACHE_BACKEND=memory`` ignores it
        cache_store = getattr(plugin, "cache_store", None)
        if cache_store is not None:
            if self.cache_store_owner:
                raise ValueError(f"{plugin_source} sets the cache store, which {self.cache_store_owner[0]} already set")
            self.cache_store_owner.append(plugin_source)
            if self.wanted_cache_backend != "memory" and self.cache is not None:
                self.cache.use_store(cache_store)
        set_cache = getattr(plugin, "set_cache", None)
        if callable(set_cache) and self.cache is not None:
            name = re.sub(r"[^a-z0-9._-]", "-", re.sub(r"^(qodalis-server-plugin-|qodalis_server_)", "", plugin_source), flags=re.IGNORECASE) or "plugin"
            set_cache(self.cache.namespace_for(name, plugin_source))

        prefix = getattr(plugin, "prefix", None)
        router = getattr(plugin, "router", None)
        serves_qd_routes = getattr(plugin, "qd_routes", True) is not False
        if serves_qd_routes:
            _check_prefix_against_claims(prefix, self._extra_claims)
            self.add_qd_route_prefix(prefix)
            self.add_qd_route_prefix(getattr(plugin, "console_prefix", None))
        public_paths = [] if serves_qd_routes else _checked_public_paths(plugin, prefix, self.qd_route_prefixes)
        routes_off = serves_qd_routes and not self.options.qd_routes
        if routes_off:
            if prefix and router is not None and getattr(router, "routes", None):
                logger.warning("[qd] CLI routes are turned off; %s is not mounted", prefix)
        elif prefix and router:
            routes = self.app.router.routes
            count = len(routes)
            # A plugin mounted at the root (the portal at "/") has no prefix.
            self.app.include_router(router, prefix="" if prefix == "/" else prefix)
            if public_paths:
                # Paths served without sign-in are answered by the plugin
                # itself, never by a host route added earlier under them.
                routes[:] = routes[count:] + routes[:count]
        for path in public_paths:
            if path not in self.public_paths:
                self.public_paths.append(path)
        # More routers of the plugin under other prefixes (``extra_routers``: ``(prefix, router)``), and the CLI paths
        # among them that need no sign-in (``public_qd_routes``)
        if serves_qd_routes and not routes_off:
            extras = list(getattr(plugin, "extra_routers", None) or [])
            for extra_prefix, _ in extras:
                _check_extra_prefix(extra_prefix, self.qd_route_prefixes)
                _check_prefix_against_claims(extra_prefix, self._extra_claims)
            for path in getattr(plugin, "public_qd_routes", None) or []:
                _check_public_qd_route(path, [p for p, _ in extras])
            for extra_prefix, extra_router in extras:
                self.app.include_router(extra_router, prefix=extra_prefix)
                self.add_qd_route_prefix(extra_prefix)
            for path in getattr(plugin, "public_qd_routes", None) or []:
                if not isinstance(path, str) or not path.startswith("/api/") or ".." in path or "//" in path:
                    raise ValueError(f"invalid public CLI route: {path}")
                if path not in self.public_qd_routes:
                    self.public_qd_routes.append(path)
            for entry in getattr(plugin, "self_service_routes", None) or []:
                self._add_plugin_self_service_route(entry, prefix, [p for p, _ in extras])
            self._extra_claims.extend(["/" + p.strip("/") for p, _ in extras])
            self._extra_claims.extend(p[:-2] if p.endswith("/*") else p for p in (getattr(plugin, "public_qd_routes", None) or []))

        # What other plugins build on, however it was added: the sections of the portal (docs, public-api) and the
        # users plugin (public-api)
        services = self.builder.plugin_services
        section = getattr(plugin, "portal_section", None)
        if isinstance(section, dict) and isinstance(section.get("kind"), str) and not services.has(f"portal.section.{section['kind']}"):
            services.set(f"portal.section.{section['kind']}", plugin)
        if callable(getattr(plugin, "require_host_token", None)) and not services.has("users"):
            services.set("users", plugin)
        # Flow steps the plugin adds (``flow_steps``: ``{"plugin": id, "steps": [...]}``), for the flows plugin; a plugin mounted as a
        # server plugin shares them itself as ``flows.steps:<id>`` (the first to set the service wins)
        shared_steps = getattr(plugin, "flow_steps", None)
        if isinstance(shared_steps, dict) and shared_steps.get("steps") and not services.has(f"flows.steps:{shared_steps.get('plugin')}"):
            services.set(f"flows.steps:{shared_steps['plugin']}", shared_steps["steps"])
        # Services the plugin shares with the others (``shared``: ``[(name, value)]``); the first to set a name wins
        for name, value in getattr(plugin, "shared", None) or []:
            if not services.has(name):
                services.set(name, value)
                if owner:
                    self.builder.server_plugins.note_provider(name, owner)
        # Choice providers the plugin brings (``choices``: ``QdChoiceRegistration`` or mappings with ``id``, ``provider``, ``permission``); they replace a provider of the same id
        for choice in getattr(plugin, "choices", None) or []:
            registration = choice if isinstance(choice, dict) else {"id": choice.id, "provider": choice.provider, "permission": choice.permission}
            self.builder.choices.add(registration["id"], registration["provider"], {"permission": registration.get("permission"), "replace": True})
        # What this copy runs of the plugin's background work, for its heartbeat (contract 29.1): ``{"jobs" | "flows" | "outbox": () -> bool | None}``
        copy_runs = getattr(plugin, "copy_runs", None)
        if isinstance(copy_runs, dict):
            self.copy_runs.append(copy_runs)
        job_filters = getattr(plugin, "job_filters", None)
        if isinstance(job_filters, list) and job_filters:
            services.set(JOB_FILTERS_SERVICE, list(job_filters))
        # Extra fields of ``GET /capabilities`` (a plugin's own block, e.g. ``{"reports": {...}}``), read per request
        capabilities = getattr(plugin, "capabilities", None)
        if callable(capabilities):
            services.set(PLUGIN_CAPABILITIES_SERVICE, [*(services.get(PLUGIN_CAPABILITIES_SERVICE) or []), capabilities])

        # Permissions of the plugin's routes, under its own prefix
        for rule in getattr(plugin, "route_permissions", None) or []:
            self.route_permissions.append(_checked_route_permission(rule, prefix))
        # The plugin's terminal commands, its permissions (catalog, ``cli``
        # surface) and its MCP tools
        module = getattr(plugin, "module", None)
        if module is not None:
            self.builder.add_module(module)
        permissions = getattr(plugin, "permissions", None)
        if permissions:
            known = {p.name for p in self.builder.permissions.all()}
            fresh = [p for p in permissions if _permission_name(p) not in known]
            if fresh:
                self.builder.add_permissions(fresh, surface="cli")
        for provider in getattr(plugin, "mcp_providers", None) or []:
            self.mcp.add_provider(provider)
        # The plugin's settings (a provider the host registered under the same id wins)
        for provider in getattr(plugin, "config_providers", None) or []:
            if not self.builder.config_registry.has(provider.id):
                self.builder.add_config_provider(provider)

        # Pages the plugin adds to the Qodalis Console
        for extension in getattr(plugin, "console_extensions", None) or []:
            self.builder.add_console_extension(extension)
        if not routes_off:
            for page in getattr(plugin, "console_pages", None) or []:
                self.add_console_page(page)
            # Files the plugin serves outside the API (no sign-in); a route declines what it does not serve
            for asset in getattr(plugin, "asset_routes", None) or []:
                self.app.router.routes.append(_AssetRoute(asset))

        # Per-socket changes to the events a plugin publishes: ``(type, personalize(message, can, principal))``; ``can(permission)``
        # is the receiving socket's check (always true on a server without sign-in); ``None`` sends nothing to that socket
        for event_type, personalize in getattr(plugin, "event_personalizers", None) or []:
            self.event_socket_manager.set_personalizer(
                event_type, lambda message, principal, _p=personalize: _p(message, _socket_can(principal), principal),
            )

        # Plugins may hook into the server (e.g. the users plugin protects
        # every route and scopes events to authenticated sockets).  What a plugin publishes carries its id as ``source``:
        # the bus it receives (``set_event_bus``, ``server.event_bus`` in ``on_mount``) is a view that stamps it, the
        # host's own ``event_bus`` stays ``core``.
        # The server's own admin plugin changes settings (the Console plugins' config provider) and publishes the core's ``config:changed`` for them
        if plugin_source in ADMIN_PLUGIN_SOURCES and hasattr(self.event_bus, "trust"):
            self.event_bus.trust(plugin_source, ["config:changed"])
        plugin_bus = qd_event_bus_with_source(self.event_bus, plugin_source)
        set_event_bus = getattr(plugin, "set_event_bus", None)
        if callable(set_event_bus):
            set_event_bus(plugin_bus)
        # What the plugin's catch-all groups do, for ``GET /events/subscribers``: a handle that stamps the plugin's source
        set_event_subscribers = getattr(plugin, "set_event_subscribers", None)
        if callable(set_event_subscribers) and self.event_subscribers is not None:
            set_event_subscribers(self.event_subscribers.for_source(plugin_source))
        # A plugin that must see a refusal (an outbox relay) gets a relay that stamps its own source; the databases plugin's relay publishes each outbox row as
        # the source stamped when it was enqueued, bound by ownership (the row of a source that does not own the type is refused for good and removed)
        set_event_relay = getattr(plugin, "set_event_relay", None)
        if callable(set_event_relay):
            set_event_relay(_EventRelay(self.event_bus, plugin_source, strict=plugin_source in DATABASES_PLUGIN_SOURCES))
        on_mount = getattr(plugin, "on_mount", None)
        if callable(on_mount):
            on_mount(_PluginServerView(self, plugin_bus, owner))
        # The plugins mounted before this one are told that another plugin (and what it shares) is there now
        for earlier in list(self.mounted_plugins):
            changed = getattr(earlier, "plugins_changed", None)
            if callable(changed):
                try:
                    changed()
                except Exception as err:  # noqa: BLE001
                    logger.warning("[qd] a plugin failed to read what %s shares: %s", plugin_source, err)
        self.mounted_plugins.append(plugin)

        # A restart's graceful shutdown stops the plugin's job scheduler and releases its resources
        scheduler = getattr(plugin, "scheduler", None)
        stop = getattr(scheduler, "stop", None)
        if callable(stop):
            self.restart.on_shutdown("job scheduler", stop)
        # Other plugins schedule their own jobs on it (the admin plugin's update check)
        if callable(getattr(scheduler, "register", None)) and not services.has("jobs.scheduler"):
            services.set("jobs.scheduler", scheduler)
        drain = getattr(plugin, "drain", None)
        if callable(drain):
            self.stop_hooks.append(drain)
        on_server_start = getattr(plugin, "on_server_start", None)
        if callable(on_server_start):
            self.start_hooks.append(on_server_start)
        lifespan_start = getattr(plugin, "lifespan_start", None)  # the older name of the same hook
        if callable(lifespan_start):
            self.start_hooks.append(lifespan_start)
        dispose = getattr(plugin, "dispose", None)
        if callable(dispose):
            self.restart.on_shutdown(f"plugin {prefix or type(plugin).__name__}", dispose)
        # A plugin that stops takes its registered local caches (contract 35.4) off the Cache tab
        if self.cache is not None:
            self.restart.on_shutdown(f"plugin {prefix or type(plugin).__name__} caches", lambda: self.cache.unregister_owner(plugin_source))

        console_prefix = getattr(plugin, "console_prefix", None)
        console_app = getattr(plugin, "console_app", None)
        if console_prefix and console_app and routes_off:
            logger.warning(
                "[qd] the CLI routes are turned off (qd_routes=False); the Qodalis Console is not served",
            )
        elif console_prefix and console_app:
            self.app.mount(console_prefix, console_app)


#: The ids the databases plugin goes by (its distribution, the id of its installed plugin).
ADMIN_PLUGIN_SOURCES = ("qodalis-server-plugin-admin", "qodalis_server_admin", "admin")
DATABASES_PLUGIN_SOURCES = ("qodalis-server-plugin-databases", "qodalis_server_databases", "databases")


class _EventRelay:
    """``QdEventRelay`` of one plugin: publishes through the bus so the caller sees a refusal; the source is the plugin's own (the strict relay of the
    databases plugin keeps the source stamped on the row)."""

    def __init__(self, bus: Any, source: str, strict: bool = False) -> None:
        self._bus, self._source, self._strict = bus, source, strict

    @property
    def delays_supported(self) -> bool:
        """Whether the bus has a store for delayed events (a durable transport without a database has none): a delayed outbox row is refused at enqueue."""
        return self._bus.scheduled_store is not None

    async def publish(self, type: str, data: Any = None, audience: Any = None, options: Any = None) -> None:  # noqa: A002
        if self._strict:
            await self._bus.publish_durable(type, data, audience, options, True)
        else:
            await self._bus.publish_durable(type, data, audience, replace(options or QdEventPublishOptions(), source=self._source))


class _PluginServerView:
    """What mount hands a plugin's ``on_mount``: the server itself, with an ``event_bus`` that stamps the plugin's id as the
    ``source`` of what it publishes."""

    def __init__(self, server: Any, event_bus: Any, owner: Optional[str] = None) -> None:
        object.__setattr__(self, "_server", server)
        object.__setattr__(self, "_event_bus", event_bus)
        object.__setattr__(self, "_owner", owner)

    @property
    def event_bus(self) -> Any:
        return self._event_bus

    @property
    def builder(self) -> Any:
        """The server's builder; for a plugin the loader initialised (``owner``) its ``plugin_services`` are bound to that plugin (``site.blocks`` registers as it)."""
        builder = self._server.builder
        if not self._owner:
            return builder
        from .server_plugins.qd_server_plugins import plugin_builder_view

        return plugin_builder_view(builder, self._owner)

    @property
    def server_plugins(self) -> Any:
        """The loader, as the plugin sees it through ``builder`` (its ``services`` are the plugin's own bound view)."""
        return self.builder.server_plugins

    def __getattr__(self, name: str) -> Any:
        return getattr(self._server, name)

    def __setattr__(self, name: str, value: Any) -> None:
        setattr(self._server, name, value)


_BACKGROUND: set = set()


def _keep(task: "asyncio.Future") -> None:
    """Holds a fire-and-forget task until it ends (the loop keeps only a weak reference) and logs what it raised."""
    _BACKGROUND.add(task)

    def done(t: "asyncio.Future") -> None:
        _BACKGROUND.discard(t)
        if not t.cancelled() and t.exception() is not None:
            logger.warning("a background task failed: %s", t.exception())

    task.add_done_callback(done)


def _plugin_source(plugin: object) -> str:
    """The id a plugin goes by in the event catalog: its installed plugin's id (the distribution that ships it), else its prefix."""
    installed = getattr(plugin, "installed_plugin", None)
    installed_id = installed.get("id") if isinstance(installed, dict) else getattr(installed, "id", None)
    if isinstance(installed_id, str) and installed_id:
        return installed_id
    distribution = distribution_of(plugin)
    if distribution:
        return distribution
    prefix = getattr(plugin, "prefix", None)
    return prefix if isinstance(prefix, str) and prefix else type(plugin).__name__


def _socket_can(principal: Any) -> Callable[[str], bool]:
    """``can(permission)`` of an event socket's principal (everything on a server without sign-in)."""
    if principal is None:
        return lambda _permission: True
    can = getattr(principal, "can", None)
    return lambda permission: bool(can(permission)) if callable(can) else False


class _AssetRoute(Mount):
    """A mounted plugin's asset route (``asset_routes``: ``prefix``, ``app`` and an optional ``handles(path)``):
    the app at the prefix, matching only the paths ``handles`` accepts (the path below the prefix), so other
    routes under the same prefix (``/qd/modules/<id>`` of other plugins) still answer the rest."""

    def __init__(self, asset: Any) -> None:
        prefix = "/" + str(getattr(asset, "prefix")).strip("/")
        super().__init__(prefix, app=getattr(asset, "app"))
        self._handles = getattr(asset, "handles", None)

    def matches(self, scope: Any) -> Any:
        match, child = super().matches(scope)
        if match is Match.FULL and callable(self._handles):
            path = scope.get("path", "")
            below = path[len(self.path):] if path.startswith(self.path) else path
            if not self._handles(below or "/"):
                return Match.NONE, {}
        return match, child


def _permission_name(entry: Any) -> Any:
    return entry.get("name") if isinstance(entry, dict) else getattr(entry, "name", None)


def _checked_route_permission(rule: Any, prefix: Any) -> Any:
    """A plugin's route permission: its path is its prefix or under it (on a
    segment boundary), else ``ValueError`` (``invalid route permission: <path>``)."""
    path = getattr(rule, "path", None)
    mount = "/" + prefix.strip("/") if isinstance(prefix, str) and prefix.strip("/") else None
    valid = (
        mount is not None
        and isinstance(path, str)
        and (path.rstrip("/") == mount or path.startswith(mount + "/"))
        and isinstance(getattr(rule, "read", None), str)
    )
    if not valid:
        raise ValueError(f"invalid route permission: {path}")
    return rule


_QD_PATH = re.compile(r"^/(api|ws)/(v\d+/)?(qd|cli)(/|$)")


#: First segments after a core prefix that belong to the CLI's own API: no plugin may mount or open a path there.
_RESERVED_API_SEGMENTS = frozenset({
    "fs", "data-explorer", "mcp", "execute", "jobs", "users", "groups", "sessions", "tokens", "permissions", "audit", "config",
    "admin", "notifications", "server", "updates", "link", "versions", "version", "capabilities", "commands", "console",
    "databases", "docker", "marketplace", "logs", "health", "auth", "events", "shell", "weather", "docs",
})


def _check_extra_prefix(prefix: object, existing: list[str]) -> None:
    """An extra router's prefix: under ``/api/`` and not on the CLI's own API (a reserved area after a core prefix) or on
    another mounted plugin's prefix (equal, under it or above it)."""
    if not isinstance(prefix, str) or not prefix.startswith("/api/") or ".." in prefix or "//" in prefix:
        raise ValueError(f"invalid extra router prefix: {prefix}")
    base = "/" + prefix.strip("/")
    for core in CORE_QD_ROUTE_PREFIXES:
        if base == core or base.startswith(core + "/"):
            first = base[len(core):].strip("/").split("/")[0]
            if not first or first in _RESERVED_API_SEGMENTS:
                raise ValueError(f"extra router prefix on the CLI's own API: {prefix}")
    for other in existing:
        if other in CORE_QD_ROUTE_PREFIXES:
            continue
        if base == other or base.startswith(other + "/") or other.startswith(base + "/"):
            raise ValueError(f"extra router prefix overlaps {other}: {prefix}")


def _check_prefix_against_claims(prefix: object, claims: list[str]) -> None:
    """A mount may not sit on (equal, under or above) a path another plugin's extra router or public route occupies."""
    if not isinstance(prefix, str) or not prefix.startswith("/api/"):
        return
    base = "/" + prefix.strip("/")
    for claim in claims:
        if base == claim or base.startswith(claim + "/") or claim.startswith(base + "/"):
            raise ValueError(f"{prefix} overlaps {claim}, which another plugin's public routes occupy")


def _check_public_qd_route(path: object, prefixes: list[str]) -> None:
    """A public CLI route must lie under one of the plugin's own extra router prefixes."""
    if not isinstance(path, str) or not path.startswith("/api/") or ".." in path or "//" in path:
        raise ValueError(f"invalid public CLI route: {path}")
    base = path[:-2] if path.endswith("/*") else path
    if "*" in base or not any(base == "/" + p.strip("/") or base.startswith("/" + p.strip("/") + "/") for p in prefixes):
        raise ValueError(f"public CLI route outside the plugin's own routes: {path}")


def _checked_public_paths(plugin: object, prefix: object, qd_prefixes: list[str]) -> list[str]:
    """A host-route plugin's ``public_paths``: each one under the plugin's
    own mount (on a segment boundary), never ``/*`` alone and never a CLI
    route; anything else fails startup (``ValueError``)."""
    paths = list(getattr(plugin, "public_paths", None) or [])
    if not paths:
        return []
    mount = "/" + prefix.strip("/") if isinstance(prefix, str) and prefix.strip("/") else None
    for path in paths:
        base = path[:-2] if isinstance(path, str) and path.endswith("/*") else path
        valid = (
            mount is not None
            and isinstance(base, str)
            and (base == mount or base.startswith(mount + "/"))
            and "*" not in base
            and "//" not in base
            and not any(seg in (".", "..") for seg in base.split("/"))
            and not _QD_PATH.match(base + "/")
            and not any(base == p or base.startswith(p + "/") or p.startswith(base + "/") for p in qd_prefixes)
        )
        if not valid:
            raise ValueError(f"invalid public path: {path}")
    return paths


def create_qd_server(options: QdServerOptions | None = None) -> QdServerResult:
    """Create and configure a fully wired FastAPI CLI server.

    Args:
        options: Optional server configuration. Uses defaults if ``None``.

    Returns:
        A ``QdServerResult`` containing the FastAPI app and all services.
    """
    opts = options or QdServerOptions()
    # The first start after the upgrade from 3.0.0: an old variable stops the server, the old data folder is moved, before anything is opened or created
    pre_start_upgrade(opts.data_dir)
    # A malformed master key stops the server first, with the variable named, before anything runs; nothing is created on disk
    secret_keys = load_secret_keys(
        os.environ, resolve_data_dir(opts.data_dir),
        QdSecretCodeKeys(key=(opts.secrets or {}).get("key"), previous_keys=list((opts.secrets or {}).get("previous_keys") or [])),
        allow_generated=False,
    )
    # A wrong environment name stops the server before anything runs
    secret_environment = resolve_secret_environment(opts.environment)
    install_log_redaction()
    set_trust_proxy(bool(opts.shell.trust_proxy))

    instance_id = (opts.instance_id or os.environ.get("QD_INSTANCE_ID", "").strip() or str(uuid.uuid4()))
    deployment_id = (opts.deployment_id if opts.deployment_id is not None else os.environ.get("QD_DEPLOYMENT_ID", "")).strip()
    if deployment_id and not re.fullmatch(r"[A-Za-z0-9_-]{1,32}", deployment_id):
        raise ValueError("deployment_id is letters, digits, - and _, at most 32 characters")
    # The deployment id always exists (``default`` without the option): the Redis key prefix and the RabbitMQ exchange always carry it (contract 25)
    deployment_id = deployment_id or "default"
    # The live list of allowed origins (CORS, sockets, MCP, CSRF): the ``cors`` config provider changes its items
    allowed_origins: list[str] = list(opts.allowed_origins or [])
    origins_configured = opts.allowed_origins is not None
    # Which Host a server without sign-in answers (contract 21.2); read live, since the sign-in plugin mounts later
    listed_hosts = parse_allowed_hosts(opts.allowed_hosts, os.environ.get("QD_ALLOWED_HOSTS"))
    host_policy = HostPolicy(lambda: [*listed_hosts, *allowed_origins], lambda: not _requires_authentication(server_ref[0]) if server_ref else True)
    # The event types the core and the plugins publish (plugin service ``events.catalog``)
    event_catalog = QdEventCatalog(lambda message: logger.warning("[events] %s", message))
    event_catalog.add("core", CORE_EVENT_DECLARATIONS)
    events_failing = [False]

    class _EventsHealth:
        def ok(self) -> None:
            if events_failing[0]:
                events_failing[0] = False
                builder.service_health.report_ok("events")

        def failing(self, message: str) -> None:
            events_failing[0] = True
            builder.service_health.report_failure("events", message)

    def audit_event(event: str, details: str) -> None:
        sink = builder.audit_sink
        if sink is None:
            return
        from qodalis_server_abstractions.audit import AuditEntry

        name = details.split(":")[0]
        _keep(asyncio.ensure_future(sink(AuditEntry(event=event, username=name, details=details, actor=name))))

    custom_event_types = CustomEventTypes(event_catalog, lambda: builder.config_registry.default_store, audit_event)
    event_bus = QdEventBus(
        catalog=lambda: event_catalog, instance_id=instance_id, health=_EventsHealth(),
        stats=opts.event_stats if opts.event_stats is not None else os.environ.get("QD_EVENT_STATS", "").strip() != "0",
    )
    event_socket_manager = QdEventSocketManager(sockets=opts.sockets, instance_id=instance_id)
    cache_options = opts.cache or {}
    wanted_cache_backend = (cache_options.get("backend") or os.environ.get("QD_CACHE_BACKEND", "")).strip().lower()

    def _env_number(name: str) -> float | None:
        raw = os.environ.get(name, "").strip()
        try:
            return float(raw) if raw else None
        except ValueError:
            return None

    cache_failing = [False]

    def _cache_ok() -> None:
        if cache_failing[0]:
            cache_failing[0] = False
            builder.service_health.report_ok("cache")

    def _cache_failing(message: str) -> None:
        cache_failing[0] = True
        builder.service_health.report_failure("cache", message)

    def _positive(value: Any, fallback: Any) -> Any:
        return value if value is not None and value > 0 else fallback

    cache = QdCache(
        MemoryCacheStore(max_entries=int(_positive(cache_options.get("max_entries") or _env_number("QD_CACHE_MAX_ENTRIES"), DEFAULT_CACHE_MAX_ENTRIES)),
                         max_bytes=int(_positive(cache_options.get("max_bytes") or _env_number("QD_CACHE_MAX_BYTES"), DEFAULT_CACHE_MAX_BYTES))),
        default_ttl=_positive(cache_options.get("default_ttl") or _env_number("QD_CACHE_DEFAULT_TTL"), DEFAULT_CACHE_TTL_SECONDS),
        max_entry_bytes=int(_positive(cache_options.get("max_entry_bytes"), DEFAULT_CACHE_MAX_ENTRY_BYTES)),
        health_ok=_cache_ok, health_failing=_cache_failing,
    )
    event_socket_manager.set_trust_proxy(bool(opts.shell.trust_proxy))
    event_socket_manager.set_event_bus(event_bus)
    event_socket_manager.set_schema_lookup(lambda type_: (lambda e: e.schema if e else None)(event_catalog.find(type_)))
    event_socket_manager.attach(event_bus)
    event_socket_manager.set_stats(event_bus.stats)
    # Who reacts to events (contract 26): plugins register what their catch-all groups do; the bus and the sockets give the rest
    event_subscribers = QdEventSubscribersRegistry(
        lambda: event_bus, event_socket_manager.get_subscription_patterns,
        counter=lambda source, kind, id_, outcome: event_bus.count_subscriber(source, kind, id_, outcome),
    )
    # A user, group, token or session changed: the sockets of that user resolve their permissions again now (and every 30 s anyway)
    for pattern in ("user:*", "group:*", "token:*", "session:*"):
        event_bus.subscribe(
            pattern,
            # Not awaited: a group event revalidates every socket, which must not make the publisher (or the transport's consume path) wait for one read each
            lambda event: event_socket_manager._spawn(event_socket_manager.principal_changed(event.data.get("userId") if isinstance(event.data.get("userId"), str) else None)),
            QdEventSubscribeOptions(title="Makes the events sockets check again who they belong to", system=True),
        )
    wanted_transport = ((opts.events or {}).get("transport") or os.environ.get("QD_EVENTS_TRANSPORT", "")).strip().lower()
    transport_owner: list[str] = []
    log_socket_manager = QdLogSocketManager()
    shell_session_manager = QdShellSessionManager(opts.shell, enabled=opts.enable_shell)

    log_handler = WebSocketLogHandler(log_socket_manager)
    logging.getLogger().addHandler(log_handler)

    #: Set to the result below (the lifespan applies the stored settings).
    server_ref: list[QdServerResult] = []

    async def reload_custom_types() -> None:
        try:
            await builder.config.ready()
            await custom_event_types.load()
        except Exception as exc:  # noqa: BLE001
            logger.warning("[events] reading the custom event types failed: %s", exc)

    async def _reload_custom_types_every_minute() -> None:
        await reload_custom_types()
        while True:
            await asyncio.sleep(60)
            await reload_custom_types()

    def changed_types() -> None:
        # A type changed on any copy is read again by every copy at once (and every copy reads them once a minute anyway)
        _keep(asyncio.ensure_future(event_bus.publish("events:types-changed", {})))

    custom_event_types.on_changed = changed_types
    event_bus.subscribe("events:types-changed", lambda _event: reload_custom_types(), QdEventSubscribeOptions(title="Reloads the custom event types", system=True))

    def _register_config_health() -> bool:
        """Lists the settings store (contract 37) when settings are kept in one; not while they stay in memory."""
        if not builder.config_registry.has_default_store:
            return False
        builder.service_health.register(
            "config", "Settings store", describe_qd_config_store_name(describe_qd_config_store(builder.config_registry.default_store)),
        )
        return True

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        shell_session_manager.log_startup()
        if opts.allow_anonymous_admin:
            # At startup, as the other startup warnings: the admin plugin's log buffer is installed by then
            log_startup_warning(ANONYMOUS_ADMIN_WARNING)
        if server_ref:
            # The first start after the upgrade from 3.0.0: the official plugins installed at run time are installed again under their new names
            # (and a third-party plugin built for 3.0 is reported) before the installed list is loaded
            sp = server_ref[0].builder.server_plugins
            await reinstall_official_plugins(sp.dir, sp.upgrade_install, sp.upgrade_uninstall, server_ref[0].builder.notifications.notify)
            # Server plugins installed at runtime, after the host's own mounts
            await server_ref[0].builder.server_plugins.ready()
        if server_ref:
            # Apply the stored settings before serving (a store that cannot be read fails startup)
            try:
                await server_ref[0].builder.config.ready()
            except Exception as exc:  # noqa: BLE001
                if _register_config_health():
                    builder.service_health.report_failure("config", exc)
                raise
        # The plugins that load after the server started may set the transport: wait for them, then attach the bus to it
        if wanted_transport in ("database", "rabbitmq") and event_bus.transport_name != wanted_transport:
            raise RuntimeError(f"events.transport is {wanted_transport} but no plugin provides that transport: mount the events-{wanted_transport} plugin")
        try:
            await event_bus.start()
        except Exception as exc:  # noqa: BLE001
            builder.service_health.register("events", "Events", describe_event_transport(event_bus.transport))
            _EventsHealth().failing(str(exc) or type(exc).__name__)
            raise
        # The start is the first check: ``events`` is listed with its transport as soon as it started (contract 37)
        builder.service_health.register("events", "Events", describe_event_transport(event_bus.transport))
        if not events_failing[0]:
            builder.service_health.report_ok("events")
        if wanted_cache_backend in ("redis", "hybrid") and cache.store.name != wanted_cache_backend:
            raise RuntimeError(f"cache.backend is {wanted_cache_backend} but no plugin provides that store: mount the cache-redis plugin")
        await cache.start(instance_id, event_bus.system_view("cache"), transport_shared=lambda: event_bus.transport_name != "memory")
        builder.service_health.register("cache", "Cache", describe_cache_store(cache.store))
        # ``ok`` means it answered: a store that connects lazily (Redis, the hybrid) is pinged first; a ping that fails makes the entry failing, the start goes on
        await cache.verify()
        if not cache_failing[0]:
            builder.service_health.report_ok("cache")
        # Settings kept in a store (not in memory): listed with the store in use, ok once the store was read (``config.ready()`` above)
        if _register_config_health():
            builder.service_health.report_ok("config")
        copies.start()
        remote_logs.start()
        reload_task = asyncio.ensure_future(_reload_custom_types_every_minute())
        if server_ref:
            for start_hook in list(server_ref[0].start_hooks):  # plugins' background work starts with the server
                try:
                    started = start_hook()
                    if hasattr(started, "__await__"):
                        await started
                except Exception as exc:  # noqa: BLE001
                    logger.warning("A plugin's startup hook failed: %s", exc)
        startup["done"] = True
        config_reloader.start()
        builder.restart.watch_for_stop()
        yield
        await builder.restart.stop_watching()
        await builder.restart.begin_stopping()  # not under uvicorn (or a stop it did not signal): the same hooks, before the rest of the shutdown
        startup["done"] = False
        config_reloader.stop()
        builder.stop_config_recovery()
        remote_logs.stop()
        await copies.stop()
        reload_task.cancel()
        await asyncio.gather(reload_task, return_exceptions=True)
        if server_ref:
            for hook in reversed(server_ref[0].stop_hooks):  # every shutdown: let in-flight work finish
                try:
                    result = hook()
                    if hasattr(result, "__await__"):
                        await result
                except Exception as exc:  # noqa: BLE001
                    logger.warning("A plugin's shutdown drain failed: %s", exc)
        notifications.flush()  # a plain stop too: the file is written 250 ms after a change
        if server_ref:
            # A restart: the sockets closed with 1012, the shutdown hooks, then the mode's action
            await server_ref[0].builder.restart.server_stopped()
        await shell_session_manager.close_all()
        await cache.stop()
        await event_bus.stop()
        await event_socket_manager.broadcast_disconnect()
        await log_socket_manager.broadcast_disconnect()
        logging.getLogger().removeHandler(log_handler)

    if opts.app_docs:
        app = FastAPI(title="Qodalis CLI Server", lifespan=lifespan)
    else:
        app = FastAPI(
            title="Qodalis CLI Server", lifespan=lifespan,
            docs_url=None, redoc_url=None, openapi_url=None,
        )

    from .utils.duplicate_keys import DuplicateKeyMiddleware

    # A write body with a key given twice (json keeps the last) is refused before authentication on the vault, connections and data explorer source routes;
    # added first, so the CORS middleware below wraps its answer
    app.add_middleware(DuplicateKeyMiddleware)

    from fastapi.responses import JSONResponse

    from .utils.body_limit import RequestBodyTooLarge

    @app.exception_handler(RequestBodyTooLarge)
    async def _body_too_large(_request: Any, _exc: RequestBodyTooLarge) -> JSONResponse:
        return JSONResponse({"error": "request body too large"}, status_code=413)

    from .error_pages import ERROR_PAGES_SERVICE, ServerErrorPagesService, install_final_handlers

    # The server's own pages (404, 403, 500, 503): the admin plugin plugs its settings in, a plugin that owns an address answers an unmatched request
    # first (plugin service ``server.errorPages``); an unexpected error is generic (JSON under /api, a page for a browser)
    error_pages = ServerErrorPagesService(lambda: getattr(getattr(builder, "app_info", None), "name", None))
    install_final_handlers(app, error_pages)

    from .paging import install_paging_error_handler

    install_paging_error_handler(app)  # a PagingError raised in any list route answers 400 { error, field }

    mcp_options = resolve_mcp_options(opts.mcp)
    if mcp_options is not None and opts.qd_routes:
        # Origin check and 405s before any auth middleware (users plugin).
        app.add_middleware(
            McpGateMiddleware,
            allowed_origins=lambda: allowed_origins,
            trust_proxy=lambda: opts.shell.trust_proxy,
        )

    cors_mode = _configure_cors(app, opts, allowed_origins)
    # Every socket the server opens checks the origin, with or without configured origins (contract 3A.4 and 23): a cross-site page cannot reach the
    # logs or an anonymous shell of a server without sign-in
    app.add_middleware(
        WebSocketOriginMiddleware,
        allowed_origins=allowed_origins,
        trust_proxy=opts.shell.trust_proxy,
    )

    registry = CliCommandRegistry()
    builder = QdBuilder(registry)
    builder.app_info = QdAppInfo.resolve(opts.app)
    builder.instance_id = instance_id
    # ``events`` and ``cache`` are in the health list from the start (contract 37); a transport or store that fails turns them to failing, and ok again after it recovered
    builder.service_health.register("events", "Events")
    builder.service_health.register("cache", "Cache")

    # Settings saved on another copy are read again here (contract 35.2); the admin plugin does the same for the Console plugins' settings
    config_reload_failing = [False]

    class _ConfigReloadHealth:
        def ok(self) -> None:
            if config_reload_failing[0]:
                config_reload_failing[0] = False
                builder.service_health.report_ok(CONFIG_RELOAD_HEALTH_ID)

        def failing(self, message: str) -> None:
            config_reload_failing[0] = True
            builder.service_health.register(CONFIG_RELOAD_HEALTH_ID, "Settings reload")
            builder.service_health.report_failure(CONFIG_RELOAD_HEALTH_ID, message)

    config_reloader = ConfigReloader(ConfigReloaderOptions(
        registry=builder.config_registry, instance_id=instance_id, health=_ConfigReloadHealth(),
        warn=lambda message: logger.warning("[config] %s", message),
        **(opts.config.catch_up if opts.config is not None and opts.config.catch_up else {}),
    ))
    builder.config_reloader = config_reloader
    event_bus.system_view("core").subscribe("config:changed", config_reloader.handler("core"), QdEventSubscribeOptions(title=CONFIG_RELOAD_TITLE))

    # Every copy is visible (contract 29.1): heartbeats, the copies list, the problems, and ``/status/live`` and ``/ready``
    startup = {"done": False}
    cpu_meter = CpuMeter()

    def _copy_runs() -> dict:
        found: dict = {}
        for name in ("jobs", "flows", "outbox"):
            values = []
            for hooks in (server_ref[0].copy_runs if server_ref else []):
                fn = hooks.get(name)
                value = fn() if callable(fn) else None
                if value is not None:
                    values.append(bool(value))
            found[name] = any(values) if values else None
        return found

    def _copy_failing() -> list:
        return [
            {"id": s["id"], "name": s["name"], **({"error": s["lastError"]} if s.get("lastError") else {})}
            for s in builder.service_health.failing() if not s["id"].startswith("copies:")
        ]

    def _copy_report(key: str, title: str, failing: bool, detail: str | None) -> None:
        service_id = f"copies:{key}"
        if failing:
            builder.service_health.register(service_id, title, detail)
            builder.service_health.report_failure(service_id, detail or title)
        elif any(s["id"] == service_id for s in builder.service_health.state()):
            builder.service_health.report_ok(service_id)

    def _copy_status() -> dict:
        cores = cpu_cores()
        return {"cpu": cpu_meter.read(), **({"cores": cores} if cores is not None else {}), "memory": memory_usage_mb()}

    copies = CopiesService(event_bus, CopiesSource(
        version=builder.app_info.version or _package_version(),
        plugins=lambda: [f"{p.id}@{p.version or '?'}" for p in builder.installed_plugins],
        runs=_copy_runs, failing=_copy_failing, status=_copy_status, events_failing=lambda: events_failing[0], report=_copy_report,
    ))
    remote_logs = RemoteLogs(event_bus, lambda: builder.plugin_services.get(LOGS_REMOTE_SERVICE) if builder.plugin_services.has(LOGS_REMOTE_SERVICE) else None)

    class _CopiesAttention(IQdAttentionProvider):
        source = "copies"

        def get(self) -> list:
            return [
                QdAttentionItem(
                    id=f"copies:{p['key']}", level="error" if p["kind"] == "no_consumer" else "warning", title=p["title"], detail=p["detail"],
                    time=iso_ms(p["since"]), path="/events", source="copies",
                )
                for p in copies.problems()
            ]

    builder.attention.register(_CopiesAttention())
    builder.anonymous_admin_allowed = lambda: bool(opts.allow_anonymous_admin) or (
        _requires_login(server_ref[0]) if server_ref else False
    )
    if opts.config is not None and opts.config.store is not None:
        builder.set_config_store(opts.config.store)
    for provider_id, store in ((opts.config.stores or {}) if opts.config is not None else {}).items():
        builder.set_config_store(store, provider_id)

    def anonymous_can(permission: str) -> bool:
        """Without sign-in the admin permissions are the host's to allow (``allow_anonymous_admin``), the read ones are free: one rule for the routes and the commands."""
        return anonymous_may(permission, builder.anonymous_admin_allowed())

    builder.use_server_plugins(QdServerPlugins(
        resolve_data_dir(opts.data_dir), False if opts.server_plugins is False else opts.server_plugins,
    ))
    # Plugins read the catalog; only the host (``result.event_catalog``) declares and removes types
    builder.plugin_services.set(EVENTS_CATALOG_SERVICE, QdEventCatalogReader(event_catalog))
    builder.plugin_services.set(EVENTS_SUBSCRIBERS_SERVICE, event_subscribers)
    # Plugins get the cache without its local view and the server's own namespaces; the host keeps the whole of it (``result.cache``)
    builder.plugin_services.set(CACHE_SERVICE, QdCachePluginService(cache))
    # Plugins list what they depend on outside the process in the health list (contract 37): ``register_plugin_health(services, id, name, description)``
    builder.plugin_services.set(HEALTH_SERVICE, builder.service_health)
    # Plugin service ``server.plugins``: what the loader knows of the plugins it loaded (``capabilities_of(plugin)``: what one declared, ``None`` for one it did not
    # load, the host's own code); the site plugin checks a block pack against it
    builder.plugin_services.set("server.plugins", builder.server_plugins)
    # Plugin service ``server.hosts``: which host names the server answers (the site plugin tells an address whose host would be refused)
    builder.plugin_services.set("server.hosts", host_policy)
    # Plugin service ``server.root``: who answers ``GET /``.  The admin plugin sets ``console_redirect`` (true while its setting is on); a plugin
    # that serves pages at the root adds an owner (``async (scope) -> bool``) and wins over the redirect, whatever order the plugins mount in.
    builder.plugin_services.set("server.root", ServerRootService())
    builder.plugin_services.set(ERROR_PAGES_SERVICE, error_pages)
    # The attention list is this machine's health: kept in the process-memory cache, one computation at a time (contract 35.5)
    builder.attention.use_cache(lambda: cache.local.namespace("attention"))
    # Notifications: set up before the host's code (configure) and the plugins publish
    notification_options = QdNotificationsOptions.of(opts.notifications)
    notifications = builder.notifications.configure(
        file=False if notification_options.file is False else (
            notification_options.file or os.path.join(builder.server_plugins.data_dir, NOTIFICATIONS_FILE)
        ),
        max_items=notification_options.max_items,
        max_items_per_user=notification_options.max_items_per_user,
        max_age_days=notification_options.max_age_days,
        event_bus=lambda: event_bus,
    )

    def notification_viewer(auth: Any) -> QdNotificationViewer:
        """Who reads the notifications: the signed-in caller on a protected server, else one shared reader who
        sees everything."""
        if auth is None or not event_socket_manager._requires_authentication():
            return ANONYMOUS_NOTIFICATION_VIEWER
        user = getattr(auth, "user", None)
        user_id = getattr(user, "id", None) or getattr(auth, "user_id", None)
        if not user_id:
            return ANONYMOUS_NOTIFICATION_VIEWER
        return QdNotificationViewer(str(user_id), lambda permission: auth_can(auth, permission))

    def personalize_notification(message: dict[str, Any], principal: Any) -> dict[str, Any]:
        """Each socket gets its own unread count and read flag."""
        viewer = notification_viewer(principal)
        item = message.get("item")
        if isinstance(item, dict):
            message["item"] = {**item, "read": notifications.read_flag(message.get("id"), viewer.user_id)}
        message["unreadCount"] = notifications.unread_count(viewer)
        return message

    event_socket_manager.set_personalizer(QD_NOTIFICATION_CHANGED_EVENT, personalize_notification)
    if opts.configure:
        opts.configure(builder)

    async def close_sockets(code: int, reason: str) -> None:
        await shell_session_manager.close_all(reason, code)
        startup["done"] = False
        config_reloader.stop()
        builder.stop_config_recovery()
        remote_logs.stop()
        await copies.stop()
        await event_bus.stop()
        await event_socket_manager.broadcast_disconnect(code, reason)
        await log_socket_manager.broadcast_disconnect(code, reason)

    restart = builder.restart.configure(opts.restart, QdServerRestartServices(
        event_bus=lambda: event_bus,
        audit=lambda: builder.audit_sink,
        is_protected=lambda: _requires_login(server_ref[0]) if server_ref else False,
        close_sockets=close_sockets,
        allow_anonymous_admin=lambda: bool(opts.allow_anonymous_admin),
    ))
    # The notifications file is written 250 ms after a change: the shutdown writes what is still waiting
    restart.on_shutdown("notifications", notifications.flush)
    # A server without sign-in answers only the hosts it knows (loopback names, IP addresses, the listed names)
    app.state.qd_host_policy = host_policy
    app.state.qd_trust_proxy = bool(opts.shell.trust_proxy)
    app.state.qd_trust_proxy_hops = opts.shell.trust_proxy  # the configured value (a bool or a number of proxy hops), for the address of a visitor
    app.add_middleware(AllowedHostsMiddleware, policy=host_policy, trust_proxy=opts.shell.trust_proxy, pages=error_pages)
    # In-flight requests, which a restart's graceful shutdown waits for (outermost)
    app.add_middleware(QdRestartRequestTracker, restart=restart)

    executor = CliCommandExecutorService(registry, max_table_rows=opts.max_table_rows)
    executor.event_bus = event_bus
    # Plugins run commands as a caller of their choosing through this (the flows plugin, runtime jobs)
    builder.plugin_services.set(COMMANDS_EXECUTOR_SERVICE, CliPluginCommandExecutorService(registry, executor))
    shell_auth = lambda: shell_session_manager.access_mode  # noqa: E731
    # Read per request: plugins are mounted after the routes are created (``jobs`` when the jobs plugin is)
    extra_capabilities = lambda: _plugin_capabilities(builder)  # noqa: E731
    router = create_qd_router(
        registry, executor, enable_shell=opts.enable_shell, shell_auth=shell_auth, extra_capabilities=extra_capabilities,
        prompt_streams=CliPromptStreams(opts.prompt_timeout_seconds),
    )
    version_router = create_qd_version_router(enable_shell=opts.enable_shell, shell_auth=shell_auth, extra_capabilities=extra_capabilities)

    if opts.qd_routes:
        app.include_router(router, prefix="/api/v1/qd")
        app.include_router(version_router, prefix="/api/qd")
        # The ticket of the shell socket in token mode (the users plugin answers the same path when it is mounted: the route
        # then does not match and the plugin's, mounted later, does)
        app.router.routes.append(create_shell_ticket_route(shell_session_manager, "/api/v1/qd/sessions/ws-ticket"))
        # Restart: GET the status (admin:access), POST restarts (server:restart)
        app.include_router(create_restart_router(restart), prefix="/api/v1/qd/server/restart")
        # System notifications: every signed-in user, each sees those whose permission they hold
        app.include_router(
            create_notifications_router(notifications, lambda request: notification_viewer(get_auth_context(request))),
            prefix="/api/v1/qd/notifications",
        )

        # The copies and the probes (contract 29.1): before the admin plugin's own /status routes; live and ready are public, copies needs admin:access
        app.include_router(
            create_copies_router(copies, lambda: startup["done"], lambda: event_bus.transport_name),
            prefix="/api/v1/qd/status",
        )

        # The event catalog
        app.include_router(
            create_events_router(
                event_catalog, event_bus, custom_event_types, event_socket_manager.get_connections,
                sign_in_required=lambda: _requires_authentication(server_ref[0]) if server_ref else False,
                audit=audit_event, subscribers=event_subscribers, anonymous_admin_allowed=lambda: builder.anonymous_admin_allowed(), copies=copies,
            ),
            prefix="/api/v1/qd/events",
        )
        # The cache: stats and keys need cache:read; values and clearing cache:manage (checked per route)
        app.include_router(create_cache_router(cache, audit=audit_event, copy=instance_id), prefix="/api/v1/qd/cache")

        # Choices for forms, parameters and filters: any signed-in caller; a provider with a permission answers an empty list without it
        def choices_caller(request: Any) -> Any:
            ctx = get_auth_context(request)
            if ctx is None:
                allowed = builder.anonymous_admin_allowed
                return qd_config_context(None, "api", has_permission=lambda p: p not in ANONYMOUS_ADMIN_PERMISSIONS or bool(allowed()))
            user = getattr(ctx, "user", None)
            caller = QdConfigCaller(
                user_id=getattr(user, "id", None), user_name=getattr(user, "name", None), permissions=tuple(getattr(ctx, "permissions", None) or ()),
                groups=tuple(getattr(ctx, "groups", None) or ()), token_id=getattr(ctx, "token_id", None),
            )
            return qd_config_context(caller, "api", has_permission=lambda p: auth_can(ctx, p))

        app.include_router(create_choices_router(lambda: builder.choices, choices_caller), prefix="/api/v1/qd/choices")

        if opts.base_path != "/api/v1/qd":
            app.include_router(router, prefix=opts.base_path)

    mcp_tools = McpToolRegistry(mcp_options)
    # The tool service: what the MCP endpoint and in-process callers (the assistant) list and call; it works with the endpoint off
    # Protected means the users plugin's ``protectServer`` (Node: ``serverAuth.protectServer``): an unprotected server's tools are called with no caller
    qd_tools = QdTools(mcp_tools, lambda: _requires_login(server_ref[0]) if server_ref else False)
    builder.plugin_services.set(QD_TOOLS_SERVICE, qd_tools)
    package_version = _package_version()

    # The shell as tools (one command without a terminal): they exist while the shell is on in users or anonymous mode; the endpoint hides them
    # unless ``mcp.shell`` is set
    shell_runner = QdShellRunner(
        shell_session_manager, lambda: builder.audit_sink,
        lambda: builder.plugin_services.get("server.access") if builder.plugin_services.has("server.access") else None,
    )
    builder.plugin_services.set("shell.runner", shell_runner)
    mcp_tools.add_provider(ShellMcpToolProvider(shell_runner), builtin=True)

    mcp_tools.add_provider(ServerInfoMcpToolProvider(
        package_version,
        registry,
        features=lambda: _mcp_features(mcp_tools, opts),
        shell_enabled=opts.enable_shell,
        # The loaded server plugins plus the installed packages without a status (the list the admin Plugins page shows)
        plugins=lambda: [
            *(s.name for s in builder.server_plugins.states() if s.status == QD_SERVER_PLUGIN_LOADED),
            *(p.id for p in builder.installed_plugins if not p.status),
        ],
    ), builtin=True)

    # The filesystem API and the data explorer: wired at creation, and again once the server plugins installed at
    # runtime are loaded (one of them may set the storage or add sources)
    #: The manager of the stored data explorer sources (made once the connections service exists) and the admin routes that read it.
    source_manager: list[Any] = [None]
    wired: dict[str, Any] = {"fs": None, "fs_limits": None, "fs_service": None, "de_registry": None, "de_executor": None, "de_routed": False, "de_count": 0}

    #: The download tickets of the filesystem API (the sign-in provider attaches how an identity is kept and read again).
    download_tickets = DownloadTickets(cache)

    async def fs_audit(request: Any, event: str, details: str) -> None:
        """One audit entry per change made through the filesystem API (the caller's name, ``anonymous`` on an unprotected server)."""
        sink = builder.audit_sink
        if sink is None:
            return
        from qodalis_server_abstractions.audit import AuditEntry

        auth = get_auth_context(request)
        user = getattr(auth, "user", None)
        actor = getattr(user, "name", None) or "anonymous"
        user_id = getattr(user, "id", None)
        await sink(AuditEntry(event=event, username=actor, actor=actor, details=details, user_id=user_id, actor_id=user_id))

    def fs_storage_name() -> str:
        provider = builder.file_storage_provider
        return "os" if provider is None else str(getattr(provider, "name", None) or type(provider).__name__)

    def wire_filesystem() -> None:
        if wired["fs"] is not None:
            return
        fs_provider: Any = None
        if builder.file_storage_provider is not None:
            fs_provider = builder.file_storage_provider
        elif builder.filesystem_options is not None:
            fs_provider = OsFileStorageProvider(
                OsProviderOptions(
                    allowed_paths=builder.filesystem_options.allowed_paths
                )
            )
        if fs_provider is None:
            return
        # The API and the MCP tools share it: one fs:changed per change.
        fs_provider = EventPublishingFileStorageProvider(fs_provider, event_bus)
        wired["fs"] = fs_provider
        # The flows plugin lists ``filesystem.read`` and ``filesystem.write`` when it is mounted (they go through the same storage)
        if not builder.plugin_services.has("flows.steps:filesystem"):
            from qodalis_server_filesystem.flow_steps import create_filesystem_flow_steps

            builder.plugin_services.set("flows.steps:filesystem", create_filesystem_flow_steps(fs_provider, lambda: wired.get("fs_service")))
        # Read per request: the ``filesystem`` config provider changes the limits at runtime
        wired["fs_limits"] = (
            builder.filesystem_options.api_options() if builder.filesystem_options is not None else FileSystemApiLimits()
        )
        wired["fs_service"] = FileService(fs_provider, wired["fs_limits"])
        # Plugins that link to files (the site plugin's media) call the service in process and register with the usage registry
        if not builder.plugin_services.has("filesystem.files"):
            builder.plugin_services.set("filesystem.files", wired["fs_service"])
        if not builder.plugin_services.has("filesystem.usage"):
            builder.plugin_services.set("filesystem.usage", wired["fs_service"].usage)
        fs_router = create_filesystem_router(
            fs_provider, options=wired["fs_limits"], service=wired["fs_service"], tickets=download_tickets, audit=fs_audit,
        )
        if opts.qd_routes:
            app.include_router(fs_router, prefix="/api/qd/fs")
        mcp_tools.add_provider(FilesystemMcpToolProvider(fs_provider, wired["fs_service"]), builtin=True)

    def shared_data_explorer() -> tuple[Any, Any] | None:
        """The data explorer's registry and executor: one of each for the API, the MCP tools and the plugins'
        ``data-explorer`` service (one rate limiter).  Created once a source is added (or the data-explorer plugin is
        loaded) and brought up to date with the sources added since, so the service sees them before the API is wired."""
        registrations = builder.data_explorer_registrations
        if wired["de_registry"] is None:
            if not builder.data_explorer_enabled:
                return None
            from qodalis_server_data_explorer import DataExplorerExecutor, DataExplorerRegistry
            from qodalis_server_data_explorer.data_explorer_registry import DataExplorerRegistryMeta

            wired["de_registry"] = DataExplorerRegistry()
            wired["de_registry"].schema_cache = cache.namespace("data-explorer", private=True)
            # The audit plugin can be mounted later (mount_plugin): read it per query
            wired["de_executor"] = DataExplorerExecutor(
                wired["de_registry"],
                audit=lambda: _data_explorer_audit_sink(server_ref[0] if server_ref else None),
                # Read per use: the data-explorer plugin may load after the executor exists
                confirmation_secret=lambda: (
                    (builder.plugin_services.get(DATA_EXPLORER_POLICY_SERVICE) or {}).get("confirmation_secret") or None
                ),
            )
        # Sources added later (a plugin loaded at runtime) join the served registry
        from qodalis_server_data_explorer.data_explorer_registry import DataExplorerRegistryMeta

        for reg in registrations[wired["de_count"]:]:
            wired["de_registry"].register(reg.provider, reg.options, DataExplorerRegistryMeta(origin=reg.origin or "code"))
        wired["de_count"] = len(registrations)
        # A plugin marks the sources it registered once its entry returned: the registry may have copied them before
        for reg in registrations:
            if reg.origin and reg.origin != "code":
                wired["de_registry"].set_origin(reg.options.name, reg.origin)
        return wired["de_registry"], wired["de_executor"]

    def wire_data_explorer() -> None:
        shared = shared_data_explorer()
        if shared is None or wired["de_routed"]:
            return
        from qodalis_server_data_explorer import create_data_explorer_router

        data_explorer_registry, data_explorer_executor = shared
        wired["de_routed"] = True
        from qodalis_server_data_explorer import DataExplorerSourcesRouterOptions, create_sources_admin_router

        async def source_audit(request: Any, event: str, details: str) -> None:
            sink = builder.audit_sink
            if sink is not None:
                import time

                from qodalis_server_abstractions.audit import AuditEntry

                actor = getattr(getattr(get_auth_context(request), "user", None), "name", None) or "anonymous"
                await sink(AuditEntry(event=event, username=actor, details=details, actor=actor, timestamp=int(time.time() * 1000)))

        sources_admin = create_sources_admin_router(DataExplorerSourcesRouterOptions(
            manager=lambda: source_manager[0], can=lambda request, permission: connections_can(request, permission), audit=source_audit,
        ))
        # The ``data`` command comes with the data explorer: no setup of its own
        if registry.find_processor("data") is None:
            from qodalis_server_data_explorer.data_command import DataCommandProcessor

            builder.add_processor(DataCommandProcessor(lambda: builder.plugin_services.get(DATA_EXPLORER_FACADE_SERVICE), lambda: source_manager[0]))
        from qodalis_server_data_explorer import SavedQueriesOptions

        saved_queries_options = SavedQueriesOptions(
            store=lambda: builder.plugin_services.get(DATA_EXPLORER_SAVED_QUERIES_SERVICE),
            audit=lambda: _data_explorer_audit_sink(server_ref[0] if server_ref else None),
        )
        data_explorer_router = create_data_explorer_router(
            data_explorer_registry,
            data_explorer_executor,
            caller=lambda request: data_explorer_caller(
                get_auth_context(request), remote_address(request, opts.shell.trust_proxy),
            ),
            # The plugin entry shares the store; it is read per request (the plugin may load after the routes are made).
            # The saved queries' audit entries go through the same sink as the queries'.
            saved_queries=saved_queries_options,
            source_types=lambda: builder.data_explorer_source_types,
            sources_admin=sources_admin,
        )
        if opts.qd_routes:
            app.include_router(data_explorer_router, prefix="/api/qd/data-explorer")
        from .mcp.data_explorer_tools import DataExplorerMcpToolProvider

        mcp_tools.add_provider(
            DataExplorerMcpToolProvider(
                data_explorer_registry,
                data_explorer_executor,
                caller=lambda context: data_explorer_caller(
                    context.auth,
                    remote_address(context.request, opts.shell.trust_proxy) if context.request is not None else None,
                ),
                saved_queries=saved_queries_options,
            ),
            builtin=True,
        )

    # The service exists from the start (a plugin of any load order gets it) and reads the sources when called
    if not builder.plugin_services.has(DATA_EXPLORER_SERVICE):
        try:
            from qodalis_server_data_explorer import DataExplorerService
        except ImportError:  # pragma: no cover - the data explorer package is optional
            pass
        else:
            builder.plugin_services.set(DATA_EXPLORER_SERVICE, DataExplorerService(shared_data_explorer))

    # The operations the ``data`` command calls (the MCP tools hold their own over the same registry and executor); the
    # sources and the saved query store are read when it runs.  It runs as the caller of its request; on a protected
    # server a request without one holds no permission at all.
    if not builder.plugin_services.has(DATA_EXPLORER_FACADE_SERVICE):
        try:
            from qodalis_server_data_explorer import DataExplorerFacade, DataExplorerFacadeOptions, SavedQueriesOptions
        except ImportError:  # pragma: no cover - the data explorer package is optional
            pass
        else:
            def current_data_caller() -> Any:
                auth = command_auth.get()
                caller = data_explorer_caller(auth)
                if auth is None and server_ref and _requires_authentication(server_ref[0]):
                    caller.has_permission = lambda _permission: False
                elif auth is None:
                    # Without sign-in the admin permissions (``data:admin``: the sources commands) are the host's to allow, as for the routes
                    caller.has_permission = anonymous_can
                return caller

            builder.plugin_services.set(DATA_EXPLORER_FACADE_SERVICE, DataExplorerFacade(DataExplorerFacadeOptions(
                registry=lambda: (shared_data_explorer() or (None, None))[0],
                executor=lambda: (shared_data_explorer() or (None, None))[1],
                saved_queries=SavedQueriesOptions(
                    store=lambda: builder.plugin_services.get(DATA_EXPLORER_SAVED_QUERIES_SERVICE),
                    audit=lambda: _data_explorer_audit_sink(server_ref[0] if server_ref else None),
                ),
                current_caller=current_data_caller,
            )))

    wire_filesystem()
    wire_data_explorer()
    fs_provider = wired["fs"]
    fs_limits: FileSystemApiLimits | None = wired["fs_limits"]

    mcp_tools.add_provider(CommandsMcpToolProvider(
        registry, executor,
        # ``config`` is served by the config_* tools, ``data`` by the data_* tools (the command's sub-commands are the same
        # operations) and a command that says ``expose_to_mcp = False`` (the tasks plugin's ``todo``) by its own tools
        skip=lambda root: isinstance(root, CliConfigCommandProcessor) or getattr(root, "expose_to_mcp", True) is False,
    ))
    _register_choice_providers(builder, mcp_tools, cache, event_catalog)
    if opts.qd_routes:
        mcp_tools.add_provider(NotificationsMcpToolProvider(notifications, notification_viewer), builtin=True)
    if mcp_options is not None and opts.qd_routes:
        app.include_router(create_mcp_router(
            mcp_tools,
            mcp_options,
            server_version=package_version,
            allowed_origins=lambda: allowed_origins,
            trust_proxy=lambda: opts.shell.trust_proxy,
            qd_tools=qd_tools,
        ))

    async def websocket_events(websocket: WebSocket, v2: bool = False) -> None:
        # An upgrade that names an origin must come from the server's own or a listed one, with or without sign-in (a client without
        # the header is not a browser): refused before the handshake (HTTP 403)
        origin = websocket.headers.get("origin")
        if origin is not None and not origin_allowed(origin, allowed_origins, websocket.scope, opts.shell.trust_proxy):
            from .services.qd_event_socket_manager import refuse_upgrade

            await refuse_upgrade(websocket, 403, 4403)
            return
        logger.debug("WebSocket connection accepted: events")
        await event_socket_manager.handle_connection(websocket, get_auth_context(websocket), v2=v2)

    async def websocket_events_v2(websocket: WebSocket) -> None:
        await websocket_events(websocket, True)

    async def websocket_logs(websocket: WebSocket) -> None:
        level_filter = websocket.query_params.get("level") or None
        logger.debug("Log WebSocket connection accepted (level=%s)", level_filter or "all")
        await log_socket_manager.handle_connection(websocket, level_filter, get_auth_context(websocket))

    async def websocket_shell(websocket: WebSocket) -> None:
        await shell_session_manager.handle_connection(websocket)

    if opts.qd_routes:
        # The shell is always routed: a disabled shell answers with close 4404 (C5).
        for name, handler in (
            ("events", websocket_events), ("logs", websocket_logs), ("shell", websocket_shell),
        ):
            app.add_api_websocket_route(f"/ws/v1/qd/{name}", handler)
            app.add_api_websocket_route(f"/ws/qd/{name}", handler)
        app.add_api_websocket_route("/ws/v2/qd/events", websocket_events_v2)

    result = QdServerResult(
        app=app,
        registry=registry,
        builder=builder,
        event_socket_manager=event_socket_manager,
        log_socket_manager=log_socket_manager,
        executor=executor,
        options=opts,
        shell_session_manager=shell_session_manager,
        mcp=mcp_tools,
        event_bus=event_bus,
        allowed_origins=allowed_origins,
        cache=cache,
        wanted_cache_backend=wanted_cache_backend,
        event_catalog=event_catalog,
        event_subscribers=event_subscribers,
    )
    result.download_tickets = download_tickets
    result.add_qd_route_prefix(opts.base_path)
    builder.plugin_services.set(SERVER_MOUNTS_SERVICE, ServerMounts(result))
    if opts.qd_routes:
        result.route_permissions.append(
            QdRoutePermission(path="/api/v1/qd/server/restart", read="admin:access", write="server:restart"),
        )
        result.route_permissions.append(QdRoutePermission(path="/api/v1/qd/status/copies", read="admin:access"))
        result.route_permissions.append(QdRoutePermission(path="/api/v1/qd/events", read="events:read"))
        result.route_permissions.append(QdRoutePermission(path="/api/v1/qd/cache", read="cache:read"))
        # The secrets vault: every route needs secrets:read, writing, revealing and the admin routes their own (checked per route)
        result.route_permissions.append(QdRoutePermission(path="/api/v1/qd/secrets", read="secrets:read"))
        # Connections: reads need connections:read, everything else connections:write (the gate); /choices checks its own any-of permissions
        result.route_permissions.append(QdRoutePermission(path="/api/v1/qd/connections", read="connections:read", write="connections:write"))
    result.copies = copies
    server_ref.append(result)
    #: The live values of the settings ``secrets.keepVersions`` and ``secrets.dueSoonDays``.
    secret_settings = SecretSettings(DEFAULT_SECRET_SETTINGS.keep_versions, DEFAULT_SECRET_SETTINGS.due_soon_days)
    _configure_config_providers(
        result, opts, package_version, cors_mode, mcp_options, fs_limits, fs_storage_name(), secret_settings,
    )

    # The Console pages of the APIs the core serves
    if fs_provider is not None:
        page = filesystem_page(opts.console_pages.get("filesystem"))
        if page is not None:
            result.add_console_page(page)
    if builder.data_explorer_enabled:
        page = data_explorer_page(opts.console_pages.get("data-explorer"))
        if page is not None:
            result.add_console_page(page)

    async def after_plugins_loaded() -> None:
        """Wires what the plugins loaded at runtime set on the builder: the filesystem API (with its config provider
        and page) and the data explorer (its new sources).  The stored sources open first, once the provider plugins registered their
        source types (and again after a plugin installed later)."""
        manager = source_manager[0]
        if manager is not None:
            try:
                await manager.start()
            except Exception as err:  # noqa: BLE001
                logging.getLogger("qd.data-explorer").warning(f"the stored data sources were not opened: {err}")
        if not opts.qd_routes:
            return
        before = list(app.router.routes)
        had_fs, had_de = wired["fs"] is not None, wired["de_routed"]
        wire_filesystem()
        wire_data_explorer()
        if not had_fs and wired["fs"] is not None:
            if not builder.config_registry.has("filesystem"):
                roots = builder.filesystem_options.allowed_paths if builder.filesystem_options is not None else None
                builder.add_config_provider(create_filesystem_config_provider(fs_storage_name(), wired["fs_limits"], roots))
            page = filesystem_page(opts.console_pages.get("filesystem"))
            if page is not None:
                result.add_console_page(page)
        if not had_de and wired["de_routed"]:
            page = data_explorer_page(opts.console_pages.get("data-explorer"))
            if page is not None:
                result.add_console_page(page)
        late_routes.extend(r for r in app.router.routes if r not in before)
        _routes_first(app, late_routes)

    late_routes: list[Any] = []

    def mount_late(plugin: Any, source: Optional[str] = None, owner: Optional[str] = None) -> None:
        before = list(app.router.routes)
        result.mount_plugin(plugin, source, owner)
        late_routes.extend(r for r in app.router.routes if r not in before)

    #: The vault's API options, once it started (the command is registered before the settings store settles).
    secrets_api: list[Optional[QdSecretsApiOptions]] = [None]

    def secrets_can(request: Any, permission: str) -> bool:
        ctx = get_auth_context(request)
        if ctx is not None:
            return auth_can(ctx, permission)
        return anonymous_can(permission)

    #: The connections API's options, once the service started (the command is registered before the settings store settles).
    connections_api: list[Optional[QdConnectionsApiOptions]] = [None]

    def connections_can(request: Any, permission: str) -> bool:
        ctx = get_auth_context(request)
        if ctx is not None:
            return auth_can(ctx, permission)
        return anonymous_can(permission)

    async def core_stores_settled() -> None:
        """The vault starts once the default settings store has settled: its records sit in that store when it is shared (database, Redis), else in a JSON
        file; a host passes its own store."""
        secret_options = opts.secrets or {}
        registry = builder.config_registry
        shared_store = registry.has_default_store and getattr(registry.default_store, "source", None) == "database"
        file = secret_options.get("file") or os.environ.get("QD_SECRETS_FILE", "").strip() or os.path.join(resolve_data_dir(opts.data_dir), "secrets.json")
        store = secret_options.get("store") or (
            ConfigStoreSecretStore(registry.default_store) if shared_store else JsonFileSecretStore(file, logging.getLogger("qd.secrets"))
        )
        # Run-time use is counted in memory and flushed every minute and at stop
        usage = SecretUsageStore(file=os.path.join(resolve_data_dir(opts.data_dir), "secrets-usage.json"))
        usage.load()
        restart.on_shutdown("secrets-usage", usage.stop)
        secrets = QdSecrets(
            store=store, keys=secret_keys, logger=logging.getLogger("qd.secrets"),
            keep_versions=lambda: secret_settings.keep_versions, due_soon_days=lambda: secret_settings.due_soon_days, usage=usage,
            environment=secret_environment, environments=lambda: parse_known_environments(secret_settings.environments),
            # The key file is created on the first write, never before, and only where this copy alone uses it
            generate_key=None if store.shared else (lambda: generate_secret_key(resolve_data_dir(opts.data_dir))),
            redact=register_secret_redaction,
            publish=lambda name, change, kind=None: _keep(asyncio.ensure_future(_publish_secret_change(name, change, kind))),
        )

        async def _publish_secret_change(name: str, change: str, kind: str | None = None) -> None:
            try:
                await event_bus.publish(QD_SECRETS_CHANGED_EVENT, {"name": name, "change": change, **({"kind": kind} if kind else {}), "origin": instance_id})
            except Exception:  # noqa: BLE001 - a lost event is caught by the periodic refresh of a shared store
                pass

        await secrets.start()

        async def another_copy_changed(event: Any) -> None:
            data = event.data or {}
            if data.get("origin") != instance_id:
                try:
                    # A mount was created, changed or removed by another copy: read the mounts again; else the vault
                    if data.get("kind") == "mount" and builder.secret_mounts is not None:
                        await builder.secret_mounts.reload()
                    else:
                        await secrets.refresh()
                except Exception:  # noqa: BLE001
                    pass

        # Another copy changed a secret: read the store again (a lost event is caught by the periodic refresh of a shared store)
        event_bus.subscribe(QD_SECRETS_CHANGED_EVENT, another_copy_changed, QdEventSubscribeOptions(title="Reads the secrets vault again after another copy changed it", system=True))
        restart.on_shutdown("secrets", secrets.stop)

        async def _publish_expiring(event: dict[str, Any]) -> None:
            try:
                await event_bus.system_view("core").publish(SECRET_EXPIRING_EVENT, dict(event))
            except Exception:  # noqa: BLE001 - a lost event is sent again at the next change of state
                pass

        def _health_failing(message: str) -> None:
            # The entry exists only while a secret is expired or overdue
            builder.service_health.register(SECRET_EXPIRY_HEALTH_ID, "Secrets")
            builder.service_health.report_failure(SECRET_EXPIRY_HEALTH_ID, message)

        # The expiry check: at start and every hour (a notification and an event for each change of state, one health entry)
        expiry = SecretExpiryMonitor(
            secrets=secrets, notifications=builder.notifications, publish=lambda event: _keep(asyncio.ensure_future(_publish_expiring(event))),
            health_ok=lambda: builder.service_health.unregister(SECRET_EXPIRY_HEALTH_ID), health_failing=_health_failing,
        )
        expiry.start()
        check_queued = [False]

        def _check_soon(name: str, change: str) -> None:
            # A change of a secret (a new date, a rotation, a delete) is seen at once, not at the next hour
            if check_queued[0]:
                return
            check_queued[0] = True

            def run() -> None:
                check_queued[0] = False
                expiry.check()

            asyncio.get_running_loop().call_soon(run)

        secrets.on_change(_check_soon)
        restart.on_shutdown("secrets-expiry", expiry.stop)
        builder.set_secrets(secrets)
        builder.plugin_services.set(QD_SECRETS_SERVICE, secrets)
        # ``{{ secrets.NAME }}`` in flows resolves from the vault after the host's map and QD_FLOW_SECRET_<NAME> (unless a host set the service)
        if not builder.plugin_services.has("flows.secrets"):
            builder.plugin_services.set("flows.secrets", _FlowSecrets(secrets))

        def _secret_use(caller: Any, name: str) -> bool:
            """Whether the person who saves a flow or a job may use the secret it reads (the rules of the vault in their own view).  Judged by the rules whether or
            not the secret exists (the folders above a missing name speak for it), so no answer tells a missing name from a hidden one.  Only what is no vault path
            (an environment record never resolves; a host's own source) is decided by the reference alone."""
            name = name.split("#")[0]
            if "@" in name or not is_valid_secret_name(name):
                return True
            can = getattr(caller, "can", None)
            person = SecretPerson(
                admin=bool(can("secrets:admin")) if callable(can) else False, user_id=getattr(caller, "user_id", None), user_name=getattr(caller, "user_name", None),
                groups=list(getattr(caller, "groups", None) or []) or None, token_id=getattr(caller, "token_id", None),
            )
            return secrets.permit(name, person, "use").allowed

        builder.plugin_services.set("flows.secretUse", _secret_use)

        # Secret settings: stored providers keep them in the vault as references (those registered before the vault get the resolver now)
        builder.config_registry.set_secret_resolver(create_config_secret_resolver(secrets))
        secrets.add_usage_provider(lambda name: settings_using(builder.config_registry, name))
        secrets.add_rename_rewriter(settings_rename_rewriter(builder.config_registry))

        # External backends: mounts attach them to folders of the vault; what they hold is in memory only
        mount_store = secret_options.get("mount_store") or (
            ConfigStoreSecretMountStore(registry.default_store) if shared_store
            else JsonFileSecretMountStore(os.path.join(resolve_data_dir(opts.data_dir), "secret-mounts.json"), logging.getLogger("qd.secrets"))
        )

        async def _publish_mount_change(id_: str, change: str) -> None:
            try:
                await event_bus.publish(QD_SECRETS_CHANGED_EVENT, {"name": id_, "change": "deleted" if change == "deleted" else "set", "kind": "mount", "origin": instance_id})
            except Exception:  # noqa: BLE001
                pass

        def _mount_state(info: dict[str, Any], previous: str | None) -> None:
            health_id = f"secrets-mount:{info['id']}"
            key = f"secret.mount:{info['id']}"
            if info["state"] in ("ok", "pending"):
                builder.service_health.unregister(health_id)
                builder.notifications.resolve(key)
                return
            builder.service_health.register(health_id, f"Secrets mount {info['id']}")
            last_error = info.get("lastError")
            builder.service_health.report_failure(
                health_id,
                f"the backend cannot be reached: serving the last values read{f' ({last_error})' if last_error else ''}" if info["state"] == "stale" else (last_error or "the backend cannot be reached"),
            )
            if previous != info["state"]:
                is_error = info["state"] == "error"
                builder.notifications.notify({
                    "key": key, "kind": "secret", "severity": "error" if is_error else "warning",
                    "title": "A secrets mount cannot be read" if is_error else "A secrets mount cannot be reached",
                    "message": (f"The mount {info['id']} ({info['path']}) holds nothing: {last_error or 'its backend did not answer'}." if is_error
                                else f"The mount {info['id']} ({info['path']}) serves the values it read last, until they are too old."),
                    "link": "/system/secrets", "requiredPermission": "secrets:admin", "data": {"mount": info["id"], "state": info["state"]},
                })

        mounts = SecretMounts(
            secrets=secrets, store=mount_store, backends=lambda: list(builder.secret_backends.values()), logger=logging.getLogger("qd.secrets"),
            timeout_ms=secret_options.get("mount_timeout_ms") or None,
            publish=lambda id_, change: _keep(asyncio.ensure_future(_publish_mount_change(id_, change))), on_state=_mount_state,
        )
        await mounts.start()
        restart.on_shutdown("secret-mounts", mounts.stop)
        builder.set_secret_mounts(mounts)
        builder.plugin_services.set(QD_SECRET_MOUNTS_SERVICE, mounts)

        def caller_person(request: Any = None) -> SecretPerson:
            """Who the rules of the vault judge: the signed-in person (or the token's owner) of the request, or of the command being run, and whether they hold ``secrets:admin``."""
            ctx = get_auth_context(request) if request is not None else command_auth.get()
            if ctx is None:
                return SecretPerson(admin=anonymous_can("secrets:admin"))
            user = getattr(ctx, "user", None)
            groups = getattr(ctx, "groups", None)
            return SecretPerson(
                admin=auth_can(ctx, "secrets:admin"), user_id=getattr(user, "id", None), user_name=getattr(user, "name", None),
                groups=list(groups) if groups else None, token_id=getattr(ctx, "token_id", None),
            )

        async def subject_labels(kind: str, ids: list[str]) -> dict[str, str]:
            provider = {"user": "users", "plugin": "plugins", "flow": "flows", "token": "tokens", "group": "groups"}.get(kind)
            out: dict[str, str] = {}
            if provider is None:
                return out
            for c in await builder.choices.lookup(provider):
                if c.label and c.value in ids:
                    out[c.value] = c.label
            return out

        async def audit(entry: Any) -> None:
            sink = builder.audit_sink
            if sink is not None:
                await sink(entry)

        async def _secret_audit_entries(name: str) -> list[Any]:
            reader = builder.audit_reader
            if reader is None:
                return []
            from qodalis_server_abstractions.audit import AuditQueryOptions

            # The filter goes to the store (``q``), a bounded page at a time: never the whole log
            out: list[Any] = []
            for offset in range(0, 2000, 200):
                chunk = list(await reader(AuditQueryOptions(q=name, limit=200, offset=offset)))
                out.extend(chunk)
                if len(chunk) < 200:
                    break
            return out

        secrets_api[0] = QdSecretsApiOptions(
            secrets=secrets, mounts=mounts, mount_test_rate_limit=secret_options.get("mount_test_rate_limit"),
            backend="file" if isinstance(store, JsonFileSecretStore) else "settings-store" if isinstance(store, ConfigStoreSecretStore) else "custom",
            # The settings (and later the connections) that refer to a secret are added with ``secrets.add_usage_provider``
            used_by=secrets.usages, audit=audit, can=secrets_can, anonymous_can=anonymous_can,
            plain_text_settings=lambda: find_plain_text_settings(builder.config_registry),
            migrate=lambda: migrate_plain_text_settings(builder.config_registry, secrets),
            reveal_rate_limit=secret_options.get("reveal_rate_limit"), input_dir=os.path.join(resolve_data_dir(opts.data_dir), "secrets-input"),
            audit_entries=_secret_audit_entries, caller_person=caller_person, subject_labels=subject_labels,
            environment=secret_environment,
        )
        if opts.qd_routes:
            before = list(app.router.routes)
            app.include_router(create_secrets_router(secrets_api[0]), prefix="/api/v1/qd/secrets")
            late_routes.extend(r for r in app.router.routes if r not in before)
            _routes_first(app, late_routes)

        # Connections: on the same settled store, after the vault (secret fields are its managed secrets)
        connection_options = opts.connections or {}
        connection_store = connection_options.get("store") or (
            ConfigStoreConnectionStore(registry.default_store) if shared_store else JsonFileConnectionStore(
                connection_options.get("file") or os.environ.get("QD_CONNECTIONS_FILE", "").strip()
                or os.path.join(resolve_data_dir(opts.data_dir), "connections.json"), logging.getLogger("qd.connections"))
        )

        async def _publish_connection_change(name: str, change: str) -> None:
            try:
                await event_bus.publish(QD_CONNECTIONS_CHANGED_EVENT, {"name": name, "change": change, "origin": instance_id})
            except Exception:  # noqa: BLE001 - a lost event is caught by the periodic refresh of a shared store
                pass

        connections = QdConnections(
            store=connection_store, secrets=secrets, logger=logging.getLogger("qd.connections"), data_dir=resolve_data_dir(opts.data_dir),
            test_timeout_ms=connection_options.get("test_timeout_ms") or None,
            publish=lambda name, change: _keep(asyncio.ensure_future(_publish_connection_change(name, change))),
        )
        await connections.start()

        async def connections_changed_elsewhere(event: Any) -> None:
            if (event.data or {}).get("origin") != instance_id:
                try:
                    await connections.refresh()
                except Exception:  # noqa: BLE001
                    pass

        event_bus.subscribe(
            QD_CONNECTIONS_CHANGED_EVENT, connections_changed_elsewhere,
            QdEventSubscribeOptions(title="Reads the connections again after another copy changed them", system=True),
        )
        restart.on_shutdown("connections", connections.stop)
        builder.set_connections(connections)
        for code_set in result.code_database_sets[:]:
            code_set.announce_to(connections)
        result.code_database_sets.clear()
        builder.plugin_services.set(QD_CONNECTIONS_SERVICE, connections)
        builder.connection_hook = create_connection_hook(connections)
        connections.add_usage_provider(lambda name: settings_using_connection(builder.config_registry, connections, name))
        secrets.add_usage_provider(lambda name: connections.secret_usage(name))
        secrets.add_rename_rewriter(_connections_rewriter(connections))

        async def connection_audit(entry: Any) -> None:
            sink = builder.audit_sink
            if sink is not None:
                await sink(entry)

        connections_api[0] = QdConnectionsApiOptions(
            connections=connections, audit=connection_audit, can=connections_can, anonymous_can=anonymous_can, person_of=caller_person,
            rate_limit=connection_options.get("rate_limit") or None,
        )
        if opts.qd_routes:
            before_connections = list(app.router.routes)
            app.include_router(create_connections_router(connections_api[0]), prefix="/api/v1/qd/connections")
            late_routes.extend(r for r in app.router.routes if r not in before_connections)
            _routes_first(app, late_routes)

        # Data explorer sources made at run time: records name a connection, the provider plugins' source types open them
        try:
            from qodalis_server_data_explorer import ConfigStoreDataExplorerSourceStore, DataExplorerSourceManager, JsonFileDataExplorerSourceStore
            from qodalis_server_abstractions.data_explorer_sources import DATA_EXPLORER_SOURCES_SERVICE
        except ImportError:  # pragma: no cover - the data explorer package is optional
            return
        source_options = opts.data_explorer_sources or {}
        source_store = source_options.get("store") or (
            ConfigStoreDataExplorerSourceStore(registry.default_store) if shared_store else JsonFileDataExplorerSourceStore(
                source_options.get("file") or os.path.join(resolve_data_dir(opts.data_dir), "data-explorer", "sources.json"),
                logging.getLogger("qd.data-explorer"))
        )

        def source_registry() -> Any:
            builder.enable_data_explorer()
            shared = shared_data_explorer()
            return shared[0]

        def cancel_running(source: str) -> None:
            executor = wired["de_executor"]
            if executor is not None:
                executor.running.cancel_source(source)

        manager = DataExplorerSourceManager(
            registry=source_registry, store=source_store, connections=connections, types=lambda: builder.data_explorer_source_types,
            policy=lambda: builder.plugin_services.get(DATA_EXPLORER_POLICY_SERVICE), cancel_running=cancel_running, logger=logging.getLogger("qd.data-explorer"),
        )
        source_manager[0] = manager
        restart.on_shutdown("data-explorer sources", manager.stop)
        builder.plugin_services.set(DATA_EXPLORER_SOURCES_SERVICE, manager)

        def data_source_choices(request: Any) -> list[QdConfigChoice]:
            """The sources a person may pick (for a setting, a flow step or a report): those of the explorer the caller may query or manage."""
            caller = request.caller
            if caller is not None and not (caller.has_permission("data:admin") or caller.has_permission("data:query")):
                return []
            return [
                QdConfigChoice(value=s.name, description=s.description or None, badge=s.type or None, disabled=True if s.state == "error" else None)
                for s in manager.list()["items"]
            ]

        builder.choices.add("data-sources", data_source_choices)

    builder.server_plugins.attach(QdServerPluginsHost(core_stores_settled=core_stores_settled, 
        builder=builder, config=builder.config, event_bus=event_bus, restart=restart,
        mount=mount_late, after_load=after_plugins_loaded,
        # Plugins that failed to load or need configuration, once this start loaded them
        on_ready=lambda states: sync_plugin_notifications(notifications, states), deployment_id=deployment_id, cache=cache,
        cache_backend=wanted_cache_backend, event_subscribers=event_subscribers,
    ))

    if opts.qd_routes and result.registry.find_processor("secrets") is None:
        builder.add_processor(CliSecretsCommandProcessor(lambda: secrets_api[0]))
    if opts.qd_routes and result.registry.find_processor("connections") is None:
        builder.add_processor(CliConnectionsCommandProcessor(lambda: connections_api[0]))
    if opts.qd_routes and result.registry.find_processor("notifications") is None:
        builder.add_processor(CliNotificationsCommandProcessor(
            notifications, lambda: notification_viewer(command_auth.get()),
        ))
    if opts.qd_routes and result.registry.find_processor("events") is None:
        if registry.find_processor("cache") is None:
            builder.add_processor(CliCacheCommandProcessor(cache, lambda details: audit_event("cache.clear", f"{(getattr(get_qd_caller(), 'user_name', None) or 'anonymous')}: {details}")))
        builder.add_processor(CliEventsCommandProcessor(event_catalog, lambda: event_bus, custom_event_types, event_socket_manager.get_connections,
                                                  lambda: event_socket_manager._revalidate, event_subscribers,
                                                  lambda event, details: audit_event(event, f"{(getattr(get_qd_caller(), 'user_name', None) or 'anonymous')}: {details}"),
                                                  lambda: builder.anonymous_admin_allowed(), lambda: copies))
    if opts.qd_routes and result.registry.find_processor("attention") is None:
        builder.add_processor(CliAttentionCommandProcessor(builder.attention))
    # The server's own sources: the security warning, restart required (now and on every change)
    sync_anonymous_admin_notification(notifications, bool(opts.allow_anonymous_admin))
    sync_restart_notification(notifications, restart.pending())
    event_bus.subscribe(
        QD_SERVER_RESTART_REQUIRED_EVENT, lambda _event: sync_restart_notification(notifications, restart.pending()),
        QdEventSubscribeOptions(title="Shows or clears the restart notice", system=True),
    )
    return result


def _register_choice_providers(builder: QdBuilder, mcp_tools: McpToolRegistry, cache: Any, event_catalog: Any) -> None:
    """The lists settings pick from, the core's (plugins add theirs with ``add_choice_provider``)."""

    def permissions(request: Any) -> list[QdConfigChoice]:
        caller = request.caller
        return [
            QdConfigChoice(value=p.name, description=p.description, group=p.group)
            for p in builder.permissions.all() if caller is None or caller.has_permission(p.name)
        ]

    async def mcp_tool_names(request: Any) -> list[QdConfigChoice]:
        tools = await mcp_tools.tools(McpCallContext(), apply_read_only=False)
        return [QdConfigChoice(value=t.name, description=t.description or None) for t in tools.values()]

    async def cache_namespaces(request: Any) -> list[QdConfigChoice]:
        return [QdConfigChoice(value=n.name) for n in (await cache.statistics()).namespaces]

    def time_zones(request: Any) -> list[QdConfigChoice]:
        import zoneinfo

        names = sorted(zoneinfo.available_timezones())
        # ``UTC`` is not always in the runtime's list
        return [QdConfigChoice(value=name) for name in (names if "UTC" in names else ["UTC", *names])]

    def event_types(request: Any) -> list[QdConfigChoice]:
        """The event types a trigger, a publish step or a subscriber names: the catalog and the custom types, but not the internal ones; a type only holders
        of its permission see is left out for the rest."""
        caller = request.caller
        out = []
        for e in event_catalog.all():
            if e.audience == "internal":
                continue
            if isinstance(e.audience, dict) and e.audience.get("permission") and caller is not None and not caller.has_permission(e.audience["permission"]):
                continue
            out.append(QdConfigChoice(value=e.type, group=e.source, **({"description": e.description} if e.description else {}), **({"badge": "custom"} if e.custom else {})))
        return out

    async def shared_secrets(request: Any) -> list[QdConfigChoice]:
        secrets = builder.secrets
        if secrets is None or (request.caller is not None and not request.caller.has_permission("secrets:read")):
            return []
        # Only what the caller may read (the rules of the vault); a caller with no identity (no sign-in) sees all
        context = request.caller
        if context is not None:
            who = getattr(context, "caller", None)
            person = SecretPerson(
                admin=context.has_permission("secrets:admin"), user_id=getattr(who, "user_id", None), user_name=getattr(who, "user_name", None),
                groups=list(getattr(who, "groups", ()) or ()) or None, token_id=getattr(who, "token_id", None),
            )
        else:
            person = SecretPerson(admin=True)
        listed = await secrets.for_caller(person).list(QdSecretFilter(owner=None, managed=False))
        return [
            QdConfigChoice(value=s.name, description=s.description or None, **({} if s.readable else {"disabled": True, "badge": "unreadable"}))
            for s in listed["items"]
        ]

    builder.choices.add("permissions", permissions)
    builder.choices.add("mcp-tools", mcp_tool_names)
    builder.choices.add("cache-namespaces", cache_namespaces)
    builder.choices.add("time-zones", time_zones)
    builder.choices.add("event-types", event_types)
    builder.choices.add("secrets", shared_secrets)

    def plugin_choices(request: Any) -> list[QdConfigChoice]:
        """The plugins a secret rule can name (the subject ``plugin:<id>``): the server plugins by name, and the installed packages."""
        seen: dict[str, QdConfigChoice] = {}
        for state in builder.server_plugins.states():
            seen[state.name] = QdConfigChoice(value=state.name, description=getattr(state, "package", None))
        for p in builder.installed_plugins:
            if p.id not in seen:
                seen[p.id] = QdConfigChoice(value=p.id, label=p.name, **({"description": p.description} if getattr(p, "description", None) else {}))
        return sorted(seen.values(), key=lambda c: c.value)

    builder.choices.add("plugins", plugin_choices, {"permission": ["secrets:read", "secrets:admin", "config:read"]})

    def connection_choices(request: Any) -> list[QdConfigChoice]:
        """The connections a ``connection`` setting or a picker offers: the params ``kind`` and ``types`` (comma separated) narrow the list."""
        connections = builder.connections
        if connections is None:
            return []
        params = request.params or {}
        caller = request.caller
        # Any one of connections:read, config:read or data:admin sees them all; a caller who may run SQL (databases:query) sees the SQL ones (kind=sql)
        sees = caller is None or any(caller.has_permission(p) for p in ("connections:read", "config:read", "data:admin")) or (
            params.get("kind") == "sql" and caller.has_permission("databases:query"))
        if not sees:
            return []
        types = [t.strip() for t in (params.get("types") or "").split(",") if t.strip()]
        titles = {t.id: t.title for t in connections.types()}
        # ``none=<label>`` (the ``connection.noneLabel`` of the setting, ``true`` for "None"): the value ``none`` of a ``connection`` setting, first in the list
        none = [] if params.get("none") is None else [QdConfigChoice(
            value="none", label=params["none"] if params["none"] and params["none"] != "true" else "None", description="No connection", group="none")]
        return none + [
            QdConfigChoice(
                value=c.name, label=c.name, group=c.kind, description=" · ".join(x for x in (titles.get(c.type, c.type), c.description) if x),
                **({"badge": "default"} if c.is_default else {}),
            )
            for c in connections.list(kind=params.get("kind") or None)["items"] if not types or c.type in types
        ]

    builder.choices.add("connections", connection_choices)


def _connections_rewriter(connections: Any) -> Any:
    async def rewrite(renames: Any) -> dict[str, Any]:
        return {"kind": "connections", **(await connections.rewrite_secret_refs(renames))}

    return rewrite


def _routes_first(app: FastAPI, routes: list[Any]) -> None:
    """Moves the routes of plugins loaded at runtime ahead of a host's catch-all added before them."""
    if not routes:
        return
    current = app.router.routes
    current[:] = [r for r in current if r in routes] + [r for r in current if r not in routes]


def data_explorer_caller(auth: Any, remote: str | None = None) -> Any:
    """The data explorer's caller for a server auth context (``None`` without
    an auth provider: the source's permission options are then not enforced)."""
    try:
        from qodalis_server_abstractions import DataExplorerCaller
    except ImportError:  # pragma: no cover - older abstractions package
        from types import SimpleNamespace as DataExplorerCaller  # type: ignore[assignment]

    user = getattr(auth, "user", None)
    return DataExplorerCaller(
        user_id=getattr(auth, "user_id", None) or getattr(user, "id", None),
        user_name=getattr(auth, "user_name", None) or getattr(user, "name", None),
        remote_address=remote,
        has_permission=(lambda p: auth_can(auth, p)) if auth is not None else None,
        token_id=getattr(getattr(auth, "api_token", None), "id", None),
    )


def _data_explorer_audit_sink(server: Any) -> Any:
    """Writes data explorer audit entries to the server's audit log (the
    audit plugin, mounted by the users plugin), or ``None`` without one."""
    plugin = getattr(server, "_qd_audit_plugin", None) if server is not None else None
    if plugin is None:
        return None

    async def sink(entry: Any) -> None:
        from qodalis_server_abstractions.audit import AuditEntry

        await plugin.log(AuditEntry(
            event=entry.event,
            username=entry.user_name,
            details=str(entry.metadata.get("source") or entry.metadata.get("name") or ""),
            actor=entry.user_name,
            metadata=with_tool_origin(entry.metadata),
            user_id=entry.user_id or None,
            actor_id=entry.user_id or None,
        ))

    return sink


def _package_version() -> str:
    """Installed ``qodalis-server`` version (MCP ``serverInfo``)."""
    from .version import server_version

    return server_version()


def _mcp_features(tools: McpToolRegistry, opts: QdServerOptions) -> list[str]:
    """Enabled server features, as reported by the ``server_info`` tool."""
    features = [
        name for p in tools.providers
        if isinstance(name := getattr(p, "name", None), str) and name != "server"
    ]
    if opts.enable_shell:
        features.append("shell")
    if tools.enabled:
        features.append("mcp")
    return features


def _configure_cors(app: FastAPI, opts: QdServerOptions, allowed_origins: list[str]) -> str:
    """CORS is off unless origins are configured (or ``cors=True``); ``*``
    is never combined with credentials.  Returns the mode the ``cors`` config
    provider shows: ``disabled`` (``cors=False``), ``custom`` (``cors_origins``,
    fixed), ``permissive`` (``cors=True`` without origins: any origin) or
    ``origins`` (the live allowed origins, changeable at runtime)."""
    if opts.cors is False:
        return "disabled"
    if opts.cors_origins is not None:
        origins = list(opts.cors_origins) or ["*"]
        if opts.cors is None and not opts.cors_origins:
            return "disabled"
        app.add_middleware(LiveCorsMiddleware, origins=lambda: origins)
        return "custom"
    forced = opts.cors is True
    # While origins are allowed (the list changes at runtime); cors=True without any allows every origin
    app.add_middleware(
        LiveCorsMiddleware,
        origins=lambda: list(allowed_origins) if allowed_origins else (["*"] if forced else None),
    )
    return "permissive" if forced and not allowed_origins else "origins"


def _configure_config_providers(
    result: QdServerResult,
    opts: QdServerOptions,
    version: str,
    cors_mode: str,
    mcp_options: QdMcpOptions | None,
    fs_limits: FileSystemApiLimits | None,
    fs_storage_name: str,
    secret_settings: SecretSettings,
) -> None:
    """The built-in config providers (a provider the host registered under the
    same id wins), the audit sink and event bus, the ``config`` command and
    the ``config_*`` MCP tools."""
    builder = result.builder
    config_options = opts.config or QdServerConfigOptions()

    def add_builtin(provider: Any) -> None:
        if not builder.config_registry.has(provider.id):
            builder.add_config_provider(provider)

    def host_options() -> list[QdHostOption]:
        shell = result.shell_session_manager
        return [
            QdHostOption("basePath", opts.base_path, "Base path", "Base path of the CLI routes"),
            QdHostOption("cliRoutes", opts.qd_routes, "CLI routes", "The CLI's routes and sockets are served"),
            QdHostOption("enableShell", opts.enable_shell, "Shell", "Interactive shell sessions are accepted"),
            QdHostOption(
                "shellAuth", str(getattr(shell, "access_mode", None) or "none"),
                "Shell access", "How shell sessions are authorized",
            ),
            QdHostOption(
                "trustProxy", int(opts.shell.trust_proxy),
                "Trusted proxy hops", "Reverse proxies trusted for the client address",
            ),
            QdHostOption(
                "maxTableRows", opts.max_table_rows, "Table rows", "Rows a table returns without paging (0: no limit)",
            ),
            QdHostOption(
                "externalAuthentication", opts.external_authentication,
                "External authentication", "The host application authenticates requests",
            ),
            QdHostOption(
                "protected", _requires_authentication(result),
                "Protected", "An auth provider protects every route",
            ),
        ]

    add_builtin(QdServerConfigProvider(version))
    add_builtin(QdHostConfigProvider(host_options, config_options.environment))
    add_builtin(create_cors_config_provider(result.allowed_origins, cors_mode))
    add_builtin(create_secrets_config_provider(secret_settings))
    add_builtin(create_mcp_config_provider(mcp_options, MCP_PATH))
    if opts.qd_routes and fs_limits is not None:
        roots = builder.filesystem_options.allowed_paths if builder.filesystem_options is not None else None
        add_builtin(create_filesystem_config_provider(fs_storage_name, fs_limits, roots))
    add_builtin(create_custom_config_provider())
    # The server's audit log (the audit plugin, mounted by the users plugin), unless set_config_audit_store set one
    builder.attach_config_audit(lambda: _audit_log_sink(result), lambda: _audit_log_reader(result))
    builder.config.attach(event_bus=lambda: result.event_bus)
    builder.config_registry.start()
    if opts.qd_routes and config_options.command is not False and result.registry.find_processor("config") is None:
        builder.add_processor(CliConfigCommandProcessor(builder.config))
    result.mcp.add_provider(ConfigMcpToolProvider(builder.config), builtin=True)


def _requires_authentication(result: QdServerResult) -> bool:
    check = getattr(result.event_socket_manager, "_requires_authentication", None)
    return bool(check()) if callable(check) else False


def _requires_login(result: QdServerResult) -> bool:
    """True when every route and socket needs a sign-in (``protectServer`` of the users plugin), unlike ``_requires_authentication``, which a users plugin turns on even when it protects nothing (scoped events)."""
    check = getattr(result.event_socket_manager, "_requires_login", None)
    return bool(check()) if callable(check) else False


def _audit_log_reader(server: Any) -> Any:
    """Reads the server's audit log (the one the Audit page lists), or ``None`` without one."""
    plugin = getattr(server, "_qd_audit_plugin", None)
    getter = getattr(getattr(plugin, "store", None), "get_entries", None)
    return getter if callable(getter) else None


def _audit_log_sink(server: Any) -> Any:
    """Writes config changes to the server's audit log, or ``None`` without one."""
    plugin = getattr(server, "_qd_audit_plugin", None)
    if plugin is None:
        return None
    return plugin.log
