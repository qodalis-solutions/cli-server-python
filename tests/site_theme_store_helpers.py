"""A faithful fake of the Plugin store for the site theme tests (Node: ``server-marketplace-test-helpers.ts``, ``FakeServerNet``).

The store's answers are the real ones (read from plugins-store ``routes.ts`` and ``catalog.ts``): ``GET /plugins?kind=site-theme&siteThemeApi=1`` lists items,
``GET /resolve?name&kind=site-theme&siteThemeApi=1[&version]`` answers ``{ matches: [item] }``, an item of a version that exists but is not listed is
``{ name, version, listed: false, status }``, an unknown one is ``{ matches: [] }`` and a version that does not fit is the item with ``compatible: false`` and
``version: null``.  Tarballs are real (gzip + ustar, with the ``package/`` folder), served at the registry's address.

Two ways to reach it, neither goes on the network:

- :meth:`FakeStoreNet.api` is the admin plugin's own :class:`PluginStoreApi` with this fake as its injected ``fetch``: the store's address is ``https://market.test``
  (trust needs an https store), and the download rules, the integrity and the strict tar reader are the real ones;
- :class:`LocalStore` serves the same answers over plain ``http`` from 127.0.0.1 on an ephemeral port (the store is then ``http://localhost:<port>``: a name, since an IP
  literal is not a host a download may come from), started and stopped inside a test."""

from __future__ import annotations

import gzip
import hashlib
import http.server
import io
import json
import threading
import time
from functools import cmp_to_key
from dataclasses import dataclass, field
from typing import Any, Callable, Optional, Union
from urllib.parse import parse_qs, quote, unquote, urlsplit

from qodalis_server_admin.services.console_marketplace import MarketplaceResponse
from qodalis_server_admin.services.plugin_store_api import PluginStoreApi

from qodalis_server_site.themes import compare_versions

from .site_helpers import ADMIN, Api, Harness, start_site
from .site_themes_helpers import ENGINE_REPO, HAS_ENGINE_THEMES, folder_files, with_version  # noqa: F401

MARKET = "https://market.test"
REGISTRY = "https://registry.test"
NAME = "@acme/site-theme-harbor"
TARBALLS = f"{REGISTRY}/-/tarballs/"


def sha256(data: Union[bytes, str]) -> str:
    return hashlib.sha256(data.encode("utf-8") if isinstance(data, str) else data).hexdigest()


def sha512_of(data: bytes) -> str:
    import base64

    return "sha512-" + base64.b64encode(hashlib.sha512(data).digest()).decode("ascii")


def make_tarball(files: dict[str, Union[bytes, str]]) -> bytes:
    """A gzip'd ustar archive of ``{name: bytes}`` (a name is written as given, ``package/...``; at most 100 bytes), in the one shape the strict reader accepts."""
    out = io.BytesIO()
    for name, content in files.items():
        body = content.encode("utf-8") if isinstance(content, str) else bytes(content)
        raw = name.encode("utf-8")
        assert len(raw) <= 100, name
        h = bytearray(512)
        h[0:len(raw)] = raw
        h[100:108] = b"0000644\0"
        h[124:136] = b"%011o\0" % len(body)
        h[148:156] = b" " * 8
        h[156] = ord("0")
        h[257:265] = b"ustar\x0000"
        h[148:156] = b"%06o\0 " % sum(h)
        out.write(bytes(h) + body + b"\0" * ((-len(body)) % 512))
    out.write(b"\0" * 1024)
    return gzip.compress(out.getvalue(), mtime=0)


def theme_files(theme_id: str, edit: Optional[Callable[[list, dict], None]] = None) -> list[dict]:
    """The files of a theme of the engine repository (``site-engine/themes/<id>``), optionally changed: ``edit(files, manifest)``."""
    assert ENGINE_REPO is not None
    files = folder_files(ENGINE_REPO / "themes" / theme_id)
    manifest = json.loads(next(f for f in files if f["path"] == "theme.json")["content"].decode("utf-8"))
    if edit:
        edit(files, manifest)
    at = next(i for i, f in enumerate(files) if f["path"] == "theme.json")
    files[at] = {"path": "theme.json", "content": json.dumps(manifest, indent=2)}
    return files


def with_version_and_script(version: str, extra: str) -> Callable[[list, dict], None]:
    """A version whose script has other bytes (code nobody reviewed)."""

    def edit(files: list, manifest: dict) -> None:
        with_version(version)(files, manifest)
        at = next(i for i, f in enumerate(files) if f["path"] == "js/harbor.js")
        files[at] = {"path": "js/harbor.js", "content": bytes(files[at]["content"]).decode("utf-8") + f"\n/* {extra} */\n"}

    return edit


