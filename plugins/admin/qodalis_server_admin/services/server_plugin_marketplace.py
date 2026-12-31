"""Server plugins from the marketplace (``kind=server``), the Python package only (``platforms.python``): browse them,
install, update and remove them at runtime.  An install downloads the wheel PyPI lists for the version, checks its
sha256 against PyPI's and the marketplace's, checks the wheel itself (its name, version, ``qodalis_server.plugins`` entry
point and the server range of its ``Requires-Dist``), then runs ``pip install --target <dir> --no-deps`` on it in a
staging directory, with the dependencies the server's environment lacks (the server's own packages never), and moves
the result into ``<data dir>/server-plugins``.  The plugin is recorded in ``installed.json`` and a restart is marked
as required: the loader runs it at the next start.  The plugins a plugin requires (the marketplace version's
``requires``, ``requiresCapability``) are installed with it, dependencies first (``GET /plan`` says what a change does);
removing or updating a plugin others require is refused unless forced.  The same contract and JSON as the Node
server."""

from __future__ import annotations

import asyncio
import contextlib
import base64
import hashlib
import importlib.metadata as metadata
import io
import logging
import os
import re
import secrets
import shutil
import sys
import time
import urllib.error
import urllib.request
import zipfile
from dataclasses import dataclass
from datetime import datetime, timezone
from email.parser import Parser
from typing import Any, AsyncIterator, Awaitable, Callable, Mapping, Optional
from urllib.parse import quote, urlencode

from packaging.requirements import InvalidRequirement, Requirement
from packaging.specifiers import InvalidSpecifier, SpecifierSet
from packaging.tags import sys_tags
from packaging.utils import InvalidWheelFilename, canonicalize_name, parse_wheel_filename
from packaging.version import InvalidVersion, Version

from qodalis_server_abstractions.audit import AuditEntry
from qodalis_server_abstractions.plugin_entry import (
    QD_PLUGINS_INSTALL_PERMISSION,
    QD_SERVER_PLUGIN_ENTRY_GROUP,
    QD_SERVER_PLUGIN_KIND,
)
from qodalis_server_abstractions.plugin_setup import (
    parse_plugin_setup_manifest,
    plugin_setup_plan,
    qd_plugin_setup_secret_prefix,
)
from qodalis_server_abstractions.plugin_dependencies import (
    normalize_plugin_capabilities,
    normalize_plugin_dependencies,
    plugin_capability_fields,
    plugin_dependency_entries,
    plugin_dependency_fields,
    plugin_id_of_package,
    satisfies_plugin_version_range,
)

from .plugin_manifest import manifest_of_distribution, manifest_of_wheel
from .plugin_store_api import PluginStoreApi
from .store_list_cache import StoreListCache
from .plugins_folder import DATA_DIR_HINT, plugins_folder_error
from .console_marketplace import (
    DEFAULT_MARKETPLACE_URL,
    INSTALL_POLICIES,
    MARKETPLACE_API_PATH,
    ConsoleMarketplaceActor,
    ConsoleMarketplaceError,
    MarketplaceFetch,
    MarketplaceResponse,
    default_marketplace_fetch,
    require_signed_in,
)

logger = logging.getLogger("qd-admin")

#: This server's platform in the marketplace (``platforms.python``).
SERVER_PLUGIN_PLATFORM = "python"
#: The platforms a server plugin may have a package for.
SERVER_PLUGIN_PLATFORMS = ("node", "python", "dotnet")
#: What ``search`` lists: ``this`` (default) this server's platform, ``all`` every server plugin, or one platform's
#: (the marketplace's ``platform`` filter).
SERVER_PLUGIN_PLATFORM_FILTERS = ("this", "all", *SERVER_PLUGIN_PLATFORMS)
PLUGINS_INSTALL_PERMISSION = QD_PLUGINS_INSTALL_PERMISSION
#: The package index wheels and their hashes come from.
DEFAULT_PYPI_URL = "https://pypi.org"
#: The npm registry the tarballs of site themes (Plugin store) come from.
DEFAULT_NPM_REGISTRY = "https://registry.npmjs.org"
#: The largest wheel accepted.
SERVER_PLUGIN_MAX_WHEEL_BYTES = 50 * 1024 * 1024
#: The server package whose version this server reports (every server package shares one version).
SERVER_CORE_PACKAGE = "qodalis-server"
#: The packages a plugin's server range may be on (the core, then the abstractions); never installed with a plugin.
SERVER_CORE_PACKAGES = ("qodalis-server", "qodalis-server-abstractions")
#: Published when a server plugin is installed, updated or removed (audience ``admin:access``).
SERVER_PLUGINS_CHANGED_EVENT = "server:plugins-changed"

_PLUGIN_ID = re.compile(r"[a-z0-9][a-z0-9._-]{0,63}")
_PYPI_NAME = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9._-]{0,98}[A-Za-z0-9])?")
_SHA256 = re.compile(r"sha256-[A-Za-z0-9+/]{43}=")


@dataclass
class PipRunResult:
    """What pip printed and how it ended."""

    code: int
    stdout: str = ""
    stderr: str = ""


#: Runs ``python -m pip`` with these arguments (tests pass a fake: no pip, no network).
PipRunner = Callable[[list[str]], Awaitable[PipRunResult]]


async def default_pip_runner(args: list[str]) -> PipRunResult:
    """Runs this interpreter's pip (``sys.executable -m pip``), 5 minutes at most."""
    process = await asyncio.create_subprocess_exec(
        sys.executable, "-m", "pip", *args,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE, stdin=asyncio.subprocess.DEVNULL,
    )
    try:
        out, err = await asyncio.wait_for(process.communicate(), timeout=300)
    except asyncio.TimeoutError:
        process.kill()
        await process.wait()
        return PipRunResult(1, "", "pip timed out after 5 minutes")
    return PipRunResult(process.returncode or 0, out.decode("utf-8", "replace"), err.decode("utf-8", "replace"))


async def default_wheel_fetch(url: str, headers: Mapping[str, str], timeout: float) -> MarketplaceResponse:
    """GETs a wheel with the standard library (in a thread); reads at most 50 MB and a byte."""

    def get() -> MarketplaceResponse:
        request = urllib.request.Request(url, headers={"User-Agent": "qodalis-server-python", **headers})
        try:
            with urllib.request.urlopen(request, timeout=timeout) as res:  # noqa: S310 - https URLs from PyPI
                return MarketplaceResponse(
                    res.status, res.read(SERVER_PLUGIN_MAX_WHEEL_BYTES + 1), {k.lower(): v for k, v in res.headers.items()},
                )
        except urllib.error.HTTPError as exc:
            return MarketplaceResponse(exc.code, b"", {})

    return await asyncio.to_thread(get)


@dataclass
class ServerPluginMarketplaceOptions:
    """The server marketplace's options (from the admin plugin's ``set_marketplace``, shared with Console plugins)."""

    url: Optional[str] = None
    install: Optional[str] = None
    #: The HTTP client of the marketplace and PyPI's JSON API (default: the standard library's).
    fetch: Optional[MarketplaceFetch] = None
    #: The HTTP client of wheel downloads (default: ``fetch`` when given, else the standard library's, 50 MB).
    download: Optional[MarketplaceFetch] = None
    timeout: float = 15.0
    #: The package index (default ``https://pypi.org``; its JSON API at ``/pypi/<name>/<version>/json``).
    pypi_url: Optional[str] = None
    #: Runs pip (default: ``sys.executable -m pip``).
    pip: Optional[PipRunner] = None
    #: The server's version (default: the installed ``qodalis-server``'s).
    server_version: Optional[str] = None
    #: Dependencies a plugin may bring when the marketplace pins none (names, or prefixes ``acme-*``); without a pin
    #: or a match the install is refused ("untrusted dependency").
    trusted_dependencies: Optional[list[str]] = None
    #: The npm registry the site themes' tarballs come from (default ``https://registry.npmjs.org``; only the Plugin store client, ``store_api()``).
    npm_registry: Optional[str] = None
    #: Hosts a download for another plugin (a site theme's tarball) may come from, besides the Plugin store's and the npm registry's.
    download_hosts: Optional[list[str]] = None


@dataclass
class ServerPluginMarketplaceDeps:
    #: The server's runtime plugins (``builder.server_plugins``): the installed list and what this process loaded.
    plugins: Any
    #: Every installed package (the host's and the marketplace's), for clashes.
    installed_plugins: Callable[[], list[Any]]
    #: The server's restart service: every change is marked as needing a restart.
    restart: Any = None
    audit: Callable[[], Any] = lambda: None
    publish: Optional[Callable[[str, dict[str, Any]], Awaitable[None]]] = None
    #: Whether callers who are not signed in may install, update and remove (the server's ``allow_anonymous_admin``,
    #: or a protected server); default false.
    anonymous_allowed: Callable[[], bool] = lambda: False
    #: What to do when the plugins folder cannot be written (default: set ``data_dir`` or ``QD_DATA_DIR``).
    folder_hint: Optional[str] = None
    #: The unscoped vault: the typed secret answers of the setup wizard of a removed plugin are deleted with it.
    secrets: Callable[[], Any] = lambda: None


def is_valid_server_plugin_name(name: Any) -> bool:
    """True for a marketplace plugin id (``jobs``) or a PyPI name."""
    return isinstance(name, str) and len(name) <= 100 and (
        _PLUGIN_ID.fullmatch(name) is not None or _PYPI_NAME.fullmatch(name) is not None
    )


def _is_package(name: Any) -> bool:
    return isinstance(name, str) and _PYPI_NAME.fullmatch(name) is not None


def _version(text: Any) -> Optional[Version]:
    if not isinstance(text, str) or len(text) > 64:
        return None
    try:
        return Version(text)
    except InvalidVersion:
        return None


def _is_version(text: Any) -> bool:
    return _version(text) is not None


def compare_server_plugin_versions(a: str, b: str) -> int:
    """PEP 440 order (``1.0.0b31`` < ``1.0.0``); text order for anything else."""
    va, vb = _version(a), _version(b)
    if va is None or vb is None:
        return -1 if a < b else 1 if a > b else 0
    return -1 if va < vb else 1 if va > vb else 0


def satisfies_server_range(server: str, spec: Any) -> bool:
    """Whether ``server`` (``1.0.0b31``) satisfies a PEP 440 specifier (``>=1.0.0b7``), prereleases included; no range,
    ``*`` or an unreadable one: true."""
    if not isinstance(spec, str) or not spec.strip() or spec.strip() == "*":
        return True
    version = _version(server)
    if version is None:
        return True
    try:
        return SpecifierSet(spec.strip(), prereleases=True).contains(version, prereleases=True)
    except InvalidSpecifier:
        return True


def sha256_integrity(data: bytes) -> str:
    """``sha256-<base64>`` of the bytes (the marketplace's form of PyPI's sha256)."""
    return "sha256-" + base64.b64encode(hashlib.sha256(data).digest()).decode("ascii")


def _hex_to_integrity(hex_digest: Any) -> Optional[str]:
    if not isinstance(hex_digest, str) or not re.fullmatch(r"[0-9a-fA-F]{64}", hex_digest):
        return None
    return "sha256-" + base64.b64encode(bytes.fromhex(hex_digest)).decode("ascii")


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


# ---------------------------------------------------------------------- marketplace records


def _platforms_of(item: Mapping[str, Any]) -> dict[str, dict[str, Any]]:
    """The platforms of an item (``{ python: {...} }``) from either form (a map or a list with ``platform``)."""
    out: dict[str, dict[str, Any]] = {}
    raw = item.get("platforms")
    if isinstance(raw, list):
        for p in raw:
            if isinstance(p, dict) and isinstance(p.get("platform"), str) and isinstance(p.get("package"), str):
                out[p["platform"]] = p
    elif isinstance(raw, dict):
        for key, p in raw.items():
            if isinstance(p, dict) and isinstance(p.get("package"), str):
                out[key] = p
    return out


def _platform_versions(item: Mapping[str, Any], p: Mapping[str, Any]) -> Optional[list[dict[str, Any]]]:
    """This platform's versions: the plugin's flat list (each with its ``platform``), else the platform's own."""
    if isinstance(item.get("versions"), list):
        return [v for v in item["versions"] if isinstance(v, dict) and v.get("platform", SERVER_PLUGIN_PLATFORM) == SERVER_PLUGIN_PLATFORM]
    return [v for v in p["versions"] if isinstance(v, dict)] if isinstance(p.get("versions"), list) else None


