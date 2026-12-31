"""The server's plugins loaded through their entry point (``create_plugin(context)``): those the host added in code
(``builder.add_plugin(entry, options)``) and those installed at runtime (the admin plugin's server marketplace:
``<data dir>/server-plugins`` holds the packages, ``pip install --target``, and ``installed.json``).  At startup the
directory is added to ``sys.path`` after the server's own packages; every plugin loads in its declared ``order``
(``QD_PLUGIN_LOAD_ORDER``) with a :class:`QdPluginContext`.  A plugin whose required settings have no value is
``needs-configuration``; one that fails is logged and its error kept in ``installed.json``: startup goes on.  A plugin
declares its dependencies on other plugins on its entry's ``plugin`` (``requires``, ``optional``,
``requires_capability``, ``provides``; an installed record's copy of the marketplace's declarations otherwise): they
load first, and a plugin whose hard dependency is missing, incompatible or did not load is ``needs-dependencies``.
The same ``installed.json`` and states as the Node server."""

from __future__ import annotations

import importlib.metadata as metadata
import inspect
import json
import logging
import os
import re
import secrets
import sys
import weakref
from dataclasses import dataclass, field, replace
from typing import Any, Callable, Optional

from qodalis_server_abstractions.config import (
    QdConfigSectionDefinition,
    QdConfigSettingDefinition,
    QdStoredConfigProvider,
    JsonFileConfigStore,
)
from qodalis_server_abstractions.connections import QdPluginConnections
from qodalis_server_abstractions.events import qd_event_bus_with_source
from qodalis_server_abstractions.plugin_entry import (
    QD_SERVER_PLUGIN_ENTRY_GROUP,
    QD_SERVER_PLUGIN_FAILED,
    QD_SERVER_PLUGIN_LOADED,
    QD_SERVER_PLUGIN_NEEDS_CONFIGURATION,
    QD_SERVER_PLUGIN_NEEDS_DEPENDENCIES,
    QD_SERVER_PLUGIN_SKIPPED,
    QD_SERVER_PLUGINS_DIR,
    QD_SERVER_PLUGINS_FILE,
    QdPluginContext,
    QD_PLUGIN_LOAD_ORDER,
    QdPluginEntryInfo,
    QdPluginInfo,
    QdPluginNeedsConfiguration,
    QdServerPluginState,
)
from qodalis_server_abstractions.plugin_dependencies import (
    QdPluginResolved,
    blocking_plugin_dependencies,
    normalize_plugin_capabilities,
    normalize_plugin_dependencies,
    plugin_dependencies_at_load,
    plugin_capability_fields,
    plugin_dependency_fields,
    plugin_dependency_problems,
    plugin_id_of_package,
    resolve_plugin_dependencies,
)

from .qd_setup_answers import QdSetupAnswers
from .setup_apply import SetupApplyHost, apply_kept_answers, finish_kept_answers
from ..connections.connection_upgrade import legacy_connection_settings, upgrade_plugin_settings
from ..models.qd_installed_plugin import QdInstalledPlugin, short_plugin_name

logger = logging.getLogger("qodalis_server.server_plugins")

#: The server's data directory unless ``data_dir`` is given: ``./qd-data`` (from the working directory).
DEFAULT_DATA_DIR = "qd-data"
#: The environment variable that moves the data directory when ``data_dir`` is not given.
QD_DATA_DIR_ENV = "QD_DATA_DIR"


def resolve_data_dir(data_dir: Optional[str] = None) -> str:
    """The server's data directory: ``data_dir`` when given, else ``QD_DATA_DIR``, else ``./qd-data``."""
    return data_dir or os.environ.get(QD_DATA_DIR_ENV) or DEFAULT_DATA_DIR
#: The settings file of the plugins while the server keeps its settings in memory (no default store set).
QD_PLUGIN_SETTINGS_FILE = "plugin-settings.json"

_PLUGIN_ID = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}\Z")
_DIST_NAME = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9._-]{0,98}[A-Za-z0-9])?\Z")
_VERSION = re.compile(r"^[0-9][0-9A-Za-z.+!_-]{0,63}\Z")


def is_valid_server_plugin_name(name: Any) -> bool:
    """True for a marketplace plugin id (``jobs``, ``data-explorer-postgres``)."""
    return isinstance(name, str) and _PLUGIN_ID.match(name) is not None


def is_valid_server_plugin_package(name: Any) -> bool:
    """True for a PyPI distribution name (``qodalis-server-plugin-weather``)."""
    return isinstance(name, str) and _DIST_NAME.match(name) is not None


def is_valid_server_plugin_version(version: Any) -> bool:
    """True for a PEP 440 looking version (``1.0.0b31``, ``2.1.0``)."""
    return isinstance(version, str) and _VERSION.match(version) is not None


def normalize_distribution(name: str) -> str:
    """PEP 503 normalized name (``Qodalis_CLI.x`` -> ``qodalis-cli-x``)."""
    return re.sub(r"[-_.]+", "-", name).lower()


@dataclass
class QdServerPluginsOptions:
    """The ``server_plugins`` option of ``create_qd_server``."""

    #: ``<data dir>/server-plugins`` by default.
    dir: Optional[str] = None


@dataclass
class QdServerPluginsHost:
    """What the loader needs from the server (set by ``create_qd_server``)."""

    builder: Any
    config: Any
    event_bus: Any
    restart: Any
    #: Mounts a plugin result (``mount_plugin``), its routes ahead of a host's catch-all.
    mount: Callable[..., None]
    #: Wires what the plugins set on the builder (filesystem storage, data explorer sources).
    after_load: Callable[[], Any]
    #: Called once this start loaded its plugins, with their states (the server's plugin notifications).
    on_ready: Optional[Callable[[list[QdServerPluginState]], None]] = None
    #: ``QD_DEPLOYMENT_ID`` (or the option): handed to every plugin as ``context.deployment_id``.
    deployment_id: str = ""
    #: The cache backend asked for (option or ``QD_CACHE_BACKEND``), handed to plugins as ``context.cache_backend``.
    cache_backend: str = ""
    #: The server's cache: each plugin gets the namespace of its id (``context.cache``).
    cache: Any = None
    #: The subscribers registry (``events.subscribers``): each plugin gets a handle stamped with its own id (``context.event_subscribers``).
    event_subscribers: Any = None
    #: Called once, when the default settings store has settled (after the plugins of load order 20, before every other plugin): starts the secrets vault.
    core_stores_settled: Optional[Callable[[], Any]] = None


