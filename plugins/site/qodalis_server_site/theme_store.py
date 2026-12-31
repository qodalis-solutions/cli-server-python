"""Themes from the Plugin store (kind ``site-theme``): browsing, installing and updating.  The Node plugin's ``theme-store.ts``; the rules a port copies are in
"Themes from the Plugin store" of its CHOICES.md and in the reviews of that work.

It uses the one Plugin store client of the server (the admin plugin's, shared as the service ``plugin-store``: its address, fetch, timeouts, download host list and
size cap); there is no second client and no second tarball reader.  An install is an upload in every way that matters: the tarball is downloaded from the address the
store resolved (an allowed host only), its integrity is checked **before** it is unpacked (by the one strict reader of the admin plugin), its folder becomes a theme
package and goes through the same checks and rules as an uploaded one; ``source: "store"`` is set here, never by a client.

**Trust** (this is a security boundary: a trusted theme's scripts run without the sandbox on the visitors' pages).  The store's word counts only when all of these hold:

- the store's address is ``https://``;
- the store says ``theme.scriptsReviewed === true`` for exactly the version installed;
- the store lists ``theme.scripts`` (``[{path, sha256}]``, at least one), and the ``js`` files installed (the manifest's ``js`` and every file under ``js/``) are exactly
  that set, by path and SHA-256 (a missing or malformed list is no trust).

An administrator's "yes" is kept only for identical script hashes, an administrator's "no" always.  The store's word is not a snapshot: a timer (at start and every 10
minutes) asks again for the installed version: a definite "no" (not listed, not offered, another version, not reviewed, other scripts) withdraws the trust at once; "I do
not know" (404, an empty list, another package, a shape this server does not know) keeps it and notes ``unconfirmedSince``, and withdraws it only after 7 days of nothing
else; a failure to reach the store (the network, a 5xx) changes nothing; trust the store withdrew returns on a later positive answer; an administrator's decision is never
touched; a change is written only if the record still has the version and integrity that were checked."""

from __future__ import annotations

import asyncio
import json
import re
import time
from datetime import datetime, timezone
from typing import Any, Awaitable, Callable, Optional
from urllib.parse import unquote, urlencode, urlsplit

from . import inputs as v
from .model import SiteError, SitePermissions
from .theme_package import MAX_FILES
from .themes import MAX_THEME_UPLOAD_BYTES, InstallFlags, compare_versions, same_scripts

Json = dict[str, Any]

#: The most the unpacked tarball may be (the engine's limit for an unpacked package is 40 MB).
MAX_UNPACKED_BYTES = 40 * 1024 * 1024
_NPM_NAME = re.compile(r"(?:@[a-z0-9][a-z0-9._~-]*/)?[a-z0-9][a-z0-9._~-]*", re.ASCII)
_SEMVER = re.compile(r"\d+\.\d+\.\d+(?:-[0-9A-Za-z.-]+)?", re.ASCII)
_SHA512 = re.compile(r"sha512-[A-Za-z0-9+/]{86}==", re.ASCII)
_SHA256_HEX = re.compile(r"[0-9a-f]{64}", re.ASCII)
_HEX = re.compile(r"#[0-9a-fA-F]{3,8}", re.ASCII)
#: Files npm or a build tool leaves in a folder that a theme package never has.
_NOT_PART_OF_A_THEME = [re.compile(p, re.I if i == 2 else 0) for i, p in enumerate((
    r"\.[\s\S]*\Z", r"(?:[\s\S]*/)?node_modules/[\s\S]*\Z", r"[\s\S]*\.(?:zip|tgz)\Z", r"package-lock\.json\Z", r"npm-shrinkwrap\.json\Z", r"yarn\.lock\Z", r"pnpm-lock\.yaml\Z"))]
#: How long the newest version the store knows of a theme is kept (an update is looked for at most this often per theme), and the interval of the check of trust.
UPDATE_TTL_SECONDS = 10 * 60.0
UNCONFIRMED_DAYS = 7
_PICTURE_FILE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,99}\.(?:png|jpe?g|webp|avif)", re.I | re.ASCII)
MAX_PICTURE_BYTES = 2 * 1024 * 1024
PICTURE_CACHE_ENTRIES = 24
#: Hosts besides the store's, the registry's and ``download_hosts`` a picture may come from: the CDN the store serves its files through.
PICTURE_HOSTS = ("cdn.jsdelivr.net",)


def _is_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _is_object(value: Any) -> bool:
    return isinstance(value, dict)


def _str(value: Any, limit: int = 500) -> Optional[str]:
    return value[:limit] if isinstance(value, str) else None


def _strings(value: Any, limit: int = 30) -> Optional[list[str]]:
    return [x[:200] for x in [x for x in value if isinstance(x, str)][:limit]] if isinstance(value, list) else None


def _defined(**fields: Any) -> Json:
    return {k: x for k, x in fields.items() if x is not None}