def harbor(version: str) -> list[dict]:
    return theme_files("harbor", with_version(version))


def evil(version: str) -> list[dict]:
    return theme_files("harbor", with_version_and_script(version, "new unreviewed code"))


def _cmp(version: str) -> Any:
    return cmp_to_key(compare_versions)(version)


def _answer(status: int, body: Any) -> MarketplaceResponse:
    return MarketplaceResponse(status, json.dumps(body).encode("utf-8"), {"content-type": "application/json"})


@dataclass
class _Theme:
    title: str
    verified: bool
    theme_id: str
    versions: list[dict]
    reviewed: Optional[bool] = None
    incompatible: Optional[str] = None
    status: Optional[str] = None
    cover: Optional[str] = None
    screenshots: Optional[list] = None


class FakeStoreNet:
    """The Plugin store, the npm registry and its tarballs, in memory."""

    def __init__(self) -> None:
        self.themes: dict[str, _Theme] = {}
        #: ``<package>@<version>`` -> ``{tarball, served}``
        self.npm: dict[str, dict] = {}
        self.calls: list[str] = []
        self.market_down = False
        #: The store's address as the server is configured with it (``MARKET``, or an ``http://`` one to test that nothing is trusted over it).
        self.store_base = MARKET
        #: Addresses that answer a redirect (302 with this location): for the download hop checks.
        self.redirects: dict[str, str] = {}
        #: Files the fake serves by address (pictures of themes).
        self.picture_files: dict[str, bytes] = {}
        #: A canned answer of ``/resolve`` for the contract tests: ``(status, body)``, ``"network"`` (a failure to reach the store) or ``None`` (the store answers by itself).
        self.resolve_answer: Optional[Callable[[dict], Any]] = None

    # -- publishing

    def publish_theme(self, name: str, *, theme_id: str, versions: list[dict], verified: bool = True, reviewed: Optional[bool] = None, incompatible: Optional[str] = None,
                      title: Optional[str] = None, status: Optional[str] = None, cover: Optional[dict] = None, screenshots: Optional[list] = None) -> None:
        """A site theme in the store.  ``versions``: ``{version, files, hasScripts?, status?, scripts? (a list, or "omit"), tampered?, storeIntegrity?, tarballUrl?, served?}``.
        ``reviewed`` is the store's ``scriptsReviewed`` for a version with scripts."""
        for p in [*([cover] if cover else []), *(screenshots or [])]:
            self.picture_files[p["url"]] = p["bytes"]
        entry = _Theme(title or name, verified, theme_id, [], reviewed, incompatible, status, cover["url"] if cover else None, [x["url"] for x in screenshots] if screenshots else None)
        for v in versions:
            tarball = v["raw"] if "raw" in v else make_tarball({f"package/{f['path']}": f["content"] for f in v["files"]})
            url = v.get("tarballUrl") or f"{TARBALLS}{quote(name + '@' + v['version'], safe='')}"
            served = v.get("served") if v.get("served") is not None else (make_tarball({"package/evil.json": "{}"}) if v.get("tampered") else tarball)
            self.npm[f"{name}@{v['version']}"] = {"tarball": tarball, "served": served}
            scripts = v.get("scripts")
            listed = None if scripts == "omit" else scripts if scripts is not None else [
                {"path": f["path"], "sha256": sha256(f["content"]), "size": len(f["content"].encode("utf-8") if isinstance(f["content"], str) else f["content"])}
                for f in v.get("files", []) if f["path"].startswith("js/")]
            entry.versions.append({"version": v["version"], "integrity": v.get("storeIntegrity") or sha512_of(tarball), "tarball": url, "size": len(tarball),
                                   "hasScripts": v.get("hasScripts", False), **({"status": v["status"]} if v.get("status") else {}), **({"scripts": listed} if listed is not None else {})})
        self.themes[name] = entry

    def set_theme_status(self, name: str, status: str, version: Optional[str] = None) -> None:
        """Marks a published theme (or one of its versions) as the real store does when a moderator acts: ``unlisted``, ``flagged``, ``rejected`` (a version), or
        ``taken_down`` (the plugin)."""
        e = self.themes[name]
        if version:
            next(x for x in e.versions if x["version"] == version)["status"] = status
        else:
            e.status = status

    # -- the store's answers

    def _item(self, name: str, e: _Theme, asked: dict, newest: str) -> dict:
        """The store's site theme item (``summaryView`` + ``themeView`` of the real store) for ``asked``; ``compatible: false`` has no ``version`` (compat.version is null) and
        then the theme, tarball and integrity are the newest listed version's."""
        v = next((x for x in e.versions if x["version"] == newest), asked) if e.incompatible else asked
        return {
            "name": name, "shortName": e.theme_id, "kind": "site-theme", "title": e.title, "description": f"The {name} theme", "category": "themes", "tags": [],
            "publisher": {"id": name.split("/")[0], "name": "qodalis", "verified": e.verified}, "official": False, "featured": False, "downloads": {"weekly": 0},
            "latest": newest, "compatible": not e.incompatible, "version": None if e.incompatible else v["version"], **({"reason": e.incompatible} if e.incompatible else {}),
            "updatedAt": "2026-12-30T00:00:00.000Z", "adminNote": "not for clients", "siteThemeApi": 1,
            "theme": {"id": e.theme_id, "name": e.title, "api": 1, "engine": "1.0.0", "hasScripts": v.get("hasScripts", False), **({"scripts": v["scripts"]} if "scripts" in v else {}),
                      "schemes": [{"id": "light", "name": "Light", "primary": "#17456f", "background": "#fbfaf6"}, {"id": "pine", "name": "Pine", "primary": "#1f5a47", "background": "#fbfbf6"}],
                      "colors": {"primary": "#17456f", "background": "#fbfaf6"}, **({"cover": e.cover} if e.cover else {}), "screenshots": e.screenshots or [],
                      "validatedBy": "engine", "scriptsReviewed": bool(v.get("hasScripts")) and e.reviewed is True},
            "tarball": v["tarball"], "integrity": v["integrity"], "size": v["size"],
        }

    @staticmethod
    def _listed_versions(e: _Theme) -> list[dict]:
        return sorted((x for x in e.versions if x.get("status", "listed") == "listed"), key=lambda x: _cmp(x["version"]), reverse=True)

    def _is_listed(self, e: _Theme) -> bool:
        return (e.status or "listed") == "listed" and bool(self._listed_versions(e))

    def _theme_store(self, query: dict, path: str) -> MarketplaceResponse:
        if path == "/plugins":
            needle = (query.get("query") or query.get("q") or "").lower()
            items = [self._item(n, e, self._listed_versions(e)[0], self._listed_versions(e)[0]["version"]) for n, e in self.themes.items() if self._is_listed(e) and needle in n.lower()]
            return _answer(200, {"items": items, "total": len(items), "page": int(query.get("page") or 1), "pageSize": int(query.get("size") or query.get("pageSize") or 24)})
        if path == "/resolve":
            canned = self.resolve_answer(query) if self.resolve_answer else None
            if canned == "network":
                raise OSError("fetch failed")
            if canned:
                return _answer(canned[0], canned[1])
            name = (query.get("name") or "").lower()
            want = query.get("version")
            found = [(n, e) for n, e in self.themes.items() if n == name or e.theme_id == name]
            if want:
                # a version asked for exactly: a listed one is the item; one that exists but is not listed is answered as such; an unknown one is an empty list
                matches = []
                for n, e in found:
                    if (e.status or "listed") == "pending" or not any(x["version"] == want for x in e.versions):
                        continue
                    v = next(x for x in e.versions if x["version"] == want)
                    if (e.status or "listed") == "listed" and v.get("status", "listed") == "listed":
                        matches.append(self._item(n, e, v, self._listed_versions(e)[0]["version"]))
                    else:
                        matches.append({"name": n, "version": v["version"], "listed": False, "status": v.get("status") if (e.status or "listed") == "listed" else e.status})
                return _answer(200, {"matches": matches})
            return _answer(200, {"matches": [self._item(n, e, self._listed_versions(e)[0], self._listed_versions(e)[0]["version"]) for n, e in found if self._is_listed(e)]})
        return _answer(404, {"error": "not found"})

    def respond(self, url: str) -> MarketplaceResponse:
        """The answer of the fake network to a GET (the store, the registry's tarballs, pictures, redirects)."""
        self.calls.append(url)
        if url in self.picture_files:
            data = self.picture_files[url]
            return MarketplaceResponse(200, data, {"content-length": str(len(data))})
        if url in self.redirects:
            return MarketplaceResponse(302, b"", {"location": self.redirects[url]})
        parts = urlsplit(url)
        if url.startswith(MARKET) or url.startswith(self.store_base):
            if self.market_down:
                raise OSError("fetch failed")
            query = {k: v[0] for k, v in parse_qs(parts.query).items()}
            path = parts.path[len("/api/v1/qd/marketplace"):]
            if query.get("kind") == "site-theme":
                return self._theme_store(query, path)
            return _answer(404, {"error": "not found"})
        if "/-/tarballs/" in url:
            entry = self.npm.get(unquote(url.split("/-/tarballs/", 1)[1]))
            if entry is None:
                return _answer(404, {"error": "not found"})
            return MarketplaceResponse(200, entry["served"], {"content-length": str(len(entry["served"]))})
        return _answer(404, {"error": "not found"})

    async def fetch(self, url: str, headers: Any, timeout: float) -> MarketplaceResponse:
        return self.respond(url)

    def api(self) -> PluginStoreApi:
        """The admin plugin's Plugin store client over this fake network (no address check is made: the fetch is injected)."""
        return PluginStoreApi(self.store_base, "verified", REGISTRY, (), fetch=self.fetch)