class _Skipped(Exception):
    """A plugin left out on purpose (the host has the same package)."""


def _is_mountable(value: Any) -> bool:
    return isinstance(getattr(value, "prefix", None), str) and getattr(value, "router", None) is not None


def _is_module(value: Any) -> bool:
    return isinstance(getattr(value, "name", None), str) and isinstance(getattr(value, "processors", None), (list, tuple))


def _first_line(exc: BaseException) -> str:
    text = str(exc) or type(exc).__name__
    return text.split("\n")[0][:500]


class QdServerPlugins:
    """The server's runtime-installed plugins (``builder.server_plugins``, ``result.server_plugins``)."""

    def __init__(self, data_dir: str = DEFAULT_DATA_DIR, options: Any = None) -> None:
        self.data_dir = os.path.abspath(data_dir)
        #: The server's data folder held more than the feature's files before this start (see ``server_existed_before``).
        self._server_existed = server_existed_before(self.data_dir)
        #: An upgrade of a plugin's connection settings failed in this start: the next start tries again, and no default is chosen before every plugin
        #: holds its explicit value.
        self._upgrade_failed = False
        self.enabled = options is not False
        custom = getattr(options, "dir", None) if options not in (None, False) else None
        if isinstance(options, dict):
            custom = options.get("dir")
        self.dir = os.path.abspath(custom or os.path.join(self.data_dir, QD_SERVER_PLUGINS_DIR))
        #: Set by the admin plugin: installs an official plugin again under its new package name (``await upgrade_install(name)``) and removes the old
        #: package (``upgrade_uninstall(package)``): the first start after the upgrade from 3.0.0 uses them (``qodalis_server.upgrade``).
        self.upgrade_install: Any = None
        self.upgrade_uninstall: Any = None
        self._states: list[QdServerPluginState] = []
        #: The capabilities each plugin declared (``QD_PLUGIN_CAPABILITIES``), known from the moment its entry is read (before it mounts): what the host
        #: checks a plugin's registrations against.  A plugin the loader did not load is not in it.
        self.declared_capabilities: dict[str, list[str]] = {}
        self._host: Optional[QdServerPluginsHost] = None
        self._loaded = False
        self._code: list[_Candidate] = []
        self._services = QdPluginServices()
        self._settings_file: Any = None
        self._config_store_pending = False
        #: The core services on the settled default store (the secrets vault) start once, before the first plugin after load order 20.
        self._core_stores_pending = True
        self._parked: list[str] = []
        #: The host's packages (installed without an entry) at this start: loaded plugins for the dependencies.
        self._host_packages: list[dict[str, Any]] = []
        #: Which plugin shared a service (``context.provide``).
        self._providers: dict[str, str] = {}
        #: The services whose provider said another plugin may replace them (``context.provide(name, value, replaceable=True)``).
        self._replaceable: set[str] = set()
        #: The setup wizard's answers for plugins that have not loaded yet: applied inside ``context.settings(...)``.
        self.setup_answers = QdSetupAnswers(self.dir)

    def note_provider(self, name: str, plugin: str) -> None:
        """A service the host mounted for a plugin (``shared`` of its result) belongs to that plugin: another plugin cannot replace it."""
        self._providers.setdefault(name, plugin)

    @staticmethod
    def is_early_order(order: int) -> bool:
        """A plugin of this load order loads before the settings store and the vault settle: it gets no setup answers before its first load."""
        return order <= QD_PLUGIN_LOAD_ORDER.CONFIG_STORE

    def attach(self, host: QdServerPluginsHost) -> None:
        """Set by the server; :meth:`ready` (the app's startup) loads the plugins."""
        self._host = host

    # ------------------------------------------------------------------ the installed list

    def records(self) -> list[dict[str, Any]]:
        """The installed list (``installed.json``); empty when there is none or it is not readable."""
        path = os.path.join(self.dir, QD_SERVER_PLUGINS_FILE)
        if not os.path.isfile(path):
            return []
        try:
            with open(path, encoding="utf-8") as f:
                plugins = json.load(f).get("plugins")
        except Exception as exc:  # noqa: BLE001
            logger.warning("%s is not readable JSON: %s", path, exc)
            return []
        if not isinstance(plugins, list):
            return []
        return [
            r for r in plugins
            if isinstance(r, dict) and is_valid_server_plugin_name(r.get("name"))
            and is_valid_server_plugin_package(r.get("package")) and is_valid_server_plugin_version(r.get("version"))
            and isinstance(r.get("integrity"), str)
        ]

    def save(self, records: list[dict[str, Any]]) -> None:
        """Writes the installed list atomically."""
        os.makedirs(self.dir, exist_ok=True)
        path = os.path.join(self.dir, QD_SERVER_PLUGINS_FILE)
        temp = f"{path}.{os.getpid()}.{secrets.token_hex(4)}.tmp"
        try:
            fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as out:
                out.write(json.dumps({"plugins": records}, indent=2, ensure_ascii=False) + "\n")
            os.replace(temp, path)
        except BaseException:
            try:
                os.remove(temp)
            except OSError:
                pass
            raise

    def capabilities_of(self, plugin: str) -> Optional[list[str]]:
        """What a plugin the loader loaded declared (``QD_PLUGIN_CAPABILITIES``); ``None`` for one it did not load (the host's own code): the plugin service
        ``server.plugins``."""
        declared = self.declared_capabilities.get(plugin)
        return None if declared is None else list(declared)

    def states(self) -> list[QdServerPluginState]:
        """What this process loaded at startup (empty before :meth:`ready`)."""
        return [QdServerPluginState(**vars(s)) for s in self._states]

    # ------------------------------------------------------------------ loading

    @property
    def services(self) -> "QdPluginServices":
        """What plugins share (``context.services``, ``builder.plugin_services``)."""
        return self._services

    def add(self, entry: Any, options: Optional[dict[str, Any]] = None) -> None:
        """A plugin the host adds in code (``builder.add_plugin``): its entry module (or ``create_plugin`` itself),
        whose module names the plugin (``plugin = QdPluginEntryInfo(id, package)``); loaded with the installed ones,
        in order, with ``options`` as its settings' defaults (origin ``code``)."""
        create_plugin, module = _entry_of(entry)
        if create_plugin is None:
            raise TypeError("add_plugin: the entry has no create_plugin(context)")
        info = _info_of(getattr(module, "plugin", None)) or _info_of(getattr(create_plugin, "plugin", None))
        if info is None:
            raise ValueError("add_plugin: the entry's module names no plugin = QdPluginEntryInfo(id, package)")
        if self._loaded:
            raise RuntimeError(f"add_plugin({info.id}): the plugins are already loaded; add it before the server starts")
        if any(normalize_distribution(c.package) == normalize_distribution(info.package) for c in self._code):
            raise ValueError(f"add_plugin: {info.package} is added twice")
        version = info.version
        version_unknown = False
        if version is None:
            try:
                version = metadata.version(info.package)
            except metadata.PackageNotFoundError:
                version, version_unknown = "0.0.0", True
        self._code.append(_Candidate(
            name=info.id, package=info.package, version=version, source="code", entry=create_plugin,
            order=_order_of(getattr(create_plugin, "order", None), getattr(module, "order", None)),
            options=dict(options or {}), title=info.title, icon=info.icon, description=info.description,
            dependencies=normalize_plugin_dependencies(info), version_unknown=version_unknown,
            capabilities=normalize_plugin_capabilities(info),
        ))

    async def ready(self) -> list[QdServerPluginState]:
        """Loads the plugins added in code and the installed ones once (the app's startup calls it; tests and hosts
        may call it before)."""
        if self._host is None or self._loaded:
            return self.states()
        self._loaded = True
        try:
            await self._load_all(self._host)
        except Exception as exc:  # noqa: BLE001
            logger.error("loading the server plugins failed: %s", exc)
        if self._host.on_ready is not None:
            try:
                self._host.on_ready(self.states())
            except Exception as exc:  # noqa: BLE001
                logger.error("reporting the server plugins' states failed: %s", exc)
        return self.states()

    def _add_to_path(self) -> None:
        # After the server's own packages: a plugin never replaces them
        if self.dir not in sys.path:
            sys.path.append(self.dir)
        importlib_invalidate()

    def _host_distribution(self, package: str) -> Any:
        """The package as the server's own environment has it (outside the plugins directory), or ``None``."""
        paths = [p for p in sys.path if os.path.abspath(p or ".") != self.dir]
        return next(iter(metadata.distributions(name=package, path=paths)), None)

    def _prepare(self, host: QdServerPluginsHost, record: dict[str, Any]) -> "_Candidate":
        """An installed package checked and its entry loaded (raises _Skipped or an error)."""
        package = record["package"]
        normalized = normalize_distribution(package)
        installed = getattr(host.builder, "installed_plugins", None) or []
        if any(normalize_distribution(c.package) == normalized for c in self._code) or any(
            normalize_distribution(p.id) == normalized and getattr(p, "source", None) not in ("marketplace", "code")
            for p in installed
        ):
            raise _Skipped("already installed by the host")
        own = self._host_distribution(package)
        bundled = record.get("bundled") is True
        if own is not None and not bundled:
            # Its modules would be imported from the server's environment, not from the plugins directory
            raise _Skipped(f"installed in the server's environment ({package} {own.version})")
        if bundled:
            # Enabled from the marketplace, its package in the server's environment (the filesystem plugin)
            if own is None:
                raise ValueError(f"not installed in the server's environment: {package}")
            dist = own
        else:
            dist = next(iter(metadata.distributions(name=package, path=[self.dir])), None)
            if dist is None:
                raise ValueError(f"not installed in {self.dir}")
            if dist.version != record["version"]:
                raise ValueError(f"the installed version is {dist.version}, not {record['version']}")
        entries = list(dist.entry_points.select(group=QD_SERVER_PLUGIN_ENTRY_GROUP))
        if not entries:
            raise ValueError(f"not a server plugin (no {QD_SERVER_PLUGIN_ENTRY_GROUP} entry point)")
        entry = entries[0]
        create_plugin = entry.load()
        module = sys.modules.get(entry.module)
        origin = os.path.realpath(getattr(module, "__file__", "") or "")
        if not bundled and not origin.startswith(os.path.realpath(self.dir) + os.sep):
            raise ValueError(f"the entry {entry.value} is outside the plugins directory")
        if not callable(create_plugin):
            raise ValueError(f"the entry {entry.value} is not a function create_plugin(context)")
        info = _info_of(getattr(module, "plugin", None))
        summary = dist.metadata.get("Summary") if dist.metadata else None
        return _Candidate(
            name=record["name"], package=package, version=dist.version if bundled else record["version"], source="marketplace",
            entry=create_plugin, order=_order_of(getattr(create_plugin, "order", None), getattr(module, "order", None)),
            options={}, title=record.get("title") or (info.title if info else None) or short_plugin_name(package),
            icon=record.get("icon"), description=record.get("description") or summary or None, record=record,
            # The record's copy of the marketplace's declarations, the entry's ``plugin`` winning per field
            dependencies=normalize_plugin_dependencies(record, info),
            capabilities=normalize_plugin_capabilities(record, info),
        )

    async def _load_all(self, host: QdServerPluginsHost) -> None:
        candidates: list[_Candidate] = list(self._code)
        records = self.records() if self.enabled else []
        if records:
            self._add_to_path()
        # Installed packages that cannot be prepared are still installed: a plugin requiring one is ``not-loaded``
        unprepared: list[dict[str, Any]] = []
        for record in records:
            try:
                if any(normalize_distribution(c.package) == normalize_distribution(record["package"]) and c.source == "marketplace" for c in candidates):
                    raise _Skipped("listed twice")
                candidates.append(self._prepare(host, record))
            except BaseException as exc:  # noqa: BLE001 - a plugin never stops the server (SyntaxError, SystemExit, ...)
                if isinstance(exc, KeyboardInterrupt):
                    raise
                self._fail(record["name"], record["package"], record["version"], "marketplace", QD_PLUGIN_LOAD_ORDER.DEFAULT, exc)
                if not isinstance(exc, _Skipped):
                    unprepared.append({"id": record["name"], "version": record["version"], "source": "marketplace"})
        # What every plugin declares is known from here on, whether it loads, waits for a dependency or fails: a registration it makes later is checked against it
        for c in candidates:
            self.declared_capabilities[c.name] = list(c.capabilities)
        # The host's own packages (mount_plugin, add_module) count as loaded plugins
        entry_packages = {normalize_distribution(c.package) for c in candidates} | {normalize_distribution(r["package"]) for r in records}
        self._host_packages = [
            {"id": plugin_id_of_package(p.id), **({"version": p.version} if getattr(p, "version", None) else {})}
            for p in getattr(host.builder, "installed_plugins", None) or []
            if getattr(p, "source", None) != "marketplace" and normalize_distribution(p.id) not in entry_packages
        ]
        # The load order: by ``order`` (code first on a tie), dependencies first; without declarations, by order alone
        resolution = resolve_plugin_dependencies(
            [
                *(
                    {
                        "id": c.name, **({} if c.version_unknown else {"version": c.version}), "order": c.order,
                        "source": c.source, **c.dependencies,
                    }
                    for c in candidates
                ),
                *unprepared,
            ],
            self._host_packages,
        )
        for i, c in enumerate(candidates):
            if resolution.plugins[i].blocked:
                self._needs_dependencies(host, c, resolution.plugins[i], resolution.plugins[i].dependencies)
        ordered = [i for i in resolution.indexes if i < len(candidates)]
        effective = [r.effective_order for r in resolution.plugins]
        self._config_store_pending = any(effective[i] == QD_PLUGIN_LOAD_ORDER.CONFIG_STORE for i in ordered)
        host_ids = {h["id"] for h in self._host_packages}
        for i in ordered:
            candidate = candidates[i]
            resolved = resolution.plugins[i]
            if effective[i] > QD_PLUGIN_LOAD_ORDER.CONFIG_STORE:
                await self._settle_config_store(host)
            # Every hard dependency must be loaded by now
            at_load = plugin_dependencies_at_load(
                resolved.dependencies,
                lambda pid: any(s.name == pid and s.status == QD_SERVER_PLUGIN_LOADED for s in self._states),
                lambda pid: pid in host_ids,
            )
            if any(d["status"] == "not-loaded" for d in at_load):
                self._needs_dependencies(host, candidate, resolved, at_load)
                continue
            try:
                await self._load_one(host, candidate, resolved)
            except BaseException as exc:  # noqa: BLE001
                if isinstance(exc, KeyboardInterrupt):
                    raise
                self._fail(candidate.name, candidate.package, candidate.version, candidate.source, candidate.order, exc)
        await self._settle_config_store(host)
        await self._settle_connections(host)
        if self._parked_moved_need_ready(host):
            await host.config.ready()
        # Also without a plugin to load: the stored data explorer sources open once the provider plugins registered their source types
        try:
            wired = host.after_load()
            if inspect.isawaitable(wired):
                await wired
        except Exception as exc:  # noqa: BLE001
            logger.error("wiring the server plugins failed: %s", exc)
        self._save_states(records)

    async def _settle_connections(self, host: QdServerPluginsHost) -> None:
        """After the upgrade of every plugin of this start: the connections the upgrade made give their kinds a default (none of them was promoted before, so
        no plugin that still waited for its upgrade could resolve to one).  Not when an upgrade failed: that plugin has no explicit value yet."""
        connections = getattr(host.builder, "connections", None)
        settle = getattr(connections, "settle_upgrade", None)
        if not callable(settle):
            return
        if self._upgrade_failed:
            logger.warning("connections: an upgrade of plugin settings failed: no default connection is chosen until the next start succeeds")
            return
        try:
            await settle()
        except Exception as exc:  # noqa: BLE001
            logger.error("connections: choosing the default connections failed: %s", exc)

    @staticmethod
    def _parked_moved_need_ready(host: QdServerPluginsHost) -> bool:
        registry = getattr(host.builder, "config_registry", None)
        return bool(getattr(registry, "_pending", None))

    def _needs_dependencies(
        self, host: QdServerPluginsHost, candidate: "_Candidate", resolved: QdPluginResolved,
        dependencies: list[dict[str, Any]],
    ) -> None:
        """A plugin whose hard dependencies are not all ``ok`` (statically, or not loaded at its turn): it registers
        nothing, is listed ``needs-dependencies`` with them, and runs once they are there and the server restarts."""
        fields = _dependency_fields(candidate, resolved, dependencies)
        self._states.append(QdServerPluginState(
            candidate.name, candidate.package, candidate.version, QD_SERVER_PLUGIN_NEEDS_DEPENDENCIES,
            source=candidate.source, order=candidate.order, **fields,
        ))
        host.builder.add_installed_plugin(QdInstalledPlugin(
            id=candidate.package,
            name=candidate.title or short_plugin_name(candidate.package),
            version=candidate.version,
            description=candidate.description,
            icon=candidate.icon,
            source=candidate.source,
            status=QD_SERVER_PLUGIN_NEEDS_DEPENDENCIES,
            plugin_id=candidate.name,
            **_installed_fields(fields),
        ))
        logger.warning("%s needs dependencies: %s", candidate.name, plugin_dependency_problems(dependencies))

    def _plugin_info(self, plugin_id: str) -> Optional[QdPluginInfo]:
        """``context.plugin(id)``: a plugin of this start (attempted already) or a host package."""
        state = next((s for s in reversed(self._states) if s.name == plugin_id), None)
        if state is not None:
            return QdPluginInfo(id=plugin_id, version=state.version, status=state.status)
        pkg = next((h for h in self._host_packages if h["id"] == plugin_id), None)
        if pkg is None:
            return None
        return QdPluginInfo(id=plugin_id, version=pkg.get("version"), status=QD_SERVER_PLUGIN_LOADED)

    def _fail(self, name: str, package: str, version: str, source: str, order: int, exc: BaseException) -> None:
        skipped = isinstance(exc, _Skipped)
        state = QdServerPluginState(
            name, package, version, QD_SERVER_PLUGIN_SKIPPED if skipped else QD_SERVER_PLUGIN_FAILED,
            error=_first_line(exc), source=source, order=order,
        )
        self._states.append(state)
        (logger.warning if skipped else logger.error)("%s (%s %s) not loaded: %s", name, package, version, state.error)

    def _save_states(self, records: list[dict[str, Any]]) -> None:
        """The status of the installed plugins in installed.json (error, needs-configuration and its settings)."""

        def apply(r: dict[str, Any]) -> bool:
            s = next((x for x in self._states if x.source == "marketplace" and x.name == r["name"] and x.version == r["version"]), None)
            if s is None:
                return False
            def snapshot() -> str:
                return json.dumps([r.get("error"), r.get("status"), r.get("missing"), r.get("unmetDependencies"), r.get("settings")])

            before = snapshot()
            if s.error:
                r["error"] = s.error
            else:
                r.pop("error", None)
            r.pop("missing", None)
            r.pop("unmetDependencies", None)
            if s.status == QD_SERVER_PLUGIN_NEEDS_CONFIGURATION:
                r["status"] = QD_SERVER_PLUGIN_NEEDS_CONFIGURATION
                r["missing"] = list(s.missing or [])
            elif s.status == QD_SERVER_PLUGIN_NEEDS_DEPENDENCIES:
                # Named so: ``dependencies`` are the PyPI packages installed with it
                r["status"] = QD_SERVER_PLUGIN_NEEDS_DEPENDENCIES
                r["unmetDependencies"] = [dict(d) for d in blocking_plugin_dependencies(s.dependencies or [])]
            else:
                r.pop("status", None)
            if s.settings:
                r["settings"] = s.settings
            return before != snapshot()

        if not any([apply(r) for r in records]):
            return
        try:
            current = self.records()
            for r in current:
                apply(r)
            self.save(current)
        except Exception as exc:  # noqa: BLE001
            logger.warning("could not write the plugins' status to %s: %s", QD_SERVER_PLUGINS_FILE, exc)

    def settings_file(self) -> JsonFileConfigStore:
        """The plugins' settings file (``<data dir>/plugin-settings.json``, mode 0600), one store for all."""
        if self._settings_file is None:
            self._settings_file = JsonFileConfigStore(os.path.join(self.data_dir, QD_PLUGIN_SETTINGS_FILE))
        return self._settings_file

    def _settings_store(self, host: QdServerPluginsHost, provider_id: str) -> Any:
        """While the server keeps its settings in memory, a plugin's go to a file of the data directory (they must
        survive the restart they wait for); a store the host set wins.  Before a config store plugin they wait on the
        default store, which it may replace (else they move to the file after it)."""
        registry = getattr(host.builder, "config_registry", None)
        if registry is None:
            return None
        if getattr(registry, "has_default_store", True) or provider_id in getattr(registry, "provider_stores", {}):
            return None
        if self._config_store_pending:
            self._parked.append(provider_id)
            return None
        return self.settings_file()

    async def _settle_config_store(self, host: QdServerPluginsHost) -> None:
        """After the config store plugins: when none set the default store, the parked settings move to the file."""
        if self._config_store_pending:
            self._config_store_pending = False
            registry = getattr(host.builder, "config_registry", None)
            if registry is not None and not registry.has_default_store:
                for provider_id in self._parked:
                    if provider_id not in registry.provider_stores:
                        registry.move_provider(provider_id, self.settings_file())
            self._parked = []
        # The core services that sit on the settled default store (the secrets vault): once, before the first plugin after load order 20
        if self._core_stores_pending:
            self._core_stores_pending = False
            try:
                if host.core_stores_settled is not None:
                    result = host.core_stores_settled()
                    if inspect.isawaitable(result):
                        await result
            except Exception as exc:  # noqa: BLE001
                logger.error("starting the core services failed: %s", exc)

    async def _load_one(
        self, host: QdServerPluginsHost, candidate: "_Candidate", resolved: Optional[QdPluginResolved] = None,
    ) -> None:
        self.declared_capabilities[candidate.name] = list(candidate.capabilities)
        fields = _dependency_fields(candidate, resolved, resolved.dependencies if resolved is not None else [])
        state = QdServerPluginState(
            candidate.name, candidate.package, candidate.version, QD_SERVER_PLUGIN_LOADED,
            source=candidate.source, order=candidate.order, **fields,
        )
        # Listed first (the plugin's own listing of the package is then ignored)
        host.builder.add_installed_plugin(QdInstalledPlugin(
            id=candidate.package,
            name=candidate.title or short_plugin_name(candidate.package),
            version=candidate.version,
            description=candidate.description,
            icon=candidate.icon,
            source=candidate.source,
            plugin_id=candidate.name,
            **_installed_fields(fields),
        ))
        data_dir = os.path.join(self.data_dir, "plugin-data", re.sub(r"[^A-Za-z0-9._-]", "-", candidate.name))
        os.makedirs(data_dir, exist_ok=True)
        options = candidate.options
        missing: list[list[str]] = []
        #: The settings providers this plugin registered: ``context.connections.for_setting`` reads their ``connection`` settings.
        own_providers: list[QdStoredConfigProvider] = []
        # The setup wizard's kept answers of this plugin (installed ones only, never for a plugin that loads before the store and the vault settle)
        early = self.is_early_order(resolved.effective_order if resolved is not None else candidate.order)
        kept_host = SetupApplyHost(
            config=host.config, answers=self.setup_answers, logger=logger, secrets=getattr(host.builder, "secrets", None),
        )
        apply_kept = candidate.source == "marketplace" and not early

        async def settings(
            *, settings: Optional[list[Any]] = None, sections: Optional[list[Any]] = None, id: Optional[str] = None,
            title: Optional[str] = None, description: Optional[str] = None, store: Any = None, legacy_source: Optional[dict[str, Any]] = None,
        ) -> QdStoredConfigProvider:
            provider_id = id or candidate.name
            defs = sections or [QdConfigSectionDefinition(
                id="settings", title="Settings",
                settings=[s if isinstance(s, QdConfigSettingDefinition) else QdConfigSettingDefinition(**s) for s in settings or []],
            )]
            provider_sections = with_code_defaults(defs, options)
            provider = QdStoredConfigProvider(
                id=provider_id,
                title=title or candidate.title or short_plugin_name(candidate.package),
                description=description,
                sections=provider_sections,
                store=store if store is not None else self._settings_store(host, provider_id),
            )
            host.builder.add_config_provider(provider)
            own_providers.append(provider)
            state.settings = provider_id
            await host.config.ready()
            # The kept setup answers go in before anything reads a value (the plugin's own ``context.settings`` result)
            if apply_kept:
                try:
                    await apply_kept_answers(kept_host, candidate.name, provider_id, provider_sections)
                except Exception as exc:  # noqa: BLE001
                    logger.warning("%s: applying the setup answers failed: %s", candidate.name, exc)
            # The per-plugin upgrade of old connection settings: only for a version that declares it, once the connections service exists
            connections = getattr(host.builder, "connections", None)
            if connections is not None and (legacy_source or legacy_connection_settings(provider_sections)):
                # Decided once for the whole server: before the feature (every plugin of this start keeps what it used) or fresh / a plugin installed later
                decide = getattr(connections, "decide_era", None)
                existed = decide(self._server_existed) if callable(decide) else True
                upgraded = await upgrade_plugin_settings(
                    existed=existed, plugin_id=candidate.name, provider=provider, sections=provider_sections, legacy_source=legacy_source, code_options=options,
                    connections=connections,
                    # The data explorer's stored sources, once that plugin shares them (a later start converts a provider's source)
                    sources=self._services.get("data-explorer.sources"),
                    secrets=getattr(host.builder, "secrets", None), data_dir=data_dir, logger=plugin_logger,
                )
                if not upgraded:
                    self._upgrade_failed = True
            return provider

        def needs_configuration(reason: Any) -> None:
            items = [str(r) for r in (reason if isinstance(reason, (list, tuple)) else [reason]) if r]
            missing.append(items or ["settings"])
            return None

        plugin_logger = logging.getLogger(f"qd.plugin.{candidate.name}")

        # A service already shared (by the host or by another plugin) is not replaced: the plugin fails to load, naming both.  A plugin may replace its own, and a
        # service whose provider declared it replaceable (an override point it designed) may be replaced by any plugin.  One rule for ``provide`` and ``services.set``.
        def claim(name: str, value: Any, replaceable: bool = False) -> None:
            if self._services.has(name):
                previous = self._providers.get(name)
                if previous != candidate.name and not (previous is not None and name in self._replaceable):
                    holder = "the host" if previous is None else f'the plugin "{previous}"'
                    raise RuntimeError(f'the plugin "{candidate.name}" cannot provide the service "{name}": it is already provided by {holder}')
                if previous is not None and previous != candidate.name:
                    plugin_logger.warning("replaces the service %s provided by %s", name, previous)
            self._services.set(name, value)
            self._providers[name] = candidate.name
            if replaceable:
                self._replaceable.add(name)
            else:
                self._replaceable.discard(name)

        def provide(name: str, value: Any, replaceable: bool = False) -> None:
            claim(name, value, replaceable is True)

        async def audit(entry: Any) -> None:
            try:
                sink = getattr(host.builder, "audit_sink", None)
                if sink is None:
                    return
                if isinstance(entry, dict):
                    from qodalis_server_abstractions import AuditEntry

                    entry = AuditEntry(**entry)
                await sink(entry)
            except Exception as exc:  # noqa: BLE001 - an audit failure never breaks the action
                plugin_logger.warning("audit failed: %s", exc)

        def outbox(database: str) -> Any:
            databases = self._services.get("databases")
            if databases is None or not hasattr(databases, "outbox"):
                raise RuntimeError("the databases plugin is not installed")
            return databases.outbox(database).for_source(candidate.package)

        bound_services = bind_plugin_services(self._services, candidate.name, claim)
        context = QdPluginContext(
            plugin_id=candidate.name, package_name=candidate.package, version=candidate.version, builder=plugin_builder_view(host.builder, candidate.name, bound_services),
            config=host.config, logger=plugin_logger, data_dir=data_dir,
            server_data_dir=self.data_dir, restart=host.restart, settings=settings,
            event_bus=qd_event_bus_with_source(host.event_bus, candidate.package) if host.event_bus is not None else None,
            event_subscribers=host.event_subscribers.for_source(candidate.package) if host.event_subscribers is not None else None,
            needs_configuration=needs_configuration, options=dict(options), source=candidate.source,
            services=bound_services, settings_file=self.settings_file(),
            notifications=getattr(host.builder, "notifications", None),
            secrets=host.builder.secrets.scoped(candidate.name) if getattr(host.builder, "secrets", None) is not None else None,
            connections=(
                QdPluginConnections(host.builder.connections, lambda: own_providers) if getattr(host.builder, "connections", None) is not None else None
            ),
            outbox=outbox, provide=provide, plugin=self._plugin_info, audit=audit, deployment_id=host.deployment_id, cache_backend=host.cache_backend,
            cache=host.cache.namespace_for(_cache_namespace(candidate.name, candidate.package), candidate.package) if host.cache is not None else None,
        )
        # What the plugin adds to the data explorer from its own settings is listed with origin ``plugin`` (read-only in the Console)
        sources_before = {r.options.name for r in host.builder.data_explorer_registrations} if hasattr(host.builder, "data_explorer_registrations") else set()
        try:
            try:
                result = candidate.entry(context)
                if inspect.isawaitable(result):
                    result = await result
            except QdPluginNeedsConfiguration as exc:
                needs_configuration(exc.missing)
                result = None
            for added in getattr(host.builder, "data_explorer_registrations", []):
                if added.options.name not in sources_before and added.origin != "code":
                    added.origin = "plugin"
            # Whatever no ``settings`` call claimed is dropped now; an early plugin takes none before its first load
            if candidate.source == "marketplace":
                await finish_kept_answers(
                    kept_host, candidate.name, "the plugin loads before the settings store and the vault settle" if early else None,
                )
            # A plugin waiting for its settings registers nothing, whatever it returned
            if not missing:
                self._register(host, result, candidate.package, candidate.name)
        except BaseException:
            host.builder.remove_installed_plugin(candidate.package)
            raise
        update = getattr(host.builder, "update_installed_plugin", None)
        if missing:
            state.status, state.missing = QD_SERVER_PLUGIN_NEEDS_CONFIGURATION, missing[-1]
            if callable(update):
                update(candidate.package, status=QD_SERVER_PLUGIN_NEEDS_CONFIGURATION, missing=tuple(missing[-1]))
            hint = f" (config set {state.settings}.<section>.<key> <value>, then restart)" if state.settings else ""
            logger.warning("%s needs configuration: %s%s", candidate.name, ", ".join(missing[-1]), hint)
        else:
            logger.info("loaded %s (%s %s, %s)", candidate.name, candidate.package, candidate.version, candidate.source)
        if state.settings and callable(update):
            update(candidate.package, settings=state.settings)
        self._states.append(state)

    @staticmethod
    def _register(host: QdServerPluginsHost, result: Any, package: Optional[str] = None, owner: Optional[str] = None) -> None:
        if result is None:
            return
        if _is_mountable(result):
            # Mounting adds its ``module`` (commands) too
            # Mounted as the distribution the loader loaded, never as the id the plugin states about itself (contract 23)
            # ``owner``: the plugin the loader is initialising; what it reaches through ``on_mount`` is bound to it (``site.blocks`` registers as that plugin)
            host.mount(result, package, owner) if package else host.mount(result)
        elif _is_module(result):
            host.builder.add_module(result)
        else:
            raise ValueError("create_plugin returned neither a plugin result (prefix, router) nor a module (name, processors)")


