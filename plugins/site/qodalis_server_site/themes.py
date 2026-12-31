"""Installed themes: install (upload), check, list, show, files, download and remove, and the themes that ship with the plugin.  The Node plugin's
``themes.ts``; the rules the ports copy are in "Themes rules" of its CHOICES.md.  A theme is a data package (a ``.zip`` of ``theme.json``, styles, fonts,
templates, pages ...) that the package reader checks; the plugin stores the files, never runs anything of it.  This server does not render: what Node does
with a build (``bundleTheme``, the preview) is the Console's, so those parts are not here.

A caller is anything with ``name`` and ``can(permission)``; results are dicts with the API's camelCase keys.

Locks: a theme id has the lock ``theme:<id>``.  Every path that takes a theme lock waits for the bundled install FIRST (:meth:`SiteThemes.when_ready`),
because the install takes the same locks: waiting for it while holding one is a deadlock."""

from __future__ import annotations

import asyncio
import base64
import copy
import hashlib
import json
import re
from contextlib import asynccontextmanager
from dataclasses import dataclass, field, replace as replace_flags
from pathlib import Path
from typing import Any, AsyncIterator, Awaitable, Callable, Optional

from . import inputs as v
from .model import SitePermissions, SiteError, StoreConflictError, is_trusted_theme
from .engine import base_theme_manifest
from .store import SiteStore
from .theme_apply import is_reserved_address, reserved_targets
from .theme_package import _decode, _parse_json, read_theme_package
from .theme_zip import ZipError, read_zip, write_zip

Json = dict[str, Any]

#: The built-in look: no files, never removed, never stored.
BASE_THEME_ID = "base"
THEME_ID_PATTERN = re.compile(r"[a-z][a-z0-9-]{1,39}", re.ASCII)
#: Ids a theme cannot take: ``GET /themes/store``, ``/themes/check`` and ``/themes/upload`` are routes before ``/themes/{id}``.
RESERVED_THEME_IDS = frozenset(("store", "check", "upload"))
#: The most a packed theme may be (the engine's limit, 20 MB); the upload route reads at most this.
MAX_THEME_UPLOAD_BYTES = 20 * 1024 * 1024
#: ``installedBy`` is clipped to the width of its column.
MAX_INSTALLED_BY = 200
THEME_SCRIPTS_MODES = ("allow", "official", "deny")

#: Folders of a package whose files may be sent to a browser (the Console's preview, a published site); nothing else of a package is ever served.
SERVED_FOLDERS = ("screenshots/", "assets/", "fonts/", "css/", "js/")
_CONTENT_TYPES = {
    "json": "application/json", "css": "text/css; charset=utf-8", "js": "text/javascript; charset=utf-8", "html": "text/html; charset=utf-8", "svg": "image/svg+xml",
    "png": "image/png", "jpg": "image/jpeg", "jpeg": "image/jpeg", "webp": "image/webp", "avif": "image/avif", "gif": "image/gif", "woff2": "font/woff2",
    "md": "text/markdown; charset=utf-8", "txt": "text/plain; charset=utf-8",
}
_RESERVED_FILE = re.compile(r"(?:pages|parts|sections)/[^/]+\.json", re.ASCII)
_COVER = re.compile(r"screenshots/cover\.(?:png|jpg|webp)", re.ASCII)
_JSON_NAME = re.compile(r"[a-z0-9-]{1,64}", re.ASCII)
_DIGITS = re.compile(r"[0-9]+", re.ASCII)
#: The file name of a packed bundled theme: ``<id>-<version>.zip``.
_BUNDLED_FILE = re.compile(r"([a-z][a-z0-9-]{1,39})-\d+\.\d+\.\d+(?:-[0-9A-Za-z.-]+)?\.zip", re.ASCII)


def is_served_theme_path(path: str) -> bool:
    return any(path.startswith(f) for f in SERVED_FOLDERS) and ".." not in path


def theme_content_type(path: str) -> str:
    """The content type a package file is sent with, by its extension (never by what the file claims)."""
    dot = path.rfind(".")
    return (dot > path.rfind("/") and _CONTENT_TYPES.get(path[dot + 1:].lower())) or "application/octet-stream"


def _number(text: str) -> float:
    return float(int(text)) if _DIGITS.fullmatch(text) else 0.0


def compare_versions(a: str, b: str) -> int:
    """Semantic version precedence (``1.2.3``, ``1.2.3-rc.1``; build metadata ignored): negative when ``a`` is lower than ``b``."""

    def parse(s: str) -> tuple[list[float], list[str]]:
        core, _, pre = s.split("+")[0].partition("-")
        return [_number(n) for n in core.split(".")], pre.split(".") if pre else []

    xn, xp = parse(a)
    yn, yp = parse(b)
    for i in range(3):
        p = xn[i] if i < len(xn) else 0.0
        q = yn[i] if i < len(yn) else 0.0
        if p != q:
            return -1 if p < q else 1
    if not xp or not yp:
        return 0 if len(xp) == len(yp) else (-1 if xp else 1)
    for i in range(max(len(xp), len(yp))):
        if i >= len(xp):
            return -1
        if i >= len(yp):
            return 1
        p, q = xp[i], yp[i]
        pn, qn = _DIGITS.fullmatch(p) is not None, _DIGITS.fullmatch(q) is not None
        if pn and qn:
            if _number(p) != _number(q):
                return -1 if _number(p) < _number(q) else 1
        elif pn != qn:
            return -1 if pn else 1
        elif p != q:
            return -1 if p < q else 1
    return 0