def _listed_versions(item: Mapping[str, Any], p: Mapping[str, Any]) -> list[dict[str, Any]]:
    """The listed versions of this platform, newest first (its ``latest`` alone for a list item)."""
    versions = _platform_versions(item, p)
    if versions is None:
        versions = [{"version": p["latest"], "status": "listed", "serverRange": p.get("serverRange")}] if p.get("latest") else []
    listed = [v for v in versions if _is_version(v.get("version")) and v.get("status", "listed") == "listed"]
    listed.sort(key=lambda v: _version(v["version"]), reverse=True)  # type: ignore[arg-type, return-value]
    return listed


#: The fields of a list item that describe the platform the marketplace was asked for.
_PLATFORM_VIEW_FIELDS = ("latest", "version", "compatible", "reason", "autoInstall", "autoInstallReason", "autoInstallDerived", "needsConfiguration")


def _without_platform_view(item: Mapping[str, Any]) -> dict[str, Any]:
    """A list item without the marketplace's view of the platform it was asked for (another one's, or none), so this
    server's annotation comes from its own package only."""
    return {k: v for k, v in item.items() if k not in _PLATFORM_VIEW_FIELDS}


def _auto_install_of(item: Mapping[str, Any], p: Optional[Mapping[str, Any]], v: Optional[Mapping[str, Any]] = None) -> tuple[bool, Optional[str]]:
    """Whether the plugin installs at runtime: the version's, else the platform's, else the item's ``autoInstall``."""
    for source in (v, p, item):
        if source is not None and isinstance(source.get("autoInstall"), bool):
            if source["autoInstall"]:
                return True, None
            reason = source.get("autoInstallReason")
            return False, reason if isinstance(reason, str) else None
    return True, None


def _needs_configuration_of(item: Mapping[str, Any], p: Optional[Mapping[str, Any]], v: Optional[Mapping[str, Any]] = None) -> list[str]:
    for source in (v, p, item):
        if source is not None and isinstance(source.get("needsConfiguration"), list):
            return [k for k in source["needsConfiguration"] if isinstance(k, str)]
    return []


# ---------------------------------------------------------------------- wheels


def _choose_wheel(files: list[Any]) -> Optional[dict[str, Any]]:
    """The wheel pip would take here: a pure-Python one, else the most specific compatible wheel; ``None`` if none."""
    tags = {str(t): i for i, t in enumerate(sys_tags())}
    best: Optional[tuple[int, dict[str, Any]]] = None
    for f in files:
        if not isinstance(f, dict) or f.get("packagetype") != "bdist_wheel" or f.get("yanked") is True:
            continue
        filename = f.get("filename")
        try:
            _, _, _, wheel_tags = parse_wheel_filename(filename)
        except (InvalidWheelFilename, TypeError):
            continue
        ranks = [tags[str(t)] for t in wheel_tags if str(t) in tags]
        if not ranks:
            continue
        pure = any(t.abi == "none" and t.platform == "any" for t in wheel_tags)
        rank = -1 if pure else min(ranks)
        if best is None or rank < best[0]:
            best = (rank, f)
    return best[1] if best else None


def _marketplace_wheel(
    release: Mapping[str, Any], target: Mapping[str, Any], package: str, version: str,
) -> tuple[dict[str, Any], str]:
    """The wheel to install and its sha256 (SRI): picked from the marketplace's ``files`` (the exact filename, with the
    marketplace's hash, which PyPI's must equal), else the file of the marketplace's ``integrity`` (an older
    marketplace).  Refused when the marketplace names no wheel for this Python or PyPI disagrees: never PyPI's hash
    alone."""
    urls = [u for u in (release.get("urls") if isinstance(release.get("urls"), list) else []) if isinstance(u, dict)]
    python = f"{sys.version_info.major}.{sys.version_info.minor}"
    if _choose_wheel(urls) is None:
        raise ConsoleMarketplaceError(400, f"no wheel of {package}=={version} for this Python ({python})")
    raw = target.get("files") if isinstance(target.get("files"), list) else []
    listed = {
        f["path"]: f["integrity"] for f in raw
        if isinstance(f, dict) and isinstance(f.get("path"), str) and isinstance(f.get("integrity"), str)
        and _SHA256.fullmatch(f["integrity"])
    }
    if raw:
        wheel = _choose_wheel([u for u in urls if u.get("filename") in listed])
        if wheel is None:
            raise ConsoleMarketplaceError(
                502, f"the plugin store lists no wheel of {package}=={version} for this Python ({python})",
            )
        expected = listed[wheel["filename"]]
    else:
        expected = target.get("integrity")
        if not isinstance(expected, str) or not _SHA256.fullmatch(expected):
            raise ConsoleMarketplaceError(502, f"the plugin store has no sha256 of {package}=={version}")
        wheel = _choose_wheel([
            u for u in urls if _hex_to_integrity((u.get("digests") or {}).get("sha256")) == expected
        ])
        if wheel is None:
            raise ConsoleMarketplaceError(502, "integrity mismatch: the plugin store and PyPI disagree")
    integrity = _hex_to_integrity((wheel.get("digests") or {}).get("sha256"))
    if integrity is None:
        raise ConsoleMarketplaceError(502, "the PyPI record has no sha256")
    if integrity != expected:
        raise ConsoleMarketplaceError(502, "integrity mismatch: the plugin store and PyPI disagree")
    return wheel, integrity


@dataclass
class WheelInfo:
    name: str
    version: str
    summary: Optional[str]
    requires: list[str]
    entry_points: list[str]
    #: The manifest the package ships (``<import package>/qodalis.json``), ``None`` when it has none or it is unusable.
    manifest: Optional[dict[str, Any]] = None


def read_wheel(data: bytes) -> WheelInfo:
    """The name, version, summary, ``Requires-Dist`` and ``qodalis_server.plugins`` entries of a wheel."""
    try:
        archive = zipfile.ZipFile(io.BytesIO(data))
    except zipfile.BadZipFile as exc:
        raise ConsoleMarketplaceError(502, "invalid wheel") from exc
    names = archive.namelist()
    meta = next((n for n in names if re.fullmatch(r"[^/]+\.dist-info/METADATA", n)), None)
    if meta is None:
        raise ConsoleMarketplaceError(502, "invalid wheel: no .dist-info/METADATA")
    for n in names:
        if n.startswith("/") or ".." in n.split("/"):
            raise ConsoleMarketplaceError(502, "invalid wheel: a path outside the package")
    message = Parser().parsestr(archive.read(meta).decode("utf-8", "replace"))
    entries: list[str] = []
    values: list[str] = []
    ep_path = meta.rsplit("/", 1)[0] + "/entry_points.txt"
    if ep_path in names:
        section = None
        for line in archive.read(ep_path).decode("utf-8", "replace").splitlines():
            line = line.strip()
            if not line or line.startswith(("#", ";")):
                continue
            if line.startswith("[") and line.endswith("]"):
                section = line[1:-1].strip()
            elif section == QD_SERVER_PLUGIN_ENTRY_GROUP and "=" in line:
                entries.append(line.split("=", 1)[0].strip())
                values.append(line.split("=", 1)[1].strip())
    return WheelInfo(
        name=str(message.get("Name") or ""),
        version=str(message.get("Version") or ""),
        summary=message.get("Summary"),
        requires=[str(r) for r in message.get_all("Requires-Dist") or []],
        entry_points=entries,
        manifest=manifest_of_wheel(archive, values, str(message.get("Name") or "the wheel")),
    )


def _host_version(name: str, exclude: str) -> Optional[str]:
    """A distribution's version in the server's environment (outside ``exclude``), else ``None``."""
    paths = [p for p in sys.path if os.path.abspath(p or ".") != exclude]
    dist = next(iter(metadata.distributions(name=name, path=paths)), None)
    return dist.version if dist is not None else None


def _dir_version(name: str, directory: str) -> Optional[str]:
    if not os.path.isdir(directory):
        return None
    dist = next(iter(metadata.distributions(name=name, path=[directory])), None)
    return dist.version if dist is not None else None


def missing_requirements(requires: list[str], plugins_dir: str) -> list[str]:
    """The ``Requires-Dist`` this environment does not satisfy: markers evaluated (extras left out), the server's own
    packages never, a requirement met by the server's environment or the plugins directory skipped."""
    out: list[str] = []
    for text in requires:
        try:
            req = Requirement(text)
        except InvalidRequirement:
            continue
        if req.marker is not None and not req.marker.evaluate({"extra": ""}):
            continue
        name = canonicalize_name(req.name)
        if name in SERVER_CORE_PACKAGES:
            continue
        host = _host_version(req.name, plugins_dir)
        if host is not None:
            # Never installed beside (or shadowing) the server's own copy
            if req.specifier and not req.specifier.contains(host, prereleases=True):
                raise ConsoleMarketplaceError(400, f"incompatible dependency: needs {req.name}{req.specifier}, the server has {host}")
            continue
        have = _dir_version(req.name, plugins_dir)
        if have is not None and (not req.specifier or req.specifier.contains(have, prereleases=True)):
            continue
        out.append(str(req))
    return out


#: The most packages a plugin's trusted dependencies may bring, resolved.
_MAX_RESOLVED = 100


def _refuse_direct_url(req: Requirement, parent: str) -> None:
    """A requirement installed from a URL (``name @ https://...``) is never installed: it bypasses the index and the
    trust checks."""
    if req.url:
        raise ConsoleMarketplaceError(400, f"direct-URL dependency refused: {req.name} (needed by {parent})")


def _requirements_of(requires: list[str], extras: set[str]) -> list[Requirement]:
    """``Requires-Dist`` that apply here: markers evaluated for no extra and each of ``extras``."""
    out: list[Requirement] = []
    for text in requires:
        try:
            req = Requirement(text)
        except InvalidRequirement:
            continue
        if req.marker is not None and not any(req.marker.evaluate({"extra": e}) for e in ("", *sorted(extras))):
            continue
        req.marker = None
        out.append(req)
    return out


def is_trusted_dependency(name: str, trusted: list[str]) -> bool:
    """Whether the host's ``trusted_dependencies`` allows a package: a name (``httpx``) or a prefix (``qodalis-*``),
    compared normalized."""
    wanted = canonicalize_name(name)
    for pattern in trusted:
        if not isinstance(pattern, str) or not pattern.strip():
            continue
        text = pattern.strip()
        if text.endswith("*"):
            if wanted.startswith(canonicalize_name(text[:-1]) if text[:-1] else ""):
                return True
        elif canonicalize_name(text) == wanted:
            return True
    return False


def _integrity_hex(integrity: Any) -> Optional[str]:
    """``sha256-<base64>`` -> its hex digest; ``None`` for anything else."""
    if not isinstance(integrity, str) or not _SHA256.fullmatch(integrity):
        return None
    try:
        return base64.b64decode(integrity[len("sha256-"):]).hex()
    except ValueError:
        return None


#: The packages of the official server plugins: never pinned (each is a marketplace plugin of its own).
_SERVER_PLUGIN_PREFIX = "qodalis-server-plugin-"


def _refuse_missing_server_plugins(missing: list[str]) -> None:
    """A server plugin the plugin needs (``filesystem-sqlite`` needs ``databases``) is installed on its own, from the
    marketplace: says which, rather than "untrusted dependency"."""
    for text in missing:
        name = canonicalize_name(Requirement(text).name)
        if name.startswith(_SERVER_PLUGIN_PREFIX):
            raise ConsoleMarketplaceError(
                400, f"needs the server plugin {name[len(_SERVER_PLUGIN_PREFIX):]} ({text}): install it first, then this one",
            )