class QdPluginServices:
    """What plugins share with each other (``context.services``): ``set("users", plugin)``, ``get("users")``."""

    def __init__(self) -> None:
        self._values: dict[str, Any] = {}

    def get(self, name: str) -> Any:
        return self._values.get(name)

    def set(self, name: str, value: Any) -> None:
        self._values[name] = value

    def has(self, name: str) -> bool:
        return name in self._values

    def names(self, prefix: str = "") -> list[str]:
        """The names of the shared services that start with ``prefix`` (the flows plugin lists ``flows.steps:<pluginId>``)."""
        return [name for name in self._values if name.startswith(prefix)]


def bind_plugin_services(
    services: "QdPluginServices", owner: str, claim: Optional[Callable[[str, Any], None]] = None,
) -> "QdBoundServices":
    """These services as the plugin ``owner`` sees them (Node: ``boundPluginServices``): a service that has a ``bound_to(owner)`` (``site.blocks``) is handed as the
    closed view bound to that plugin, so what the plugin does through it is done as that plugin and no other (the owner is the loader's word, not an argument the
    plugin passes), and ``set`` shares a service by the loader's rule (``claim``): one that exists is not replaced.  Everything else is the shared registry.
    A module-level function of the loader: neither the registry nor the object a plugin receives has a way to bind as another plugin."""
    return QdBoundServices(services, owner, claim)


