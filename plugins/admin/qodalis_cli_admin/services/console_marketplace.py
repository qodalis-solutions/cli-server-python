"""Console plugins from the marketplace: browse its catalog of Console plugins (``kind=dashboard``, the wire value
every marketplace understands; records of kind ``console`` are accepted too), install, update and remove plugins at
runtime (bundles from jsDelivr then unpkg, checked against the marketplace's sha384 before anything is stored),
keep them in ``<dir>/<name>/<version>/`` with ``<dir>/installed.json`` (written atomically), register each as a
Console extension and serve its files at ``/qcli/modules/<id>/``.  The same contract and JSON as the Node server.

The old names (``DashboardMarketplace``, ``DASHBOARD_*``, ``dashboard_plugin_*``, ...) are deprecated aliases, also
importable from the old module :mod:`qodalis_cli_admin.services.dashboard_marketplace`."""

from __future__ import annotations

import asyncio
import contextlib
import base64
import functools
import hashlib
import json
import logging
import os
import re
import secrets
import shutil
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, AsyncIterator, Awaitable, Callable, Mapping, Optional
from urllib.parse import quote, urlencode

from qodalis_cli_server_abstractions.audit import AuditEntry
from qodalis_cli_server_abstractions.config import validate_cli_config_value
from qodalis_cli_server_abstractions.console_modules import (
    CONSOLE_MODULES_PREFIX,
    console_module_page,
    official_console_module_id,
)
from qodalis_cli_server_abstractions.permission_aliases import (
    CONSOLE_INSTALL_PERMISSION,
    DASHBOARD_INSTALL_PERMISSION,
)

from .plugins_folder import DATA_DIR_HINT, plugins_folder_error
from .store_list_cache import StoreListCache
from .console_plugin_config import (
    CONSOLE_PLUGINS_CONFIG_PROVIDER_ID,
    ConsolePluginConfig,
    ConsolePluginsConfigProvider,
    parse_console_plugin_config,
    validate_console_plugin_config_values,
)

logger = logging.getLogger("qcli-admin")

#: The Console extension API this server's Console implements; versions needing a newer one are refused.
CONSOLE_API_VERSION = 1
DEFAULT_MARKETPLACE_URL = "https://plugins.qodalis.com"
#: The folder installed Console plugins are kept in, below the data directory.
CONSOLE_PLUGINS_FOLDER = "console-plugins"
#: The folder's old name, moved to :data:`CONSOLE_PLUGINS_FOLDER` on the first start.
LEGACY_CONSOLE_PLUGINS_FOLDER = "dashboard-plugins"
#: Where installed Console plugins are kept, relative to the working directory.
DEFAULT_CONSOLE_PLUGINS_DIR = os.path.join("qcli-data", CONSOLE_PLUGINS_FOLDER)
#: CDNs the bundles are downloaded from, in order (jsDelivr, then unpkg).
DEFAULT_CONSOLE_PLUGIN_CDNS: tuple[str, ...] = ("https://cdn.jsdelivr.net/npm", "https://unpkg.com")
#: The most bytes one file of a Console plugin may have.
CONSOLE_PLUGIN_MAX_FILE_BYTES = 5 * 1024 * 1024
#: The public API of the marketplace, below its URL.
MARKETPLACE_API_PATH = "/api/v1/qcli/marketplace"
#: The event published when a marketplace plugin is installed, updated or removed (audience ``admin:access``).
#: Published back to back with :data:`LEGACY_CONSOLE_EXTENSIONS_CHANGED_EVENT` (same payload).
CONSOLE_EXTENSIONS_CHANGED_EVENT = "console:extensions-changed"
#: The event's old name, still published next to :data:`CONSOLE_EXTENSIONS_CHANGED_EVENT` (Consoles before the
#: rename listen to it).
LEGACY_CONSOLE_EXTENSIONS_CHANGED_EVENT = "dashboard:extensions-changed"
INSTALL_POLICIES = ("verified", "listed", "off")
#: Every plugin lookup names its kind: the marketplace answers 404 for a plugin of another kind, or none given.  The
#: wire value stays ``dashboard`` (every marketplace understands it).
_KIND_QUERY = "kind=dashboard"
#: The kinds of a Console plugin in marketplace records: ``dashboard`` (the wire value), ``console`` (accepted).
_CONSOLE_KINDS = ("dashboard", "console")

_NPM_NAME = re.compile(r"(?:@[a-z0-9\-~][a-z0-9\-._~]*/)?[a-z0-9\-~][a-z0-9\-._~]*")
_SEMVER = re.compile(
    r"(\d+)\.(\d+)\.(\d+)(?:-([0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*))?(?:\+[0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*)?"
)
_EXTENSION_ID = re.compile(r"[a-z0-9][a-z0-9-]{0,39}")
_FILE_PATH = re.compile(r"[A-Za-z0-9_-][A-Za-z0-9._-]*(?:/[A-Za-z0-9_-][A-Za-z0-9._-]*)*")
_INTEGRITY = re.compile(r"sha384-[A-Za-z0-9+/]+={0,2}")
_SERVED = re.compile(r"/([a-z0-9][a-z0-9-]{0,39})(/.*)?")
INSTALLED_FILE = "installed.json"


def is_console_plugin_kind(kind: Any) -> bool:
    """True for a marketplace record's kind that is a Console plugin: ``dashboard`` (the wire value) or ``console``."""
    return kind in _CONSOLE_KINDS


def resolve_console_plugins_dir(data_dir: str, log: Optional[logging.Logger] = None) -> str:
    """The folder of the installed Console plugins below ``data_dir``: ``<data_dir>/console-plugins``.  When only the
    old ``<data_dir>/dashboard-plugins`` exists, it is renamed to the new name (one log line); when the rename fails,
    the old folder is used where it is (with a warning), so the installed plugins stay loaded.  Nothing is created."""
    log = log or logger
    new = os.path.join(data_dir, CONSOLE_PLUGINS_FOLDER)
    legacy = os.path.join(data_dir, LEGACY_CONSOLE_PLUGINS_FOLDER)
    if os.path.exists(new) or not os.path.exists(legacy):
        return new
    try:
        os.rename(legacy, new)
    except OSError as exc:
        log.warning("could not move the Console plugins folder %s to %s, using it where it is: %s", legacy, new, exc)
        return legacy
    log.info("moved the Console plugins folder %s to %s", legacy, new)
    return new


def same_console_plugin(a: Any, b: Any) -> bool:
    """True when two package names are the same Console plugin: equal, or the same official module under either name
    family (``@qodalis/console-module-<id>`` and the old ``@qodalis/cli-dashboard-module-<id>``)."""
    if a == b:
        return True
    module_id = official_console_module_id(a)
    return module_id is not None and module_id == official_console_module_id(b)


@dataclass
class MarketplaceResponse:
    """What the marketplace client reads of an HTTP response."""

    status: int
    body: bytes = b""
    headers: Mapping[str, str] = field(default_factory=dict)

    @property
    def ok(self) -> bool:
        return 200 <= self.status < 300

    def json(self) -> Any:
        return json.loads(self.body.decode("utf-8"))


#: The HTTP client of the marketplace and the CDNs: ``await fetch(url, headers, timeout)`` (tests pass a fake).
MarketplaceFetch = Callable[[str, Mapping[str, str], float], Awaitable[MarketplaceResponse]]