def pinned_dependencies(target: Any) -> Optional[list[dict[str, Any]]]:
    """The dependencies the marketplace pinned for a version (``dependencies: [{ id, version, integrity, range,
    hashes? }]``, sha256 in SRI form; ``hashes``: every wheel of a release without a universal one, pip picking this
    platform's), or ``None`` when it pins none.  One pin per package (pip installs one version of each): the same
    package pinned again at the same version adds its hashes, at another version is refused.  Raises 502 for a
    malformed pin."""
    raw = target.get("dependencies") if isinstance(target, Mapping) else None
    if not isinstance(raw, list) or not raw:
        return None
    pins: dict[str, dict[str, Any]] = {}
    for d in raw:
        if not isinstance(d, Mapping) or not _is_package(d.get("id")) or not _is_version(d.get("version")):
            raise ConsoleMarketplaceError(502, "invalid plugin store record: dependencies")
        digest = _integrity_hex(d.get("integrity"))
        if digest is None:
            raise ConsoleMarketplaceError(502, f"invalid plugin store record: no sha256 for the dependency {d.get('id')}")
        hashes = [digest]
        listed = d.get("hashes")
        if listed is not None:
            if not isinstance(listed, list) or not listed:
                raise ConsoleMarketplaceError(502, f"invalid plugin store record: a wheel hash of the dependency {d['id']}")
            for item in listed:
                h = _integrity_hex(item)
                if h is None:
                    raise ConsoleMarketplaceError(502, f"invalid plugin store record: a wheel hash of the dependency {d['id']}")
                if h not in hashes:
                    hashes.append(h)
        key = canonicalize_name(str(d["id"]))
        version = str(d["version"])
        known = pins.get(key)
        if known is None:
            pins[key] = {"id": str(d["id"]), "version": version, "sha256": digest, "hashes": hashes,
                         "range": d["range"] if isinstance(d.get("range"), str) else "*"}
        elif known["version"] == version:
            known["hashes"] += [h for h in hashes if h not in known["hashes"]]
        else:
            raise ConsoleMarketplaceError(
                400, f"conflicting dependency: the plugin store pins {known['id']} at {known['version']} and {version} (one version per package)",
            )
    return list(pins.values())


def _dist_info_dirs(directory: str, package: str) -> list[str]:
    """The ``*.dist-info`` directories of ``package`` in ``directory``."""
    wanted = canonicalize_name(package)
    out = []
    if not os.path.isdir(directory):
        return out
    for entry in os.listdir(directory):
        if entry.endswith(".dist-info"):
            name = entry[: -len(".dist-info")].rsplit("-", 1)[0]
            if canonicalize_name(name) == wanted:
                out.append(os.path.join(directory, entry))
    return out


def _remove_bytecode(source: str) -> None:
    """The bytecode Python wrote for a module (``__pycache__/<module>.<tag>.pyc``), which ``RECORD`` does not list."""
    cache = os.path.join(os.path.dirname(source), "__pycache__")
    stem = os.path.splitext(os.path.basename(source))[0] + "."
    try:
        names = os.listdir(cache)
    except OSError:
        return
    for name in names:
        if name.startswith(stem) and name.endswith(".pyc"):
            try:
                os.remove(os.path.join(cache, name))
            except OSError:
                pass


def _remove_if_empty(path: str) -> None:
    try:
        os.rmdir(path)
    except OSError:
        pass


def uninstall_from(directory: str, package: str) -> list[str]:
    """Removes a distribution installed with ``pip install --target``: the files its ``RECORD`` lists (inside
    ``directory`` only), the directories left empty and its ``.dist-info``.  Its dependencies stay."""
    removed: list[str] = []
    root = os.path.realpath(directory)
    for info in _dist_info_dirs(directory, package):
        record = os.path.join(info, "RECORD")
        dirs: set[str] = set()
        if os.path.isfile(record):
            with open(record, encoding="utf-8") as f:
                for line in f:
                    rel = line.split(",", 1)[0].strip()
                    if not rel:
                        continue
                    path = os.path.realpath(os.path.join(directory, rel))
                    if not path.startswith(root + os.sep):
                        continue
                    if os.path.isfile(path) or os.path.islink(path):
                        os.remove(path)
                        removed.append(rel)
                    if path.endswith(".py"):
                        _remove_bytecode(path)
                    parent = os.path.dirname(path)
                    while parent.startswith(root + os.sep):
                        dirs.add(parent)
                        parent = os.path.dirname(parent)
        for d in sorted(dirs, key=len, reverse=True):
            # Its __pycache__ (bytecode written at runtime, never in RECORD): gone once its modules' files are
            _remove_if_empty(os.path.join(d, "__pycache__"))
            _remove_if_empty(d)
        shutil.rmtree(info, ignore_errors=True)
    return removed


# ---------------------------------------------------------------------- the service

#: The states of a plugin that runs in this process (registered, or waiting for its settings or its dependencies).
_RUNNING = ("loaded", "needs-configuration", "needs-dependencies")


def _range_of(value: str) -> str:
    """``before:*`` -> ``*``."""
    return (value[len("before:"):] if value.startswith("before:") else value).strip() or "*"


def _empty_plan(action: str, name: str, version: Optional[str]) -> dict[str, Any]:
    """A plan with nothing in it (``GET /plan``)."""
    return {
        "action": action, "ok": True, "plugin": {"name": name, "version": version}, "install": [], "update": [],
        "satisfied": [], "optional": [], "capabilities": [], "conflicts": [], "dependents": [],
    }


@dataclass
class _Present:
    """A plugin present on this server for the plan: installed from the marketplace, added in code, or a host
    package."""

    name: str
    package: str
    version: Optional[str]
    #: ``marketplace``, ``code`` or ``host``.
    source: str
    dependencies: dict[str, Any]
    bundled: bool = False


@dataclass
class _PlanStep:
    """One install or update the plan carries out, dependencies first."""

    action: str
    item: dict[str, Any]