class QdBoundServices:
    """:class:`QdPluginServices` as one plugin sees it: ``get`` hands a service that offers ``bound_to(owner)`` as its view bound to the plugin; ``set`` never replaces a
    service of the host or of another plugin.  Only ``get``, ``set``, ``has`` and ``names`` exist, each a closure over the registry (it is no attribute and no
    ``__self__``); there is no ``bound``: binding belongs to the loader (:func:`bind_plugin_services`).  This is not a security boundary: plugins are trusted code
    running in the server's process (introspecting closures is out of scope); the binding stops mistakes and keeps the surface tidy, it does not sandbox."""

    __slots__ = ("get", "set", "has", "names")

    def __init__(self, services: "QdPluginServices", owner: str, claim: Optional[Callable[[str, Any], None]] = None) -> None:
        def get(name: str) -> Any:
            value = services.get(name)
            bind = getattr(value, "bound_to", None) if value is not None else None
            return bind(owner) if callable(bind) else value

        def set(name: str, value: Any) -> None:  # noqa: A001
            if claim is not None:
                claim(name, value)
                return
            if services.has(name):
                raise RuntimeError(f'the service "{name}" is already shared: a plugin cannot replace it')
            services.set(name, value)

        def has(name: str) -> bool:
            return services.has(name)

        def names(prefix: str = "") -> list[str]:
            return services.names(prefix)

        for member, fn in (("get", get), ("set", set), ("has", has), ("names", names)):
            object.__setattr__(self, member, fn)

    def __setattr__(self, name: str, value: Any) -> None:
        raise AttributeError("the services a plugin gets cannot be changed")