async def default_marketplace_fetch(url: str, headers: Mapping[str, str], timeout: float) -> MarketplaceResponse:
    """GETs ``url`` with the standard library (in a thread); reads at most 5 MB and a byte."""

    def get() -> MarketplaceResponse:
        request = urllib.request.Request(url, headers={"User-Agent": "qodalis-cli-server-python", **headers})
        try:
            with urllib.request.urlopen(request, timeout=timeout) as res:  # noqa: S310 - https URLs of the options
                return MarketplaceResponse(
                    res.status, res.read(CONSOLE_PLUGIN_MAX_FILE_BYTES + 1), {k.lower(): v for k, v in res.headers.items()},
                )
        except urllib.error.HTTPError as exc:
            return MarketplaceResponse(exc.code, b"", {})

    return await asyncio.to_thread(get)


class ConsoleMarketplaceError(Exception):
    """A refused or failed marketplace operation: the HTTP status and the ``{ error }`` text (``errors``: per-key
    messages of settings)."""

    def __init__(
        self, status: int, message: str, errors: Optional[dict[str, str]] = None,
        details: Optional[dict[str, Any]] = None,
    ) -> None:
        super().__init__(message)
        self.status = status
        self.message = message
        self.errors = errors
        #: More fields of the error's body (``code``, ``plan``, ``dependents``, ``installed``).
        self.details = details


@dataclass
class ConsoleMarketplaceActor:
    """Who installs or removes a plugin (``installedBy`` and the audit log)."""

    user_name: str
    user_id: Optional[str] = None
    #: A caller who is not signed in (a command on a server without sign-in): changes are refused unless the
    #: server allows it (``allow_anonymous_admin``).
    anonymous: bool = False


def require_signed_in(actor: ConsoleMarketplaceActor, allowed: Callable[[], bool], permission: str) -> None:
    """403 when ``actor`` is not signed in and the server does not let such callers change it (as on Node)."""
    if actor.anonymous and not allowed():
        raise ConsoleMarketplaceError(
            403, f"sign-in required: protect the server (users plugin) or set allow_anonymous_admin=True ({permission})",
        )


@dataclass
class ConsoleMarketplaceOptions:
    """The admin plugin's marketplace options (``CliAdminBuilder.set_marketplace``)."""

    #: The marketplace (default ``https://plugins.qodalis.com``).
    url: Optional[str] = None
    #: ``verified`` (default): listed versions of verified publishers only; ``listed``: any listed version;
    #: ``off``: browse only.
    install: Optional[str] = None
    #: Where installed plugins are kept.  The admin plugin defaults it to ``<data_dir>/console-plugins`` (the server's
    #: ``data_dir``, else ``QCLI_DATA_DIR``, else ``./qcli-data``); a ``ConsoleMarketplace`` built directly uses
    #: ``./qcli-data/console-plugins``.  An old ``dashboard-plugins`` folder next to it is moved to the new name
    #: (:func:`resolve_console_plugins_dir`); a ``dir`` given is used as given.
    dir: Optional[str] = None
    #: The HTTP client for the marketplace and the CDNs (default: the standard library's).
    fetch: Optional[MarketplaceFetch] = None
    #: The CDNs bundles are downloaded from, in order (default jsDelivr, then unpkg).
    cdns: Optional[list[str]] = None
    #: Timeout of each request in seconds (default 15).
    timeout: float = 15.0
    #: Server plugins: the package index (default ``https://pypi.org``).
    pypi_url: Optional[str] = None
    #: Server plugins: runs pip (default ``sys.executable -m pip``; tests pass a fake).
    pip: Optional[Callable[[list[str]], Awaitable[Any]]] = None
    #: Server plugins: the HTTP client of wheel downloads (default: ``fetch`` when given, else the standard library's).
    download: Optional[MarketplaceFetch] = None
    #: Server plugins: the server's version (default: the installed ``qodalis-cli-server``'s).
    server_version: Optional[str] = None
    #: Server plugins: the dependencies a plugin may bring when the marketplace pins none (names, or ``prefix*``).
    trusted_dependencies: Optional[list[str]] = None


@dataclass
class ConsoleMarketplaceDeps:
    """Where the plugins' pages go and what the marketplace reports to."""

    #: The registered extensions' ids, now.
    extension_ids: Callable[[], list[str]]
    #: Adds a Console extension (raises ``ValueError`` when the id is taken or it is invalid).
    add_extension: Callable[[Mapping[str, Any]], Any]
    #: Removes a Console extension by id.
    remove_extension: Callable[[str], bool]
    #: The server plugin packages installed (``GET /plugins/installed``), for ``requires.installed``.
    server_plugins: Callable[[], list[str]] = lambda: []
    #: The audit sink, read on every change (an async function taking an ``AuditEntry``).
    audit: Callable[[], Any] = lambda: None
    #: Publishes an event to holders of ``admin:access``.
    publish: Optional[Callable[[str, dict[str, Any]], Awaitable[None]]] = None
    #: Publishes ``config:changed`` (audience ``config:read``) when an install, update or removal changes stored settings.
    publish_config_changed: Optional[Callable[[dict[str, Any]], Awaitable[None]]] = None
    #: Resolves once the config providers have their stores (``builder.config.ready``): awaited before the settings
    #: are read or written, so they go to the store the server resolved for ``console-plugins`` (or its old id
    #: ``dashboard-plugins``).
    config_ready: Optional[Callable[[], Awaitable[None]]] = None
    #: The registered extensions now, in their JSON shape (``id``, ``version``, ``package``), for the pages the host
    #: adds in code; default: :attr:`extension_ids` only.
    extensions: Optional[Callable[[], list[Mapping[str, Any]]]] = None
    #: Whether callers who are not signed in may install, update and remove (the server's ``allow_anonymous_admin``,
    #: or a protected server); default false.
    anonymous_allowed: Callable[[], bool] = lambda: False
    #: What to do when the plugins folder cannot be written (default: set ``data_dir`` or ``QCLI_DATA_DIR``).
    folder_hint: Optional[str] = None


def is_valid_console_plugin_name(name: Any) -> bool:
    """True for a valid npm package name (lower case, optionally scoped, at most 214 characters)."""
    return isinstance(name, str) and len(name) <= 214 and _NPM_NAME.fullmatch(name) is not None


def is_valid_console_plugin_version(version: Any) -> bool:
    """True for a semver version (``1.2.3``, ``1.2.3-beta.1``)."""
    return isinstance(version, str) and len(version) <= 64 and _SEMVER.fullmatch(version) is not None


def console_plugin_dir_name(name: str) -> str:
    """The directory a package is kept in: the name with the scope's ``/`` as ``+`` (``@acme/tickets`` ->
    ``@acme+tickets``), which no npm name contains, so names never clash or leave the storage directory.
    Raises 400 for an invalid name."""
    if not is_valid_console_plugin_name(name):
        raise ConsoleMarketplaceError(400, "invalid package name")
    return name.replace("/", "+", 1)


def console_plugin_id(name: str, extension_id: Any = None) -> Optional[str]:
    """The Console extension id of a package: an official module of either name family
    (``@qodalis/console-module-<id>``, ``@qodalis/cli-dashboard-module-<id>``) -> ``<id>``, else the extension's own id
    (the marketplace record's ``extension.id``), else the package's own name (scope dropped, ``console-module-`` /
    ``console-plugin-``, then ``cli-dashboard-`` and ``module-``/``plugin-`` prefixes dropped, other characters as
    ``-``, at most 40).  ``None`` when nothing fits."""
    official = official_console_module_id(name)
    if official:
        return official
    if isinstance(extension_id, str) and _EXTENSION_ID.fullmatch(extension_id):
        return extension_id
    base = name.split("/")[-1]
    base = re.sub(r"^console-(?:module|plugin)-", "", base)
    base = re.sub(r"^cli-dashboard-(?:module-|plugin-)?", "", base)
    base = re.sub(r"[^a-z0-9-]+", "-", base)
    base = re.sub(r"^-+", "", base)[:40]
    base = re.sub(r"-+$", "", base)
    return base if _EXTENSION_ID.fullmatch(base) else None


