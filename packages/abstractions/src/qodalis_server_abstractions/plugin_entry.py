"""Server plugins installed at runtime (from the marketplace): the entry point a plugin package declares and the context
the server hands it.  The same contract on every platform: Node (``qodalis.entry`` exporting ``createPlugin(context)``),
Python (entry point group ``qodalis_server.plugins``) and .NET (``[assembly: QdPlugin]``).

A Python package declares it in its ``pyproject.toml``::

    [project.entry-points."qodalis_server.plugins"]
    weather = "qodalis_server_weather.plugin:create_plugin"

and the function takes a :class:`QdPluginContext` (sync or async)::

    async def create_plugin(context):
        settings = await context.settings(title="Weather", settings=[
            QdConfigSettingDefinition(key="defaultLocation", type="string", default="London"),
        ])
        return WeatherModule(default_location=lambda: settings.value("settings", "defaultLocation"))

It returns a plugin result the server mounts (anything with ``prefix`` and ``router``, like the official plugins'
builders give), a module (``name`` and ``processors``), or ``None`` when it registered everything on the builder.

The same entry serves a plugin added in code: ``builder.add_plugin(entry, options)`` calls ``create_plugin`` with
``context.options`` (the code's values: the defaults of its settings, origin ``code``; a saved setting overrides
them) and ``context.source`` ``code``.  Both install paths show the same settings on the Console's Config page.
The entry module names its plugin (``plugin = QdPluginEntryInfo(id="weather", package="qodalis-server-plugin-
weather")``) and may set ``order`` (:data:`QD_PLUGIN_LOAD_ORDER`) to load before or after the others.

A plugin whose required settings (``required=True``) have no value returns
``context.needs_configuration(provider.missing_required())``: it registers nothing, its state is
``needs-configuration``, and it runs once they are saved and the server restarts.

The entry's ``plugin`` declares its dependencies on other plugins (``requires``, ``optional``,
``requires_capability``, ``provides``; see :mod:`.plugin_dependencies`): they load first, and without them the plugin
is ``needs-dependencies`` (it registers nothing).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable, Optional, Protocol

#: The entry point group of server plugins installed at runtime.
QD_SERVER_PLUGIN_ENTRY_GROUP = "qodalis_server.plugins"
#: The kind of a server plugin in the marketplace.
QD_SERVER_PLUGIN_KIND = "server"
#: Where a server keeps its runtime-installed plugins, below its data directory.
QD_SERVER_PLUGINS_DIR = "server-plugins"
#: The list of installed plugins in that directory.
QD_SERVER_PLUGINS_FILE = "installed.json"
#: The permission to install, update and remove server plugins.
QD_PLUGINS_INSTALL_PERMISSION = "plugins:install"

#: The states of a server plugin after startup.
QD_SERVER_PLUGIN_LOADED = "loaded"
QD_SERVER_PLUGIN_FAILED = "failed"
QD_SERVER_PLUGIN_SKIPPED = "skipped"
QD_SERVER_PLUGIN_NEEDS_CONFIGURATION = "needs-configuration"
#: A plugin it requires is missing, incompatible or did not load: it registered nothing.
QD_SERVER_PLUGIN_NEEDS_DEPENDENCIES = "needs-dependencies"


class QD_PLUGIN_LOAD_ORDER:  # noqa: N801 - a constant namespace, as on Node and .NET
    """When an entry loads (its module's ``order``, lower first; code-added and installed plugins sorted together,
    code first on a tie): ``AUTH`` (the sign-in: users; its stores at ``AUTH - 5``), ``CONFIG_STORE`` (config stores:
    the server's default store is replaced and the providers already using it move to the new one), ``CORE`` (the
    databases, the data explorer before its sources), ``DEFAULT``, ``SOURCE`` (data explorer sources)."""

    AUTH = 10
    CONFIG_STORE = 20
    CORE = 30
    DEFAULT = 50
    SOURCE = 70


@dataclass
class QdPluginEntryInfo:
    """The plugin an entry belongs to (``plugin = QdPluginEntryInfo(...)`` in the entry's module), for
    ``builder.add_plugin`` (the marketplace's record says it for an installed one), with its dependencies on other
    plugins (``requires={"users": "before:*"}``; a field here wins over the installed record's)."""

    #: The marketplace entry's id (``users``): the default id of its settings provider.
    id: str
    #: The PyPI distribution.
    package: str
    version: Optional[str] = None
    title: Optional[str] = None
    icon: Optional[str] = None
    description: Optional[str] = None
    #: The plugins it needs: ``{"contacts": ">=1.2", "users": "before:*"}`` (or ``{"range": "*", "order":
    #: "before"}``); it does not load without them.
    requires: Optional[dict[str, Any]] = None
    #: The plugins it uses when present (loaded first); never blocks.
    optional: Optional[dict[str, str]] = None
    #: Capabilities it needs (``requiresCapability`` in JSON): any plugin that ``provides`` one.
    requires_capability: Optional[list[str]] = None
    #: Capabilities it provides (its own id always).
    provides: Optional[list[str]] = None
    #: What it does beyond its server (``QD_PLUGIN_CAPABILITIES``: ``site-blocks``, ``visitor-scripts``, ``public-routes``, ``outbound-http``), shown to the
    #: administrator before the install; the host refuses what a plugin uses without declaring it.  An unknown value is ignored.
    capabilities: Optional[list[str]] = None


@dataclass
class QdPluginInfo:
    """A plugin as ``context.plugin(id)`` describes it."""

    id: str
    status: str
    version: Optional[str] = None


class IQdPluginServices(Protocol):
    """What plugins share with each other: the users plugin (``users``), the public API, ..."""

    def get(self, name: str) -> Any: ...

    def set(self, name: str, value: Any) -> None: ...

    def has(self, name: str) -> bool: ...

    def names(self, prefix: str = "") -> list[str]:
        """The names of the shared services that start with ``prefix``."""
        ...


class QdPluginNeedsConfiguration(Exception):
    """Raised by an entry instead of returning ``context.needs_configuration(missing)``: the same state."""

    def __init__(self, missing: list[str] | str, message: Optional[str] = None) -> None:
        self.missing = [missing] if isinstance(missing, str) else list(missing)
        super().__init__(message or f"needs configuration: {', '.join(self.missing)}")


@dataclass
class QdPluginContext:
    """What the server hands a plugin's ``create_plugin``."""

    #: The marketplace entry's id (``weather``).
    plugin_id: str
    #: The PyPI distribution (``qodalis-server-plugin-weather``).
    package_name: str
    #: The installed version.
    version: str
    #: The server's builder (``QdBuilder``): ``add_module``, ``add_processor``, ``add_config_provider``,
    #: ``set_file_storage_provider``, ``add_data_explorer_provider``, ...
    builder: Any
    #: The server's configuration service.
    config: Any
    #: Logs under ``qd.plugin.<id>``.
    logger: Any
    #: A directory of the plugin's own (``<data dir>/plugin-data/<id>``), created; kept across updates.
    data_dir: str
    #: The server's data directory (``./qd-data`` by default).
    server_data_dir: str
    #: The server's event bus.
    event_bus: Any
    #: The server's restart service.
    restart: Any
    #: ``await context.settings(title=..., settings=[...] | sections=[...], id=..., description=..., store=...)``:
    #: registers the plugin's settings as a ``QdStoredConfigProvider`` (default id: the plugin's id, one section
    #: ``settings``) and returns it once its stored values are loaded: read them with ``provider.value(section, key)``.
    #: A setting whose key is in ``options`` takes that value as its default (origin ``code``).  While the server
    #: keeps its settings in memory, a plugin's are kept in ``<data dir>/plugin-settings.json`` (they must survive the
    #: restart they wait for); a store the host set wins.
    settings: Callable[..., Awaitable[Any]]
    #: ``return context.needs_configuration(provider.missing_required())``: marks the plugin ``needs-configuration``
    #: with the settings it still needs (``section.key``, or a reason); what it returns is not registered.
    needs_configuration: Callable[[Any], None] = lambda missing: None
    #: The options the host added the plugin with (``builder.add_plugin(entry, options)``; empty from the
    #: marketplace).  Values that are not settings (a pool, a store, a function) are read from here directly.
    options: dict[str, Any] = field(default_factory=dict)
    #: ``marketplace`` or ``code``.
    source: str = "marketplace"
    #: What plugins share (``IQdPluginServices``).
    services: Any = None
    #: The plugins' settings file (``<data dir>/plugin-settings.json``, a ``JsonFileConfigStore``): for settings that
    #: must not live in the server's config store (the config-redis plugin's own URL).
    settings_file: Any = None
    #: The server's notifications (``IQdNotifications``): ``notify({"key", "kind", "severity", "title", "message"})``
    #: tells the Console's users, ``resolve(key)`` removes it once the condition ended.  ``None`` on servers before it.
    notifications: Any = None
    #: The secrets vault scoped to this plugin (``IQdSecrets``): it reads the shared secrets and its own and writes its own only.
    #: ``None`` for a plugin that loads before the settings store settled (load order 20 and earlier) and on servers before it.
    secrets: Any = None
    #: The connections (:class:`QdPluginConnections`): ``resolve(name)``, ``get``, ``default_of(kind)`` and ``for_setting(key)`` for the plugin's own
    #: ``connection`` settings.  ``None`` for a plugin that loads before the settings store settled (load order 20 and earlier) and on servers before it.
    connections: Any = None
    #: ``context.provide(name, value)``: shares a service (``services.set``) remembering this plugin as its provider:
    #: a warning is logged when another plugin replaces it.  By convention a capability's name is the name of the
    #: service its provider shares.  ``None`` on servers before it.
    provide: Optional[Callable[[str, Any], None]] = None
    #: ``context.plugin(id)``: a plugin or host package of this start (:class:`QdPluginInfo`: ``id``, ``version``,
    #: ``status``), ``None`` when there is none or it has not been attempted yet (it loads later): how a plugin checks
    #: an optional dependency (``(context.plugin("search") or ...).status == "loaded"``).  ``None`` on servers before it.
    plugin: Optional[Callable[[str], Optional[QdPluginInfo]]] = None
    #: ``await context.audit(entry)``: records an action in the server's audit log (the users plugin's, or the store
    #: the host set).  ``entry`` is an :class:`AuditEntry` or a mapping of its fields (``event``, ``username``,
    #: ``actor``, ``target``, ``details``, ``properties``, ...; ``timestamp`` defaults to now).  A no-op when the server
    #: has no audit log; never raises.
    audit: Callable[[Any], Awaitable[None]] = None  # type: ignore[assignment]
    #: The deployment this server belongs to (``QD_DEPLOYMENT_ID``): plugins that share a broker or a Redis between deployments (events-rabbitmq,
    #: cache-redis) name their exchange and key prefix with it.  Empty without one.
    deployment_id: str = ""
    #: The cache backend the server was asked for (option ``cache={"backend": ...}`` or ``QD_CACHE_BACKEND``): ``memory``, ``redis``, ``hybrid`` or empty.
    cache_backend: str = ""
    #: A handle on the subscribers registry (``GET /events/subscribers``), stamped with this plugin's source: ``register(group, provider)`` tells the
    #: server what the plugin's catch-all event groups do.  A plugin that returns a result with ``set_event_subscribers`` gets the same handle when the
    #: server mounts it.  ``None`` on servers before it.
    event_subscribers: Any = None
    #: ``outbox(database)``: the event outbox of a database (databases plugin) as this plugin's handle: every event it enqueues is stamped with the plugin's own id.
    outbox: Any = None
    #: The server's cache, already the namespace of this plugin's id (contract section 11); ``None`` on servers before it.
    cache: Any = None

    def __post_init__(self) -> None:
        if self.audit is None:
            async def _no_audit(entry: Any) -> None:
                return None

            self.audit = _no_audit


#: ``create_plugin(context)``: sync or async, returns a plugin result, a module or ``None``.
QdPluginEntry = Callable[[QdPluginContext], Any]


@dataclass
class QdServerPluginState:
    """A plugin the server tried to load at startup: ``loaded``, ``failed``, ``skipped``, ``needs-configuration``
    (``error`` why, ``missing`` the required settings without a value) or ``needs-dependencies`` (a plugin it requires
    is missing, incompatible or did not load: ``dependencies``)."""

    name: str
    package: str
    version: str
    status: str
    error: Optional[str] = None
    #: ``marketplace`` or ``code``.
    source: str = "marketplace"
    #: ``needs-configuration``: the settings it needs (``section.key``) or the reason.
    missing: Optional[list[str]] = None
    #: The id of its settings provider, when it registered one.
    settings: Optional[str] = None
    #: Its load order (its own: the effective order only drives the loading).
    order: int = 50
    #: Its dependencies on other plugins as declared (normalized: ``before:<range>``); ``None`` when none.
    requires: Optional[dict[str, str]] = None
    optional: Optional[dict[str, str]] = None
    #: ``requiresCapability`` in JSON.
    requires_capability: Optional[list[str]] = None
    provides: Optional[list[str]] = None
    #: What it declared it does beyond its server (``QD_PLUGIN_CAPABILITIES``).
    capabilities: Optional[list[str]] = None
    #: Its declared dependencies and how each is doing (dicts with the JSON keys; ``needs-dependencies``: some are
    #: not ``ok``).
    dependencies: Optional[list[dict[str, Any]]] = None
    #: Ids of the plugins of this start that hard-require it.
    dependents: Optional[list[str]] = None

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "name": self.name, "package": self.package, "version": self.version, "status": self.status,
            "source": self.source, "order": self.order,
        }
        if self.error:
            out["error"] = self.error
        if self.missing:
            out["missing"] = list(self.missing)
        if self.settings:
            out["settings"] = self.settings
        if self.requires:
            out["requires"] = dict(self.requires)
        if self.optional:
            out["optional"] = dict(self.optional)
        if self.requires_capability:
            out["requiresCapability"] = list(self.requires_capability)
        if self.provides:
            out["provides"] = list(self.provides)
        if self.capabilities:
            out["capabilities"] = list(self.capabilities)
        if self.dependencies:
            out["dependencies"] = [dict(d) for d in self.dependencies]
        if self.dependents:
            out["dependents"] = list(self.dependents)
        return out


__all__ = [
    "QD_PLUGINS_INSTALL_PERMISSION",
    "QD_PLUGIN_LOAD_ORDER",
    "QD_SERVER_PLUGINS_DIR",
    "QD_SERVER_PLUGINS_FILE",
    "QD_SERVER_PLUGIN_ENTRY_GROUP",
    "QD_SERVER_PLUGIN_FAILED",
    "QD_SERVER_PLUGIN_KIND",
    "QD_SERVER_PLUGIN_LOADED",
    "QD_SERVER_PLUGIN_NEEDS_CONFIGURATION",
    "QD_SERVER_PLUGIN_NEEDS_DEPENDENCIES",
    "QD_SERVER_PLUGIN_SKIPPED",
    "QdPluginContext",
    "QdPluginEntry",
    "QdPluginEntryInfo",
    "QdPluginInfo",
    "QdPluginNeedsConfiguration",
    "QdServerPluginState",
    "IQdPluginServices",
]