#: What each view holds, kept here and not on the view: no attribute of a view leads to the builder or the raw loader behind it.
_VIEWED: "weakref.WeakKeyDictionary[Any, tuple[Any, Any]]" = weakref.WeakKeyDictionary()


class _LoaderView:
    """``builder.server_plugins`` as a plugin sees it: the loader, with ``services`` the plugin's own bound view (the raw map is not reachable through it)."""

    __slots__ = ("__weakref__",)

    def __init__(self, loader: Any, services: Any) -> None:
        _VIEWED[self] = (loader, services)

    @property
    def services(self) -> Any:
        return _VIEWED[self][1]

    def __getattr__(self, name: str) -> Any:
        if name.startswith("_"):
            raise AttributeError(name)
        return getattr(_VIEWED[self][0], name)

    def __setattr__(self, name: str, value: Any) -> None:
        setattr(_VIEWED[self][0], name, value)


class QdPluginBuilderView:
    """The builder as a plugin the loader initialised sees it (``context.builder``): the same builder, but every way to the shared services (``plugin_services`` and
    ``server_plugins.services``) answers the plugin's own bound view, the one of ``context.services``, never the raw map, and a private name of the builder is not
    reachable.  Like :class:`QdBoundServices` this is not a security boundary (closures, module state and introspection are out of scope): the obvious attribute paths
    are closed."""

    __slots__ = ("__weakref__",)

    def __init__(self, builder: Any, services: Any) -> None:
        _VIEWED[self] = (builder, services)

    @property
    def plugin_services(self) -> Any:
        return _VIEWED[self][1]

    @property
    def server_plugins(self) -> Any:
        builder, services = _VIEWED[self]
        loader = builder.server_plugins
        return _LoaderView(loader, services) if loader is not None else None

    def __getattr__(self, name: str) -> Any:
        if name.startswith("_"):
            raise AttributeError(name)
        return getattr(_VIEWED[self][0], name)

    def __setattr__(self, name: str, value: Any) -> None:
        setattr(_VIEWED[self][0], name, value)