class ServerPluginMarketplace:
    """Server plugins from the marketplace (see the module's docstring)."""

    def __init__(self, options: ServerPluginMarketplaceOptions, deps: ServerPluginMarketplaceDeps) -> None:
        self.lists = StoreListCache("server")
        url = (options.url or DEFAULT_MARKETPLACE_URL).strip().rstrip("/")
        if not re.match(r"^https?://[^/\s]+", url, re.IGNORECASE):
            raise ValueError(f"invalid plugin store url: {options.url}")
        install = options.install or "verified"
        if install not in INSTALL_POLICIES:
            raise ValueError(f"invalid plugin store install policy: {install}")
        pypi = (options.pypi_url or DEFAULT_PYPI_URL).strip().rstrip("/")
        if not re.match(r"^https?://[^/\s]+", pypi, re.IGNORECASE):
            raise ValueError(f"invalid package index: {options.pypi_url}")
        self.url = url
        self.install = install
        self.pypi_url = pypi
        self._fetch: MarketplaceFetch = options.fetch or default_marketplace_fetch
        self._download: MarketplaceFetch = options.download or options.fetch or default_wheel_fetch
        self._pip: PipRunner = options.pip or default_pip_runner
        self._timeout = options.timeout
        self._server_version = options.server_version
        self.trusted_dependencies = [t for t in options.trusted_dependencies or [] if isinstance(t, str) and t.strip()]
        self._deps = deps
        self._locks: dict[int, asyncio.Lock] = {}
        npm_registry = (options.npm_registry or DEFAULT_NPM_REGISTRY).strip().rstrip("/")
        if not re.match(r"^https?://[^/\s]+", npm_registry, re.IGNORECASE):
            raise ValueError(f"invalid npm registry: {options.npm_registry}")
        self.npm_registry = npm_registry
        self._download_hosts = [h for h in options.download_hosts or [] if isinstance(h, str) and h.strip()]
        self._injected_fetch = options.fetch
        self._injected_download = options.download
        self._store_api: Optional[PluginStoreApi] = None

    def store_api(self) -> PluginStoreApi:
        """What other plugins use of the Plugin store's client (the site plugin's themes; shared as the service ``plugin-store``): its JSON, guarded
        downloads (the store's, the npm registry's and the configured hosts, ``https`` unless the store itself is ``http``) and the strict tarball
        reader.  The one client: the address, the fetch, the timeout and the install policy are the admin plugin's ``set_marketplace``."""
        if self._store_api is None:
            self._store_api = PluginStoreApi(
                self.url, self.install, self.npm_registry, self._download_hosts,
                fetch=self._injected_fetch, download=self._injected_download, timeout=self._timeout,
            )
        return self._store_api

    @property
    def server_version(self) -> Optional[str]:
        """The running server's version (``qodalis-server``)."""
        if self._server_version:
            return self._server_version
        try:
            return metadata.version(SERVER_CORE_PACKAGE)
        except metadata.PackageNotFoundError:
            return None

    @property
    def _plugins(self) -> Any:
        return self._deps.plugins

    def info(self) -> dict[str, Any]:
        """``GET /``: the marketplace, the policy, this platform and the server's version."""
        return {
            "marketplaceUrl": self.url, "install": self.install, "platform": SERVER_PLUGIN_PLATFORM,
            "serverVersion": self.server_version, "enabled": bool(self._plugins.enabled),
        }

    # ------------------------------------------------------------------ browsing

    def _platform_query(self) -> dict[str, str]:
        qs = {"kind": QD_SERVER_PLUGIN_KIND, "platform": SERVER_PLUGIN_PLATFORM}
        if self.server_version:
            qs["serverVersion"] = self.server_version
        return qs

    async def search(
        self, query: Optional[str] = None, page: Optional[int] = None, page_size: Optional[int] = None, platform: Optional[str] = None,
    ) -> dict[str, Any]:
        """``GET /plugins``: the marketplace's server plugins, annotated for this server.

        ``platform``: ``this`` (default) the ones with a Python package, checked against this server's version; ``all``
        every server plugin; or ``node``, ``python``, ``dotnet``, passed on to the marketplace. Plugins without a Python
        package are listed but not installable (``not available for python``), also when the marketplace ignores the
        filter.
        """
        wanted = "this" if platform is None or platform == "" else platform
        if wanted not in SERVER_PLUGIN_PLATFORM_FILTERS:
            raise ConsoleMarketplaceError(400, f"invalid platform: {wanted} ({', '.join(SERVER_PLUGIN_PLATFORM_FILTERS)})")
        asked = SERVER_PLUGIN_PLATFORM if wanted == "this" else None if wanted == "all" else wanted
        # The marketplace's view of an item (latest, compatible, reason, autoInstall) is this server's only when it was asked for this platform
        own_view = asked == SERVER_PLUGIN_PLATFORM
        qs = self._platform_query() if own_view else {"kind": QD_SERVER_PLUGIN_KIND, **({"platform": asked} if asked else {})}
        if query and query.strip():
            qs["query"] = query.strip()[:200]
        if page is not None:
            qs["page"] = str(page)
        if page_size is not None:
            qs["pageSize"] = str(page_size)
        query_string = urlencode(qs)
        body = await self.lists.read(f"search:{query_string}", lambda: self._get_json(f"{self.url}{MARKETPLACE_API_PATH}/plugins?{query_string}"))
        if not isinstance(body, dict) or not isinstance(body.get("items"), list):
            raise ConsoleMarketplaceError(502, "plugin store unreachable")
        everything = body["items"]
        items = [i for i in everything if isinstance(i, dict) and is_valid_server_plugin_name(i.get("name")) and i.get("kind") == "server"]
        filtered = len(items) == len(everything)
        return {
            "items": [{**item, **self._annotate(item if own_view else _without_platform_view(item))} for item in items],
            "total": body["total"] if filtered and isinstance(body.get("total"), int) else len(items),
            "page": body["page"] if isinstance(body.get("page"), int) else (page or 1),
            "pageSize": body["pageSize"] if isinstance(body.get("pageSize"), int) else (page_size or len(items)),
        }

    async def details(self, name: Any) -> dict[str, Any]:
        """``GET /plugins/{name}``: one plugin with its platforms and versions (this platform's with ``allowed``)."""
        plugin = await self.lists.read(f"details:{name}", lambda: self._fetch_plugin(name))
        own = _platforms_of(plugin).get(SERVER_PLUGIN_PLATFORM)
        out = dict(plugin)
        if isinstance(plugin.get("versions"), list):
            versions = []
            for v in plugin["versions"]:
                if own is None or not isinstance(v, dict) or v.get("platform", SERVER_PLUGIN_PLATFORM) != SERVER_PLUGIN_PLATFORM:
                    versions.append(v)
                    continue
                reason = self._version_blocked_reason(plugin, own, v)
                versions.append({**v, "allowed": reason is None, **({"blockedReason": reason} if reason else {})})
            out["versions"] = versions
        return {**out, **self._annotate(plugin)}

    def _annotate(self, item: Mapping[str, Any]) -> dict[str, Any]:
        platforms = _platforms_of(item)
        own = platforms.get(SERVER_PLUGIN_PLATFORM)
        record = self._record_of(item.get("name"))
        auto, auto_reason = _auto_install_of(item, own)
        platform: Optional[dict[str, Any]] = None
        if own is not None and _platform_versions(item, own) is None:
            # A list item: the marketplace says whether it runs here (it was given this server's version)
            compatible = item.get("compatible") is not False
            latest = item["latest"] if isinstance(item.get("latest"), str) else own.get("latest") if compatible and isinstance(own.get("latest"), str) else None
            platform = {"package": own["package"], "latest": latest, "installed": record["version"] if record else None, "compatible": compatible}
            if not compatible:
                platform["reason"] = item["reason"] if isinstance(item.get("reason"), str) else "not compatible with this server"
        elif own is not None:
            listed = _listed_versions(item, own)
            server = self.server_version
            fitting = next((v for v in listed if not server or satisfies_server_range(server, v.get("serverRange", own.get("serverRange")))), None)
            rng = listed[0].get("serverRange", own.get("serverRange")) if listed else own.get("serverRange")
            platform = {
                "package": own["package"], "latest": fitting["version"] if fitting else None,
                "installed": record["version"] if record else None, "compatible": fitting is not None,
            }
            if fitting is None:
                platform["reason"] = f"needs server {rng} (this server has {server})" if listed else f"no listed version for {SERVER_PLUGIN_PLATFORM}"
        blocked = self._blocked_reason(item, own, platform, auto)
        out: dict[str, Any] = {
            "platform": platform,
            "otherPlatforms": [p for p in platforms if p != SERVER_PLUGIN_PLATFORM],
            "autoInstall": auto,
        }
        if auto_reason:
            out["autoInstallReason"] = auto_reason
        listed_own = _listed_versions(item, own) if own is not None and _platform_versions(item, own) is not None else []
        needs = _needs_configuration_of(item, own) or (_needs_configuration_of({}, None, listed_own[0]) if listed_own else [])
        if needs:
            out["needsConfiguration"] = needs
        code = self._added_in_code(own["package"]) if record is None and own is not None else None
        code_version = getattr(code, "version", None) if code is not None else None
        installed: Optional[dict[str, Any]] = (
            {"version": record["version"], "source": "marketplace"} if record
            else {"version": code_version if isinstance(code_version, str) and _is_version(code_version) else None, "source": "code"}
            if code is not None else None
        )
        out["installed"] = installed
        latest = platform.get("latest") if platform else None
        out["updateAvailable"] = bool(
            installed and installed["version"] and isinstance(latest, str) and _is_version(latest)
            and compare_server_plugin_versions(latest, installed["version"]) > 0
        )
        out["allowed"] = blocked is None
        if blocked:
            out["blockedReason"] = blocked
        return out

    def _blocked_reason(self, item: Mapping[str, Any], own: Any, platform: Optional[Mapping[str, Any]], auto: bool) -> Optional[str]:
        if not self._plugins.enabled:
            return "server plugins disabled"
        if self.install == "off":
            return "install disabled"
        if self.install == "verified" and (item.get("publisher") or {}).get("verified") is not True:
            return "unverified publisher"
        if own is None:
            return f"not available for {SERVER_PLUGIN_PLATFORM}"
        if not auto:
            return "needs setup in code"
        if platform is not None and not platform.get("compatible"):
            return platform.get("reason")
        return None

    def _version_blocked_reason(self, plugin: Mapping[str, Any], own: Mapping[str, Any], v: Mapping[str, Any]) -> Optional[str]:
        auto, _ = _auto_install_of(plugin, own, v)
        server = self.server_version
        rng = v.get("serverRange", own.get("serverRange"))
        compatible = not server or satisfies_server_range(server, rng)
        platform = None if compatible else {"compatible": False, "reason": f"needs server {rng} (this server has {server})"}
        reason = self._blocked_reason(plugin, own, platform, auto)
        if reason:
            return reason
        if v.get("status", "listed") != "listed":
            return f"version {v.get('status')}"
        return None

    async def _get_json(self, url: str) -> Any:
        what = "plugin store unreachable" if url.startswith(self.url) else "package index unreachable"
        try:
            res = await self._fetch(url, {"Accept": "application/json"}, self._timeout)
        except Exception as exc:  # noqa: BLE001
            raise ConsoleMarketplaceError(502, what) from exc
        if res.status == 404:
            return None
        if not res.ok:
            raise ConsoleMarketplaceError(502, what)
        try:
            return res.json()
        except Exception as exc:  # noqa: BLE001
            raise ConsoleMarketplaceError(502, what) from exc

    async def _fetch_plugin(self, name: Any) -> dict[str, Any]:
        if not is_valid_server_plugin_name(name):
            raise ConsoleMarketplaceError(400, "invalid plugin name")
        plugin = await self._get_json(
            f"{self.url}{MARKETPLACE_API_PATH}/plugins/{quote(name, safe='')}?{urlencode(self._platform_query())}",
        )
        if not isinstance(plugin, dict):
            raise ConsoleMarketplaceError(404, f"plugin not found: {name}")
        if plugin.get("name") != name:
            raise ConsoleMarketplaceError(502, "plugin store unreachable")
        return plugin

    # ------------------------------------------------------------------ installed

    def installed_records(self) -> list[dict[str, Any]]:
        """The installed list (``installed.json``): the update checker compares its versions after a change."""
        return self._plugins.records()

    def _record_of(self, name: Any) -> Optional[dict[str, Any]]:
        return next((r for r in self._plugins.records() if r["name"] == name), None)

    def _loaded_of(self, name: str) -> Any:
        return next((
            s for s in self._plugins.states()
            if s.name == name and s.source == "marketplace" and s.status in _RUNNING
        ), None)

    def view(self, record: Mapping[str, Any]) -> dict[str, Any]:
        """One installed plugin with how it runs in this process: ``loaded``, ``pending`` (runs after a restart),
        ``failed``, ``skipped``, ``needs-configuration`` (``missing``), ``needs-dependencies`` (``dependencies``) or
        ``removed``; its declared dependencies, those of this start and the plugins that require it."""
        state = next((s for s in self._plugins.states() if s.name == record["name"] and s.source == "marketplace"), None)
        # Running: loaded, or waiting for its settings or dependencies (its version is this process's all the same)
        running = state is not None and state.status in _RUNNING
        loaded = state.version if running else None
        error = record.get("error")
        missing = None
        dependencies = None
        if loaded == record["version"]:
            status = state.status
            if status == "needs-configuration":
                missing = state.missing or record.get("missing") or []
            dependencies = getattr(state, "dependencies", None)
        elif state is not None and state.version == record["version"]:
            status = state.status
            error = state.error or error
        else:
            status = "pending"
        # Its settings provider (config get <id>), once it registered one: this process's, else the record's
        settings = (getattr(state, "settings", None) if state is not None and state.version == record["version"] else None) \
            or record.get("settings")
        out: dict[str, Any] = {
            "name": record["name"],
            "package": record["package"],
            "version": record["version"],
            "title": record.get("title") or record["name"],
            "icon": record.get("icon"),
            "description": record.get("description"),
            "installedAt": record.get("installedAt") or "",
            "installedBy": record.get("installedBy") or "",
            "status": status,
            "loadedVersion": loaded,
        }
        if error and status not in ("loaded", "pending", "needs-configuration"):
            out["error"] = error
        if missing is not None:
            out["missing"] = list(missing)
        if isinstance(settings, str) and settings:
            out["settings"] = settings
        if not dependencies and isinstance(record.get("unmetDependencies"), list) and record["unmetDependencies"]:
            dependencies = record["unmetDependencies"]
        out.update(plugin_dependency_fields(normalize_plugin_dependencies(record)))
        out.update(plugin_capability_fields(normalize_plugin_capabilities(record)))
        if dependencies:
            out["dependencies"] = [dict(d) for d in dependencies if isinstance(d, dict)]
        dependents = [d["name"] for d in self.dependents_of(record["name"])]
        if dependents:
            out["dependents"] = dependents
        if record.get("auto") is True:
            out["auto"] = True
        setup = record.get("setup")
        if isinstance(setup, dict) and setup.get("state") in ("pending", "skipped", "done"):
            out["setup"] = setup["state"]
        return out

    # ------------------------------------------------------------------ what the setup wizard reads

    def installed_record(self, name: Any) -> Optional[dict[str, Any]]:
        """The installed record of a plugin."""
        return self._record_of(name)

    def package_manifest(self, record: Mapping[str, Any]) -> Optional[dict[str, Any]]:
        """The manifest of an installed package (``<import package>/qodalis.json``), read from disk so it is there before the
        plugin ever loads; ``None`` when the package has none or it is unreadable."""
        package = record["package"]
        if record.get("bundled") is True:
            dist = self._bundled(package)
        else:
            dist = next(iter(metadata.distributions(name=package, path=[self._plugins.dir])), None)
        if dist is None:
            return None
        return manifest_of_distribution(dist, QD_SERVER_PLUGIN_ENTRY_GROUP, package)

    @property
    def server_plugins(self) -> Any:
        """The server's runtime plugins (the installed list, what this process loaded, the kept setup answers)."""
        return self._plugins

    def loaded_state(self, name: str) -> Any:
        """What this process loaded for an installed plugin (whatever its status), ``None`` when it did not load it."""
        return self._loaded_of(name)

    def restart_pending_for(self, name: str) -> bool:
        """True when the installed list differs from what this process runs for the plugin (a restart brings it in)."""
        return self._restart_pending(name)

    def run_exclusive(self, fn: Callable[[], Awaitable[Any]]) -> Awaitable[Any]:
        """Runs a change of the installed list after the changes in progress, one at a time (the wizard's state shares it with installs)."""
        async def run() -> Any:
            async with self._exclusive():
                return await fn()

        return run()

    async def audit_setup(self, actor: ConsoleMarketplaceActor, record: Mapping[str, Any], properties: dict[str, Any], details: str) -> None:
        """What the audit log records for a plugin's setup (never a value)."""
        sink = self._deps.audit()
        if sink is None:
            return
        try:
            result = sink(AuditEntry(
                timestamp=int(time.time() * 1000),
                event="server.plugin.setup",
                username=actor.user_name,
                user_id=actor.user_id,
                actor=actor.user_name,
                actor_id=actor.user_id,
                target=record["name"],
                details=details,
                properties={"name": record["name"], "package": record["package"], "version": record["version"], **properties},
            ))
            if asyncio.iscoroutine(result) or isinstance(result, asyncio.Future):
                await result
        except Exception as exc:  # noqa: BLE001 - the change is made; the audit failing is logged
            logger.error("audit of a server plugin setup failed: %s", exc)

    async def _forget_setup(self, name: str) -> None:
        """Removes the kept setup answers of a plugin and every ``setup:<id>:*`` secret in the vault."""
        try:
            answers = getattr(self._plugins, "setup_answers", None)
            if answers is not None:
                await answers.delete(name)
            vault = self._deps.secrets()
            if vault is not None:
                from qodalis_server_abstractions.secrets import QdSecretFilter

                prefix = qd_plugin_setup_secret_prefix(name)
                listed = await vault.list(QdSecretFilter(owner=name, size=200))
                for item in listed["items"]:
                    item_name = item["name"] if isinstance(item, dict) else item.name
                    if item_name.startswith(prefix):
                        await vault.delete(item_name)
        except Exception as exc:  # noqa: BLE001
            logger.error("removing the setup answers of a plugin failed: %s", exc)

    async def installed(self, check_updates: bool = False) -> list[dict[str, Any]]:
        """``GET /installed``: the installed plugins, then the removed ones still running; ``updateAvailable`` when
        the marketplace answers."""
        records = self._plugins.records()
        views = [self.view(r) for r in records]
        for s in self._plugins.states():
            if s.source != "marketplace" or s.status not in _RUNNING or any(r["name"] == s.name for r in records):
                continue
            views.append({
                "name": s.name, "package": s.package, "version": s.version, "title": s.name, "icon": None,
                "description": None, "installedAt": "", "installedBy": "", "status": "removed", "loadedVersion": s.version,
            })
        if not check_updates:
            return views

        async def check(v: dict[str, Any]) -> dict[str, Any]:
            if v["status"] == "removed":
                return v
            try:
                latest = (self._annotate(await self._fetch_plugin(v["name"])).get("platform") or {}).get("latest")
            except Exception:  # noqa: BLE001
                return v
            return {**v, "updateAvailable": isinstance(latest, str) and _is_version(latest) and compare_server_plugin_versions(latest, v["version"]) > 0}

        return list(await asyncio.gather(*(check(v) for v in views)))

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
                message = plugins_folder_error(exc, self._deps.plugins.dir, self._deps.folder_hint or DATA_DIR_HINT)
                if message is None:
                    raise
                raise ConsoleMarketplaceError(500, message) from None

    async def install_plugin(
        self, name: Any, version: Any, actor: ConsoleMarketplaceActor, dependencies: bool = True,
    ) -> dict[str, Any]:
        """``POST /installed``: installs the Python package of ``name`` (the newest compatible version, or ``version``),
        with the plugins it requires first (the plan's ``install`` and ``update``, dependencies before dependents;
        ``dependencies=False`` installs it alone, it then shows ``needs-dependencies``).  A conflict refuses everything
        (409 ``dependency-conflict`` with the plan); a failure stops there and says what was installed
        (``installed``)."""
        require_signed_in(actor, self._deps.anonymous_allowed, PLUGINS_INSTALL_PERMISSION)
        async with self._exclusive():
            plugin, own, target = await self._prepare(name, version)
            existing = self._record_of(plugin["name"])
            if existing is not None:
                raise ConsoleMarketplaceError(409, f"already installed: {plugin['name']}@{existing['version']}")
            installed: list[dict[str, str]] = []
            if dependencies:
                plan, steps = await self._plan_change("install", plugin, own, target)
                if not plan["ok"]:
                    raise ConsoleMarketplaceError(
                        409, f"dependency conflict: {'; '.join(c['message'] for c in plan['conflicts'])}",
                        details={"code": "dependency-conflict", "plan": plan},
                    )
                await self._run_steps(steps, actor, installed)
            record = await self._install_one(plugin, own, target, actor, None)
            self._plugins.save([*(r for r in self._plugins.records() if r["name"] != record["name"]), record])
            restart_required = self._sync_restart(record["name"], f"Install {record['name']} {record['version']}")
            await self._changed("install", record, actor)
            installed.append({"name": record["name"], "version": record["version"]})
            return {
                **self.view(record), "restartRequired": restart_required, **self._needs(plugin, own, target),
                "installed": installed,
            }

    async def _install_one(
        self, plugin: Mapping[str, Any], own: Mapping[str, Any], target: Mapping[str, Any],
        actor: ConsoleMarketplaceActor, current: Optional[Mapping[str, Any]],
    ) -> dict[str, Any]:
        """The record of a package installed (downloaded and checked), or enabled when the server's environment has it
        (``bundled``)."""
        bundled = self._bundled(own["package"]) if current is None else None
        if bundled is not None:
            return self._bundled_record(plugin, own, bundled, actor, target)
        return await self._install_package(plugin, own, target, actor, current)

    async def update_plugin(
        self, name: Any, version: Any, actor: ConsoleMarketplaceActor, force: bool = False,
    ) -> dict[str, Any]:
        """``PUT /installed/{name}``: updates to ``version`` (default: the newest compatible), with what the new version
        requires first; ``changed: False`` when it already is.  Refused (409 ``breaks-dependents`` with the plan) when
        an installed plugin requires a range the new version leaves, unless ``force``."""
        require_signed_in(actor, self._deps.anonymous_allowed, PLUGINS_INSTALL_PERMISSION)
        async with self._exclusive():
            if not is_valid_server_plugin_name(name):
                raise ConsoleMarketplaceError(400, "invalid plugin name")
            current = self._record_of(name)
            if current is None:
                raise ConsoleMarketplaceError(404, f"not installed: {name}")
            if current.get("bundled") is True:
                raise ConsoleMarketplaceError(
                    409, f"{current['package']} comes with the server: it is updated with the server, not from here",
                )
            plugin, own, target = await self._prepare(name, version)
            if canonicalize_name(own["package"]) != canonicalize_name(current["package"]):
                raise ConsoleMarketplaceError(
                    409, f"the plugin store's package is {own['package']}, {current['package']} is installed: remove it first",
                )
            if target["version"] == current["version"]:
                return {
                    **self.view(current), "restartRequired": self._restart_pending(current["name"]), "changed": False,
                    "previousVersion": current["version"],
                }
            plan, steps = await self._plan_change("update", plugin, own, target)
            breaks = [c for c in plan["conflicts"] if c["reason"] == "breaks-dependent"]
            others = [c for c in plan["conflicts"] if c["reason"] != "breaks-dependent"]
            if others:
                raise ConsoleMarketplaceError(
                    409, f"dependency conflict: {'; '.join(c['message'] for c in others)}",
                    details={"code": "dependency-conflict", "plan": plan},
                )
            if breaks and not force:
                raise ConsoleMarketplaceError(
                    409, f"breaks dependents: {'; '.join(c['message'] for c in breaks)} (force to update anyway)",
                    details={"code": "breaks-dependents", "plan": plan},
                )
            installed: list[dict[str, str]] = []
            await self._run_steps(steps, actor, installed)
            record = await self._install_package(plugin, own, target, actor, current)
            if current.get("auto") is True:
                record["auto"] = True
            # Updating keeps where the wizard stands (a new version that asks for more shows ``needs-configuration``, the wizard reopens by hand)
            if current.get("setup"):
                record["setup"] = current["setup"]
            else:
                record.pop("setup", None)
            self._plugins.save([record if r["name"] == record["name"] else r for r in self._plugins.records()])
            restart_required = self._sync_restart(
                record["name"], f"Update {record['name']} {current['version']} -> {record['version']}",
            )
            await self._changed("update", record, actor, current["version"])
            installed.append({"name": record["name"], "version": record["version"]})
            return {
                **self.view(record), "restartRequired": restart_required, "changed": True,
                "previousVersion": current["version"], **self._needs(plugin, own, target), "installed": installed,
            }

    async def remove_plugin(self, name: Any, actor: ConsoleMarketplaceActor, force: bool = False) -> dict[str, Any]:
        """``DELETE /installed/{name}``: removes the package (its dependencies stay); it runs until a restart.  Refused
        (409 ``has-dependents`` with them) while installed or loaded plugins require it, unless ``force``."""
        require_signed_in(actor, self._deps.anonymous_allowed, PLUGINS_INSTALL_PERMISSION)
        async with self._exclusive():
            if not is_valid_server_plugin_name(name):
                raise ConsoleMarketplaceError(400, "invalid plugin name")
            if not self._plugins.enabled:
                raise ConsoleMarketplaceError(403, "server plugins disabled")
            current = self._record_of(name)
            if current is None:
                raise ConsoleMarketplaceError(404, f"not installed: {name}")
            dependents = self.dependents_of(current["name"])
            if dependents and not force:
                raise ConsoleMarketplaceError(
                    409,
                    f"has dependents: {', '.join(d['name'] for d in dependents)} require {current['name']} "
                    "(force to remove it anyway)",
                    details={"code": "has-dependents", "dependents": dependents},
                )
            if current.get("bundled") is not True:
                await asyncio.to_thread(uninstall_from, self._plugins.dir, current["package"])
                self._remove_wheel(current)
            self._plugins.save([r for r in self._plugins.records() if r["name"] != current["name"]])
            await self._forget_setup(current["name"])
            restart_required = self._sync_restart(current["name"], f"Remove {current['name']} {current['version']}")
            await self._changed("remove", current, actor)
            view = self.view(current)
            if self._loaded_of(current["name"]) is not None:
                view["status"] = "removed"
            return {**view, "restartRequired": restart_required}

    # ------------------------------------------------------------------ dependencies

    async def plan(self, action: Any, name: Any, version: Any = None) -> dict[str, Any]:
        """``GET /plan``: what installing (``install``), updating (``update``) or removing (``remove``) a plugin does to
        the others: the plugins installed or updated with it, those already there, the conflicts, its dependents."""
        if action not in ("install", "update", "remove"):
            raise ConsoleMarketplaceError(400, "invalid action (install, update, remove)")
        if not is_valid_server_plugin_name(name):
            raise ConsoleMarketplaceError(400, "invalid plugin name")
        if action == "remove":
            current = self._record_of(name)
            if current is None:
                raise ConsoleMarketplaceError(404, f"not installed: {name}")
            dependents = self.dependents_of(current["name"])
            return {**_empty_plan("remove", current["name"], current["version"]), "ok": not dependents, "dependents": dependents}
        if action == "update" and self._record_of(name) is None:
            raise ConsoleMarketplaceError(404, f"not installed: {name}")
        plugin, own, target = await self._prepare(name, None if version == "" else version)
        plan, _steps = await self._plan_change(action, plugin, own, target)
        return plan

    def _present(self) -> dict[str, _Present]:
        """What is on this server for the dependencies: the installed records, the plugins added in code, the host's
        packages."""
        present: dict[str, _Present] = {}

        def add(p: _Present) -> None:
            present.setdefault(p.name, p)

        for r in self._plugins.records():
            add(_Present(r["name"], r["package"], r["version"], "marketplace", normalize_plugin_dependencies(r), r.get("bundled") is True))
        states = self._plugins.states()
        for s in states:
            if s.source == "code":
                add(_Present(s.name, s.package, s.version, "code", normalize_plugin_dependencies(s)))
        entry_packages = {canonicalize_name(s.package) for s in states}
        for p in self._deps.installed_plugins():
            pid = str(getattr(p, "id", ""))
            if getattr(p, "source", None) == "marketplace" or canonicalize_name(pid) in entry_packages:
                continue
            add(_Present(plugin_id_of_package(pid), pid, getattr(p, "version", None), "host", normalize_plugin_dependencies()))
        return present

    def dependents_of(self, name: str, present: Optional[dict[str, _Present]] = None) -> list[dict[str, Any]]:
        """The installed or loaded plugins that hard-require ``name``: by id, or through a capability no other plugin
        present provides."""
        present = self._present() if present is None else present
        out: list[dict[str, Any]] = []

        def version(p: _Present) -> dict[str, Any]:
            return {"version": p.version} if p.version else {}

        def providers(cap: str) -> list[str]:
            return [p.name for p in present.values() if p.name == cap or cap in p.dependencies["provides"]]

        for p in present.values():
            if p.name == name:
                continue
            required = p.dependencies["requires"].get(name)
            if required is not None:
                out.append({"name": p.name, **version(p), "range": _range_of(required)})
                continue
            for cap in p.dependencies["requiresCapability"]:
                by = [i for i in providers(cap) if i != p.name]
                if len(by) == 1 and by[0] == name:
                    out.append({"name": p.name, **version(p), "range": "*"})
                    break
        return out

    async def _plan_change(
        self, action: str, plugin: Mapping[str, Any], own: Mapping[str, Any], target: Mapping[str, Any],
    ) -> tuple[dict[str, Any], list[_PlanStep]]:
        """The plan of installing or updating ``plugin`` at ``target``: depth first through what it requires (a plugin
        present and in range is satisfied; one installed from the marketplace and out of range is updated to the
        newest version in the range and its dependents' ranges; an absent one is installed at the newest version in
        range the server can install; the host's own out of range, an unknown plugin, a capability nobody present
        provides are conflicts).  ``steps``: the installs and updates in order, dependencies first."""
        plan = _empty_plan(action, plugin["name"], target["version"])
        declared_capabilities = normalize_plugin_capabilities(target)
        if declared_capabilities:
            plan["plugin"]["capabilities"] = declared_capabilities
        steps: list[_PlanStep] = []
        present = self._present()
        # What will be there once the plan is carried out: id -> version, dependencies and its step
        planned: dict[str, dict[str, Any]] = {
            plugin["name"]: {"version": target["version"], "dependencies": normalize_plugin_dependencies(target)},
        }

        def conflict(c: dict[str, Any]) -> None:
            same = next((x for x in plan["conflicts"] if x["id"] == c["id"] and x["reason"] == c["reason"] and x["kind"] == c["kind"]), None)
            if same is None:
                plan["conflicts"].append(c)
            elif c.get("requiredBy"):
                same["requiredBy"] = list(dict.fromkeys([*(same.get("requiredBy") or []), *c["requiredBy"]]))

        def version_of(pid: str) -> Optional[str]:
            if pid in planned:
                return planned[pid]["version"]
            return present[pid].version if pid in present else None

        def provides(pid: str, cap: str) -> bool:
            if pid == cap:
                return True
            deps = planned[pid]["dependencies"] if pid in planned else present[pid].dependencies if pid in present else None
            return deps is not None and cap in deps["provides"]

        async def visit(frm: str, dependencies: dict[str, Any]) -> None:
            for entry in plugin_dependency_entries(frm, dependencies):
                if entry.kind == "optional":
                    if not any(o["name"] == entry.id for o in plan["optional"]):
                        found = version_of(entry.id)
                        plan["optional"].append({
                            "name": entry.id, "range": entry.range, "installed": found is not None,
                            **({"version": found} if found else {}),
                        })
                    continue
                if entry.invalid:
                    conflict({
                        "id": entry.id, "kind": "capability" if entry.kind == "capability" else "requires",
                        "reason": "invalid", "message": f"{frm}: {entry.invalid}", "requiredBy": [frm],
                    })
                    continue
                if entry.kind == "capability":
                    by = [pid for pid in dict.fromkeys([*present, *planned]) if pid != frm and provides(pid, entry.id)]
                    if by:
                        known = next((c for c in plan["capabilities"] if c["capability"] == entry.id), None)
                        if known is not None:
                            known["providedBy"] = list(dict.fromkeys([*known["providedBy"], *by]))
                        else:
                            plan["capabilities"].append({"capability": entry.id, "providedBy": by})
                        continue
                    offered = await self._capability_providers(entry.id)
                    conflict({
                        "id": entry.id, "kind": "capability", "reason": "capability",
                        "message": f"{frm} needs a plugin that provides {entry.id}: none is installed"
                        + (f" (the plugin store has: {', '.join(offered)})" if offered else ""),
                        "requiredBy": [frm],
                    })
                    continue
                pid, range_ = entry.id, entry.range
                already = planned.get(pid)
                if already is not None:
                    if not satisfies_plugin_version_range(already["version"], range_):
                        conflict({
                            "id": pid, "kind": "requires", "reason": "incompatible", "range": range_,
                            "found": already["version"],
                            "message": f"{frm} needs {pid} {range_}: {already['version']} is planned", "requiredBy": [frm],
                        })
                    elif already.get("step") is not None and frm not in already["step"].item["requiredBy"]:
                        already["step"].item["requiredBy"].append(frm)
                    continue
                current = present.get(pid)
                if current is not None and current.version is not None and satisfies_plugin_version_range(current.version, range_):
                    if not any(x["name"] == pid for x in plan["satisfied"]):
                        plan["satisfied"].append({"name": pid, "version": current.version, "range": range_, "source": current.source})
                    continue
                if current is not None and (current.source != "marketplace" or current.bundled):
                    has = current.version or "an unknown version"
                    conflict({
                        "id": pid, "kind": "requires", "reason": "incompatible", "range": range_,
                        **({"found": current.version} if current.version else {}),
                        "message": (
                            f"{frm} needs {pid} {range_}: the server has {has} ({current.package} comes with the server)"
                            if current.bundled else f"{frm} needs {pid} {range_}: the host has {has} (update it in code)"
                        ),
                        "requiredBy": [frm],
                    })
                    continue
                # From the marketplace: the newest version in the range (and in the ranges of what already requires it)
                ranges = [range_]
                if current is not None:
                    ranges += [
                        d["range"] for d in self.dependents_of(pid, present)
                        if d["name"] != plugin["name"] and d["name"] not in planned
                    ]
                picked = await self._pick_version(pid, ranges)
                if "reason" in picked:
                    conflict({
                        "id": pid, "kind": "requires", "reason": picked["reason"], "range": range_,
                        **({"found": current.version} if current is not None and current.version else {}),
                        "message": f"{frm} needs {pid} {range_}: {picked['message']}", "requiredBy": [frm],
                    })
                    continue
                item: dict[str, Any] = {
                    "name": pid, "package": picked["package"], "version": picked["version"]["version"],
                    **({"from": current.version} if current is not None and current.version else {}),
                    "range": range_, "requiredBy": [frm],
                }
                step = _PlanStep("update" if current is not None else "install", item)
                deps = normalize_plugin_dependencies(picked["version"])
                planned[pid] = {"version": item["version"], "dependencies": deps, "step": step}
                await visit(pid, deps)
                # Its own dependencies first
                steps.append(step)
                (plan["update"] if current is not None else plan["install"]).append(item)

        await visit(plugin["name"], planned[plugin["name"]]["dependencies"])

        if action == "update":
            plan["dependents"] = self.dependents_of(plugin["name"], present)
            for d in plan["dependents"]:
                if not satisfies_plugin_version_range(target["version"], d["range"]):
                    conflict({
                        "id": d["name"], "kind": "dependent", "reason": "breaks-dependent", "range": d["range"],
                        "found": target["version"],
                        "message": f"{d['name']} needs {plugin['name']} {d['range']}, not {target['version']}",
                    })
        plan["ok"] = not plan["conflicts"]
        return plan, steps

    async def _pick_version(self, name: str, ranges: list[str]) -> dict[str, Any]:
        """The newest listed version of a marketplace plugin in every range, that this server can install (its server
        range, ``autoInstall``, the install policy): ``{package, version}``; else ``{reason, message}``."""
        try:
            plugin = await self._fetch_plugin(name)
        except ConsoleMarketplaceError as exc:
            if exc.status == 404:
                return {"reason": "missing", "message": "the plugin store has no such plugin"}
            raise
        own = _platforms_of(plugin).get(SERVER_PLUGIN_PLATFORM)
        if plugin.get("kind") != "server" or own is None or not _is_package(own.get("package")):
            return {"reason": "blocked", "message": f"not available for {SERVER_PLUGIN_PLATFORM}"}
        if self.install == "off":
            return {"reason": "blocked", "message": "install disabled"}
        if self.install == "verified" and (plugin.get("publisher") or {}).get("verified") is not True:
            return {"reason": "blocked", "message": "publisher not verified"}
        if self._added_in_code(own["package"]) is not None:
            return {"reason": "incompatible", "message": f"added in code: {own['package']}"}
        server = self.server_version
        fitting = [
            v for v in _listed_versions(plugin, own)
            if all(satisfies_plugin_version_range(v["version"], r) for r in ranges)
            and (not server or satisfies_server_range(server, v.get("serverRange", own.get("serverRange"))))
        ]
        installable = next((v for v in fitting if _auto_install_of(plugin, own, v)[0]), None)
        if installable is not None:
            return {"package": own["package"], "version": installable}
        if fitting:
            _auto, reason = _auto_install_of(plugin, own, fitting[0])
            return {"reason": "needs-setup", "message": f"needs setup in code{': ' + reason if reason else ''}"}
        return {"reason": "incompatible", "message": f"no version of it in {' and '.join(ranges)} runs on this server"}

    async def _capability_providers(self, capability: str) -> list[str]:
        """The marketplace's plugins that provide a capability (``GET /plugins?kind=server&provides=``); none when it
        cannot say."""
        try:
            qs = {**self._platform_query(), "provides": capability}
            body = await self._get_json(f"{self.url}{MARKETPLACE_API_PATH}/plugins?{urlencode(qs)}")
            items = body.get("items") if isinstance(body, dict) else None
            return [
                i["name"] for i in items or []
                if isinstance(i, dict) and isinstance(i.get("name"), str) and is_valid_server_plugin_name(i["name"])
            ]
        except Exception:  # noqa: BLE001
            return []

    async def _run_steps(self, steps: list[_PlanStep], actor: ConsoleMarketplaceActor, installed: list[dict[str, str]]) -> None:
        """Carries out the plan's installs and updates in order; a failure stops there, naming what was installed."""
        for step in steps:
            try:
                plugin, own, target = await self._prepare(step.item["name"], step.item["version"])
                current = self._record_of(plugin["name"])
                record = await self._install_one(plugin, own, target, actor, current)
                if step.action == "install" or (current is not None and current.get("auto") is True):
                    record["auto"] = True
                if current is not None:
                    self._plugins.save([record if r["name"] == record["name"] else r for r in self._plugins.records()])
                    self._sync_restart(record["name"], f"Update {record['name']} {current['version']} -> {record['version']}")
                    await self._changed("update", record, actor, current["version"])
                else:
                    self._plugins.save([*(r for r in self._plugins.records() if r["name"] != record["name"]), record])
                    self._sync_restart(
                        record["name"],
                        f"Install {record['name']} {record['version']} (required by {', '.join(step.item['requiredBy'])})",
                    )
                    await self._changed("install", record, actor)
                installed.append({"name": record["name"], "version": record["version"]})
            except Exception as exc:  # noqa: BLE001
                if isinstance(exc, ConsoleMarketplaceError):
                    status, message = exc.status, exc.message
                else:
                    status = 500
                    folder = plugins_folder_error(exc, self._plugins.dir, self._deps.folder_hint or DATA_DIR_HINT) if isinstance(exc, OSError) else None
                    message = folder or f"install failed: {exc}"
                done = ""
                if installed:
                    done = "; installed before it: " + ", ".join(f"{i['name']}@{i['version']}" for i in installed)
                raise ConsoleMarketplaceError(
                    status, f"{step.item['name']} (required by {', '.join(step.item['requiredBy'])}): {message}{done}",
                    details={"code": "dependency-failed", "failed": step.item["name"], "installed": list(installed)},
                ) from None

    @staticmethod
    def _needs(plugin: Mapping[str, Any], own: Mapping[str, Any], target: Mapping[str, Any]) -> dict[str, Any]:
        needs = _needs_configuration_of(plugin, own, target)
        return {"needsConfiguration": needs} if needs else {}

    async def _prepare(self, name: Any, version: Any) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
        """The plugin, its Python package and the version to install, after the policy, platform and range checks."""
        if not is_valid_server_plugin_name(name):
            raise ConsoleMarketplaceError(400, "invalid plugin name")
        if version is not None and not _is_version(version):
            raise ConsoleMarketplaceError(400, "invalid version")
        if not self._plugins.enabled:
            raise ConsoleMarketplaceError(403, "server plugins disabled")
        plugin = await self._fetch_plugin(name)
        if plugin.get("kind") != "server":
            raise ConsoleMarketplaceError(400, f"not a server plugin: {name}")
        if self.install == "off":
            raise ConsoleMarketplaceError(403, "install disabled")
        if self.install == "verified" and (plugin.get("publisher") or {}).get("verified") is not True:
            raise ConsoleMarketplaceError(403, "publisher not verified")
        own = _platforms_of(plugin).get(SERVER_PLUGIN_PLATFORM)
        if own is None:
            raise ConsoleMarketplaceError(400, f"not available for {SERVER_PLUGIN_PLATFORM}: {name}")
        if not _is_package(own.get("package")):
            raise ConsoleMarketplaceError(502, "invalid plugin store record: package")
        listed = _listed_versions(plugin, own)
        server = self.server_version
        if version:
            target = next((v for v in listed if v["version"] == version), None)
            if target is None:
                raise ConsoleMarketplaceError(404, f"version not found: {name}@{version}")
        else:
            target = next((v for v in listed if not server or satisfies_server_range(server, v.get("serverRange", own.get("serverRange")))), None)
            target = target or (listed[0] if listed else None)
            if target is None:
                raise ConsoleMarketplaceError(404, f"no installable version: {name}")
        auto, reason = _auto_install_of(plugin, own, target)
        if not auto:
            raise ConsoleMarketplaceError(400, f"needs setup in code{': ' + reason if reason else ''}")
        rng = target.get("serverRange", own.get("serverRange"))
        if server and not satisfies_server_range(server, rng):
            raise ConsoleMarketplaceError(
                400, f"incompatible: {own['package']}=={target['version']} needs server {rng} (this server has {server})",
            )
        host = self._added_in_code(own["package"])
        if host is not None:
            version = getattr(host, "version", None)
            raise ConsoleMarketplaceError(409, f"already added in code: {own['package']}{'@' + version if version else ''}")
        return plugin, own, target

    def _added_in_code(self, package: str) -> Any:
        """The package as the host adds it in its code (listed among the installed plugins, not from the marketplace)."""
        wanted = canonicalize_name(package)
        return next(
            (
                p for p in self._deps.installed_plugins()
                if canonicalize_name(str(getattr(p, "id", ""))) == wanted and getattr(p, "source", None) != "marketplace"
            ),
            None,
        )

    def _bundled(self, package: str) -> Any:
        """The package as the server's environment has it (it comes with the server, e.g. the filesystem plugin), or
        ``None``."""
        paths = [p for p in sys.path if os.path.abspath(p or ".") != self._plugins.dir]
        return next(iter(metadata.distributions(name=package, path=paths)), None)

    def _bundled_record(
        self, plugin: Mapping[str, Any], own: Mapping[str, Any], dist: Any, actor: ConsoleMarketplaceActor,
        target: Optional[Mapping[str, Any]] = None,
    ) -> dict[str, Any]:
        """A package already in the server's environment is enabled, not downloaded: its entry point is checked and
        it is recorded with ``bundled`` (its version the environment's)."""
        if not list(dist.entry_points.select(group=QD_SERVER_PLUGIN_ENTRY_GROUP)):
            raise ConsoleMarketplaceError(
                400, f"not a server plugin package: {own['package']} (no {QD_SERVER_PLUGIN_ENTRY_GROUP} entry point)",
            )
        title = next((t for t in (plugin.get("title"), plugin.get("name")) if isinstance(t, str) and t.strip()), plugin["name"])
        record: dict[str, Any] = {
            "name": plugin["name"], "package": own["package"], "version": dist.version, "integrity": "",
            "bundled": True, "title": title.strip()[:60],
        }
        if isinstance(plugin.get("icon"), str):
            record["icon"] = plugin["icon"]
        description = plugin.get("description") if isinstance(plugin.get("description"), str) else dist.metadata.get("Summary")
        if isinstance(description, str) and description:
            record["description"] = description[:500]
        record["installedAt"] = _now_iso()
        record["installedBy"] = actor.user_name
        # Its dependencies on other plugins, from the marketplace's version: its dependents are known without loading it
        record.update(plugin_dependency_fields(normalize_plugin_dependencies(target)))
        record.update(plugin_capability_fields(normalize_plugin_capabilities(target)))
        self._start_setup(record, manifest_of_distribution(dist, QD_SERVER_PLUGIN_ENTRY_GROUP, own["package"]), actor)
        return record

    def _start_setup(self, record: dict[str, Any], manifest: Optional[Mapping[str, Any]], actor: ConsoleMarketplaceActor) -> None:
        """A package that needs setup (its manifest, ``plugin_setup_plan``) starts ``pending``; one that does not has no ``setup``."""
        if manifest is None:
            return
        if manifest.get("setup") is not None:
            parse_plugin_setup_manifest(manifest["setup"], lambda reason: logger.warning(
                "%s: the setup block of qodalis.json is ignored: %s", record["package"], reason))
        if plugin_setup_plan(manifest).has_setup:
            record["setup"] = {"state": "pending", "at": _now_iso(), "by": actor.user_name}

    async def _install_package(
        self, plugin: Mapping[str, Any], own: Mapping[str, Any], target: Mapping[str, Any],
        actor: ConsoleMarketplaceActor, current: Optional[Mapping[str, Any]],
    ) -> dict[str, Any]:
        """Downloads the wheel, checks it and installs it with pip (staged, then moved in).  Throws without changing
        anything when a check fails."""
        package, version = own["package"], target["version"]
        release = await self._get_json(f"{self.pypi_url}/pypi/{quote(package, safe='')}/{quote(version, safe='')}/json")
        if not isinstance(release, dict):
            raise ConsoleMarketplaceError(404, f"not on PyPI: {package}=={version}")
        wheel, integrity = _marketplace_wheel(release, target, package, version)
        url = wheel.get("url")
        if not isinstance(url, str) or not re.match(r"^https?://", url, re.IGNORECASE):
            raise ConsoleMarketplaceError(502, "the PyPI record has no wheel url")
        data = await self._download_wheel(url)
        if sha256_integrity(data) != integrity:
            raise ConsoleMarketplaceError(502, f"integrity mismatch: {package}=={version}")

        # The wheel itself must be this package, a server plugin, for this server
        info = read_wheel(data)
        if canonicalize_name(info.name) != canonicalize_name(package) or info.version != version:
            raise ConsoleMarketplaceError(502, f"the wheel is {info.name}=={info.version}, not {package}=={version}")
        if not info.entry_points:
            raise ConsoleMarketplaceError(
                400, f"not a server plugin package: {package} (no {QD_SERVER_PLUGIN_ENTRY_GROUP} entry point)",
            )
        server = self.server_version
        for text in info.requires:
            try:
                req = Requirement(text)
            except InvalidRequirement:
                continue
            _refuse_direct_url(req, package)
            if canonicalize_name(req.name) in SERVER_CORE_PACKAGES and server and req.specifier and not req.specifier.contains(server, prereleases=True):
                raise ConsoleMarketplaceError(
                    400, f"incompatible: {package}=={version} needs {req.name}{req.specifier} (this server has {server})",
                )

        # Its dependencies: pinned by the marketplace (hash-checked), else only those the host trusts; never a
        # package of the server's environment.  Decided before anything is stored.
        directory = self._plugins.dir
        plan = self._dependency_plan(info.requires, target, directory)
        if plan.get("trusted"):
            plan = {"pinned": await self._resolve_trusted(plan["trusted"], package, directory)}
        if plan.get("pinned"):
            plan["pinned"] = _reconcile_with_directory(plan["pinned"], directory, package)

        # Verified: pip installs the wheel (kept) and the missing dependencies into a staging directory
        filename = os.path.basename(str(wheel["filename"]))
        wheels = os.path.join(directory, "wheels")
        os.makedirs(wheels, exist_ok=True)
        wheel_path = os.path.join(wheels, filename)
        with open(wheel_path, "wb") as f:
            f.write(data)
        staging = os.path.join(directory, f".staging-{secrets.token_hex(4)}")
        try:
            await self._run_pip(["install", "--target", staging, "--no-deps", *self._pip_flags(), wheel_path], "pip install")
            await self._install_dependencies(plan, staging)
            await asyncio.to_thread(_drop_host_packages, staging, directory, package)
            if current is not None:
                await asyncio.to_thread(uninstall_from, directory, current["package"])
                self._remove_wheel(current)
            replaced = [p["id"] for p in plan.get("pinned") or [] if p.get("replace")]
            for name in replaced:
                await asyncio.to_thread(uninstall_from, directory, name)
            await asyncio.to_thread(_move_into, staging, directory, package, replaced)
        except BaseException:
            if current is None or current.get("file") != filename:
                try:
                    os.remove(wheel_path)
                except OSError:
                    pass
            raise
        finally:
            shutil.rmtree(staging, ignore_errors=True)
        title = next((t for t in (plugin.get("title"), plugin.get("name")) if isinstance(t, str) and t.strip()), plugin["name"])
        record: dict[str, Any] = {
            "name": plugin["name"],
            "package": package,
            "version": version,
            "integrity": integrity,
            "file": filename,
            "title": title.strip()[:60],
        }
        if isinstance(plugin.get("icon"), str):
            record["icon"] = plugin["icon"]
        description = plugin.get("description") if isinstance(plugin.get("description"), str) else info.summary
        if isinstance(description, str) and description:
            record["description"] = description[:500]
        record["installedAt"] = _now_iso()
        record["installedBy"] = actor.user_name
        # Its dependencies on other plugins, from the marketplace's version: its dependents are known without loading it
        record.update(plugin_dependency_fields(normalize_plugin_dependencies(target)))
        record.update(plugin_capability_fields(normalize_plugin_capabilities(target)))
        self._start_setup(record, info.manifest, actor)
        return record

    def _dependency_plan(self, requires: list[str], target: Mapping[str, Any], directory: str) -> dict[str, Any]:
        """What pip installs besides the wheel: ``{"pinned": [...]}`` (exact versions with their sha256),
        ``{"trusted": [...]}`` (requirements the host allows) or nothing."""
        missing = missing_requirements(requires, directory)
        _refuse_missing_server_plugins(missing)
        pins = pinned_dependencies(target)
        if pins is not None:
            # Every pin the server lacks (they are the whole tree: installed with --no-deps)
            wanted = [
                p for p in pins
                if canonicalize_name(p["id"]) not in SERVER_CORE_PACKAGES and _host_version(p["id"], directory) is None
                and _dir_version(p["id"], directory) != p["version"]
            ]
            pinned = {canonicalize_name(p["id"]) for p in pins}
            for text in missing:
                if canonicalize_name(Requirement(text).name) not in pinned:
                    raise ConsoleMarketplaceError(400, f"untrusted dependency: {Requirement(text).name} (not pinned by the plugin store)")
            return {"pinned": wanted}
        untrusted = [Requirement(t).name for t in missing if not is_trusted_dependency(Requirement(t).name, self.trusted_dependencies)]
        if untrusted:
            raise ConsoleMarketplaceError(400, f"untrusted dependency: {', '.join(untrusted)} (the plugin store pins none and the server does not trust it)")
        return {"trusted": missing}

    async def _resolve_trusted(self, missing: list[str], package: str, directory: str) -> list[dict[str, Any]]:
        """The whole tree of trusted dependencies, resolved here from PyPI (pip installs it with ``--no-deps`` and
        ``--require-hashes``, so it brings nothing unchecked): for each requirement the newest version with a wheel
        for this Python, its wheels' sha256 and its own requirements, each one met by the server, the plugins
        directory or this tree, else trusted and resolved in turn.  Refused: an untrusted or direct-URL requirement,
        a conflict, more than ``_MAX_RESOLVED`` packages."""
        chosen: dict[str, dict[str, Any]] = {}
        queue: list[tuple[Requirement, str]] = [(Requirement(t), package) for t in missing]
        while queue:
            req, parent = queue.pop(0)
            _refuse_direct_url(req, parent)
            key = canonicalize_name(req.name)
            have = chosen.get(key)
            if have is not None:
                if req.specifier and not req.specifier.contains(have["version"], prereleases=True):
                    raise ConsoleMarketplaceError(
                        400, f"conflicting dependency: {parent} needs {req.name}{req.specifier}, {have['version']} is chosen",
                    )
                for extra in sorted(set(req.extras) - have["extras"]):
                    have["extras"].add(extra)
                    queue.extend((r, have["id"]) for r in _requirements_of(have["requires"], {extra}))
                continue
            if parent != package and not missing_requirements([str(req)], directory):
                continue  # met by the server or the plugins directory (an incompatible server package raises)
            if not is_trusted_dependency(req.name, self.trusted_dependencies):
                raise ConsoleMarketplaceError(
                    400, f"untrusted dependency: {req.name} (needed by {parent}; the plugin store pins none and the "
                    "server does not trust it)",
                )
            if len(chosen) >= _MAX_RESOLVED:
                raise ConsoleMarketplaceError(400, f"too many dependencies (more than {_MAX_RESOLVED})")
            entry = await self._resolve_one(req)
            entry["extras"] = set(req.extras)
            chosen[key] = entry
            queue.extend((r, entry["id"]) for r in _requirements_of(entry["requires"], set(req.extras)))
        return [{"id": e["id"], "version": e["version"], "hashes": e["hashes"]} for e in chosen.values()]

    async def _resolve_one(self, req: Requirement) -> dict[str, Any]:
        """The newest version of ``req`` with a wheel for this Python: its wheels' sha256 and ``Requires-Dist``."""
        name = quote(req.name, safe="")
        project = await self._get_index_json(f"{self.pypi_url}/pypi/{name}/json")
        releases = project.get("releases") if isinstance(project, dict) else None
        if not isinstance(releases, dict):
            raise ConsoleMarketplaceError(400, f"dependency not found on PyPI: {req.name}")
        by_version: dict[Version, tuple[str, Any]] = {}
        for text, files in releases.items():
            try:
                by_version[Version(text)] = (text, files)
            except (InvalidVersion, TypeError):
                continue
        for v in sorted(req.specifier.filter(by_version), reverse=True):
            text, files = by_version[v]
            if not isinstance(files, list) or _choose_wheel(files) is None:
                continue
            release = await self._get_index_json(f"{self.pypi_url}/pypi/{name}/{quote(text, safe='')}/json")
            if not isinstance(release, dict):
                continue
            urls = [u for u in release.get("urls") or [] if isinstance(u, dict)]
            wheels = [u for u in urls if u.get("packagetype") == "bdist_wheel" and u.get("yanked") is not True]
            hashes = [h for h in ((u.get("digests") or {}).get("sha256") for u in wheels) if isinstance(h, str) and re.fullmatch(r"[0-9a-f]{64}", h)]
            if _choose_wheel(urls) is None or not hashes:
                continue
            info = release.get("info") if isinstance(release.get("info"), dict) else {}
            requires = [t for t in info.get("requires_dist") or [] if isinstance(t, str)]
            project_name = info.get("name") if isinstance(info.get("name"), str) and _is_package(info.get("name")) else req.name
            return {"id": project_name, "version": text, "hashes": hashes, "requires": requires}
        raise ConsoleMarketplaceError(
            400, f"no version of {req.name}{req.specifier} with a wheel for this Python "
            f"({sys.version_info.major}.{sys.version_info.minor})",
        )

    async def _get_index_json(self, url: str) -> Any:
        """A PyPI JSON document, read with the download's larger limit (a project's list of releases can be large)."""
        try:
            res = await self._download(url, {"Accept": "application/json"}, max(self._timeout, 60.0))
        except Exception as exc:  # noqa: BLE001
            raise ConsoleMarketplaceError(502, "package index unreachable") from exc
        if res.status == 404:
            return None
        if not res.ok:
            raise ConsoleMarketplaceError(502, "package index unreachable")
        try:
            return res.json()
        except Exception as exc:  # noqa: BLE001
            raise ConsoleMarketplaceError(502, "package index unreachable") from exc

    async def _install_dependencies(self, plan: dict[str, Any], staging: str) -> None:
        if plan.get("pinned"):
            os.makedirs(staging, exist_ok=True)
            requirements = os.path.join(staging, "..", f".requirements-{secrets.token_hex(4)}.txt")
            with open(requirements, "w", encoding="utf-8") as f:
                for p in plan["pinned"]:
                    hashes = " ".join(f"--hash=sha256:{h}" for h in p.get("hashes") or [p["sha256"]])
                    f.write(f"{p['id']}=={p['version']} {hashes}\n")
            try:
                await self._run_pip(
                    ["install", "--target", staging, "--require-hashes", "--no-deps", *self._pip_flags(), "-r", requirements],
                    "pip install of its dependencies",
                )
            finally:
                try:
                    os.remove(requirements)
                except OSError:
                    pass

    def _pip_flags(self) -> list[str]:
        return ["--disable-pip-version-check", "--no-input", "--no-compile", "--only-binary", ":all:", "--quiet"]

    async def _run_pip(self, args: list[str], what: str) -> None:
        try:
            result = await self._pip(args)
        except Exception as exc:  # noqa: BLE001
            raise ConsoleMarketplaceError(502, f"{what} failed: {exc}") from exc
        if result.code != 0:
            lines = [ln.strip() for ln in (result.stderr or "").splitlines() if ln.strip()]
            line = next((ln for ln in lines if re.search(r"error", ln, re.IGNORECASE)), lines[-1] if lines else "")
            raise ConsoleMarketplaceError(502, f"{what} failed (exit {result.code}){': ' + line[:300] if line else ''}")

    def _remove_wheel(self, record: Mapping[str, Any]) -> None:
        file = record.get("file")
        if isinstance(file, str) and file == os.path.basename(file) and file.endswith(".whl"):
            try:
                os.remove(os.path.join(self._plugins.dir, "wheels", file))
            except OSError:
                pass

    async def _download_wheel(self, url: str) -> bytes:
        try:
            res = await self._download(url, {}, max(self._timeout, 60.0))
        except Exception as exc:  # noqa: BLE001
            raise ConsoleMarketplaceError(502, "download failed: wheel") from exc
        if not res.ok:
            raise ConsoleMarketplaceError(502, f"download failed: wheel ({res.status})")
        if len(res.body) > SERVER_PLUGIN_MAX_WHEEL_BYTES:
            raise ConsoleMarketplaceError(502, "wheel too large")
        return res.body

    def _restart_pending(self, name: str) -> bool:
        """True when the installed list differs from what this process runs for ``name``."""
        record = self._record_of(name)
        loaded = self._loaded_of(name)
        return (loaded is None or loaded.version != record["version"]) if record else loaded is not None

    def _sync_restart(self, name: str, description: str) -> bool:
        """Marks (or clears, when back to what runs) the restart for a plugin; true when one is needed."""
        pending = self._restart_pending(name)
        restart = self._deps.restart
        if restart is not None:
            restart_id = f"plugin:{name}"
            restart.clear_required(restart_id)
            if pending:
                restart.mark_required(restart_id, "plugins", description)
        return pending

    async def _changed(
        self, action: str, record: Mapping[str, Any], actor: ConsoleMarketplaceActor, previous: Optional[str] = None,
    ) -> None:
        properties: dict[str, Any] = {"name": record["name"], "package": record["package"], "version": record["version"]}
        if previous:
            properties["previousVersion"] = previous
        sink = self._deps.audit()
        if sink is not None:
            try:
                result = sink(AuditEntry(
                    timestamp=int(time.time() * 1000),
                    event=f"server.plugin.{action}",
                    username=actor.user_name,
                    user_id=actor.user_id,
                    actor=actor.user_name,
                    actor_id=actor.user_id,
                    target=record["name"],
                    details=f"{record['package']} {previous} -> {record['version']}" if previous else f"{record['package']}=={record['version']}",
                    properties=properties,
                ))
                if asyncio.iscoroutine(result) or isinstance(result, asyncio.Future):
                    await result
            except Exception as exc:  # noqa: BLE001 - the change is made; the audit failing is logged
                logger.error("audit of a server plugin change failed: %s", exc)
        if self._deps.publish is not None:
            try:
                await self._deps.publish(SERVER_PLUGINS_CHANGED_EVENT, {"action": action, **properties})
            except Exception as exc:  # noqa: BLE001
                logger.error("publishing %s failed: %s", SERVER_PLUGINS_CHANGED_EVENT, exc)