def compare_console_plugin_versions(a: str, b: str) -> int:
    """Compares two semver versions (prereleases before their release); a non-semver text compares as text."""
    pa, pb = _SEMVER.fullmatch(a), _SEMVER.fullmatch(b)
    if not pa or not pb:
        return -1 if a < b else 1 if a > b else 0
    for i in (1, 2, 3):
        d = int(pa.group(i)) - int(pb.group(i))
        if d:
            return 1 if d > 0 else -1
    xa, xb = pa.group(4), pb.group(4)
    if not xa and not xb:
        return 0
    if not xa:
        return 1
    if not xb:
        return -1
    sa, sb = xa.split("."), xb.split(".")
    for i in range(max(len(sa), len(sb))):
        if i >= len(sa):
            return -1
        if i >= len(sb):
            return 1
        na, nb = sa[i].isdigit(), sb[i].isdigit()
        if na and nb:
            d = int(sa[i]) - int(sb[i])
            if d:
                return 1 if d > 0 else -1
        elif na != nb:
            return -1 if na else 1
        elif sa[i] != sb[i]:
            return -1 if sa[i] < sb[i] else 1
    return 0


def sha384_integrity(data: bytes) -> str:
    """``sha384-<base64>`` of the bytes (Subresource Integrity)."""
    return "sha384-" + base64.b64encode(hashlib.sha384(data).digest()).decode("ascii")


def python_server_package(server_packages: Any) -> Optional[str]:
    """The Python server package a plugin needs: ``serverPackages.python`` (``{node, python, dotnet}``), or the
    ``pypi`` entry of the marketplace's list form (``[{"ecosystem": "pypi", "name": ...}]``)."""
    if isinstance(server_packages, list):
        entry = next((p for p in server_packages if isinstance(p, dict) and p.get("ecosystem") == "pypi"), None)
        name = entry.get("name") if entry else None
        return name if isinstance(name, str) and name else None
    if isinstance(server_packages, dict):
        name = server_packages.get("python")
        return name if isinstance(name, str) and name else None
    return None


_VERSION_KEY = functools.cmp_to_key(compare_console_plugin_versions)


def _positive_int(value: Any) -> Optional[int]:
    return value if isinstance(value, int) and not isinstance(value, bool) and value > 0 else None


def _api_of(record: Any) -> int:
    """The Console API a record needs: ``consoleApi``, else its old name ``dashboardApi``, else 1."""
    if not isinstance(record, Mapping):
        return 1
    api = _positive_int(record.get("consoleApi"))
    if api is None:
        api = _positive_int(record.get("dashboardApi"))
    return api if api is not None else 1


def _is_console_version(v: Mapping[str, Any], plugin: Mapping[str, Any]) -> bool:
    """True when a version record is a Console bundle (its own ``kind``, else the plugin's: ``dashboard`` or
    ``console``)."""
    return is_console_plugin_kind(v.get("kind") if v.get("kind") is not None else plugin.get("kind"))


def _listed_versions(plugin: Mapping[str, Any]) -> list[dict[str, Any]]:
    versions = [
        v for v in plugin.get("versions") or []
        if isinstance(v, dict) and is_valid_console_plugin_version(v.get("version"))
        and v.get("status") == "listed" and _is_console_version(v, plugin)
    ]
    return sorted(versions, key=lambda v: _VERSION_KEY(v["version"]), reverse=True)


def _latest_fitting(plugin: Mapping[str, Any]) -> Optional[dict[str, Any]]:
    """The newest listed version this Console can run."""
    return next((v for v in _listed_versions(plugin) if _api_of(v) <= CONSOLE_API_VERSION), None)


def _latest_listed(plugin: Mapping[str, Any]) -> Optional[dict[str, Any]]:
    """The newest listed version, whatever API it needs."""
    versions = _listed_versions(plugin)
    return versions[0] if versions else None


def _planned_files(files: Any) -> list[dict[str, Any]]:
    """The files to store: exactly one ``.js`` (as ``extension.js``) and at most one ``.css`` (``extension.css``)."""
    invalid = ConsoleMarketplaceError(502, "invalid plugin store record: files")
    if not isinstance(files, list) or not files or len(files) > 2:
        raise invalid
    out: list[dict[str, Any]] = []
    for f in files:
        path = f.get("path") if isinstance(f, dict) else None
        if not isinstance(path, str) or not _FILE_PATH.fullmatch(path) or any(s in (".", "..") for s in path.split("/")):
            raise invalid
        integrity = f.get("integrity")
        if not isinstance(integrity, str) or not _INTEGRITY.fullmatch(integrity):
            raise invalid
        file = "extension.js" if path.endswith(".js") else "extension.css" if path.endswith(".css") else None
        if file is None or any(o["file"] == file for o in out):
            raise invalid
        size = f.get("size")
        if size is not None and (not isinstance(size, (int, float)) or isinstance(size, bool) or size < 0):
            raise invalid
        if isinstance(size, (int, float)) and size > CONSOLE_PLUGIN_MAX_FILE_BYTES:
            raise ConsoleMarketplaceError(502, f"file too large: {path}")
        entry: dict[str, Any] = {"file": file, "path": path, "integrity": integrity}
        if size is not None:
            entry["size"] = size
        out.append(entry)
    if not any(o["file"] == "extension.js" for o in out):
        raise invalid
    return out


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _installed_view(r: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "name": r["name"], "version": r["version"], "title": r["title"], "icon": r.get("icon"), "id": r["id"],
        "installedAt": r["installedAt"], "installedBy": r["installedBy"], "hasConfig": bool(r.get("config")),
    }


def _config_values_of(config: Any) -> dict[str, Any]:
    """The ``config`` of an install or update: ``{ key: value }``; absent or ``None`` is none.  400 for anything else."""
    if config is None:
        return {}
    if not isinstance(config, dict):
        raise ConsoleMarketplaceError(400, "config must be an object")
    return dict(config)


def _check_config_values(config: Optional[ConsolePluginConfig], values: Mapping[str, Any]) -> None:
    """400 ``validation failed`` with per-key errors when values do not fit the settings."""
    errors = validate_console_plugin_config_values(config, values)
    if errors:
        raise ConsoleMarketplaceError(400, "validation failed", errors)


def _settings_of(name: str, target: Mapping[str, Any]) -> tuple[Optional[ConsolePluginConfig], Optional[str]]:
    """A version's settings; a bad record (a secret, invalid rules or defaults) installs without them, with a warning."""
    try:
        return parse_console_plugin_config(target.get("config")), None
    except ValueError as exc:
        return None, f"the settings of {name}@{target['version']} are invalid and were ignored: {exc}"


def _record_config(record: Mapping[str, Any]) -> Optional[ConsolePluginConfig]:
    """The settings kept with an installed plugin (already checked when installed or loaded)."""
    try:
        return parse_console_plugin_config(record.get("config"))
    except ValueError:
        return None


@dataclass
class _ServedPlugin:
    record: dict[str, Any]
    app: Any