def scripts_of(value: Any) -> Optional[list[Json]]:
    """``theme.scripts`` of a store item: ``[{path, sha256}]`` of the scripts the store reviewed for that version; ``None`` when missing or malformed (then no trust)."""
    if not isinstance(value, list):
        return None
    out: list[Json] = []
    for e in value:
        if (not _is_object(e) or not isinstance(e.get("path"), str) or not isinstance(e.get("sha256"), str) or _SHA256_HEX.fullmatch(e["sha256"]) is None
                or not e["path"] or len(e["path"]) > 200):
            return None
        out.append({"path": e["path"], "sha256": e["sha256"]})
    return out


def schemes_of_store(value: Any) -> Optional[list[Json]]:
    """``theme.schemes`` of a store item: ``[{id, name, primary, background}]``, at most 40; an entry that is not that (strings, hex colours) is left out."""
    if not isinstance(value, list):
        return None
    out: list[Json] = []
    for e in value:
        if len(out) >= 40:
            break
        if (not _is_object(e) or not isinstance(e.get("id"), str) or not e["id"] or len(e["id"]) > 60 or not isinstance(e.get("primary"), str)
                or _HEX.fullmatch(e["primary"]) is None or not isinstance(e.get("background"), str) or _HEX.fullmatch(e["background"]) is None):
            continue
        out.append({"id": e["id"], "name": e["name"][:100] if isinstance(e.get("name"), str) else e["id"], "primary": e["primary"], "background": e["background"]})
    return out


def pick_store_item(i: Json) -> Json:
    """What a store item passes through to the Console and the MCP tool: named fields only (what the store adds later does not reach a client unseen; never
    ``tarball`` or ``integrity``)."""
    p = i.get("publisher") if _is_object(i.get("publisher")) else {}
    t = i.get("theme") if _is_object(i.get("theme")) else None
    downloads = i.get("downloads")
    theme = None
    if t is not None:
        colors = t.get("colors")
        counts = t.get("counts")
        theme = _defined(
            id=_str(t.get("id"), 60), name=_str(t.get("name"), 200), description=_str(t.get("description"), 1000), api=t["api"] if _is_number(t.get("api")) else None,
            engine=_str(t.get("engine"), 40), hasScripts=t.get("hasScripts") is True, schemes=schemes_of_store(t.get("schemes")),
            colors=_defined(primary=_str(colors.get("primary"), 20), background=_str(colors.get("background"), 20)) if _is_object(colors) else None,
            cover=_str(t.get("cover"), 500), screenshots=_strings(t.get("screenshots"), 10), demo=_str(t.get("demo"), 500),
            counts=_defined(**{k: counts[k] for k in ("pages", "sections", "blocks") if _is_number(counts.get(k))}) if _is_object(counts) else None,
            license=_str(t.get("license"), 100), validatedBy="engine" if t.get("validatedBy") == "engine" else "basic", scriptsReviewed=t.get("scriptsReviewed") is True,
            scripts=scripts_of(t.get("scripts")),
        )
    out = _defined(
        shortName=_str(i.get("shortName"), 100), kind="site-theme", title=_str(i.get("title"), 200), description=_str(i.get("description"), 1000), category=_str(i.get("category"), 100),
        tags=_strings(i.get("tags")), publisher=_defined(id=_str(p.get("id"), 200), name=_str(p.get("name"), 200), verified=p.get("verified") is True),
        official=i.get("official") is True, featured=i.get("featured") is True,
        downloads={"weekly": downloads["weekly"]} if _is_object(downloads) and _is_number(downloads.get("weekly")) else None,
        compatible=i.get("compatible") is not False, reason=_str(i.get("reason"), 300),
        updatedAt=_str(i.get("updatedAt"), 40), siteThemeApi=i["siteThemeApi"] if _is_number(i.get("siteThemeApi")) else None, size=i["size"] if _is_number(i.get("size")) else None,
        theme=theme,
    )
    # present as null when the store has none
    out["latest"] = _str(i.get("latest"), 64)
    out["version"] = _str(i.get("version"), 64)
    return out


def store_word_counts(https_store: bool, reviewed: bool, listed: Optional[list]) -> bool:
    """Whether the store's word counts for the scripts of an item on this server: the store is https, it says ``theme.scriptsReviewed === true`` for the version, and
    it lists the scripts (so there are some).  The install adds the last check (the files installed are exactly the listed ones); the list shows this as ``willTrustScripts``."""
    return https_store and reviewed and listed is not None and len(listed) > 0


def _sniff_picture(b: bytes) -> Optional[str]:
    """PNG, JPEG, WebP or AVIF by the first bytes; anything else (SVG, HTML, text) is not a picture here."""
    if len(b) > 12 and b[:8] == b"\x89PNG\r\n\x1a\n":
        return "image/png"
    if len(b) > 4 and b[:3] == b"\xff\xd8\xff":
        return "image/jpeg"
    if len(b) > 12 and b[:4] == b"RIFF" and b[8:12] == b"WEBP":
        return "image/webp"
    if len(b) > 12 and b[4:8] == b"ftyp" and b[8:12] in (b"avif", b"avis"):
        return "image/avif"
    return None


def _last_segment(address: str) -> str:
    try:
        return unquote(urlsplit(address).path.rsplit("/", 1)[-1])
    except ValueError:
        return ""