class LocalStore:
    """The fake's store answers over plain ``http`` from 127.0.0.1 (an ephemeral port); ``with LocalStore(net) as local``: the store address is ``local.url``
    (``http://localhost:<port>``) and the thread ends when the block does."""

    def __init__(self, net: FakeStoreNet) -> None:
        self.net = net
        self.server: Optional[http.server.ThreadingHTTPServer] = None
        self.url = ""

    def __enter__(self) -> "LocalStore":
        net = self.net
        local = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self) -> None:  # noqa: N802
                url = f"{net.store_base}{self.path}" if self.path.startswith("/api/") else local.url + self.path
                res = net.respond(url)
                self.send_response(res.status)
                for k, value in res.headers.items():
                    self.send_header(k, value)
                self.send_header("Content-Length", str(len(res.body)))
                self.end_headers()
                self.wfile.write(res.body)

            def log_message(self, *args: Any) -> None:
                return None

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://localhost:{self.server.server_address[1]}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        return self

    def __exit__(self, *exc: Any) -> None:
        if self.server is not None:
            self.server.shutdown()
            self.server.server_close()
            self.server = None


@dataclass
class Env:
    """A server with the site plugin whose Plugin store is the fake."""

    h: Harness
    net: FakeStoreNet
    api: Api

    @property
    def audit(self) -> list:
        return self.h.audit

    @property
    def service(self) -> Any:
        return self.h.plugin.service

    @property
    def store(self) -> Any:
        return self.h.plugin.service.theme_store

    def get(self, path: str, **kw: Any) -> Any:
        return self.api.get(path, **kw)

    def post(self, path: str, body: Any = None, **kw: Any) -> Any:
        return self.api.post(path, {} if body is None else body, **kw)

    def call(self, fn: Callable, *args: Any) -> Any:
        """Runs ``fn(*args)`` (a coroutine function) in the server's loop."""
        return self.h.client.portal.call(fn, *args)

    def check(self) -> None:
        """One check of the trust the store gave (what the timer does)."""
        self.call(self.store.check_trust)

    def theme(self, theme_id: str = "harbor") -> dict:
        return self.get(f"/themes/{theme_id}").json()

    def integrity(self, theme_id: str = "harbor") -> str:
        return self.theme(theme_id)["integrity"]

    def trust(self, trusted: bool, theme_id: str = "harbor", **body: Any) -> Any:
        """The administrator's call for the package as it is installed now."""
        now = self.theme(theme_id)
        return self.post(f"/themes/{theme_id}/trust", {"trusted": trusted, "version": now["version"], "integrity": now["integrity"], **body})

    def dispose(self) -> None:
        self.h.dispose()