class ConsoleMarketplace:
    """Console plugins from the marketplace (see the module's docstring)."""

    def __init__(self, options: ConsoleMarketplaceOptions, deps: ConsoleMarketplaceDeps) -> None:
        self.lists = StoreListCache("console")
        url = (options.url or DEFAULT_MARKETPLACE_URL).strip().rstrip("/")
        if not re.match(r"^https?://[^/\s]+", url, re.IGNORECASE):
            raise ValueError(f"invalid plugin store url: {options.url}")
        install = options.install or "verified"
        if install not in INSTALL_POLICIES:
            raise ValueError(f"invalid plugin store install policy: {install}")
        self.url = url
        self.install = install
        self.dir = os.path.abspath(options.dir or resolve_console_plugins_dir(os.path.abspath("qcli-data")))
        self._fetch: MarketplaceFetch = options.fetch or default_marketplace_fetch
        self._cdns = [c.rstrip("/") for c in (options.cdns or list(DEFAULT_CONSOLE_PLUGIN_CDNS))]
        self._timeout = options.timeout
        self._deps = deps
        self._plugins: dict[str, _ServedPlugin] = {}
        #: The ``console-plugins`` config provider (alias ``dashboard-plugins``): a section per installed plugin with
        #: settings (registered by
        #: the admin plugin).
        self.config = ConsolePluginsConfigProvider()
        # One lock per event loop (a test client may run each request on its own loop)
        self._locks: dict[int, asyncio.Lock] = {}

    def info(self) -> dict[str, Any]:
        """``GET /``: the marketplace, the install policy and the Console API this server runs (``consoleApi``, and
        ``dashboardApi`` for older Consoles)."""
        return {
            "marketplaceUrl": self.url, "install": self.install,
            "consoleApi": CONSOLE_API_VERSION, "dashboardApi": CONSOLE_API_VERSION,
        }

    def has_extension(self, extension_id: str) -> bool:
        """True when ``extension_id`` is the page of an installed marketplace plugin."""
        return extension_id in self._plugins

    # ------------------------------------------------------------------ browsing

    async def search(self, query: Optional[str] = None, page: Optional[int] = None, page_size: Optional[int] = None) -> dict[str, Any]:
        """``GET /plugins``: the marketplace's Console plugins, annotated.  502 when it is unreachable.  Asks with
        ``kind=dashboard&dashboardApi=<n>``, which every marketplace understands."""
        params: dict[str, str] = {"kind": "dashboard", "dashboardApi": str(CONSOLE_API_VERSION)}
        if query and query.strip():
            params["query"] = query.strip()[:200]
        if page is not None:
            params["page"] = str(page)
        if page_size is not None:
            params["pageSize"] = str(page_size)
        qs = urlencode(params)
        body = await self.lists.read(f"search:{qs}", lambda: self._get_json(f"/plugins?{qs}"))
        if not isinstance(body, dict) or not isinstance(body.get("items"), list):
            raise ConsoleMarketplaceError(502, "plugin store unreachable")
        everything = body["items"]
        # Only Console plugins (kind ``dashboard``, or ``console``), whatever an older marketplace sends
        items = [
            i for i in everything
            if isinstance(i, dict) and is_valid_console_plugin_name(i.get("name")) and is_console_plugin_kind(i.get("kind"))
        ]
        # A marketplace that ignored the kind filter counted its other plugins too: its total only holds when it
        # sent nothing else
        filtered = len(items) == len(everything)
        total = body.get("total")
        return {
            "items": [{**item, **self._annotate(item)} for item in items],
            "total": total if filtered and isinstance(total, int) and not isinstance(total, bool) else len(items),
            "page": body["page"] if isinstance(body.get("page"), int) else (page if page is not None else 1),
            "pageSize": body["pageSize"] if isinstance(body.get("pageSize"), int) else (page_size if page_size is not None else len(items)),
        }

    async def details(self, name: str) -> dict[str, Any]:
        """``GET /plugins/{name}``: one plugin with its versions, annotated.  404 or 502."""
        plugin = await self.lists.read(f"details:{name}", lambda: self._fetch_plugin(name))
        versions = []
        for v in plugin.get("versions") or []:
            if not isinstance(v, dict):
                continue
            reason = self._version_blocked_reason(plugin, v)
            versions.append({**v, "allowed": not reason, **({"blockedReason": reason} if reason else {})})
        return {**plugin, "versions": versions, **self._annotate(plugin)}

    def added_in_code(self, name: Any, extension_id: Any = None) -> Optional[Mapping[str, Any]]:
        """The page the host adds in code for the package ``name``: one whose ``package`` is ``name``, else (a page
        without one) the page of an official module's id (``@qodalis/console-module-<id>``, or the old
        ``@qodalis/cli-dashboard-module-<id>``; a page built from either name matches both). Marketplace installs
        are not code."""
        if not isinstance(name, str):
            return None
        listed = self._deps.extensions() if self._deps.extensions else [{"id": i} for i in self._deps.extension_ids()]
        pages = [e for e in listed if e.get("id") not in self._plugins]
        by_package = next(
            (e for e in pages if isinstance(e.get("package"), str) and same_console_plugin(e.get("package"), name)), None,
        )
        if by_package is not None:
            return by_package
        if not official_console_module_id(name):
            return None
        extension_id = console_plugin_id(name, extension_id)
        return next((e for e in pages if not e.get("package") and e.get("id") == extension_id), None)

    def _annotate(self, item: Mapping[str, Any]) -> dict[str, Any]:
        record = self._record_of(item.get("name"))
        ext = item.get("extension") if isinstance(item.get("extension"), Mapping) else {}
        code = None if record else self.added_in_code(item.get("name"), ext.get("id"))
        installed: Optional[dict[str, Any]] = (
            {"version": record["version"], "source": "marketplace"} if record
            else {"version": code.get("version") if isinstance(code.get("version"), str) else None, "source": "code"} if code
            else None
        )
        if isinstance(item.get("versions"), list):
            fitting = _latest_fitting(item)
            latest = fitting.get("version") if fitting else None
            listed = _latest_listed(item)
            api = _api_of(fitting) if fitting else _api_of(listed)
        else:
            latest = item.get("version") if item.get("version") is not None else item.get("latest")
            api = _api_of(item)
        # An official module installed under its old package name: the entry under the new name is its update
        renamed = bool(record) and record["name"] != item.get("name")
        blocked = self._blocked_reason(item, api)
        server_package = python_server_package(item.get("serverPackages"))
        out: dict[str, Any] = {
            "installed": installed,
            "updateAvailable": bool(
                installed and installed["version"] and is_valid_console_plugin_version(latest)
                and is_valid_console_plugin_version(installed["version"])
                and (
                    compare_console_plugin_versions(latest, installed["version"]) >= 0 if renamed
                    else compare_console_plugin_versions(latest, installed["version"]) > 0
                )
            ),
            "allowed": not blocked,
        }
        if blocked:
            out["blockedReason"] = blocked
        out["requires"] = (
            {"serverPackage": server_package, "installed": server_package in self._deps.server_plugins()}
            if server_package else None
        )
        return out

    def _blocked_reason(self, item: Mapping[str, Any], api: int) -> Optional[str]:
        """Why the trust policy or the API refuses a plugin."""
        if self.install == "off":
            return "install disabled"
        publisher = item.get("publisher")
        if self.install == "verified" and not (isinstance(publisher, dict) and publisher.get("verified") is True):
            return "unverified publisher"
        if api > CONSOLE_API_VERSION:
            return f"needs Console API {api}"
        return None

    def _version_blocked_reason(self, plugin: Mapping[str, Any], v: Mapping[str, Any]) -> Optional[str]:
        reason = self._blocked_reason(plugin, _api_of(v))
        if reason:
            return reason
        if not _is_console_version(v, plugin):
            return "not a Console plugin"
        if v.get("status") != "listed":
            return f"version {v.get('status') or 'not listed'}"
        return None

    async def _get_json(self, path: str) -> Any:
        """GETs a path of the marketplace's public API: its JSON, ``None`` for a 404, 502 otherwise."""
        try:
            res = await self._fetch(f"{self.url}{MARKETPLACE_API_PATH}{path}", {"Accept": "application/json"}, self._timeout)
        except Exception:
            raise ConsoleMarketplaceError(502, "plugin store unreachable") from None
        if res.status == 404:
            return None
        if not res.ok:
            raise ConsoleMarketplaceError(502, "plugin store unreachable")
        try:
            return res.json()
        except Exception:
            raise ConsoleMarketplaceError(502, "plugin store unreachable") from None

    async def _fetch_plugin(self, name: Any) -> dict[str, Any]:
        """A plugin's details with its versions.  400 for an invalid name, 404 when the marketplace does not list it.
        A lookup by an official module's old name may answer the entry under its new name (``aliases`` lists the old
        one)."""
        if not is_valid_console_plugin_name(name):
            raise ConsoleMarketplaceError(400, "invalid package name")
        plugin = await self._get_json(f"/plugins/{quote(name, safe='')}?{_KIND_QUERY}")
        if not isinstance(plugin, dict):
            raise ConsoleMarketplaceError(404, f"plugin not found: {name}")
        aliases = plugin.get("aliases")
        aliased = (
            isinstance(aliases, list) and name in aliases and isinstance(plugin.get("name"), str)
            and same_console_plugin(plugin["name"], name)
        )
        if plugin.get("name") != name and not aliased:
            raise ConsoleMarketplaceError(502, "plugin store unreachable")
        return {**plugin, "versions": plugin["versions"] if isinstance(plugin.get("versions"), list) else []}

    # ------------------------------------------------------------------ installed

    def records(self) -> list[dict[str, Any]]:
        """The installed plugins, in installation order."""
        return [json.loads(json.dumps(p.record)) for p in self._plugins.values()]

    def record_of(self, name: Any) -> Optional[dict[str, Any]]:
        """The installed record of ``name``: the same name, else an official module installed under its other name."""
        return self._record_of(name)

    def _record_of(self, name: Any) -> Optional[dict[str, Any]]:
        """The installed record of ``name``: the same name, else an official module installed under its other name."""
        exact = next((p.record for p in self._plugins.values() if p.record["name"] == name), None)
        if exact is not None:
            return exact
        return next((p.record for p in self._plugins.values() if same_console_plugin(p.record["name"], name)), None)

    async def installed(self, check_updates: bool = False) -> list[dict[str, Any]]:
        """``GET /installed``: the installed plugins; with ``check_updates``, ``updateAvailable`` from the
        marketplace (left out of a plugin the marketplace does not answer for)."""

        async def view(r: dict[str, Any]) -> dict[str, Any]:
            out = _installed_view(r)
            if not check_updates:
                return out
            try:
                plugin = await self._fetch_plugin(r["name"])
            except Exception:
                return out
            latest = _latest_fitting(plugin)
            version = latest.get("version") if latest else None
            # Installed under an official module's old name: the entry under the new name is its update
            renamed = plugin.get("name") != r["name"]
            order = compare_console_plugin_versions(version, r["version"]) if version else -1
            out["updateAvailable"] = bool(version) and (order >= 0 if renamed else order > 0)
            return out

        return list(await asyncio.gather(*(view(r) for r in self.records())))

    # ------------------------------------------------------------------ changes

    def _lock(self) -> asyncio.Lock:
        loop = id(asyncio.get_running_loop())
        lock = self._locks.get(loop)
        if lock is None:
            lock = self._locks[loop] = asyncio.Lock()
        return lock

    @contextlib.asynccontextmanager
    async def _exclusive(self) -> AsyncIterator[None]:
        """Runs changes one at a time; a file system error on the plugins folder becomes a 500 naming the folder."""
        async with self._lock():
            try:
                yield
            except OSError as exc:
                message = plugins_folder_error(exc, self.dir, self._deps.folder_hint or DATA_DIR_HINT)
                if message is None:
                    raise
                raise ConsoleMarketplaceError(500, message) from None

    async def install_plugin(
        self, name: Any, version: Any, actor: ConsoleMarketplaceActor, config: Any = None,
    ) -> dict[str, Any]:
        """``POST /installed``: installs ``name`` (the newest fitting version when ``version`` is absent) with the
        values of its settings in ``config`` (``{ key: value }``, checked against the version's settings before
        anything is downloaded: 400 ``validation failed`` with per-key ``errors``).  The installed plugin; ``warnings``
        when the marketplace's settings of the version are invalid (it is installed without settings)."""
        require_signed_in(actor, self._deps.anonymous_allowed, CONSOLE_INSTALL_PERMISSION)
        async with self._exclusive():
            if not is_valid_console_plugin_name(name):
                raise ConsoleMarketplaceError(400, "invalid package name")
            if version is not None and not is_valid_console_plugin_version(version):
                raise ConsoleMarketplaceError(400, "invalid version")
            values = _config_values_of(config)
            existing = self._record_of(name)
            if existing:
                raise ConsoleMarketplaceError(409, f"already installed: {existing['name']}@{existing['version']}")
            code = self.added_in_code(name)
            if code is not None:
                at = f"@{code['version']}" if code.get("version") else ""
                raise ConsoleMarketplaceError(409, f"already added in code: {name}{at}")
            plugin, target = await self._resolve(name, version)
            settings, warning = _settings_of(name, target)
            _check_config_values(settings, values)
            ext = target.get("extension") if isinstance(target.get("extension"), dict) else None
            ext = ext or (plugin.get("extension") if isinstance(plugin.get("extension"), dict) else None) or {}
            extension_id = console_plugin_id(name, ext.get("id"))
            if not extension_id:
                raise ConsoleMarketplaceError(400, f"no Console extension id for {name}")
            if extension_id in self._deps.extension_ids():
                raise ConsoleMarketplaceError(409, f"Console extension already registered: {extension_id}")
            await self._config_ready()
            record = await self._store(name, target, extension_id, plugin, actor)
            if settings is not None:
                record["config"] = settings.to_dict()
            try:
                self._register(record)
            except ValueError as exc:
                shutil.rmtree(self._version_dir(name, target["version"]), ignore_errors=True)
                raise ConsoleMarketplaceError(409, str(exc)) from None
            self._save()
            # A section left from an earlier install of the page (removed while its store was unreachable) starts clean
            leftover = list((await self.config.stored_values(extension_id)).keys())
            given = [k for k, v in values.items() if v is not None]
            changes: dict[str, Any] = {k: None for k in leftover if k not in given}
            changes.update({k: values[k] for k in given})
            await self._write_config(record, changes, actor)
            await self._changed("install", record, actor, extra={"config": given} if given else None)
            out = _installed_view(record)
            if warning:
                out["warnings"] = [warning]
            return out

    async def update_plugin(
        self, name: Any, version: Any, actor: ConsoleMarketplaceActor, config: Any = None,
    ) -> dict[str, Any]:
        """``PUT /installed/{name}``: updates to ``version`` (default: the newest fitting one), with values of its
        settings in ``config`` (checked against the new version's settings before anything is downloaded).  Stored
        values whose key the new version still has and whose value it still accepts are kept, the others deleted
        (``configDropped``).  Returns ``{ plugin, changed, previousVersion, configDropped, warnings? }``; ``changed``
        is false when it already is that version (the given values are applied all the same).

        An official module installed under its old name (``@qodalis/cli-dashboard-module-<id>``) is updated to the
        marketplace's entry under the new name (``@qodalis/console-module-<id>``, which lists the old one in
        ``aliases``), also at the same version: the new package replaces the old record and folder, the page keeps
        its id."""
        require_signed_in(actor, self._deps.anonymous_allowed, CONSOLE_INSTALL_PERMISSION)
        async with self._exclusive():
            if not is_valid_console_plugin_name(name):
                raise ConsoleMarketplaceError(400, "invalid package name")
            if version is not None and not is_valid_console_plugin_version(version):
                raise ConsoleMarketplaceError(400, "invalid version")
            values = _config_values_of(config)
            current = self._record_of(name)
            if not current:
                raise ConsoleMarketplaceError(404, f"not installed: {name}")
            plugin, target = await self._resolve(current["name"], version)
            # The package to install: the marketplace's name (an official module's new name for a record under the
            # old one)
            package = plugin["name"]
            renamed = package != current["name"]
            await self._config_ready()
            if target["version"] == current["version"] and not renamed:
                _check_config_values(_record_config(current), values)
                await self._write_config(current, values, actor)
                return {
                    "plugin": _installed_view(current), "changed": False, "previousVersion": current["version"],
                    "configDropped": [],
                }
            settings, warning = _settings_of(package, target)
            _check_config_values(settings, values)
            # The page keeps its id, so open Consoles and links keep working
            record = await self._store(package, target, current["id"], plugin, actor)
            if settings is not None:
                record["config"] = settings.to_dict()
            self._unregister(current["id"])
            try:
                self._register(record)
            except ValueError as exc:
                self._register(current)
                shutil.rmtree(self._version_dir(package, target["version"]), ignore_errors=True)
                raise ConsoleMarketplaceError(409, str(exc)) from None
            self._save()
            # The old version's files; the whole folder of a package installed under its old name
            if renamed:
                shutil.rmtree(os.path.join(self.dir, console_plugin_dir_name(current["name"])), ignore_errors=True)
            else:
                shutil.rmtree(self._version_dir(package, current["version"]), ignore_errors=True)
            # Stored values the new version still accepts are kept, the others dropped
            stored = await self.config.stored_values(record["id"])
            given = [k for k, v in values.items() if v is not None]
            dropped = [
                key for key, value in stored.items()
                if (entry := settings.entry(key) if settings is not None else None) is None
                or validate_cli_config_value(entry, value) is not None
            ]
            changes: dict[str, Any] = {k: None for k in dropped}
            changes.update(values)
            await self._write_config(record, changes, actor)
            config_dropped = [k for k in dropped if k not in given]
            extra: dict[str, Any] = {}
            if given:
                extra["config"] = given
            if config_dropped:
                extra["configDropped"] = config_dropped
            await self._changed("update", record, actor, current["version"], extra or None)
            out: dict[str, Any] = {
                "plugin": _installed_view(record), "changed": True, "previousVersion": current["version"],
                "configDropped": config_dropped,
            }
            if warning:
                out["warnings"] = [warning]
            return out

    async def remove_plugin(self, name: Any, actor: ConsoleMarketplaceActor) -> dict[str, Any]:
        """``DELETE /installed/{name}``: unregisters the page, deletes its files and its settings."""
        require_signed_in(actor, self._deps.anonymous_allowed, CONSOLE_INSTALL_PERMISSION)
        async with self._exclusive():
            if not is_valid_console_plugin_name(name):
                raise ConsoleMarketplaceError(400, "invalid package name")
            current = self._record_of(name)
            if not current:
                raise ConsoleMarketplaceError(404, f"not installed: {name}")
            self._unregister(current["id"])
            self._save()
            shutil.rmtree(os.path.join(self.dir, console_plugin_dir_name(current["name"])), ignore_errors=True)
            # Its settings go with it
            await self._config_ready()
            keys, config_version = await self.config.clear(current["id"])
            if config_version is not None:
                await self._config_changed(current["id"], keys, config_version, actor)
            await self._changed("remove", current, actor)
            return _installed_view(current)

    async def plugin_config(self, name: Any) -> dict[str, Any]:
        """``GET /installed/{name}/config``: the values of a plugin's settings (stored over defaults) and the
        section's version; ``{ values: {}, version: None }`` for a plugin without settings.  404 when it is not
        installed."""
        if not is_valid_console_plugin_name(name):
            raise ConsoleMarketplaceError(400, "invalid package name")
        record = self._record_of(name)
        if not record:
            raise ConsoleMarketplaceError(404, f"not installed: {name}")
        await self._config_ready()
        return (await self.config.values(record["id"])) or {"values": {}, "version": None}

    async def plugin_info(self, name: Any) -> dict[str, Any]:
        """An installed plugin with its files and its settings' values (``admin console info``): ``{ plugin, files,
        configVersion, settings }``.  404 when it is not installed."""
        if not is_valid_console_plugin_name(name):
            raise ConsoleMarketplaceError(400, "invalid package name")
        record = self._record_of(name)
        if not record:
            raise ConsoleMarketplaceError(404, f"not installed: {name}")
        await self._config_ready()
        current = await self.config.values(record["id"])
        stored = await self.config.stored_values(record["id"]) if current else {}
        settings = _record_config(record)
        return {
            "plugin": _installed_view(record),
            "files": [dict(f) for f in record.get("files") or []],
            "configVersion": current["version"] if current else None,
            "settings": [
                {**e.to_dict(), "value": current["values"].get(e.key) if current else e.default, "isDefault": e.key not in stored}
                for e in (settings.entries if settings is not None else [])
            ],
        }

    async def _config_ready(self) -> None:
        if self._deps.config_ready is not None:
            await self._deps.config_ready()

    async def _write_config(self, record: Mapping[str, Any], changes: Mapping[str, Any], actor: ConsoleMarketplaceActor) -> list[str]:
        """Writes a plugin's setting changes (none: nothing written) and publishes ``config:changed``; the keys written."""
        keys = list(changes.keys())
        if not keys:
            return keys
        config_version = await self.config.write(record["id"], changes)
        await self._config_changed(record["id"], keys, config_version, actor)
        return keys

    async def _config_changed(self, section: str, keys: list[str], version: str, actor: ConsoleMarketplaceActor) -> None:
        if self._deps.publish_config_changed is None:
            return
        try:
            await self._deps.publish_config_changed({
                "provider": CONSOLE_PLUGINS_CONFIG_PROVIDER_ID, "section": section, "keys": keys, "version": version,
                "requiresRestart": False, "store": self.config.store_kind, "user": actor.user_name,
            })
        except Exception as exc:  # noqa: BLE001 - the change is made; the event failing is logged
            logger.error("publishing config:changed failed: %s", exc)

    async def _resolve(self, name: str, version: Optional[str]) -> tuple[dict[str, Any], dict[str, Any]]:
        """The plugin and the version to install, after the kind, trust policy and API checks."""
        plugin = await self._fetch_plugin(name)
        if not is_console_plugin_kind(plugin.get("kind")):
            raise ConsoleMarketplaceError(400, f"not a Console plugin: {name}")
        if self.install == "off":
            raise ConsoleMarketplaceError(403, "install disabled")
        publisher = plugin.get("publisher")
        if self.install == "verified" and not (isinstance(publisher, dict) and publisher.get("verified") is True):
            raise ConsoleMarketplaceError(403, "publisher not verified")
        target: Optional[dict[str, Any]]
        if version:
            target = next((v for v in plugin["versions"] if isinstance(v, dict) and v.get("version") == version), None)
            if not target or target.get("status") != "listed":
                raise ConsoleMarketplaceError(404, f"version not found: {name}@{version}")
            if not _is_console_version(target, plugin):
                raise ConsoleMarketplaceError(400, f"not a Console plugin: {name}@{version}")
            api = _api_of(target)
            if api > CONSOLE_API_VERSION:
                raise ConsoleMarketplaceError(400, f"needs Console API {api}")
        else:
            target = _latest_fitting(plugin)
            if not target:
                newest = _latest_listed(plugin)
                if newest:
                    raise ConsoleMarketplaceError(400, f"needs Console API {_api_of(newest)}")
                raise ConsoleMarketplaceError(404, f"no installable version: {name}")
        if not isinstance(target.get("files"), list) or "config" not in target:
            # A details view without files (an older marketplace) or settings: the version record has them
            record = await self._get_json(
                f"/plugins/{quote(plugin['name'], safe='')}/versions/{quote(target['version'], safe='')}?{_KIND_QUERY}",
            )
            if not isinstance(record, dict) and not isinstance(target.get("files"), list):
                raise ConsoleMarketplaceError(404, f"version not found: {name}@{target['version']}")
            record = record if isinstance(record, dict) else {}
            target = {
                **target,
                "files": target["files"] if isinstance(target.get("files"), list) else record.get("files"),
                "config": target["config"] if target.get("config") is not None else record.get("config"),
            }
        return plugin, target

    async def _store(
        self, name: str, target: Mapping[str, Any], extension_id: str, plugin: Mapping[str, Any], actor: ConsoleMarketplaceActor,
    ) -> dict[str, Any]:
        """Downloads and verifies every file, then stores them in ``<dir>/<name>/<version>/`` (staged, then
        renamed into place)."""
        planned = _planned_files(target.get("files"))
        downloaded: list[tuple[dict[str, Any], bytes]] = []
        for f in planned:
            data = await self._download(name, target["version"], f["path"], f["integrity"])
            downloaded.append(({"file": f["file"], "path": f["path"], "integrity": f["integrity"], "size": len(data)}, data))
        # Verified: now write
        os.makedirs(self.dir, exist_ok=True)
        staging = os.path.join(self.dir, f".staging-{secrets.token_hex(6)}")
        final = self._version_dir(name, target["version"])
        try:
            os.mkdir(staging)
            for info, data in downloaded:
                with open(os.path.join(staging, info["file"]), "wb") as out:
                    out.write(data)
            os.makedirs(os.path.join(self.dir, console_plugin_dir_name(name)), exist_ok=True)
            shutil.rmtree(final, ignore_errors=True)
            os.rename(staging, final)
        except BaseException:
            shutil.rmtree(staging, ignore_errors=True)
            raise
        title = next(
            (t for t in (plugin.get("title"), plugin.get("shortName"), name) if isinstance(t, str) and t.strip()), name,
        )
        record: dict[str, Any] = {"name": name, "version": target["version"], "id": extension_id, "title": title.strip()[:40]}
        if isinstance(plugin.get("icon"), str) and plugin["icon"]:
            record["icon"] = plugin["icon"]
        record["files"] = [info for info, _ in downloaded]
        record["installedAt"] = _now_iso()
        record["installedBy"] = actor.user_name
        return record

    async def _download(self, name: str, version: str, path: str, integrity: str) -> bytes:
        """One file from the first CDN whose bytes match ``integrity``; 502 ``integrity mismatch`` or
        ``download failed``."""
        encoded_path = "/".join(quote(s, safe="") for s in path.split("/"))
        mismatch = False
        for cdn in self._cdns:
            url = f"{cdn}/{name}@{quote(version, safe='')}/{encoded_path}"
            try:
                res = await self._fetch(url, {}, self._timeout)
            except Exception:
                continue
            if not res.ok:
                continue
            length = res.headers.get("content-length") if res.headers else None
            if length is not None and str(length).isdigit() and int(length) > CONSOLE_PLUGIN_MAX_FILE_BYTES:
                continue
            data = res.body
            if len(data) > CONSOLE_PLUGIN_MAX_FILE_BYTES:
                continue
            if sha384_integrity(data) == integrity:
                return data
            mismatch = True
        raise ConsoleMarketplaceError(502, f"integrity mismatch: {path}" if mismatch else f"download failed: {path}")

    def _version_dir(self, name: str, version: str) -> str:
        path = os.path.abspath(os.path.join(self.dir, console_plugin_dir_name(name), version))
        # Valid names and versions never leave the directory; checked all the same
        if not path.startswith(self.dir + os.sep) or not is_valid_console_plugin_version(version):
            raise ConsoleMarketplaceError(400, "invalid version")
        return path

    def _register(self, record: dict[str, Any]) -> None:
        """Adds the plugin's page and serves its files.  Raises ``ValueError`` when the id is taken."""
        extension: dict[str, Any] = {
            "id": record["id"], "title": record["title"], "version": record["version"], "package": record["name"],
        }
        if record.get("icon"):
            extension["icon"] = record["icon"]
        page = console_module_page(
            self._version_dir(record["name"], record["version"]), f"{CONSOLE_MODULES_PREFIX}/{record['id']}", extension,
        )
        try:
            self._deps.add_extension(page.extension)
        except ValueError as exc:
            if "icon" not in page.extension or "already registered" in str(exc):
                raise
            # An icon the Console cannot show is left out
            self._deps.add_extension({k: v for k, v in page.extension.items() if k != "icon"})
        self._plugins[record["id"]] = _ServedPlugin(record=record, app=page.app)
        settings = _record_config(record)
        if settings is not None:
            self.config.set_section(record["id"], record["title"], settings, f"{record['name']}@{record['version']}")
        else:
            self.config.remove_section(record["id"])

    def _unregister(self, extension_id: str) -> None:
        self._deps.remove_extension(extension_id)
        self._plugins.pop(extension_id, None)
        self.config.remove_section(extension_id)

    def _save(self) -> None:
        """Writes ``installed.json`` atomically (a temporary file renamed over it)."""
        os.makedirs(self.dir, exist_ok=True)
        path = os.path.join(self.dir, INSTALLED_FILE)
        temp = f"{path}.{os.getpid()}.{secrets.token_hex(4)}.tmp"
        body = json.dumps({"plugins": [p.record for p in self._plugins.values()]}, indent=2, ensure_ascii=False) + "\n"
        try:
            fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as out:
                out.write(body)
            os.replace(temp, path)
        except BaseException:
            try:
                os.remove(temp)
            except OSError:
                pass
            raise

    async def _changed(
        self, action: str, record: Mapping[str, Any], actor: ConsoleMarketplaceActor, previous: Optional[str] = None,
        extra: Optional[Mapping[str, Any]] = None,
    ) -> None:
        event: dict[str, Any] = {"name": record["name"], "version": record["version"], "id": record["id"]}
        if previous:
            event["previousVersion"] = previous
        properties = {**event, **(extra or {})}
        sink = self._deps.audit()
        if sink is not None:
            try:
                result = sink(AuditEntry(
                    timestamp=int(time.time() * 1000),
                    event=f"console.plugin.{action}",
                    username=actor.user_name,
                    user_id=actor.user_id,
                    actor=actor.user_name,
                    actor_id=actor.user_id,
                    target=record["name"],
                    details=f"{record['name']} {previous} -> {record['version']}" if previous else f"{record['name']}@{record['version']}",
                    properties=properties,
                ))
                if asyncio.iscoroutine(result) or isinstance(result, asyncio.Future):
                    await result
            except Exception as exc:  # noqa: BLE001 - the change is made; the audit failing is logged
                logger.error("audit of a Console plugin change failed: %s", exc)
        if self._deps.publish is not None:
            # Under the new name and the old one (same payload), back to back: Consoles before the rename listen to
            # the old one
            for event_type in (CONSOLE_EXTENSIONS_CHANGED_EVENT, LEGACY_CONSOLE_EXTENSIONS_CHANGED_EVENT):
                try:
                    await self._deps.publish(event_type, {"action": action, **event})
                except Exception as exc:  # noqa: BLE001
                    logger.error("publishing %s failed: %s", event_type, exc)

    # ------------------------------------------------------------------ startup and serving

    def load(self) -> None:
        """Registers the plugins ``installed.json`` lists (at startup).  A plugin whose files are missing or changed
        on disk, or whose id is taken, is skipped with a warning; a broken ``installed.json`` loads nothing."""
        path = os.path.join(self.dir, INSTALLED_FILE)
        if not os.path.isfile(path):
            return
        try:
            with open(path, encoding="utf-8") as f:
                records = json.load(f).get("plugins")
        except Exception as exc:  # noqa: BLE001
            logger.warning("%s is not readable JSON, no Console plugins loaded: %s", path, exc)
            return
        if not isinstance(records, list):
            return
        for raw in records:
            raw = raw if isinstance(raw, dict) else {}
            label = f"{raw.get('name')}@{raw.get('version')}"
            try:
                name, version, extension_id = raw.get("name"), raw.get("version"), raw.get("id")
                if (
                    not is_valid_console_plugin_name(name) or not is_valid_console_plugin_version(version)
                    or not isinstance(extension_id, str) or not _EXTENSION_ID.fullmatch(extension_id)
                ):
                    raise ValueError("invalid record")
                if self._record_of(name):
                    raise ValueError("listed twice")
                raw_files = raw.get("files") if isinstance(raw.get("files"), list) else None
                files = _planned_files(
                    [{"path": f.get("path"), "integrity": f.get("integrity")} if isinstance(f, dict) else None for f in raw_files]
                    if raw_files is not None else None
                )
                directory = self._version_dir(name, version)
                for f in files:
                    file_path = os.path.join(directory, f["file"])
                    if not os.path.isfile(file_path):
                        raise ValueError(f"{f['file']} is missing or changed on disk")
                    with open(file_path, "rb") as fh:
                        if sha384_integrity(fh.read()) != f["integrity"]:
                            raise ValueError(f"{f['file']} is missing or changed on disk")
                if extension_id in self._deps.extension_ids():
                    raise ValueError(f"Console extension already registered: {extension_id}")
                title = raw.get("title")
                record: dict[str, Any] = {
                    "name": name, "version": version, "id": extension_id,
                    "title": title[:40] if isinstance(title, str) and title.strip() else name[:40],
                }
                if isinstance(raw.get("icon"), str):
                    record["icon"] = raw["icon"]
                record["files"] = [
                    {"file": f.get("file"), "path": f.get("path"), "integrity": f.get("integrity"), "size": f.get("size")}
                    for f in raw_files or []
                ]
                record["installedAt"] = raw["installedAt"] if isinstance(raw.get("installedAt"), str) else ""
                record["installedBy"] = raw["installedBy"] if isinstance(raw.get("installedBy"), str) else ""
                try:
                    settings = parse_console_plugin_config(raw.get("config"))
                    if settings is not None:
                        record["config"] = settings.to_dict()
                except ValueError as exc:
                    logger.warning("the settings of Console plugin %s are invalid, loaded without them: %s", label, exc)
                self._register(record)
            except (ValueError, ConsoleMarketplaceError, OSError) as exc:
                logger.warning("Console plugin %s not loaded: %s", label, exc)

    def handles(self, path: str) -> bool:
        """Whether ``path`` (below ``/qcli/modules``) is a file of an installed plugin (``/<id>/...``)."""
        match = _SERVED.fullmatch(path)
        return bool(match and match.group(1) in self._plugins)

    async def app(self, scope: dict, receive: Any, send: Any) -> None:
        """ASGI app serving the installed plugins' files below ``/qcli/modules`` (``/<id>/extension.js``,
        ``/<id>/extension.css``), mounted by the server through the plugin's ``asset_routes``."""
        root = scope.get("root_path", "")
        path = scope.get("path", "")
        below = path[len(root):] if root and path.startswith(root) else path
        match = _SERVED.fullmatch(below)
        plugin = self._plugins.get(match.group(1)) if match else None
        if plugin is None:
            from starlette.responses import PlainTextResponse

            await PlainTextResponse("Not Found", status_code=404)(scope, receive, send)
            return
        await plugin.app({**scope, "root_path": f"{root}/{match.group(1)}"}, receive, send)