def _millis(iso: str) -> float:
    moment = datetime.fromisoformat(iso.replace("Z", "+00:00"))
    return (moment if moment.tzinfo else moment.replace(tzinfo=timezone.utc)).timestamp() * 1000


def _omit_unconfirmed(trust: Json) -> Json:
    return {k: x for k, x in trust.items() if k != "unconfirmedSince"}


def _omit_withdrawn(trust: Json) -> Json:
    return {k: x for k, x in trust.items() if k != "withdrawnAt"}


class SiteThemeStore:
    """The store client of the site plugin.  ``o``: ``api() -> the plugin-store service or None``, ``themes`` (:class:`SiteThemes`), ``now() -> ISO text``, ``warn``,
    ``system`` (the caller of what the server does by itself), ``prefix`` (the site API address, the pictures are sent from it), ``mono() -> seconds`` (a clock that only
    goes forward, for how long an answer is kept)."""

    def __init__(self, *, api: Callable[[], Any], themes: Any, now: Callable[[], str], warn: Callable[[str], None], system: Any, prefix: str,
                 mono: Optional[Callable[[], float]] = None) -> None:
        self._api = api
        self.themes = themes
        self._now = now
        self._warn = warn
        self.system = system
        self.prefix = prefix
        self._mono = mono or time.monotonic
        self._latest: dict[str, tuple[float, Optional[str]]] = {}
        self._refreshing: set[str] = set()
        self._tasks: set["asyncio.Future[Any]"] = set()
        self._timer: Optional["asyncio.Task[None]"] = None
        self._checking: Optional["asyncio.Future[None]"] = None
        #: Installs from the store go one at a time: one holds up to about 150 MB while it is unpacked.
        self._install_lock = asyncio.Lock()
        self._pictures: dict[str, tuple[bytes, str]] = {}
        # one download per picture at a time: requests for a key that is not kept yet share the pending one
        self._picture_pending: dict[str, "asyncio.Future[tuple[bytes, str]]"] = {}

    # ------------------------------------------------------------------ talking to the store

    @staticmethod
    def _unavailable(reason: str, detail: Optional[str] = None) -> SiteError:
        message = "no Plugin store is configured on this server" if reason == "not_configured" else f"the Plugin store cannot be reached{f' ({detail})' if detail else ''}"
        return SiteError(message, 503, None, "store_unavailable", {"reason": reason})

    def api(self) -> Any:
        api = self._api()
        if api is None:
            raise self._unavailable("not_configured")
        return api

    async def _ask(self, path: str) -> Any:
        """A call to the store: any failure of the client is ``store_unavailable`` (503), a 404 is ``None``."""
        api = self.api()
        try:
            return await api.json(path)
        except Exception:  # noqa: BLE001
            raise self._unavailable("unreachable") from None

    # ------------------------------------------------------------------ browsing

    async def list(self, query: Any, caller: Any) -> Json:
        """``GET /themes/store?page=&size=&q=``: the store's themes, passed through (paged) and marked with what this server has of each: ``installed: {version} | null``
        and ``update: boolean``."""
        self.themes.require_themes(caller)
        p = v.page_params(query)
        page, size = p["page"], p["size"]
        raw_q = v.query_string(query, "q")
        q = raw_q.strip()[:200] if isinstance(raw_q, str) else ""
        params = {"kind": "site-theme", "siteThemeApi": "1", "page": str(page), "size": str(size), "pageSize": str(size)}
        if q:
            params["query"] = q
            params["q"] = q
        body = await self._ask(f"/plugins?{urlencode(params)}")
        if not _is_object(body) or not isinstance(body.get("items"), list):
            raise self._unavailable("unreachable", "unexpected answer")
        installed = await self.themes.all_records()
        https_store = self.api().url.startswith("https://")
        items: list[Json] = []
        for i in body["items"]:
            if not _is_object(i) or not isinstance(i.get("name"), str) or _NPM_NAME.fullmatch(i["name"]) is None:
                continue
            name = i["name"]
            # the item of the real store has ``shortName`` and ``theme.id`` (the theme's id); a theme installed from the store under another package name is still the same theme
            theme_ids = [x for x in (_str(i["theme"].get("id"), 40) if _is_object(i.get("theme")) else None, _str(i.get("shortName"), 100)) if x]
            have = next((t for t in installed if t.get("package") == name), None) or next((t for t in installed if t["source"] == "store" and t["id"] in theme_ids), None)
            version = _str(i.get("latest"), 64) or _str(i.get("version"), 64)
            info = i.get("theme") if _is_object(i.get("theme")) else None
            picked = pick_store_item(i)
            pics = self._picture_addresses(name, _str(i.get("version"), 64) or _str(i.get("latest"), 64), info)
            if _is_object(picked.get("theme")):
                picked["theme"] = {**picked["theme"], **({"cover": pics["cover"]} if pics.get("cover") else {}), "screenshots": pics["screenshots"]}
            update = bool(have and version and _SEMVER.fullmatch(version) and _SEMVER.fullmatch(have["version"]) and compare_versions(version, have["version"]) > 0)
            items.append({**picked, "name": name,
                          "willTrustScripts": store_word_counts(https_store, bool(info and info.get("scriptsReviewed") is True), scripts_of(info.get("scripts")) if info else None),
                          "installed": {"version": have["version"], "id": have["id"]} if have else None, "update": update})
        return {
            "items": items,
            "total": body["total"] if _is_number(body.get("total")) else len(items),
            "page": body["page"] if _is_number(body.get("page")) else page,
            "size": body["pageSize"] if _is_number(body.get("pageSize")) else body["size"] if _is_number(body.get("size")) else size,
        }

    # ------------------------------------------------------------------ installing

    async def _ask_item(self, name: str, version: Optional[str] = None) -> Json:
        """What the store answers for a name (and version): the item of exactly that package."""
        params = {"name": name, "kind": "site-theme", "siteThemeApi": "1"}
        if version:
            params["version"] = version
        answer = await self._ask(f"/resolve?{urlencode(params)}")
        not_found = SiteError(f'the Plugin store has no theme "{name}"{f" in version {version}" if version else ""}', 404, "name", "theme_not_found")
        if answer is None:
            raise not_found
        matches = [m for m in answer["matches"] if _is_object(m)] if _is_object(answer) and isinstance(answer.get("matches"), list) else None
        if matches is None:
            raise self._unavailable("unreachable", "unexpected answer")
        item = next((m for m in matches if m.get("name") == name), None)
        if item is None or item.get("listed") is False:
            raise not_found
        return item

    async def _resolve(self, name: str, version: Optional[str] = None) -> Json:
        params = {"name": name, "kind": "site-theme", "siteThemeApi": "1"}
        if version:
            params["version"] = version
        answer = await self._ask(f"/resolve?{urlencode(params)}")
        suffix = f" in version {version}" if version else ""
        # ``{ matches }``: the items of that package name or short name; the one with this package name is meant (the item is the one of ``list``)
        if answer is None:
            raise SiteError(f'the Plugin store has no theme "{name}"{suffix}', 404, "name", "theme_not_found")
        matches = [m for m in answer["matches"] if _is_object(m)] if _is_object(answer) and isinstance(answer.get("matches"), list) else None
        if matches is None:
            raise self._unavailable("unreachable", "unexpected answer")
        body = next((m for m in matches if m.get("name") == name), None)
        if body is None:
            raise SiteError(f'the Plugin store has no theme "{name}"{suffix}', 404, "name", "theme_not_found")
        # a version that exists but is not listed (unlisted, flagged, rejected): ``{ name, version, listed: false, status }``
        if body.get("listed") is False:
            raise SiteError(f'the Plugin store does not list {name}{f" {version}" if version else ""}', 404, "version", "theme_not_found")
        # the store answers the newest listed version for one it does not have
        if version and body.get("version") != version and body.get("compatible") is not False:
            raise SiteError(f'the Plugin store has no version {version} of the theme "{name}"', 404, "version", "theme_not_found")
        publisher = body.get("publisher") if _is_object(body.get("publisher")) else None
        info = body.get("theme") if _is_object(body.get("theme")) else None
        if body.get("compatible") is False:
            reason = _str(body.get("reason"), 300)
            raise SiteError(f'the theme "{name}" cannot be installed on this server{f": {reason}" if reason else ""}', 409, None, "theme_incompatible")
        listed = scripts_of(info.get("scripts")) if info else None
        publisher_name = _str(publisher.get("name"), 100) if publisher else None
        resolved: Json = {
            "name": _str(body.get("name"), 214) or "", "version": _str(body.get("version"), 64) or "", "tarball": _str(body.get("tarball"), 2000) or "",
            "integrity": _str(body.get("integrity"), 200) or "", "verified": bool(publisher and publisher.get("verified") is True),
            # the store's review of the scripts of exactly this version; a missing field is not reviewed
            "reviewed": bool(info and info.get("scriptsReviewed") is True),
            **({"scripts": listed} if listed is not None else {}), **({"publisher": publisher_name} if publisher_name else {}),
        }
        algorithm = re.match(r"sha(?:1|256|384)-", resolved["integrity"])
        if algorithm:
            raise SiteError(f'the Plugin store lists "{name}" with a {resolved["integrity"].split("-")[0]} integrity: only sha512 can be installed', 502, None, "integrity_unsupported")
        if resolved["name"] != name or _SEMVER.fullmatch(resolved["version"]) is None or not resolved["tarball"] or _SHA512.fullmatch(resolved["integrity"]) is None:
            raise SiteError("the Plugin store answered with a theme that cannot be installed (no tarball, version or sha512 integrity, or another name)", 502, None, "store_invalid")
        return resolved

    async def install(self, body: Any, caller: Any, *, force_replace: bool = False) -> tuple[Json, bool]:
        """``POST /themes/store/install {name, version?, replace?, downgrade?}``: resolve, download (the resolved address only, an allowed host, size capped), verify the
        integrity, unpack, and install through the path of an upload (``source: "store"``, set here).  The store's word about the publisher is recorded; the scripts of the
        theme are trusted only as the module's docstring says; the publisher's ``verified`` flag is only recorded.  ``(theme, created)``."""
        self.themes.require_themes(caller)
        async with self._install_lock:
            return await self._install_now(body, caller, force_replace)

    async def _install_now(self, body: Any, caller: Any, force_replace: bool) -> tuple[Json, bool]:
        if not v.is_object(body):
            raise SiteError("the body must be a JSON object")
        name = v.text(body, "name", 214, required=True) or ""
        if _NPM_NAME.fullmatch(name) is None:
            raise SiteError("name must be an npm package name", 400, "name", "invalid_name")
        wanted = v.text(body, "version", 64)
        if wanted is not None and _SEMVER.fullmatch(wanted) is None:
            raise SiteError("version must be x.y.z", 400, "version", "invalid_version")
        resolved = await self._resolve(name, wanted or None)
        api = self.api()
        try:
            data = await api.download(resolved["tarball"], MAX_THEME_UPLOAD_BYTES)
        except Exception as err:  # noqa: BLE001
            message = str(err)
            if "too large" in message:
                raise SiteError(f"the theme's tarball is larger than {MAX_THEME_UPLOAD_BYTES // 1024 // 1024} MB", 413, None, "too_large") from None
            if "download refused" in message:
                raise SiteError(f"the Plugin store sent the tarball to an address this server does not download from: {re.sub(r'^download refused: ', '', message)}",
                                502, None, "download_refused") from None
            raise self._unavailable("unreachable", "the tarball could not be downloaded") from None
        # before anything is unpacked
        if api.integrity(data) != resolved["integrity"]:
            raise SiteError(f'the tarball of {name}@{resolved["version"]} is not the one the Plugin store described (integrity mismatch)', 502, None, "integrity_mismatch")
        files = await self._package_of(api, data, name, resolved["version"])
        # Trust (decided under the lock of the theme id, from the record it replaces): the store's word counts only over https, only with ``scriptsReviewed`` for exactly this
        # version, and only when the ``js`` files installed are exactly the ones the store lists (path and hash); an administrator's "yes" holds only for the same scripts, an
        # administrator's "no" until an administrator changes it.
        https_store = api.url.startswith("https://")
        at = self._now()

        def trust_for(previous: Optional[Json], scripts: list) -> Json:
            base = {"verified": resolved["verified"], "storeReviewed": resolved["reviewed"], **({"publisher": resolved["publisher"]} if resolved.get("publisher") else {})}
            prev = previous.get("trust") if previous else None
            note: Optional[str] = None
            if isinstance(prev, dict) and prev.get("givenBy") == "admin":
                if not prev.get("trusted"):
                    return {"trust": {**prev, **base}}
                if same_scripts(prev.get("scripts"), scripts):
                    return {"trust": {**prev, **base}}
                note = f'Trust of theme "{previous["name"]}" dropped: scripts changed'
            trusted = store_word_counts(https_store, resolved["reviewed"], resolved.get("scripts")) and len(scripts) > 0 and same_scripts(resolved.get("scripts"), scripts)
            # ``givenBy`` names who made the current decision: the store when its review made the scripts trusted; an install that ends untrusted has no decision (and no
            # by/at: ``installedBy`` and ``installedAt`` are the theme's)
            record = {**base, "trusted": True, "givenBy": "store", "scripts": scripts, "at": at} if trusted else {**base, "trusted": False, "scripts": scripts}
            return {"trust": record, **({"note": note} if note else {})}

        flags = InstallFlags(source="store", package=name, replace=body.get("replace") is True or force_replace, downgrade=body.get("downgrade") is True, trust_for=trust_for)
        theme, created = await self.themes.install_package(files, caller, flags)
        return {**theme, "store": {"name": name, "version": resolved["version"], "verified": resolved["verified"], "reviewed": resolved["reviewed"], "trusted": theme.get("trusted") is True}}, created

    async def _package_of(self, api: Any, data: bytes, name: str, version: str) -> list[Json]:
        """The files of a verified tarball as a theme package: refuses an archive that is not a theme or has a path that could leave its folder."""
        try:
            unpacked = await asyncio.to_thread(api.unpack, data, MAX_UNPACKED_BYTES)
        except Exception as err:  # noqa: BLE001
            code = getattr(err, "code", None)
            if code == "too_large":
                raise SiteError(f"the theme's tarball is larger than {MAX_UNPACKED_BYTES // 1024 // 1024} MB unpacked", 413, None, "too_large") from None
            raise SiteError(f"the tarball of {name} cannot be read{f' ({code})' if isinstance(code, str) else ''}: {str(err)[:200] or 'invalid tarball'}", 400, None, "invalid_package") from None
        # the engine's own limit (twice, as its folder reader) is checked later; this one keeps a tarball of countless tiny files from being copied first
        if len(unpacked.files) > MAX_FILES * 2:
            raise SiteError(f"the tarball of {name} holds too many files", 400, None, "invalid_package")
        files: list[Json] = []
        for path, content in unpacked.files.items():
            if path.startswith("/") or "\\" in path or "\x00" in path or any(s in ("..", ".", "") for s in path.split("/")):
                raise SiteError(f"the tarball of {name} has a path that is not allowed: {path[:100]}", 400, None, "invalid_package")
            if any(rx.fullmatch(path) for rx in _NOT_PART_OF_A_THEME):
                continue
            files.append({"path": path, "content": bytes(content)})
        pkg = next((f for f in files if f["path"] == "package.json"), None)
        info: Any = None
        if pkg is not None:
            try:
                info = json.loads(pkg["content"].decode("utf-8", "replace").lstrip("\ufeff"))
            except ValueError:
                info = None
        kind = info.get("qodalis", {}).get("kind") if isinstance(info, dict) and isinstance(info.get("qodalis"), dict) else None
        if not any(f["path"] == "theme.json" for f in files) or kind != "site-theme":
            raise SiteError(f'{name} is not a site theme package (it needs theme.json and "qodalis": {{ "kind": "site-theme" }} in package.json)', 400, None, "not_a_theme")
        if info.get("version") != version:
            raise SiteError(f"the tarball is version {info.get('version')}, not {version}", 502, None, "integrity_mismatch")
        return files

    # ------------------------------------------------------------------ pictures

    async def picture(self, query: Any, caller: Any) -> tuple[bytes, str]:
        """``GET /themes/store/pictures?name=<package>&version=<v>&file=cover|<screenshot name>``: a picture of a store theme, fetched by the server (the Console's own
        policy lets a page show only pictures from the server itself).  The address is the one in the store's answer for that theme, never one the client names; the
        download has the guards of every download here (the store's host, jsDelivr and ``download_hosts``, checked redirects, no private address) and at most 2 MB; only
        what the first bytes say is a PNG, JPEG, WebP or AVIF is sent (never SVG).  A small cache keeps the last ones.  ``(bytes, content type)``."""
        self.themes.require_read(caller)
        name = query.get("name") if isinstance(query.get("name"), str) else ""
        version = query.get("version") if isinstance(query.get("version"), str) and query.get("version") else None
        file = query.get("file") if isinstance(query.get("file"), str) else ""
        if _NPM_NAME.fullmatch(name) is None:
            raise SiteError("name must be an npm package name", 400, "name", "invalid_name")
        if version is not None and _SEMVER.fullmatch(version) is None:
            raise SiteError("version must be x.y.z", 400, "version", "invalid_version")
        if file != "cover" and _PICTURE_FILE.fullmatch(file) is None:
            raise SiteError("file must be cover or the name of a screenshot", 400, "file", "invalid_file")
        key = f"{name}\n{version or ''}\n{file}"
        kept = self._pictures.get(key)
        if kept is not None:
            return kept
        pending = self._picture_pending.get(key)
        if pending is None:
            pending = self._picture_pending[key] = asyncio.ensure_future(self._load_picture(key, name, version, file))
            pending.add_done_callback(lambda done, k=key: self._picture_done(k, done))
        # shielded: a caller that goes away does not stop the download the others wait for
        return await asyncio.shield(pending)

    def _picture_done(self, key: str, done: "asyncio.Future[tuple[bytes, str]]") -> None:
        self._picture_pending.pop(key, None)
        if not done.cancelled():
            done.exception()  # retrieved here, so a failure nobody awaits any more is not reported as never retrieved

    async def _load_picture(self, key: str, name: str, version: Optional[str], file: str) -> tuple[bytes, str]:
        item = await self._ask_item(name, version)
        # only the item that was asked for: the store answers the newest version for one it does not have, and an unknown version has no pictures.  An item that is not
        # compatible with this server has no ``version`` (its ``latest`` is what the list shows), so its pictures are those of ``latest``.
        item_version = item["version"] if isinstance(item.get("version"), str) else item["latest"] if item.get("compatible") is False and isinstance(item.get("latest"), str) else None
        if version is not None and item_version != version:
            raise SiteError("the Plugin store has no such picture", 404, "file", "picture_not_found")
        info = item.get("theme")
        theme = info if _is_object(info) else {}
        if file == "cover":
            address = _str(theme.get("cover"), 2000)
        else:
            shots = theme.get("screenshots") if isinstance(theme.get("screenshots"), list) else []
            address = next((x for x in shots if isinstance(x, str) and _last_segment(x) == file), None)
        if not address:
            raise SiteError("the Plugin store has no such picture", 404, "file", "picture_not_found")
        try:
            data = await self.api().download(address, MAX_PICTURE_BYTES, PICTURE_HOSTS)
        except Exception as err:  # noqa: BLE001
            message = str(err)
            if "too large" in message:
                raise SiteError("the picture is larger than 2 MB", 413, None, "too_large") from None
            if "download refused" in message:
                raise SiteError("the Plugin store sent this picture to an address this server does not download from", 502, None, "download_refused") from None
            raise self._unavailable("unreachable", "the picture could not be downloaded") from None
        data = bytes(data)
        kind = _sniff_picture(data)
        if kind is None:
            raise SiteError("the file is not a PNG, JPEG, WebP or AVIF picture", 415, None, "not_an_image")
        if len(self._pictures) >= PICTURE_CACHE_ENTRIES:
            del self._pictures[next(iter(self._pictures))]
        self._pictures[key] = (data, kind)
        return data, kind

    def _picture_addresses(self, name: str, version: Optional[str], theme: Optional[Json]) -> Json:
        """The addresses of a store item's pictures on this server (the store's own addresses never reach the client)."""
        def address(file: str) -> str:
            return f"{self.prefix}/themes/store/pictures?{urlencode({'name': name, **({'version': version} if version else {}), 'file': file})}"

        shots = theme.get("screenshots") if theme and isinstance(theme.get("screenshots"), list) else []
        names = [_last_segment(x) for x in shots if isinstance(x, str)]
        files = list(dict.fromkeys(f for f in names if _PICTURE_FILE.fullmatch(f) and f != "cover"))[:10]
        return {**({"cover": address("cover")} if theme and isinstance(theme.get("cover"), str) and theme["cover"] else {}), "screenshots": [address(f) for f in files]}

    # ------------------------------------------------------------------ updates

    def peek_update(self, theme: Json) -> Optional[Json]:
        """The newest version the store has of a store theme, from what was kept (never waits for the store); a refresh starts when it is old."""
        if theme.get("source") != "store" or not theme.get("package"):
            return None
        kept = self._latest.get(theme["package"])
        if kept is None or self._mono() - kept[0] > UPDATE_TTL_SECONDS:
            self._refresh(theme)
        latest = kept[1] if kept else None
        if latest and _SEMVER.fullmatch(latest) and _SEMVER.fullmatch(theme["version"]) and compare_versions(latest, theme["version"]) > 0:
            return {"version": latest}
        return None

    def _refresh(self, theme: Json) -> None:
        name = theme["package"]
        if name in self._refreshing or self._api() is None:
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        self._refreshing.add(name)

        async def run() -> None:
            try:
                self._latest[name] = (self._mono(), (await self._resolve(name))["version"])
            except Exception as err:  # noqa: BLE001
                # remembered as "nothing known" for the interval, so a store that is down is not asked at every listing
                previous = self._latest.get(name)
                self._latest[name] = (self._mono(), previous[1] if previous else None)
                if not (isinstance(err, SiteError) and err.code == "store_unavailable"):
                    self._warn(f"site: looking for an update of the theme {name} failed: {err}")
            finally:
                self._refreshing.discard(name)

        task = loop.create_task(run())
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    # ------------------------------------------------------------------ trust the store gave

    def start(self, ready: Callable[[], Awaitable[Any]], interval: float = UPDATE_TTL_SECONDS) -> None:
        """Starts the check of store trust: once when the themes are ready, then every ``interval`` seconds (10 minutes), whether or not anyone opens the Console.
        Needs a running loop; :meth:`stop` ends it."""
        self.stop()
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return

        async def run() -> None:
            try:
                await ready()
            except Exception:  # noqa: BLE001
                pass
            while True:
                try:
                    await self.check_trust()
                except asyncio.CancelledError:
                    raise
                except Exception:  # noqa: BLE001
                    pass
                try:
                    # a wait that nothing ends but the time (not ``asyncio.sleep``: the interval is this timer's own)
                    await asyncio.wait_for(asyncio.Event().wait(), interval)
                except asyncio.TimeoutError:
                    pass

        self._timer = loop.create_task(run())

    def stop(self) -> None:
        """Ends the timer (safe from another thread)."""
        timer, self._timer = self._timer, None
        if timer is not None and not timer.done():
            try:
                timer.get_loop().call_soon_threadsafe(timer.cancel)
            except RuntimeError:  # the loop is closed: nothing runs any more
                pass

    async def check_trust(self) -> None:
        """Asks the store about every installed theme whose trust is the store's word (given, or withdrawn by it) and moves it between the states of
        :meth:`_recheck_trust`.  One check runs at a time (a second call waits for the one running)."""
        if self._checking is None:
            async def run() -> None:
                try:
                    if self._api() is None:
                        return
                    for theme in await self.themes.all_records():
                        trust = theme.get("trust")
                        if theme["source"] != "store" or not isinstance(trust, dict) or trust.get("givenBy") == "admin" or not theme.get("package"):
                            continue
                        try:
                            await self._recheck_trust(theme)
                        except Exception as err:  # noqa: BLE001
                            self._warn(f"site: checking the trust of the theme {theme['id']} failed: {err}")
                finally:
                    self._checking = None

            self._checking = asyncio.ensure_future(run())
        await asyncio.shield(self._checking)

    def _judge(self, answer: Any, theme: Json) -> tuple[str, str]:
        """What the store's answer to ``/resolve?version=<installed>`` says of a store theme: ``("positive", "")``, or ``("negative" | "unknown", why)``:

        - ``negative``: the item of this package and version says it is not listed, not offered, another version, ``scriptsReviewed`` is not true, or other scripts than the
          installed ones;
        - ``positive``: that item is listed, reviewed, and lists exactly the installed scripts;
        - ``unknown``: nothing definite (a 404, an empty list, another package, a shape this server does not know).  A failure to reach the store is not an answer at all."""
        if answer is None:
            return "unknown", 'the Plugin store answered "not found"'
        if not _is_object(answer) or not isinstance(answer.get("matches"), list):
            return "unknown", "the Plugin store answered in a shape this server does not know"
        item = next((m for m in answer["matches"] if _is_object(m) and m.get("name") == theme.get("package")), None)
        if item is None:
            return "unknown", "the Plugin store has no item of this package in its answer"
        if item.get("listed") is False:
            return "negative", f"the Plugin store no longer lists this version ({_str(item.get('status'), 40) or 'not listed'})"
        if item.get("compatible") is False:
            return "negative", f"the Plugin store does not offer this version ({_str(item.get('reason'), 200) or 'not compatible'})"
        if item.get("version") != theme["version"]:
            return "negative", "the Plugin store answered another version"
        info = item.get("theme") if _is_object(item.get("theme")) else None
        if not info or info.get("scriptsReviewed") is not True:
            return "negative", "the Plugin store no longer says its scripts are reviewed"
        if not same_scripts(scripts_of(info.get("scripts")), (theme.get("trust") or {}).get("scripts")):
            return "negative", "the scripts the Plugin store lists are not the ones installed"
        return "positive", ""

    async def _recheck_trust(self, theme: Json) -> None:
        """The states of the store's word about a theme.  Trusted: a definite negative withdraws at once; a positive keeps it (and clears ``unconfirmedSince``); only "I do
        not know" answers keep it too, noting since when (``unconfirmedSince``), and withdraw it after 7 days of nothing else.  Withdrawn by the store: a positive answer
        (https store, the installed scripts exactly) gives it back.  A failure to reach the store (the network, a 5xx) changes nothing and resets nothing.  An
        administrator's decision is never touched (those records are not looked at).  Every transition is audited."""
        params = urlencode({"name": theme["package"], "kind": "site-theme", "siteThemeApi": "1", "version": theme["version"]})
        api = self.api()
        try:
            answer = await api.json(f"/resolve?{params}")
        except Exception:  # noqa: BLE001
            return
        verdict, why = self._judge(answer, theme)
        https_store = api.url.startswith("https://")
        now = self._now()
        checked = {"version": theme["version"], "integrity": theme["integrity"]}

        async def change(fn: Callable[[Json], Optional[Json]]) -> None:
            await self.themes.change_store_trust(theme["id"], checked, fn, self.system)

        trust = theme["trust"]
        if trust.get("trusted"):
            if verdict == "positive":
                if trust.get("unconfirmedSince"):
                    await change(lambda t: {"trust": _omit_unconfirmed(t), "note": "the Plugin store confirmed it again"} if t.get("trusted") and t.get("unconfirmedSince") else None)
            elif verdict == "negative":
                await change(lambda t: {"trust": {**_omit_unconfirmed(t), "trusted": False, "givenBy": "store", "storeReviewed": False, "withdrawnAt": now, "at": now}, "note": f"withdrawn: {why}"} if t.get("trusted") else None)
            elif not trust.get("unconfirmedSince"):
                await change(lambda t: {"trust": {**t, "unconfirmedSince": now}, "note": f"the Plugin store cannot confirm it ({why}); kept for {UNCONFIRMED_DAYS} days"}
                             if t.get("trusted") and not t.get("unconfirmedSince") else None)
            elif _millis(now) - _millis(trust["unconfirmedSince"]) >= UNCONFIRMED_DAYS * 86_400_000:
                await change(lambda t: {"trust": {**_omit_unconfirmed(t), "trusted": False, "givenBy": "store", "storeReviewed": False, "withdrawnAt": now, "at": now},
                                        "note": f"withdrawn: the Plugin store could not confirm it for {UNCONFIRMED_DAYS} days ({why})"} if t.get("trusted") and t.get("unconfirmedSince") else None)
        elif verdict == "positive" and https_store:
            await change(lambda t: {"trust": {**_omit_withdrawn(_omit_unconfirmed(t)), "trusted": True, "givenBy": "store", "storeReviewed": True, "at": now},
                                    "note": ("given back" if t.get("withdrawnAt") else "granted") + ": the Plugin store lists and reviews exactly the installed scripts"}
                         if not t.get("trusted") and isinstance(t.get("scripts"), list) and len(t["scripts"]) > 0 else None)

    async def update(self, theme_id: str, caller: Any) -> Json:
        """``POST /themes/{id}/update``: installs the newest version the store has of a theme that came from it (a version it already has is ``updated: false``)."""
        self.themes.require_themes(caller)
        record = await self.themes.record(theme_id)
        if record["source"] != "store" or not record.get("package"):
            raise SiteError(f'the theme "{theme_id}" did not come from the Plugin store', 409, None, "not_a_store_theme")
        newest = await self._resolve(record["package"])
        self._latest[record["package"]] = (self._mono(), newest["version"])
        if compare_versions(newest["version"], record["version"]) <= 0:
            return {"updated": False, "version": record["version"], "latest": newest["version"]}
        done, _created = await self.install({"name": record["package"], "version": newest["version"]}, caller, force_replace=True)
        return {"updated": True, "previousVersion": record["version"], **done}


THEME_STORE_PERMISSION = SitePermissions.THEMES