def plugin_builder_view(builder: Any, owner: str, services: Any = None) -> Any:
    """``builder`` as the plugin ``owner`` sees it: ``services`` (default: the builder's registry bound to ``owner``) is the only way to the shared services.  A
    builder with no :class:`QdPluginServices` is handed over as it is."""
    registry = builder.plugin_services
    if not isinstance(registry, QdPluginServices):
        return builder
    return QdPluginBuilderView(builder, services if services is not None else bind_plugin_services(registry, owner))


@dataclass
class _Candidate:
    name: str
    package: str
    version: str
    source: str
    entry: Any
    order: int
    options: dict[str, Any]
    title: Optional[str] = None
    icon: Optional[str] = None
    description: Optional[str] = None
    record: Optional[dict[str, Any]] = None
    #: Its dependencies on other plugins (normalized: the entry's ``plugin`` winning over the record's copy).
    dependencies: dict[str, Any] = field(default_factory=lambda: normalize_plugin_dependencies())
    #: Added in code without a version and none found in the environment ("0.0.0" shown): satisfies only ``*``.
    version_unknown: bool = False
    #: What it declared it does beyond its server (``QD_PLUGIN_CAPABILITIES``; the entry's ``plugin`` winning over the record's copy).
    capabilities: list[str] = field(default_factory=list)