def theme_scripts(manifest_js: Optional[list], files: list) -> list[Json]:
    """The script files of a package (the manifest's ``js`` and every file under ``js/``) with their hashes, sorted by path: what a script trust is for.
    ``files``: ``{path, hash}`` (the SHA-256 in lower case hex)."""
    named = set(manifest_js or [])
    return sorted(({"path": f["path"], "sha256": f["hash"]} for f in files if f["path"] in named or f["path"].startswith("js/")), key=lambda x: x["path"])


def same_scripts(a: Optional[list], b: Optional[list]) -> bool:
    """Equality of two script lists as sets in both directions, with no entry twice on either side (a list with a repeated entry is not the other list).  A list
    that is missing, or that has an entry that is not ``{path, sha256}``, is never the same as anything."""
    if not isinstance(a, list) or not isinstance(b, list) or len(a) != len(b):
        return False

    def key(x: Any) -> Optional[tuple]:
        return (x["path"], x["sha256"]) if isinstance(x, dict) and isinstance(x.get("path"), str) and isinstance(x.get("sha256"), str) else None

    left = [key(x) for x in a]
    right = [key(x) for x in b]
    if None in left or None in right:
        return False
    return len(set(left)) == len(left) and len(set(right)) == len(right) and set(left) == set(right)


def default_bundled_themes_dir() -> Optional[str]:
    """Where the packed bundled themes are by default: ``bundled_themes`` inside the package, made by ``scripts/pack_themes.py``."""
    folder = Path(__file__).resolve().parent / "bundled_themes"
    return str(folder) if folder.is_dir() else None


@dataclass
class _StartCaller:
    """Who the install of the bundled themes is: nobody, who may do everything."""

    name: Optional[str] = None
    can: Callable[[str], bool] = lambda permission: True


START_CALLER = _StartCaller()


@dataclass
class SiteThemesOptions:
    store: SiteStore
    require: Callable[[Any, str], None]
    #: ``async (event, caller, target, details, properties)``.
    audit: Callable[..., Awaitable[None]]
    #: ``locked(key)``: an async context manager, one at a time per key.
    locked: Callable[[str], Any]
    now: Callable[[], str]
    #: ``() -> allow | official | deny`` (setting ``themeScripts``), read on every use.
    scripts: Callable[[], str]
    #: The route prefix the cover and file addresses of an item start with.
    prefix: str
    #: The first path segments this server answers itself besides the fixed ones: the mounts, Console and public prefixes of the other plugins (``server.mounts``).
    reserved_segments: Callable[[], list[str]]
    #: Raises a server event (``site:theme-installed``, ``site:theme-removed``); a failure is the host's to log.
    emit: Callable[[str, Json], Awaitable[None]]
    #: Whether a block pack of a plugin has this id (a theme and a pack never share one: 409 ``pack_id`` at install).
    has_pack: Optional[Callable[[str], bool]] = None
    #: The newest version the Plugin store has of a theme that came from it (kept, never waits): ``{version}`` or None.
    update_of: Optional[Callable[[Json], Optional[Json]]] = None
    #: Called once when the bundled install begins (a running loop exists): the check of store trust starts with it.
    on_start: Optional[Callable[[], None]] = None


@dataclass
class InstallFlags:
    replace: bool = False
    downgrade: bool = False
    #: No audit entry and no event (the install of the bundled themes at start is not a person's action).
    silent: bool = False
    source: Optional[str] = None
    #: The npm name of a package from the Plugin store.
    package: Optional[str] = None
    #: The caller already holds the lock of this theme id (the reinstall of a bundled theme inside ``remove``).
    held: bool = False
    #: What the Plugin store said of the publisher and whether the scripts are trusted (a store install).
    trust: Optional[Json] = None
    #: Decides the trust of a store install from the record it replaces (read under the lock of the theme id) and the scripts it installs: ``(previous, scripts) ->
    #: {trust, note?}``; the audit note is written when a decision was dropped.  Takes the place of ``trust`` for a store install.
    trust_for: Optional[Callable[[Optional[Json], list], Json]] = None


@dataclass
class _Bundled:
    manifest: Json
    files: list
    data: bytes
    warnings: list = field(default_factory=list)


def issue(i: Json) -> Json:
    out = {"path": i["path"], "code": i["code"], "message": i["message"]}
    if i.get("field"):
        out["field"] = i["field"]
    if i.get("line"):
        out["line"] = i["line"]
    return out


def _trust_view(trust: Json) -> Json:
    """The trust record as the routes show it: only the fields that are set (nothing is sent as null)."""
    return {k: trust[k] for k in ("givenBy", "unconfirmedSince", "withdrawnAt", "publisher", "verified", "storeReviewed", "by", "at") if trust.get(k) is not None}


def _same_json(a: Any, b: Any) -> bool:
    return json.dumps(a, sort_keys=True, separators=(",", ":")) == json.dumps(b, sort_keys=True, separators=(",", ":"))


def _bytes_of(content: Any) -> bytes:
    return content.encode("utf-8", "surrogatepass") if isinstance(content, str) else bytes(content)


@asynccontextmanager
async def _held() -> AsyncIterator[None]:
    yield