def _drop_host_packages(staging: str, directory: str, package: str) -> None:
    """Removes from the staging directory every distribution the server's environment has (pip may bring them as
    dependencies of a dependency): a plugin never shadows the server's packages."""
    if not os.path.isdir(staging):
        return
    for entry in os.listdir(staging):
        if not entry.endswith(".dist-info"):
            continue
        name = entry[: -len(".dist-info")].rsplit("-", 1)[0]
        if canonicalize_name(name) == canonicalize_name(package):
            continue
        if canonicalize_name(name) in SERVER_CORE_PACKAGES or _host_version(name, directory) is not None:
            uninstall_from(staging, name)


def _reconcile_with_directory(pins: list[dict[str, Any]], directory: str, package: str) -> list[dict[str, Any]]:
    """The pins to install, given what the plugins directory has (one version of each package, as pip's flat
    environment): a package there at the pinned version, or at one meeting the pin's range, is kept; one at a version
    that does not is replaced (``replace``: uninstalled, then the pinned version moved in), unless another package
    there needs a version the pin does not meet, which is refused (it would break that plugin)."""
    out: list[dict[str, Any]] = []
    replace: dict[str, dict[str, Any]] = {}
    for pin in pins:
        have = _dir_version(pin["id"], directory)
        if have is None:
            out.append(pin)
            continue
        if have == pin["version"]:
            continue
        try:
            spec = SpecifierSet("" if pin.get("range") in (None, "*") else str(pin["range"])) if "range" in pin else None
        except InvalidSpecifier:
            spec = None
        if spec is not None and spec.contains(have, prereleases=True):
            continue  # the version there meets it
        replace[canonicalize_name(pin["id"])] = pin
        out.append({**pin, "replace": True})
    if replace and os.path.isdir(directory):
        for dist in metadata.distributions(path=[directory]):
            owner = canonicalize_name(dist.metadata["Name"] or "")
            if owner in replace or owner == canonicalize_name(package):
                continue
            for text in dist.requires or []:
                try:
                    req = Requirement(text)
                except InvalidRequirement:
                    continue
                if req.marker is not None and not req.marker.evaluate({"extra": ""}):
                    continue
                pin = replace.get(canonicalize_name(req.name))
                if pin is not None and req.specifier and not req.specifier.contains(pin["version"], prereleases=True):
                    raise ConsoleMarketplaceError(400, (
                        f"conflicting dependency: {dist.metadata['Name']} {dist.version} (installed) needs "
                        f"{req.name}{req.specifier}, {package} needs {pin['id']} {pin['version']}"
                    ))
    return out