@dataclass
class ConsoleMarketplaceAssetRoute:
    """The marketplace's files at ``/qcli/modules`` (a mounted plugin's ``asset_routes`` entry)."""

    marketplace: ConsoleMarketplace
    prefix: str = CONSOLE_MODULES_PREFIX

    @property
    def app(self) -> Any:
        return self.marketplace.app

    def handles(self, path: str) -> bool:
        return self.marketplace.handles(path)


# Deprecated names (the admin UI was the "dashboard" before it became the Qodalis Console).  The constants of
# renamed values keep their old values: ``DASHBOARD_EXTENSIONS_CHANGED_EVENT`` is the old event name (still
# published), ``DASHBOARD_INSTALL_PERMISSION`` the old permission name (equivalent to ``console:install``) and
# ``DEFAULT_DASHBOARD_PLUGINS_DIR`` the old folder.

#: Deprecated: use :data:`CONSOLE_API_VERSION`.
DASHBOARD_API_VERSION = CONSOLE_API_VERSION
#: Deprecated: use :data:`DEFAULT_CONSOLE_PLUGINS_DIR` (this one names the old folder).
DEFAULT_DASHBOARD_PLUGINS_DIR = os.path.join("qcli-data", LEGACY_CONSOLE_PLUGINS_FOLDER)
#: Deprecated: use :data:`DEFAULT_CONSOLE_PLUGIN_CDNS`.
DEFAULT_DASHBOARD_PLUGIN_CDNS = DEFAULT_CONSOLE_PLUGIN_CDNS
#: Deprecated: use :data:`CONSOLE_PLUGIN_MAX_FILE_BYTES`.
DASHBOARD_PLUGIN_MAX_FILE_BYTES = CONSOLE_PLUGIN_MAX_FILE_BYTES
#: Deprecated: use :data:`CONSOLE_EXTENSIONS_CHANGED_EVENT`; the old event name (still published).
DASHBOARD_EXTENSIONS_CHANGED_EVENT = LEGACY_CONSOLE_EXTENSIONS_CHANGED_EVENT
#: Deprecated: use :class:`ConsoleMarketplaceError`.
DashboardMarketplaceError = ConsoleMarketplaceError
#: Deprecated: use :class:`ConsoleMarketplaceActor`.
DashboardMarketplaceActor = ConsoleMarketplaceActor
#: Deprecated: use :class:`ConsoleMarketplaceOptions`.
DashboardMarketplaceOptions = ConsoleMarketplaceOptions
#: Deprecated: use :class:`ConsoleMarketplaceDeps`.
DashboardMarketplaceDeps = ConsoleMarketplaceDeps
#: Deprecated: use :class:`ConsoleMarketplace`.
DashboardMarketplace = ConsoleMarketplace
#: Deprecated: use :class:`ConsoleMarketplaceAssetRoute`.
DashboardMarketplaceAssetRoute = ConsoleMarketplaceAssetRoute
#: Deprecated: use :func:`is_valid_console_plugin_name`.
is_valid_dashboard_plugin_name = is_valid_console_plugin_name
#: Deprecated: use :func:`is_valid_console_plugin_version`.
is_valid_dashboard_plugin_version = is_valid_console_plugin_version
#: Deprecated: use :func:`console_plugin_dir_name`.
dashboard_plugin_dir_name = console_plugin_dir_name
#: Deprecated: use :func:`console_plugin_id`.
dashboard_plugin_id = console_plugin_id
#: Deprecated: use :func:`compare_console_plugin_versions`.
compare_dashboard_plugin_versions = compare_console_plugin_versions