class SiteThemes:
    def __init__(self, options: SiteThemesOptions) -> None:
        self.o = options
        self._bundled: dict[str, _Bundled] = {}
        self._config: Optional[tuple] = None
        self._starting: Optional["asyncio.Future[None]"] = None
        self._built: dict[str, tuple[str, Json]] = {}
        #: The ids of the installed themes, kept in memory so that a plugin registering a block pack can be told synchronously whether a theme has its id
        #: (loaded when the bundled install ends, then kept up to date by install and remove).
        self.known_ids: set[str] = set()
        #: The ids of the themes packaged with the server (from the file names), known before they are installed: they stay reserved when the theme is removed.
        self._bundled_ids: set[str] = set()

    @property
    def store(self) -> SiteStore:
        return self.o.store

    # -- the bundled themes

    def start_bundled(self, directory: Optional[str], after_store: Callable[[], Awaitable[Any]], warn: Callable[[str], None],
                      problem: Optional[Callable[[str], None]] = None, settled: Optional[Callable[[], None]] = None) -> None:
        """Installs the packed themes of ``directory`` (``<id>-<version>.zip``) that the server does not have, or has in an older version, with source
        ``bundled`` (an upload of the same or a newer version stays).  A file that is not a valid theme, or a theme that fails to install, is logged and
        skipped: the server always starts.  Begins at once when an event loop is running, else at the first use (every read waits for it).  The ids of the packaged
        themes (``<id>-<version>.zip``) are taken here, before anything else can register, so a block pack cannot take one while the themes are still being installed.
        ``problem(message)``: a bundled theme that cannot be installed (other than "another copy installed it at the same moment") is reported there as well as in the log; ``settled()``: the install is over."""
        if directory and Path(directory).is_dir():
            for name in sorted(p.name for p in Path(directory).iterdir()):
                found = _BUNDLED_FILE.fullmatch(name)
                if found:
                    self._bundled_ids.add(found.group(1))
                    self.known_ids.add(found.group(1))
        self._config = (directory, after_store, warn, problem, settled)
        self._starting = None
        self.ensure_started()

    def ensure_started(self) -> None:
        """Begins the bundled install when it is configured and not begun (needs a running loop; a later call tries again)."""
        if self._config is None or self._starting is not None:
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        self._starting = loop.create_task(self._run_start(*self._config))
        if self.o.on_start is not None:
            self.o.on_start()

    async def when_ready(self) -> None:
        """Resolves when the bundled themes are installed (never raises).  Call it BEFORE taking any theme lock."""
        self.ensure_started()
        if self._starting is not None:
            await asyncio.shield(self._starting)

    async def _run_start(self, directory: Optional[str], after_store: Callable[[], Awaitable[Any]], warn: Callable[[str], None],
                         problem: Optional[Callable[[str], None]] = None, settled: Optional[Callable[[], None]] = None) -> None:
        try:
            await after_store()
            if not directory or not Path(directory).is_dir():
                return
            for name in sorted(p.name for p in Path(directory).iterdir() if p.name.endswith(".zip")):
                try:
                    data = (Path(directory) / name).read_bytes()
                    read = self.evaluate(data)
                    if read["errors"] or not read["manifest"]:
                        raise ValueError(read["errors"][0]["message"] if read["errors"] else "no theme.json")
                    self._bundled[read["manifest"]["id"]] = _Bundled(read["manifest"], read["files"], data, read["warnings"])
                except Exception as err:  # noqa: BLE001
                    warn(f"site: the bundled theme {name} is not valid and was left out: {err}")
            for theme_id, b in list(self._bundled.items()):
                try:
                    installed = await self.store.get_theme(theme_id)
                    if installed and compare_versions(installed["version"], b.manifest["version"]) >= 0:
                        continue
                    await self.install(b.manifest, b.files, b.data, START_CALLER, InstallFlags(source="bundled", replace=True, downgrade=True, silent=True))
                except Exception as err:  # noqa: BLE001
                    # another copy of the server installed it at the same moment (409), or the store failed: the next start tries again.  A bundled theme that cannot be
                    # installed for any other reason (its id taken by a block pack, say) is an error, in the log and in the health list, never silent.
                    if not (isinstance(err, SiteError) and err.status == 409 and err.code != "pack_id"):
                        message = f"site: installing the bundled theme {theme_id} failed: {err}"
                        warn(message)
                        if problem is not None:
                            try:
                                problem(message)
                            except Exception:  # noqa: BLE001
                                pass
        except Exception as err:  # noqa: BLE001
            warn(f"site: the bundled themes were not installed: {err}")
        finally:
            try:
                for t in await self.store.all_themes():
                    self.known_ids.add(t["id"])
            except Exception:  # noqa: BLE001
                pass  # the store failed: the ids are added as themes are installed
            if settled is not None:
                try:
                    settled()
                except Exception:  # noqa: BLE001
                    pass

    # -- reading a package

    def evaluate(self, data: bytes) -> Json:
        """Reads and checks a packed theme.  A file that is not a zip is an error of the package (code from the reader), never an exception, so ``check``
        can show it.  ``{files, manifest, errors, warnings}``."""
        try:
            archive = read_zip(data)
        except ZipError as err:
            return {"files": [], "manifest": None, "errors": [{"path": "", "code": err.code, "message": err.message}], "warnings": []}
        result = read_theme_package(archive["files"], archive["packedSize"])
        manifest = result["manifest"]
        reserved_id = [{"path": "theme.json", "code": "reserved_id", "field": "id",
                        "message": f'The id "{manifest["id"]}" is reserved by the server (a route of /themes has it)'}] if isinstance(manifest, dict) and isinstance(manifest.get("id"), str) and manifest["id"] in RESERVED_THEME_IDS else []
        errors = [*result["errors"], *reserved_id] if result["errors"] else [*self._reserved_problems(archive["files"]), *reserved_id]
        return {"files": archive["files"], "manifest": result["manifest"], "errors": errors, "warnings": result["warnings"]}

    def _reserved_problems(self, files: list) -> list[Json]:
        """A page of a theme whose address, or a link in a page, part or section whose target, is under a prefix the server answers itself (``/api``,
        ``/ws``, ``/qd``, ``/assets``, a mount of another plugin) is an error of the package (``reserved_address``).  The text is decoded like the package
        reader does (a byte order mark is dropped): a file the reader accepted is checked, never skipped."""
        problems: list[Json] = []
        extra = self.o.reserved_segments()
        for f in files:
            path = f["path"]
            if not _RESERVED_FILE.fullmatch(path):
                continue
            text = _decode(f["content"])
            if text is None:
                continue
            try:
                data = _parse_json(text)
            except (ValueError, RecursionError):
                continue
            slug = data.get("slug") if isinstance(data, dict) else None
            if path.startswith("pages/") and isinstance(slug, str) and is_reserved_address("/" + (slug[1:] if slug.startswith("/") else slug), extra):
                problems.append({"path": path, "code": "reserved_address", "field": "slug",
                                 "message": f'The page address "{slug}" is under a prefix this server answers itself (/api, /ws, /qd, /assets or a mount of another plugin).'})
            for url in reserved_targets(data, [], extra):
                problems.append({"path": path, "code": "reserved_address",
                                 "message": f'A link goes to "{url}", which is under a prefix this server answers itself (/api, /ws, /qd, /assets).'})
        return problems

    @staticmethod
    def _bytes_of_upload(file: Optional[Json]) -> bytes:
        """The bytes of an upload: present, and not over the limit the multipart reader enforced (its error is mapped by the controller)."""
        if not file:
            raise SiteError('file is required: send the theme package as the multipart field "file"', 400, "file", "required")
        return bytes(file["buffer"])

    async def _conflict_of(self, manifest: Json, flags: InstallFlags, integrity: str) -> Json:
        """What an upload of this package would replace, with the rule that decides whether it may (the 409s of the upload):
        ``{installed?, refusal?, same?}``."""
        installed = await self.store.get_theme(manifest["id"])
        if not installed:
            return {}
        info = {"installed": {"id": installed["id"], "version": installed["version"], "source": installed["source"]}}
        if not flags.replace:
            return {"installed": installed, "refusal": SiteError(f'the theme "{installed["id"]}" is installed (version {installed["version"]}); send replace=1 to replace it', 409, "id", "theme_exists", info)}
        order = compare_versions(manifest["version"], installed["version"])
        lower = order < 0
        if flags.source != "bundled":
            # A package of the same id and version is the same package: the same bytes are a no-op, other bytes need a new version number
            if order == 0 and installed["integrity"] == integrity:
                return {"installed": installed, "same": True}
            # Only a newer version replaces a bundled theme (and removing the upload brings the bundled copy back)
            if installed["source"] == "bundled" and order <= 0:
                return {"installed": installed, "refusal": SiteError(f'the theme "{installed["id"]}" is bundled with the server (version {installed["version"]}); only a newer version can replace it', 409, "version", "theme_builtin", info)}
            if order == 0:
                return {"installed": installed, "refusal": SiteError(f'the theme "{installed["id"]}" {installed["version"]} is installed with other contents: give the package a new version number', 409, "version", "theme_version_exists", info)}
        if lower and installed["source"] == "bundled":
            return {"installed": installed, "refusal": SiteError(f'the theme "{installed["id"]}" is bundled with the server (version {installed["version"]}); an older version cannot replace it', 409, "version", "theme_builtin", info)}
        if lower and not flags.downgrade:
            return {"installed": installed, "refusal": SiteError(f'the installed version {installed["version"]} is newer than {manifest["version"]}; send downgrade=1 to install the older one', 409, "version", "theme_newer", info)}
        return {"installed": installed}

    # -- routes

    async def check(self, file: Optional[Json], caller: Any) -> Json:
        """``POST /themes/check``: reads and checks a file, installs nothing.  A bad package is an answer (``ok: false``), not an error."""
        self.o.require(caller, SitePermissions.THEMES)
        await self.when_ready()
        data = self._bytes_of_upload(file)
        read = self.evaluate(data)
        manifest = read["manifest"]
        result: Json = {"ok": not read["errors"], "manifest": manifest, "errors": [issue(i) for i in read["errors"]], "warnings": [issue(i) for i in read["warnings"]]}
        if isinstance(manifest, dict) and isinstance(manifest.get("id"), str) and THEME_ID_PATTERN.fullmatch(manifest["id"]):
            installed = await self.store.get_theme(manifest["id"])
            if installed:
                result["replaces"] = {"id": installed["id"], "version": installed["version"], "source": installed["source"],
                                      "usedBy": len(await self.store.sites_using_theme(installed["id"]))}
        return result

    async def upload(self, file: Optional[Json], caller: Any, flags: Optional[InstallFlags] = None) -> tuple[Json, bool]:
        """``POST /themes/upload``: installs, or with ``replace`` updates, a theme.  ``(theme, created)``: 201 for a new theme, 200 for a replaced one."""
        self.o.require(caller, SitePermissions.THEMES)
        await self.when_ready()
        data = self._bytes_of_upload(file)
        read = self.evaluate(data)
        errors, manifest = read["errors"], read["manifest"]
        if errors or not manifest:
            raise SiteError(f"the theme package is not valid ({len(errors)} problem{'' if len(errors) == 1 else 's'}): {errors[0]['message'] if errors else 'no theme.json'}",
                            400, "file", "invalid_package", {"errors": [issue(i) for i in errors], "warnings": [issue(i) for i in read["warnings"]]})
        return await self.install(manifest, read["files"], data, caller, replace_flags(flags or InstallFlags(), source="upload"), read["warnings"])

    async def install_package(self, files: list, caller: Any, flags: InstallFlags) -> tuple[Json, bool]:
        """Packs files made by the server (an export of a site), reads them back through the same checks as an upload and installs them: a package that
        fails is 409 ``export_invalid``."""
        await self.when_ready()
        data = write_zip(files)
        read = self.evaluate(data)
        if read["errors"] or not read["manifest"]:
            errors = read["errors"]
            what = "package from the Plugin store" if flags.source == "store" else "made from the site"
            raise SiteError(f"the theme {what} is not valid ({len(errors)} problem{'' if len(errors) == 1 else 's'}): {errors[0]['message'] if errors else 'no theme.json'}",
                            409, None, "export_invalid", {"errors": [issue(i) for i in errors], "warnings": [issue(i) for i in read["warnings"]]})
        return await self.install(read["manifest"], read["files"], data, caller, flags, read["warnings"])

    async def install(self, manifest: Json, files: list, packed: bytes, caller: Any, flags: InstallFlags, warnings: Optional[list] = None) -> tuple[Json, bool]:
        """Stores a checked package.  Also used by the export of a site and by the bundled themes.  ``(theme, created)``."""
        if manifest["id"] in RESERVED_THEME_IDS:
            raise SiteError(f'the id "{manifest["id"]}" is reserved by the server', 400, "id", "reserved_id")
        if self.o.has_pack is not None and self.o.has_pack(manifest["id"]):
            raise SiteError(f'the id "{manifest["id"]}" is taken by a block pack of a plugin: a theme cannot have it', 409, None, "pack_id")
        warnings = warnings or []
        source = flags.source or "upload"
        stored: list[Json] = []
        for f in files:
            data = _bytes_of(f["content"])
            stored.append({"path": f["path"], "contentType": theme_content_type(f["path"]), "size": len(data), "hash": hashlib.sha256(data).hexdigest(),
                           "content": base64.b64encode(data).decode("ascii")})
        packed_bytes = bytes(packed)
        name = getattr(caller, "name", None)
        record: Json = {
            "id": manifest["id"], "version": manifest["version"], "name": manifest["name"], "author": manifest.get("author") or "", "description": manifest.get("description") or "",
            "source": source, "package": flags.package or None,
            "integrity": "sha512-" + base64.b64encode(hashlib.sha512(packed_bytes).digest()).decode("ascii"), "manifest": manifest,
            "hasScripts": len(manifest.get("js") or []) > 0, "size": len(packed_bytes), "installedAt": self.o.now(), "installedBy": name[:MAX_INSTALLED_BY] if name else None,
            **({"trust": copy.deepcopy(flags.trust)} if flags.trust else {}),
        }
        scripts = theme_scripts(manifest.get("js"), stored)
        trust_note: Optional[str] = None
        async with (_held() if flags.held else self.o.locked(f"theme:{manifest['id']}")):
            conflict = await self._conflict_of(manifest, flags, record["integrity"])
            if conflict.get("refusal"):
                raise conflict["refusal"]
            installed = conflict.get("installed")
            same = bool(conflict.get("same"))
            created = not installed
            if flags.trust_for is not None:
                decided = flags.trust_for(installed, scripts)
                record["trust"] = decided["trust"]
                trust_note = decided.get("note")
            if same:
                # Store trust is only for a record that came from the store: the same bytes installed some other way (an upload of the downloaded zip) stay what they are
                if flags.trust_for is not None and installed and installed["source"] != "store":
                    where = "the server" if installed["source"] == "bundled" else "an upload"
                    raise SiteError(f'the theme "{installed["id"]}" {installed["version"]} is installed from {where}, not from the Plugin store: remove it to install it from the store', 409, "id", "theme_exists")
                # The same bytes again: the trust is still refreshed from what the store said now
                if installed and flags.trust_for is not None and _same_json(installed.get("trust"), record.get("trust")):
                    pass
                elif installed and flags.trust_for is not None:
                    await self.store.set_theme_trust(installed["id"], record["trust"])
                    installed = {**installed, "trust": record["trust"]}
                    self._built.pop(installed["id"], None)
            if not same:
                try:
                    await self.store.save_theme(record, stored, replace=bool(installed))
                except StoreConflictError:
                    raise SiteError("the theme was installed at the same moment; try again", 409, None, "conflict") from None
                self.known_ids.add(record["id"])
        previous = installed
        if trust_note:
            await self.o.audit("site.theme.trust", caller, f"theme:{record['id']}", trust_note, {"themeId": record["id"], "trusted": (record.get("trust") or {}).get("trusted") is True})
        # The same package again changes nothing
        if same:
            return {**(await self.item(previous)), "previousVersion": previous["version"], "warnings": [issue(i) for i in warnings], "unchanged": True}, False
        if not flags.silent:
            trust = record.get("trust")
            from_store = f" from the Plugin store ({record['package']})" if record.get("package") else ""
            await self.o.audit("site.theme.install" if created else "site.theme.update", caller, f"theme:{record['id']}",
                               f'Theme "{record["name"]}" {record["version"]} installed{from_store}' if created else f'Theme "{record["name"]}" updated from {previous["version"]} to {record["version"]}',
                               {"themeId": record["id"], "version": record["version"], "source": source, **({"package": record["package"]} if record.get("package") else {}),
                                **({"trusted": trust.get("trusted") is True, **({"verified": trust["verified"]} if "verified" in trust else {})} if trust else {}),
                                **({"previousVersion": previous["version"]} if previous else {})})
            await self.o.emit("site:theme-installed", {"themeId": record["id"], "name": record["name"], "version": record["version"], "source": source, "updated": not created,
                                                       **({"previousVersion": previous["version"]} if previous else {})})
        note = self._scripts_note(record)
        extra: Json = {**({} if created else {"previousVersion": previous["version"]}), "warnings": [issue(i) for i in warnings], **({"notes": [note]} if note else {})}
        return {**(await self.item(record)), **extra}, created

    def _scripts_note(self, theme: Json) -> Optional[str]:
        """The sentence the install answer carries when the server's policy keeps a theme's scripts from running."""
        if theme["hasScripts"] and not self.scripts_active(theme):
            return f"this server does not run the scripts of this theme (themeScripts: {self.o.scripts()}); its pages are built without them"
        return None

    def scripts_active(self, theme: Json) -> bool:
        """Whether the scripts of an installed theme run on the sites that use it: ``allow`` always, ``deny`` never, ``official`` only for trusted themes (bundled,
        or marked trusted: see ``model.is_trusted_theme``)."""
        if not theme.get("hasScripts"):
            return False
        mode = self.o.scripts()
        return mode == "allow" or (mode == "official" and is_trusted_theme(theme))

    async def list(self, query: Any) -> Json:
        await self.when_ready()
        p = v.page_params(query)
        found = await self.store.list_themes(v.query_string(query, "q"), p["skip"], p["size"])
        usage = await self.store.theme_usage()
        files = [await self.store.list_theme_files(t["id"]) for t in found["items"]]
        return {"items": [self._item_of(t, usage.get(t["id"], 0), files[i]) for i, t in enumerate(found["items"])], "total": found["total"]}

    async def get(self, theme_id: str) -> Json:
        theme = await self._require(theme_id)
        files = await self.store.list_theme_files(theme_id)
        sites = await self.store.sites_using_theme(theme_id)
        m = theme["manifest"]
        return {
            **self._item_of(theme, len(sites), files),
            "license": m.get("license"), "homepage": m.get("homepage"), "demo": m.get("demo"), "engine": m.get("engine"), "integrity": theme["integrity"],
            "package": theme["package"], "installedBy": theme["installedBy"],
            "contents": {"pages": len(m.get("pages") or []), "sections": len(m.get("sections") or []), "parts": len(m.get("parts") or []), "blocks": len(m.get("blocks") or []),
                         "schemes": [{"id": s.get("id"), "name": s.get("name")} for s in (m.get("schemes") or [])]},
            "screenshots": [self._file_url(theme_id, f["path"]) for f in files if f["path"].startswith("screenshots/")],
            "pagesList": await self._listed(theme_id, "pages", m.get("pages") or []),
            "sectionsList": await self._listed(theme_id, "sections", m.get("sections") or []),
            "manifest": m, "files": files, "sites": sites[:10], "usedBy": len(sites),
        }

    async def _listed(self, theme_id: str, folder: str, names: list) -> list[Json]:
        """The ready pages or sections of a theme as the Console lists them: ``{id, title, slug? | description?}``, read from the package."""
        out: list[Json] = []
        for name in names:
            try:
                data = await self.read_json(theme_id, folder, name)
            except Exception:  # noqa: BLE001
                data = None
            data = data if isinstance(data, dict) else {}
            title = data.get("name") or name
            if folder == "pages":
                out.append({"id": name, "title": title, "slug": data.get("slug") or name})
            else:
                out.append({"id": name, "title": title, **({"description": data["description"]} if data.get("description") else {})})
        return out

    async def sites_of(self, theme_id: str, query: Any) -> Json:
        """``GET /themes/{id}/sites?page&size``: the sites that use the theme, paged."""
        await self._require(theme_id)
        p = v.page_params(query)
        every = await self.store.sites_using_theme(theme_id)
        return {"items": every[p["skip"]: p["skip"] + p["size"]], "total": len(every)}

    async def item(self, theme: Json) -> Json:
        """The item of a list: what a card shows."""
        return self._item_of(theme, len(await self.store.sites_using_theme(theme["id"])), await self.store.list_theme_files(theme["id"]))

    def _item_of(self, theme: Json, used_by: int, files: list) -> Json:
        cover = next((f for f in files if _COVER.fullmatch(f["path"])), None)
        manifest = theme["manifest"]
        schemes = []
        for s in manifest.get("schemes") or []:
            colors = {**((manifest.get("tokens") or {}).get("colors") or {}), **(((s.get("tokens") or {}).get("colors")) or {})}
            schemes.append({"id": s.get("id"), "name": s.get("name"), "primary": colors.get("primary"), "background": colors.get("background")})
        return {
            "id": theme["id"], "name": theme["name"], "version": theme["version"], "author": theme["author"], "description": theme["description"], "source": theme["source"],
            "builtin": theme["source"] == "bundled", "schemes": schemes, "hasScripts": theme["hasScripts"], "integrity": theme["integrity"], "scriptsActive": self.scripts_active(theme),
            "cover": self._file_url(theme["id"], cover["path"]) if cover else None, "usedBy": used_by, "update": self.o.update_of(theme) if self.o.update_of else None,
            "trusted": is_trusted_theme(theme), **({"package": theme["package"]} if theme.get("package") else {}),
            **({"trust": _trust_view(trust)} if isinstance(trust := theme.get("trust"), dict) else {}),
            "size": theme["size"], "installedAt": theme["installedAt"],
        }

    def _file_url(self, theme_id: str, path: str) -> str:
        return f"{self.o.prefix}/themes/{theme_id}/files/{path}"

    def require_read(self, caller: Any) -> None:
        """``site:read``, for the picture route of the store themes."""
        self.o.require(caller, SitePermissions.READ)

    def require_themes(self, caller: Any) -> None:
        """``site:themes``, for the store routes."""
        self.o.require(caller, SitePermissions.THEMES)

    async def all_records(self) -> list[Json]:
        """Every installed theme (for the store lists and the check of store trust)."""
        await self.when_ready()
        return await self.store.all_themes()

    async def record(self, theme_id: str) -> Json:
        """An installed theme, or 404."""
        return await self._require(theme_id)

    async def set_trust(self, theme_id: str, body: Any, caller: Any) -> Json:
        """``POST /themes/{id}/trust {trusted, version, integrity}`` (``site:admin``, audited): the administrator vouches for the scripts of the installed package they
        saw (they run without the sandbox) or takes it back.  ``version`` and ``integrity`` (the sha512 the theme item shows) are the ones the administrator looked at: when
        another package is installed by now (read again under the lock; also the same version uploaded again after a removal) the answer is 409 ``theme_changed``.  The
        decision is for the ``js`` files installed now (path and hash): an update with other scripts drops a "yes" (audited); a "no" stays until an administrator changes
        it.  A bundled theme is always trusted (409 ``theme_builtin``)."""
        self.o.require(caller, SitePermissions.ADMIN)
        if not v.is_object(body) or not isinstance(body.get("trusted"), bool):
            raise SiteError("trusted must be true or false", 400, "trusted")
        if not isinstance(body.get("version"), str) or not body["version"]:
            raise SiteError("version is required: the version of the theme you looked at", 400, "version")
        if not isinstance(body.get("integrity"), str) or not body["integrity"]:
            raise SiteError("integrity is required: the integrity of the theme package you looked at (the `integrity` of the theme)", 400, "integrity")
        wanted, wanted_integrity, trusted = body["version"], body["integrity"], body["trusted"]
        await self.when_ready()  # before the lock: the bundled install takes it too
        async with self.o.locked(f"theme:{theme_id}"):
            theme = await self._require(theme_id)
            if theme["source"] == "bundled":
                raise SiteError(f'the theme "{theme_id}" is bundled with the server: its scripts are always trusted', 409, None, "theme_builtin")
            # the bytes, not the label: a theme removed and uploaded again under the same version is another package
            if theme["version"] != wanted or theme["integrity"] != wanted_integrity:
                raise SiteError(f'the theme "{theme_id}" is not the package you looked at (version {theme["version"]} now): look at it again', 409, "version", "theme_changed")
            scripts = theme_scripts((theme["manifest"] or {}).get("js"), await self.store.list_theme_files(theme_id))
            name = getattr(caller, "name", None)
            # a fresh record: the store's facts (publisher, verified, what it said about the review) stay, nothing of the store's decision state (``unconfirmedSince``, ``withdrawnAt``)
            was = theme.get("trust") or {}
            trust = {"trusted": trusted, "givenBy": "admin", "scripts": scripts, **{k: was[k] for k in ("publisher", "verified", "storeReviewed") if was.get(k) is not None},
                     **({"by": name} if name else {}), "at": self.o.now()}
            if not await self.store.set_theme_trust(theme_id, trust):
                raise SiteError("theme not found", 404, None, "not_found")
            self._built.pop(theme_id, None)
            title = theme["name"]
        await self.o.audit("site.theme.trust", caller, f"theme:{theme_id}", f'Scripts of theme "{title}" {"marked trusted" if trusted else "no longer trusted"}',
                           {"themeId": theme_id, "trusted": trusted, "version": wanted})
        return await self.item(await self._require(theme_id))

    async def change_store_trust(self, theme_id: str, checked: Json, change: Callable[[Json], Optional[Json]], caller: Any) -> bool:
        """Changes the trust the Plugin store gave (never an administrator's decision), only when the record under the lock is still the one that was checked (same version and
        integrity: an update that landed in between is not touched).  ``change(trust)`` gets the current trust and answers ``{trust, note}``, or ``None`` for no change; the
        transition is audited with ``note``.  Answers whether something was written."""
        await self.when_ready()
        async with self.o.locked(f"theme:{theme_id}"):
            theme = await self.store.get_theme(theme_id)
            trust = theme.get("trust") if theme else None
            if not theme or theme["source"] != "store" or not isinstance(trust, dict) or trust.get("givenBy") == "admin" or theme["version"] != checked["version"] or theme["integrity"] != checked["integrity"]:
                return False
            nxt = change(trust)
            if not nxt:
                return False
            await self.store.set_theme_trust(theme_id, nxt["trust"])
            self._built.pop(theme_id, None)
            await self.o.audit("site.theme.trust", caller, f"theme:{theme_id}", f'Trust of theme "{theme["name"]}": {nxt["note"]}',
                               {"themeId": theme_id, "trusted": nxt["trust"].get("trusted"), "version": theme["version"]})
            return True

    async def _require(self, theme_id: str) -> Json:
        await self.when_ready()
        theme = await self.store.get_theme(theme_id) if THEME_ID_PATTERN.fullmatch(theme_id or "") else None
        if not theme:
            raise SiteError("theme not found", 404, None, "not_found")
        return theme

    async def file(self, theme_id: str, path: str) -> Json:
        """``GET /themes/{id}/files/{path}``: a file the browser may be sent (screenshots, assets, fonts, styles, scripts); any other path of the package is 404.
        ``{contentType, bytes, hash}``."""
        await self._require(theme_id)
        if not is_served_theme_path(path):
            raise SiteError("file not found", 404, None, "not_found")
        found = await self.store.get_theme_file(theme_id, path)
        if not found:
            raise SiteError("file not found", 404, None, "not_found")
        return {"contentType": found["contentType"], "bytes": base64.b64decode(found["content"]), "hash": found["hash"]}

    async def download(self, theme_id: str, caller: Any) -> Json:
        """``GET /themes/{id}/download``: the package packed again from the stored files (same contents; the bytes of the zip are the writer's)."""
        self.o.require(caller, SitePermissions.THEMES)
        theme = await self._require(theme_id)
        return {"fileName": f"{theme['id']}-{theme['version']}.zip", "bytes": await self.repack(theme_id)}

    async def remove(self, theme_id: str, caller: Any) -> None:
        """``DELETE /themes/{id}``: refused (409) for a bundled theme and while a site uses it."""
        self.o.require(caller, SitePermissions.THEMES)
        if theme_id == BASE_THEME_ID:
            raise SiteError("the built-in look cannot be removed", 409, None, "theme_builtin")
        await self.when_ready()  # before the lock: the bundled install takes it too, and waiting for the install while holding it is a deadlock
        async with self.o.locked(f"theme:{theme_id}"):
            theme = await self._require(theme_id)
            if theme["source"] == "bundled":
                raise SiteError(f'the theme "{theme_id}" is bundled with the server and cannot be removed; install a newer version over it to replace it', 409, None, "theme_builtin")
            sites = await self.store.sites_using_theme(theme_id)

            def in_use() -> SiteError:
                names = ", ".join(s["name"] for s in sites[:10])
                return SiteError(f'the theme "{theme_id}" is used by {len(sites)} site{"" if len(sites) == 1 else "s"}: {names}{", ..." if len(sites) > 10 else ""}',
                                 409, None, "theme_in_use", {"total": len(sites), "sites": sites[:10]})

            if sites:
                raise in_use()
            # decided again in the same transaction as the delete: a site that took the theme meanwhile (another copy of the server) keeps it
            if not await self.store.delete_theme(theme_id, unless_used=True):
                sites[:] = await self.store.sites_using_theme(theme_id)
                raise in_use()
            if theme_id not in self._bundled_ids:
                self.known_ids.discard(theme_id)
            await self.o.audit("site.theme.remove", caller, f"theme:{theme_id}", f'Theme "{theme["name"]}" {theme["version"]} removed',
                               {"themeId": theme_id, "version": theme["version"], "source": theme["source"]})
            # A bundled theme that an upload replaced goes back to the bundled copy (in the same lock: an upload cannot slip in between)
            bundled = self._bundled.get(theme_id)
            if bundled:
                try:
                    await self.install(bundled.manifest, bundled.files, bundled.data, START_CALLER, InstallFlags(source="bundled", silent=True, held=True))
                except SiteError as err:
                    if err.status != 409:
                        raise
        # outside the lock: a subscriber of the event must not be able to hold the theme's lock
        await self.o.emit("site:theme-removed", {"themeId": theme_id, "name": theme["name"], "version": theme["version"], "source": theme["source"]})

    async def repack(self, theme_id: str) -> bytes:
        """Packs the stored files of a theme again (the packed file is not kept)."""
        files = await self.store.read_theme_files(theme_id)
        return write_zip([{"path": f["path"], "content": base64.b64decode(f["content"])} for f in files])

    # -- what the rest of the service reads

    async def manifest_of(self, theme_id: str) -> Optional[Json]:
        """The manifest of an installed theme, or ``base``'s (the built-in look); ``None`` when the id is not installed."""
        if theme_id == BASE_THEME_ID:
            return base_theme_manifest()
        await self.when_ready()
        found = await self.store.get_theme(theme_id)
        return found["manifest"] if found else None

    async def bundle_theme(self, theme_id: str) -> Optional[Json]:
        """``{theme, record}`` of an installed theme: ``theme`` is what a build (and the site's catalogue) takes (``{id, version, css, js, files, blocks,
        blockStyles, ...}``, its scripts left out where the ``themeScripts`` policy does not run them); ``None`` for the built-in look.  409
        ``theme_missing`` when the id is not installed, ``theme_invalid`` when its stored files are not a valid package any more."""
        if theme_id == BASE_THEME_ID:
            return None
        await self.when_ready()
        record = await self.store.get_theme(theme_id)
        if not record:
            raise SiteError(f'the theme "{theme_id}" is not installed', 409, "themeId", "theme_missing")
        scripts = self.scripts_active(record)
        key = f"{record['integrity']}:{record['version']}:{scripts}"
        hit = self._built.get(theme_id)
        if hit and hit[0] == key:
            return {"theme": hit[1], "record": record}
        files = [{"path": f["path"], "content": base64.b64decode(f["content"])} for f in await self.store.read_theme_files(theme_id)]
        result = read_theme_package(files)
        if not result["theme"]:
            first = result["errors"][0]["message"] if result["errors"] else "unknown error"
            raise SiteError(f'the installed theme "{theme_id}" is not valid any more: {first}', 409, "themeId", "theme_invalid")
        theme = result["theme"] if scripts else {**result["theme"], "js": []}
        # a replace between the two reads would cache the new files under the old key: cache only when the record is still the one the files were read for
        again = await self.store.get_theme(theme_id)
        if again and again["integrity"] == record["integrity"]:
            self._built[theme_id] = (key, theme)
        return {"theme": theme, "record": record}

    async def read_json(self, theme_id: str, folder: str, name: str) -> Any:
        """A JSON file of a theme's ``parts/``, ``pages/`` or ``sections/`` folder (read as the package reader checked it at install time); ``None`` when the
        theme has no such file."""
        found = await self.store.get_theme_file(theme_id, f"{folder}/{name}.json") if _JSON_NAME.fullmatch(name or "") else None
        if not found:
            return None
        raw = base64.b64decode(found["content"])
        text = _decode(raw)
        if text is None:
            raise ValueError("the file is not valid UTF-8")
        data = _parse_json(text)
        # Checked at install too; the second check keeps a theme stored by an older server from putting a page or link under a reserved prefix at apply
        problems = self._reserved_problems([{"path": f"{folder}/{name}.json", "content": raw}])
        if problems:
            raise SiteError(f'the theme "{theme_id}" cannot be used: {problems[0]["message"]}', 409, "themeId", "reserved_address")
        return data

    async def file_bytes(self, theme_id: str, path: str) -> Optional[bytes]:
        """The bytes of a file of an installed theme."""
        found = await self.store.get_theme_file(theme_id, path)
        return base64.b64decode(found["content"]) if found else None