def _dependency_fields(
    candidate: _Candidate, resolved: Optional[QdPluginResolved], dependencies: list[dict[str, Any]],
) -> dict[str, Any]:
    """The dependency fields of a state (keyword arguments of ``QdServerPluginState``; absent when the plugin declares
    none and nothing needs it)."""
    declared = plugin_dependency_fields(candidate.dependencies)
    out: dict[str, Any] = dict(plugin_capability_fields(candidate.capabilities))
    if "requires" in declared:
        out["requires"] = declared["requires"]
    if "optional" in declared:
        out["optional"] = declared["optional"]
    if "requiresCapability" in declared:
        out["requires_capability"] = declared["requiresCapability"]
    if "provides" in declared:
        out["provides"] = declared["provides"]
    if dependencies:
        out["dependencies"] = [
            {**d, **({"providedBy": list(d["providedBy"])} if d.get("providedBy") else {})} for d in dependencies
        ]
    if resolved is not None and resolved.dependents:
        out["dependents"] = list(resolved.dependents)
    return out


def _installed_fields(fields: dict[str, Any]) -> dict[str, Any]:
    """The same fields for the installed list (``QdInstalledPlugin``)."""
    out: dict[str, Any] = {}
    for key in ("requires", "optional"):
        if key in fields:
            out[key] = dict(fields[key])
    for key in ("requires_capability", "provides", "capabilities", "dependents"):
        if key in fields:
            out[key] = tuple(fields[key])
    if "dependencies" in fields:
        out["dependencies"] = tuple(dict(d) for d in fields["dependencies"])
    return out