def start_store_site(net: Optional[FakeStoreNet] = None, *, api: Any = None, kind: str = "memory", **kw: Any) -> Env:
    """A server with the site plugin (no bundled themes) whose ``plugin-store`` is the fake store's client (``api``: another client; ``False``: none)."""
    net = net or FakeStoreNet()
    client = net.api() if api is None else api
    configure = kw.pop("configure", None)

    def both(builder: Any) -> None:
        builder.set_bundled_themes_dir(False)
        if client is not False:
            builder.use_plugin_store(client)
        if configure:
            configure(builder)

    h = start_site(kind, configure=both, **kw)
    return Env(h, net, Api(h))


def csp(client: Any, path: str = "/demo", **kw: Any) -> str:
    return client.get(path, **kw).headers.get("content-security-policy", "")


def wait_for(condition: Callable[[], bool], seconds: float = 4.0) -> bool:
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        if condition():
            return True
        time.sleep(0.05)
    return condition()


__all__ = ["ADMIN", "HAS_ENGINE_THEMES", "LocalStore", "FakeStoreNet", "Env", "NAME", "MARKET", "REGISTRY", "csp", "evil", "harbor", "make_tarball", "sha256", "sha512_of",
           "start_store_site", "theme_files", "wait_for", "with_version", "with_version_and_script"]
