from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any, Callable, Iterable, Mapping, Optional

from qodalis_cli_server_abstractions import (
    DataExplorerProviderOptions,
    IDataExplorerProvider,
)

from ..abstractions import ICliCommandProcessor, ICliModule
from ..filesystem import FileSystemOptions
from ..models.cli_console_extension import CliConsoleExtension
from ..models.cli_installed_plugin import (
    CORE_DISTRIBUTION,
    CliInstalledPlugin,
    distribution_of,
)
from ..permissions import (
    CORE_PERMISSIONS,
    CliPermission,
    CliPermissionCatalog,
    CliPermissionSurface,
)
from ..config.cli_config_registry import CliConfigRegistry
from ..config.cli_config_choices import CliConfigChoices
from ..config.cli_config_service import CliConfigService
from ..health_recovery import RECOVERY_PING_SECONDS, RecoveryPing
from ..restart.cli_server_restart import CliServerRestart
from qodalis_cli_server_abstractions import CliAppInfo, CliAttentionService, CliServiceHealth
from ..server_health import ServicesAttentionProvider
from ..notifications.cli_notification_service import CliNotificationService
from ..server_plugins.cli_server_plugins import CliServerPlugins, resolve_data_dir
from ..services.cli_command_registry import CliCommandRegistry

if TYPE_CHECKING:
    from qodalis_cli_filesystem import IFileStorageProvider


class _DataExplorerRegistration:
    """Internal holder for a provider + options pair."""

    __slots__ = ("provider", "options", "origin")

    def __init__(
        self,
        provider: IDataExplorerProvider,
        options: DataExplorerProviderOptions,
    ) -> None:
        self.provider = provider
        self.options = options
        #: Where the source comes from: ``code`` (default), or ``plugin`` when a plugin registered it from its own settings.
        self.origin: str | None = options.origin


def _permission_name(entry: Any) -> Any:
    return entry.get("name") if isinstance(entry, Mapping) else getattr(entry, "name", None)


#: The service the data explorer plugin's entry sets: rules every source added after it follows.
DATA_EXPLORER_POLICY_SERVICE = "data-explorer.policy"

#: The service the server shares the data explorer's operations as (the ``data`` command and the MCP tools call them).
DATA_EXPLORER_FACADE_SERVICE = "data-explorer.facade"

#: The service the data explorer plugin's entry shares the saved query store as (absent when saved queries are off).
DATA_EXPLORER_SAVED_QUERIES_SERVICE = "data-explorer.saved-queries"


def apply_data_explorer_policy(options: Any, policy: Any) -> Any:
    """A source's options under the data explorer's rules (``{force_read_only, max_rows, rate_limit}``)."""
    if not isinstance(policy, dict):
        return options
    from dataclasses import replace as _replace

    changes: dict[str, Any] = {}
    if policy.get("force_read_only"):
        changes["read_only"] = True
    max_rows = policy.get("max_rows")
    if isinstance(max_rows, int) and max_rows > 0:
        changes["max_rows"] = min(options.max_rows or max_rows, max_rows)
    if policy.get("rate_limit") is not None and getattr(options, "rate_limit", None) is None:
        changes["rate_limit"] = policy["rate_limit"]
    return _replace(options, **changes) if changes else options


#: The tasks the builder started and nothing else holds.
_BACKGROUND: set[Any] = set()