def _order_of(*values: Any) -> int:
    for v in values:
        if isinstance(v, (int, float)) and not isinstance(v, bool) and v == v and abs(v) != float("inf"):
            return int(v)
    return QD_PLUGIN_LOAD_ORDER.DEFAULT


def _entry_of(entry: Any) -> tuple[Any, Any]:
    """``create_plugin`` and its module from an entry module or the function."""
    if inspect.ismodule(entry):
        fn = getattr(entry, "create_plugin", None)
        return (fn if callable(fn) else None), entry
    if callable(entry):
        return entry, sys.modules.get(getattr(entry, "__module__", "") or "")
    return None, None


def _info_of(value: Any) -> Optional[QdPluginEntryInfo]:
    if isinstance(value, QdPluginEntryInfo):
        info = value
    elif isinstance(value, dict) and isinstance(value.get("id"), str) and isinstance(value.get("package"), str):
        info = QdPluginEntryInfo(**{
            k: value.get(k) for k in (
                "id", "package", "version", "title", "icon", "description", "requires", "optional", "provides",
            )
        }, requires_capability=value.get("requires_capability", value.get("requiresCapability")))
    else:
        return None
    if not is_valid_server_plugin_name(info.id) or not is_valid_server_plugin_package(info.package):
        raise ValueError(f"invalid plugin info: {info.id} ({info.package})")
    return info


def _is_config_value(value: Any) -> bool:
    """A value a setting can take from code options (JSON data; not a pool, a store or a function)."""
    if value is None or isinstance(value, (str, bool)):
        return True
    if isinstance(value, (int, float)):
        return value == value and abs(value) != float("inf")
    if isinstance(value, (list, tuple)):
        return all(_is_config_value(v) for v in value)
    if isinstance(value, dict):
        return all(isinstance(k, str) and _is_config_value(v) for k, v in value.items())
    return False


#: What the connections and secrets features write into the data folder: it does not tell that the server existed before them.
_FEATURE_FILES = frozenset({"connections.json", "secrets.json", "secrets.key", "secrets-usage.json"})


def server_existed_before(data_dir: str) -> bool:
    """Whether the server existed before the connections feature: its data folder holds a file or folder other than what the feature itself writes.  A
    folder that does not exist or is empty is a fresh server.  Taken before the start writes anything."""
    try:
        return any(name not in _FEATURE_FILES for name in os.listdir(data_dir))
    except OSError:
        return False


def with_code_defaults(sections: list[Any], options: dict[str, Any]) -> list[Any]:
    """The sections with the code's options as the defaults of the settings they name (source ``code``); options that
    are not settings, or not JSON data, are left to the plugin."""
    if not options:
        return list(sections)
    out = []
    for section in sections:
        settings = []
        for s in section.settings:
            value = options.get(s.key)
            if s.key in options and value is not None and _is_config_value(value) and s.mutable:
                s = replace(s, default=list(value) if isinstance(value, tuple) else value, source="code")
            settings.append(s)
        out.append(replace(section, settings=settings))
    return out


def importlib_invalidate() -> None:
    import importlib

    importlib.invalidate_caches()


def _cache_namespace(name: str, package: str) -> str:
    """The cache namespace of a plugin: its id (letters, digits, ``.``, ``_``, ``-``)."""
    import re

    return re.sub(r"[^a-z0-9._-]", "-", (name or package).lower()) or "plugin"