def _move_into(staging: str, directory: str, package: str, replaced: Optional[list[str]] = None) -> None:
    """Moves what pip installed in ``staging`` into the plugins directory: the plugin's files (and those of the
    dependencies it replaces at another version, ``replaced``) replace any left over; any other dependency already
    there is kept (another plugin may use it)."""
    if not os.path.isdir(staging):
        raise ConsoleMarketplaceError(502, "pip installed nothing")
    own_infos = {os.path.basename(p) for p in _dist_info_dirs(staging, package)}
    if not own_infos:
        raise ConsoleMarketplaceError(502, f"pip did not install {package}")
    for name in replaced or []:
        own_infos |= {os.path.basename(p) for p in _dist_info_dirs(staging, name)}
    own_top: set[str] = set()
    for info in own_infos:
        record = os.path.join(staging, info, "RECORD")
        if os.path.isfile(record):
            with open(record, encoding="utf-8") as f:
                for line in f:
                    rel = line.split(",", 1)[0].strip()
                    if rel and not rel.startswith(".."):
                        own_top.add(rel.split("/", 1)[0])
    own_top |= own_infos
    for entry in os.listdir(staging):
        source = os.path.join(staging, entry)
        target = os.path.join(directory, entry)
        if entry in ("bin", "__pycache__"):
            continue
        if os.path.lexists(target):
            if entry not in own_top:
                continue  # a dependency another plugin brought
            if os.path.isdir(target) and not os.path.islink(target):
                if entry.endswith(".dist-info"):
                    shutil.rmtree(target)
                else:
                    _merge(source, target)
                    continue
            else:
                os.remove(target)
        shutil.move(source, target)


def _merge(source: str, target: str) -> None:
    """Copies a staged package directory over an existing one (a namespace package two plugins share)."""
    for root, _dirs, files in os.walk(source):
        rel = os.path.relpath(root, source)
        dest = os.path.join(target, rel) if rel != "." else target
        os.makedirs(dest, exist_ok=True)
        for name in files:
            shutil.copy2(os.path.join(root, name), os.path.join(dest, name))


__all__ = [
    "DEFAULT_PYPI_URL",
    "PLUGINS_INSTALL_PERMISSION",
    "PipRunResult",
    "PipRunner",
    "SERVER_CORE_PACKAGE",
    "SERVER_CORE_PACKAGES",
    "SERVER_PLUGINS_CHANGED_EVENT",
    "SERVER_PLUGIN_MAX_WHEEL_BYTES",
    "SERVER_PLUGIN_PLATFORM",
    "ServerPluginMarketplace",
    "ServerPluginMarketplaceDeps",
    "ServerPluginMarketplaceOptions",
    "compare_server_plugin_versions",
    "default_pip_runner",
    "is_trusted_dependency",
    "missing_requirements",
    "pinned_dependencies",
    "read_wheel",
    "satisfies_server_range",
    "sha256_integrity",
    "uninstall_from",
]