class CliBuilder:
    """Fluent builder for registering command processors, modules, and services."""

    def __init__(self, registry: CliCommandRegistry) -> None:
        self._registry = registry
        self._modules: list[ICliModule] = []
        self._filesystem_options: FileSystemOptions | None = None
        self._file_storage_provider: IFileStorageProvider | None = None
        self._data_explorer_registrations: list[_DataExplorerRegistration] = []
        self._data_explorer_source_types: list[Any] = []
        self._data_explorer_forced = False
        self._installed_plugins: list[CliInstalledPlugin] = []
        self._console_extensions: list[CliConsoleExtension] = []
        self.add_installed_plugin(CORE_DISTRIBUTION)
        self._permissions = CliPermissionCatalog()
        self._permissions.add(CORE_PERMISSIONS, "cli")
        #: The config providers and the store of their writable settings (see :meth:`add_config_provider`).
        self.config_registry = CliConfigRegistry()
        self._config_audit_store: Any = None
        self._config_audit: Any = None
        self._config_audit_read: Any = None
        #: The server's configuration (``GET/PATCH /api/v1/qcli/config``, the
        #: ``config`` command, the ``config_*`` MCP tools): providers filtered
        #: by permission, secrets masked, changes validated, audited
        #: (``config.update``) and published (``config:changed``).
        #: Restarting the server (``/api/v1/qcli/server/restart``, ``admin restart``) and the changes waiting for
        #: it: plugins mark theirs with ``restart.mark_required(id, source, description)``; the config service
        #: marks the settings with ``requires_restart``.
        self.restart = CliServerRestart()
        #: The server's system notifications (``GET /api/v1/qcli/notifications``, the Console's bell, the
        #: ``notifications`` command): ``notify({"key", "kind", "severity", "title", "message", "link"?,
        #: "requiredPermission"?, "data"?})`` adds or updates the notification of a key, ``resolve(key)`` removes it once
        #: the condition ended.  Kept in ``<data_dir>/notifications.json``.
        self.notifications = CliNotificationService()
        self._secrets: Any = None
        self._connections: Any = None
        self._pending_connections: list[Callable[[Any], None]] = []
        #: The external secret backends plugins (or the host) registered: HashiCorp Vault, AWS Secrets Manager, ... (``add_secret_backend``).
        self.secret_backends: dict[str, Any] = {}
        self._secret_mounts: Any = None
        self._pending_mounts: list[Callable[[Any], None]] = []
        #: The host application's name, version and build time (``GET /status`` ``app``): set from
        #: ``CliServerOptions.app`` and the ``QCLI_APP_VERSION`` / ``QCLI_APP_BUILT_AT`` environment.
        self.app_info = CliAppInfo.resolve()
        #: The outside services the host depends on (``GET /api/v1/qcli/status/services``): ``register(id, name)``,
        #: ``report_ok(id)``, ``report_failure(id, error)``.
        self.service_health = CliServiceHealth()
        #: This copy's id (``create_cli_server`` sets it: the ``instance_id`` option, ``QCLI_INSTANCE_ID``, else a UUID made at start).
        self.instance_id = ""
        #: Reads a settings section again on ``config:changed`` from another copy (set by ``create_cli_server``; the admin plugin uses it for
        #: its own providers, contract 35.2).
        self.config_reloader: Any = None
        #: What needs attention (``GET /api/v1/qcli/attention``, the ``attention`` command): ``register(provider)``.
        #: The failing outside services are a built-in contributor; the jobs plugin adds its failing jobs.
        self.attention = CliAttentionService()
        self.attention.register(ServicesAttentionProvider(self.service_health))
        self._server_plugins: Any = CliServerPlugins(resolve_data_dir(), False)
        #: Whether callers who are not signed in may install, update and remove plugins and change settings (the
        #: ``config`` command, ``config_set``, ``admin plugins install``, ``admin console install``): false by
        #: default; ``create_cli_server`` sets it to ``allow_anonymous_admin`` or a protected server.
        self.anonymous_admin_allowed: Callable[[], bool] = lambda: False
        #: The choice providers of the settings (``choices={"provider": id}``; ``GET /api/v1/qcli/config/choices/{id}``): the core's and the
        #: ones added with :meth:`add_choice_provider`.
        self.choices = CliConfigChoices()
        #: The connections service's part of the ``connection`` setting type (existence and kind checks, ``resolved``); the core sets it once the
        #: connections service exists.  Until then a ``connection`` setting is checked for syntax only.
        self.connection_hook: Any = None
        self.config = CliConfigService(
            self.config_registry, audit=self._config_audit_sink, restart=lambda: self.restart,
            choices=lambda: self.choices, connections=lambda: self.connection_hook,
            anonymous_writes=lambda: self.anonymous_admin_allowed(),
            instance_id=lambda: self.instance_id or None,
            on_store_unavailable=lambda message: self.config_store_failing(message),
        )
        #: Seconds between the pings of an unreachable settings store (contract 40).
        self.config_recovery_seconds: float = RECOVERY_PING_SECONDS
        self._config_recovery: Optional[RecoveryPing] = None

    def config_store_failing(self, message: str) -> None:
        """A settings store did not answer (contract 40): the ``config`` entry fails (when it is listed) and, when a store can be pinged, every store that can is pinged every
        ``config_recovery_seconds`` until all answer; then the entry is ``ok`` again."""
        self.service_health.report_failure("config", message)
        if not any(callable(getattr(store, "ping", None)) for store in self.config_registry.stores):
            return
        if self._config_recovery is None:
            async def ping_all() -> None:
                for store in self.config_registry.stores:
                    ping = getattr(store, "ping", None)
                    if callable(ping):
                        await ping()

            self._config_recovery = RecoveryPing(ping_all, lambda: self.service_health.report_ok("config"), lambda: self.config_recovery_seconds)
        self._config_recovery.start()

    def stop_config_recovery(self) -> None:
        """Ends the recovery pings (the server stops)."""
        if self._config_recovery is not None:
            self._config_recovery.stop()

    def add_permissions(
        self,
        entries: Iterable[CliPermission | Mapping[str, Any]],
        *,
        surface: CliPermissionSurface = "host",
    ) -> CliBuilder:
        """Declare permissions tokens can be given (``CliPermission`` or
        plain dicts with ``name``, ``description`` and ``group``).

        The host declares its own routes' permissions (``surface="host"``,
        the default), which ``host`` tokens may hold; plugins declare theirs
        with ``surface="cli"``.  Raises ``ValueError`` (``invalid permission
        entry: <name>`` / ``permission already registered: <name>``).
        """
        self._permissions.add(entries, surface)
        return self

    @property
    def permissions(self) -> CliPermissionCatalog:
        """The permission catalog: core's permissions, then plugins', then
        the host's."""
        return self._permissions

    def add_installed_plugin(
        self,
        plugin: str | object,
        *,
        name: str | None = None,
        description: str | None = None,
        icon: str | None = None,
    ) -> CliBuilder:
        """List a server plugin package among the installed plugins (once,
        in the order added), shown on the Qodalis Console's plugins page.

        ``plugin`` is a distribution name (``qodalis-cli-server-plugin-users``)
        or an object (module, class or instance) of the package.  The built-in
        plugins list themselves when added or mounted; call it from a plugin of
        your own.  The host application's own code (no distribution) is never
        listed.  The icon defaults to the ``__plugin_icon__`` of the package's
        top-level ``__init__.py``.
        """
        if isinstance(plugin, CliInstalledPlugin):
            if not any(p.id == plugin.id for p in self._installed_plugins):
                self._installed_plugins.append(plugin)
            return self
        distribution = plugin if isinstance(plugin, str) else distribution_of(plugin)
        if not distribution or any(p.id == distribution for p in self._installed_plugins):
            return self
        self._installed_plugins.append(
            CliInstalledPlugin.from_distribution(
                distribution, name=name, description=description, icon=icon
            )
        )
        return self

    def remove_installed_plugin(self, plugin_id: str) -> bool:
        """Remove a package from the installed plugins (a runtime plugin that failed to load); ``False`` when it is
        not listed."""
        for i, p in enumerate(self._installed_plugins):
            if p.id == plugin_id:
                del self._installed_plugins[i]
                return True
        return False

    @property
    def server_plugins(self) -> Any:
        """The plugins installed at runtime from the marketplace (``<data dir>/server-plugins``): their installed list,
        where they are kept, and what this process loaded (``CliServerOptions(data_dir=..., server_plugins=...)``)."""
        return self._server_plugins

    def add_plugin(self, entry: Any, options: dict[str, Any] | None = None) -> CliBuilder:
        """Adds a server plugin in code through its entry (the module of its ``create_plugin(context)``, or the
        function): it loads at the app's startup in its declared order, its settings on the Console as when installed
        from there, ``options`` as their defaults (origin ``code``; saved settings override them).  Options that are
        not settings (a pool, a store, a function) reach the plugin as ``context.options``::

            from qodalis_cli_weather import plugin as weather
            builder.add_plugin(weather, {"defaultLocation": "Paris"})
        """
        self._server_plugins.add(entry, options)
        return self

    @property
    def plugin_services(self) -> Any:
        """What plugins share with each other (``context.services``): the users plugin, ..."""
        return self._server_plugins.services

    def update_installed_plugin(self, plugin_id: str, **changes: Any) -> bool:
        """Changes fields of a listed plugin (``status``, ``missing``, ``settings``); false when it is not listed."""
        from dataclasses import replace as _replace

        for i, p in enumerate(self._installed_plugins):
            if p.id == plugin_id:
                self._installed_plugins[i] = _replace(p, **changes)
                return True
        return False

    @property
    def secrets(self) -> Any:
        """The secrets vault, unscoped (the host and the core use it; a plugin gets ``context.secrets``, scoped to it).
        ``None`` before the settings store has settled (the plugins of load order 20 are done)."""
        return self._secrets

    def set_secrets(self, secrets: Any) -> CliBuilder:
        """Set by the server when the vault started."""
        self._secrets = secrets
        return self

    @property
    def secret_mounts(self) -> Any:
        """The mounts of the vault (spec 1b.8), once the settings store has settled."""
        return self._secret_mounts

    def set_secret_mounts(self, mounts: Any) -> CliBuilder:
        """Set by the server when the vault's mounts service started; applies the mounts declared before."""
        self._secret_mounts = mounts
        pending, self._pending_mounts = self._pending_mounts, []
        for apply in pending:
            try:
                apply(mounts)
            except Exception as exc:  # noqa: BLE001 - one refused declaration does not stop the others
                logging.getLogger("qcli.secrets").warning("a mount declaration was refused: %s", exc)
        return self

    def add_secret_backend(self, backend: Any) -> CliBuilder:
        """Registers a kind of external vault a mount can attach (``id`` is what a mount names as its ``backend``); mounts that waited for it read now.
        Raises when the id is taken."""
        if not getattr(backend, "id", None) or not callable(getattr(backend, "connect", None)):
            raise ValueError("a secret backend needs an id and a connect function")
        if backend.id in self.secret_backends:
            raise ValueError(f"secret backend already registered: {backend.id}")
        self.secret_backends[backend.id] = backend
        if self._secret_mounts is not None:
            self._schedule(self._secret_mounts.backends_changed())
        return self

    def add_secret_mount(self, id: str, options: Mapping[str, Any]) -> CliBuilder:  # noqa: A002
        """Declares a mount in code (or, with ``origin: "plugin"``, for a plugin): listed read-only, kept in memory, never stored.  Its credentials are text or
        ``{"secretRef": name}``.  ``options``: ``path``, ``backend``, ``settings``, ``description``, ``refreshSeconds``, ``maxStaleSeconds``, ``readOnly``, ``origin``."""
        rest = {k: v for k, v in options.items() if k not in ("id", "deferFirstRefresh", "origin")}
        origin = options.get("origin") or "code"

        def apply(mounts: Any) -> None:
            mounts.register_external({"id": id, "origin": origin, **rest})

        if self._secret_mounts is not None:
            apply(self._secret_mounts)
        else:
            self._pending_mounts.append(apply)
        return self

    @staticmethod
    def _schedule(awaitable: Any) -> None:
        import asyncio

        async def quiet() -> None:
            try:
                await awaitable
            except Exception:  # noqa: BLE001
                pass

        try:
            task = asyncio.get_running_loop().create_task(quiet())
        except RuntimeError:
            awaitable.close()
            return
        _BACKGROUND.add(task)
        task.add_done_callback(_BACKGROUND.discard)

    @property
    def connections(self) -> Any:
        """The connections service (types, stored and declared connections, defaults).  ``None`` before the settings store has settled; what
        ``add_connection_type``, ``add_connection_tester`` and ``add_connection`` were given until then is applied when it starts."""
        return self._connections

    def set_connections(self, connections: Any) -> CliBuilder:
        """Set by the server when the connections service started; applies what was registered before."""
        self._connections = connections
        pending, self._pending_connections = self._pending_connections, []
        for apply in pending:
            try:
                apply(connections)
            except Exception as exc:  # noqa: BLE001 - one refused registration does not stop the others
                logging.getLogger("qcli.connections").warning("a connection registration was refused: %s", exc)
        return self

    def _with_connections(self, apply: Callable[[Any], None]) -> None:
        if self._connections is not None:
            apply(self._connections)
        else:
            self._pending_connections.append(apply)

    def add_connection_type(self, descriptor: Any) -> CliBuilder:
        """Adds a connection type (a form and a way to build the driver's connection string); the kind may be a new string."""
        self._with_connections(lambda c: c.add_type(descriptor))
        return self

    def add_connection_tester(self, type: str, tester: Any) -> CliBuilder:  # noqa: A002
        """Registers what tries a connection of the type; without one the core only checks that the host answers."""
        self._with_connections(lambda c: c.add_tester(type, tester))
        return self

    def add_connection(
        self, name: str, type: str, kind: Optional[str] = None, settings: Optional[dict[str, Any]] = None,  # noqa: A002
        description: Optional[str] = None, default: bool = False, opaque: bool = False,
    ) -> CliBuilder:
        """Declares a connection in code (origin ``code``: listed, read-only, kept in memory).  ``default=True`` fixes the default of its kind.  The kind
        comes from the type; an ``opaque`` connection (a live object, no fields) may name one."""

        def apply(c: Any) -> None:
            found = next((t.kind for t in c.types() if t.id == type), None)
            resolved = kind or found or ("sql" if opaque else None)
            if not resolved:
                raise ValueError(f"connection {name}: unknown type {type}")
            c.register_external(name, type, resolved, "code", opaque=opaque, settings=settings, default=default, description=description)

        self._with_connections(apply)
        return self

    def use_server_plugins(self, server_plugins: Any) -> CliBuilder:
        """Set by ``create_cli_server`` from its ``data_dir`` and ``server_plugins`` options."""
        self._server_plugins = server_plugins
        return self

    def add_console_extension(self, extension: CliConsoleExtension | Mapping[str, Any]) -> CliBuilder:
        """Add a page to the Qodalis Console: the Console lists it in its
        navigation and loads ``entry`` (an ES module the plugin serves) when it
        is opened.  Served by the admin plugin at
        ``GET /api/v1/qcli/console/extensions`` (and the old
        ``/api/v1/qcli/dashboard/extensions``), in registration order.
        Raises ``ValueError`` (``invalid Console extension: <reason>`` /
        ``Console extension already registered: <id>``).

        Example::

            builder.add_console_extension(CliConsoleExtension(
                id="billing", title="Billing", icon="💳", group="data",
                permission="billing:read", entry="/billing/admin/extension.js",
                styles=("/billing/admin/extension.css",),
            ))
        """
        valid = CliConsoleExtension.of(extension).validated()
        if any(e.id == valid.id for e in self._console_extensions):
            raise ValueError(f"Console extension already registered: {valid.id}")
        self._console_extensions.append(valid)
        return self

    def remove_console_extension(self, extension_id: str) -> bool:
        """Remove a Console extension at runtime (the admin plugin's
        marketplace plugins); ``GET /api/v1/qcli/console/extensions`` reads
        the list on every request.  ``False`` when no extension has that id."""
        for i, e in enumerate(self._console_extensions):
            if e.id == extension_id:
                del self._console_extensions[i]
                return True
        return False

    @property
    def console_extensions(self) -> list[CliConsoleExtension]:
        """The Console extensions registered so far, in registration order."""
        return list(self._console_extensions)

    def add_dashboard_extension(self, extension: CliConsoleExtension | Mapping[str, Any]) -> CliBuilder:
        """Deprecated: use :meth:`add_console_extension` (the admin UI became the Qodalis Console)."""
        return self.add_console_extension(extension)

    def remove_dashboard_extension(self, extension_id: str) -> bool:
        """Deprecated: use :meth:`remove_console_extension`."""
        return self.remove_console_extension(extension_id)

    @property
    def dashboard_extensions(self) -> list[CliConsoleExtension]:
        """Deprecated: use :attr:`console_extensions`."""
        return self.console_extensions

    @property
    def installed_plugins(self) -> list[CliInstalledPlugin]:
        """The server plugin packages installed so far, in the order added."""
        return list(self._installed_plugins)

    def add_processor(self, processor: ICliCommandProcessor) -> CliBuilder:
        """Register a single command processor.

        Args:
            processor: The processor to register.

        Returns:
            This builder for chaining.
        """
        self._registry.register(processor)
        return self

    def add_module(self, module: ICliModule) -> CliBuilder:
        """Register a module and all of its processors.

        Args:
            module: The module whose processors will be registered.

        Returns:
            This builder for chaining.
        """
        self._modules.append(module)
        self.add_installed_plugin(module)
        for processor in module.processors:
            self._registry.register(processor, module.name)
        permissions = list(getattr(module, "permissions", None) or [])
        if permissions:
            # A name already in the catalog (the host's, or the module added twice) stays as registered
            known = {p.name.lower() for p in self._permissions.all()}
            fresh = [p for p in permissions if not isinstance(_permission_name(p), str) or _permission_name(p).lower() not in known]
            if fresh:
                self.add_permissions(fresh, surface="cli")
        for provider in getattr(module, "config_providers", None) or []:
            self.add_config_provider(provider)
        return self

    def add_config_provider(self, provider: Any) -> CliBuilder:
        """Register a config provider: its sections are listed by ``GET
        /api/v1/qcli/config`` and the ``config`` command; a provider that also
        implements ``ICliConfigWriter`` can be changed.  A
        ``CliStoredConfigProvider`` keeps its changes in a config store (see
        :meth:`set_config_store`).  Raises ``ValueError``: ``config provider already registered: <id>``.

        Example::

            builder.add_config_provider(CliStoredConfigProvider(
                id="billing", title="Billing",
                sections=[CliConfigSectionDefinition(id="invoices", settings=[
                    CliConfigSettingDefinition(key="dueDays", type="number", default=30,
                                               validation=CliConfigValidation(min=1)),
                ])],
            ))
        """
        self.config_registry.add(provider)
        return self

    def add_choice_provider(self, id: str, provider: Any, options: Any = None) -> CliBuilder:  # noqa: A002
        """Registers a choice provider: the options a setting with ``choices={"provider": id}`` picks its value from
        (``GET /api/v1/qcli/choices/{id}``, also ``/config/choices/{id}``); ``provider(request)`` (sync or async) returns :class:`CliConfigChoice` items or
        mappings for ``request.caller``.  With ``options`` ``{"permission": str | list[str]}`` a caller without it gets an empty list.  Raises ``ValueError``
        when the id is invalid or taken (unless ``options`` has ``"replace": True``)."""
        self.choices.add(id, provider, options)
        return self

    @property
    def config_providers(self) -> list[Any]:
        """The registered config providers, sorted by ``order``, then id."""
        return self.config_registry.providers

    def set_config_store(self, store: Any, provider_id: str | None = None) -> CliBuilder:
        """Keep writable settings in ``store``: a ``JsonFileConfigStore`` (a
        file, or a section of the app's settings file), the databases
        plugin's ``CliDatabaseConfigStore``, the config-redis plugin's
        ``CliRedisConfigStore``, ...

        - Without ``provider_id``: the default store, for every provider
          without a store of its own (in memory, lost on restart, unless
          set).  Set it in ``configure``, before the server is created.
        - With ``provider_id``: the store of that provider only, winning over
          its own store.  Set it before the provider is registered (in
          ``configure`` for plugins mounted later); raises after.

        Example::

            builder.set_config_store(JsonFileConfigStore("config.json"))
            builder.set_config_store(CliRedisConfigStore(url=os.environ["REDIS_URL"]), "jobs")
        """
        self.config_registry.set_store(store, provider_id)
        return self

    def replace_config_store(self, store: Any) -> CliBuilder:
        """Replaces the default config store after the server was created (a config store plugin loaded at startup,
        e.g. config-redis): the providers using the default store move to ``store``."""
        self.config_registry.replace_default_store(store)
        return self

    def set_config_audit_store(self, store: Any) -> CliBuilder:
        """Write config changes (``config.update``) to this audit log
        (``IAuditStore``).  By default they go to the server's audit log (the
        audit plugin, mounted by the users plugin), when there is one."""
        self._config_audit_store = store
        return self

    def attach_config_audit(self, audit: Any, read: Any = None) -> None:
        """Used by ``create_cli_server``: the default audit sink (a function returning one or ``None``) and the reader of the server's own log."""
        self._config_audit = audit
        self._config_audit_read = read

    @property
    def audit_reader(self) -> Any:
        """Reads the audit entries of the store set with :meth:`set_config_audit_store`, else of the server's audit log (the audit plugin's, the one the Audit
        page lists); an async function taking an ``AuditQueryOptions``, newest first; ``None`` when there is neither or it cannot be read."""
        store = self._config_audit_store
        if store is not None:
            getter = getattr(store, "get_entries", None)
            return getter if callable(getter) else None
        return self._config_audit_read() if self._config_audit_read is not None else None

    @property
    def audit_sink(self) -> Any:
        """Where the server's own changes are audited (``config.update``, the
        admin plugin's ``console.plugin.*``): the store set with
        :meth:`set_config_audit_store`, else the server's audit log; ``None``
        when there is neither.  An async function taking an ``AuditEntry``."""
        return self._config_audit_sink()

    def _config_audit_sink(self) -> Any:
        if self._config_audit_store is not None:
            return self._config_audit_store.log
        return self._config_audit() if self._config_audit is not None else None

    @property
    def modules(self) -> list[ICliModule]:
        """Return a copy of all registered modules."""
        return list(self._modules)

    @property
    def processors(self) -> list[ICliCommandProcessor]:
        """Every registered command processor (modules' and those added on
        their own), as the command registry holds them."""
        return list(self._registry.processors)

    def add_filesystem(self, options: FileSystemOptions) -> CliBuilder:
        """Enable the filesystem API with the given options (legacy)."""
        self._filesystem_options = options
        self.add_installed_plugin("qodalis-cli-server-plugin-filesystem")
        return self

    def set_file_storage_provider(
        self, provider: IFileStorageProvider
    ) -> CliBuilder:
        """Set a custom file storage provider for the filesystem API."""
        self._file_storage_provider = provider
        self.add_installed_plugin("qodalis-cli-server-plugin-filesystem")
        self.add_installed_plugin(provider)
        return self

    @property
    def file_storage_provider(self) -> IFileStorageProvider | None:
        """Return the configured file storage provider, if any."""
        return self._file_storage_provider

    @property
    def filesystem_options(self) -> FileSystemOptions | None:
        """Return the legacy filesystem options, if configured."""
        return self._filesystem_options

    def add_data_explorer_provider(
        self,
        provider: IDataExplorerProvider,
        options: DataExplorerProviderOptions,
    ) -> CliBuilder:
        """Register a data explorer provider with its options (the data explorer plugin's rules applied, when it is
        loaded: ``data-explorer.policy``)."""
        self._data_explorer_registrations.append(
            _DataExplorerRegistration(provider, apply_data_explorer_policy(options, self.plugin_services.get(DATA_EXPLORER_POLICY_SERVICE)))
        )
        self.add_installed_plugin("qodalis-cli-server-plugin-data-explorer")
        self.add_installed_plugin(provider)
        return self

    def add_data_explorer_source_type(self, type: Any) -> CliBuilder:  # noqa: A002
        """Registers a data explorer source type: what a provider plugin brings so that sources made at run time (the Console, ``data sources add``) can be
        opened on connections of its types.  The data explorer's routes are served as soon as one exists.  Raises ``ValueError`` when the id is taken."""
        connection_types = getattr(type, "connection_types", None)
        if not getattr(type, "type", None) or not callable(getattr(type, "create", None)) or not isinstance(connection_types, list) or not connection_types:
            raise ValueError("a data explorer source type needs a type, connection_types and create")
        if any(t.type == type.type for t in self._data_explorer_source_types):
            raise ValueError(f"data explorer source type already registered: {type.type}")
        self._data_explorer_source_types.append(type)
        return self

    @property
    def data_explorer_source_types(self) -> list[Any]:
        """The data explorer source types registered so far."""
        return list(self._data_explorer_source_types)

    def enable_data_explorer(self) -> CliBuilder:
        """Serves the data explorer (its API, page and MCP tools) even before a source is added (a stored source, or a source type, is enough)."""
        self._data_explorer_forced = True
        return self

    @property
    def data_explorer_registrations(self) -> list[_DataExplorerRegistration]:
        """Return all registered data explorer provider registrations."""
        return list(self._data_explorer_registrations)

    @property
    def data_explorer_enabled(self) -> bool:
        """True when the data explorer is served: a source was added, or its plugin (``data-explorer``) is loaded,
        which serves its API (no sources yet) so the Console's page does not take it for missing."""
        return (
            bool(self._data_explorer_registrations) or bool(self._data_explorer_source_types) or self._data_explorer_forced
            or self.plugin_services.has(DATA_EXPLORER_POLICY_SERVICE)
        )

    @property
    def registry(self) -> CliCommandRegistry:
        """Return the underlying command registry."""
        return self._registry
