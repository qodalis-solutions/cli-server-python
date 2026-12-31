"""A tiny stand-in for the Plugin store with site themes, for the demo (``QD_DEMO_THEME_STORE=1``; the Node demo's ``demo-theme-store.ts``).  It answers the shape of
the real store for ``GET /api/v1/qd/marketplace/plugins?kind=site-theme`` and ``/resolve``, and serves the tarballs and the pictures of the themes from the same port.
The themes are packed at start from the bundled theme packages (the ones the engine packed, ``bundled_themes/<id>-<version>.zip``) under other names and versions.  It
listens on 127.0.0.1 only.  The address is ``http://localhost:<port>`` (plain http), so by the rule of the site plugin nothing from this store is trusted: a theme with
scripts installs sandboxed and the administrator's trust switch can be tried."""

from __future__ import annotations

import gzip
import hashlib
import base64
import http.server
import io
import json
import os
import re
import tarfile
import threading
import zipfile
from dataclasses import dataclass, field
from typing import Any, Callable, Optional
from urllib.parse import parse_qs, quote, unquote, urlsplit

Json = dict[str, Any]
_HEX = re.compile(r"#[0-9a-fA-F]{3,8}", re.ASCII)
_TEXT = re.compile(r"\.(json|html|css|js|md|txt|svg)$")


@dataclass
class DemoTheme:
    name: str
    theme_id: str
    title: str
    version: str
    description: str
    publisher: Json
    #: The store's review of the scripts of this version.
    scripts_reviewed: bool
    files: dict[str, bytes]
    #: The store says the theme cannot be installed on this server.
    incompatible: Optional[str] = None
    tarball: bytes = field(default=b"", repr=False)
    integrity: str = ""
    scripts: list[Json] = field(default_factory=list)


def _tarball(files: dict[str, bytes]) -> bytes:
    """A gzip'd ustar archive of ``package/<path>`` files, as ``npm pack`` makes it (the shape the servers' strict reader accepts)."""
    raw = io.BytesIO()
    with tarfile.open(fileobj=raw, mode="w", format=tarfile.USTAR_FORMAT) as tar:
        for path, content in files.items():
            info = tarfile.TarInfo(f"package/{path}")
            info.size = len(content)
            info.mode = 0o644
            info.mtime = 0
            info.uid = info.gid = 0
            tar.addfile(info, io.BytesIO(content))
    return gzip.compress(raw.getvalue(), mtime=0)


def _bundled(directory: str, theme_id: str) -> dict[str, bytes]:
    """The files of a bundled theme package (``<id>-<version>.zip``)."""
    names = sorted(n for n in os.listdir(directory) if n.startswith(f"{theme_id}-") and n.endswith(".zip"))
    if not names:
        raise FileNotFoundError(f"the demo theme store needs the bundled theme {theme_id} in {directory}")
    with zipfile.ZipFile(os.path.join(directory, names[0])) as z:
        return {i.filename: z.read(i) for i in z.infolist() if not i.is_dir()}


def _edit(files: dict[str, bytes], path: str, fn: Callable[[str], str]) -> dict[str, bytes]:
    return {p: (fn(c.decode("utf-8")).encode("utf-8") if p == path else c) for p, c in files.items()}


def _renamed(files: dict[str, bytes], old: str, new: str, name: str, version: str) -> dict[str, bytes]:
    """The same theme under another id: the id and the ``<id>:`` prefix of its blocks change in every text file."""
    out = {p: (c.decode("utf-8").replace(f"{old}:", f"{new}:").encode("utf-8") if _TEXT.search(p) else c) for p, c in files.items()}
    out = {p: (re.sub(rf'"id"\s*:\s*"{re.escape(old)}"', f'"id": "{new}"', c.decode("utf-8"), count=1).encode("utf-8") if _TEXT.search(p) else c) for p, c in out.items()}
    out = _edit(out, "theme.json", lambda t: json.dumps({**json.loads(t), "id": new, "name": name, "version": version}, indent=2))
    return _edit(out, "package.json", lambda t: json.dumps({**json.loads(t), "version": version}, indent=2))


def _pack(theme: DemoTheme) -> DemoTheme:
    theme.tarball = _tarball(theme.files)
    theme.integrity = "sha512-" + base64.b64encode(hashlib.sha512(theme.tarball).digest()).decode("ascii")
    theme.scripts = [{"path": p, "sha256": hashlib.sha256(c).hexdigest(), "size": len(c)} for p, c in theme.files.items() if p.startswith("js/")]
    return theme


def themes_from(directory: str) -> list[DemoTheme]:
    publisher = {"id": "@demo", "name": "Demo publisher", "verified": False}
    verified = {"id": "@demo-verified", "name": "Demo verified publisher", "verified": True}

    def with_package(files: dict[str, bytes], name: str, version: str) -> dict[str, bytes]:
        def edit(text: str) -> str:
            info = json.loads(text)
            return json.dumps({**info, "name": name, "version": version, "qodalis": {**(info.get("qodalis") or {}), "kind": "site-theme"}}, indent=2)

        return _edit(files, "package.json", edit)

    # no scripts: the manifest names none and ``js/`` is gone
    quill = _renamed(_bundled(directory, "quill"), "quill", "quill-lite", "Quill Lite", "1.2.0")
    quill_lite = _edit({p: c for p, c in quill.items() if not p.startswith("js/")}, "theme.json", lambda t: json.dumps({**json.loads(t), "js": []}, indent=2))
    return [
        _pack(DemoTheme("@demo/site-theme-harbor-plus", "harbor-plus", "Harbor Plus", "9.0.0", "Harbor with another name and a version far above the bundled one; it has scripts and an unverified publisher.",
                        publisher, False, with_package(_renamed(_bundled(directory, "harbor"), "harbor", "harbor-plus", "Harbor Plus", "9.0.0"), "@demo/site-theme-harbor-plus", "9.0.0"))),
        _pack(DemoTheme("@demo/site-theme-quill-lite", "quill-lite", "Quill Lite", "1.2.0", "A theme without scripts.", publisher, False, with_package(quill_lite, "@demo/site-theme-quill-lite", "1.2.0"))),
        _pack(DemoTheme("@demo/site-theme-summit-reviewed", "summit-reviewed", "Summit Reviewed", "2.0.0", "Scripts the store says were reviewed (a plain-http store is still not trusted).",
                        verified, True, with_package(_renamed(_bundled(directory, "summit"), "summit", "summit-reviewed", "Summit Reviewed", "2.0.0"), "@demo/site-theme-summit-reviewed", "2.0.0"))),
        _pack(DemoTheme("@demo/site-theme-folio-next", "folio-next", "Folio Next", "4.0.0", "Needs a newer site theme API than this server has.", publisher, False,
                        with_package(_renamed(_bundled(directory, "folio"), "folio", "folio-next", "Folio Next", "4.0.0"), "@demo/site-theme-folio-next", "4.0.0"),
                        incompatible="needs site theme API 2 (this server has 1)")),
    ]


def _hex(value: Any) -> Optional[str]:
    return value if isinstance(value, str) and _HEX.fullmatch(value) else None


def _colors_of(manifest: Json) -> Json:
    colors = (manifest.get("tokens") or {}).get("colors") or {}
    return {k: _hex(colors.get(k)) for k in ("primary", "background") if _hex(colors.get(k))}


def _schemes_of(manifest: Json) -> list[Json]:
    """The real store's ``theme.schemes``: ``{id, name, primary, background}`` of each scheme (its colours, the theme's own where the scheme does not set them)."""
    base = _colors_of(manifest)
    out = []
    for s in manifest.get("schemes") or []:
        if isinstance(s, dict) and isinstance(s.get("id"), str):
            colors = ((s.get("tokens") or {}).get("colors")) or {}
            out.append({"id": s["id"], "name": str(s.get("name") or s["id"]), "primary": _hex(colors.get("primary")) or base.get("primary") or "#000000",
                        "background": _hex(colors.get("background")) or base.get("background") or "#ffffff"})
    return out


def _counts_of(files: dict[str, bytes]) -> Json:
    try:
        blocks = len(json.loads(files["theme.json"].decode("utf-8")).get("blocks") or [])
    except (KeyError, ValueError):
        blocks = 0
    return {"pages": sum(1 for p in files if re.fullmatch(r"pages/[^/]+\.json", p)), "sections": sum(1 for p in files if re.fullmatch(r"sections/[^/]+\.json", p)), "blocks": blocks}


def _pictures_of(theme: DemoTheme, base: str) -> Json:
    """The pictures of a theme (``screenshots/`` of the package), served by this store: the cover and the other screenshots as full addresses."""
    pics = [p for p in theme.files if re.fullmatch(r"screenshots/[^/]+\.(?:png|jpe?g|webp)", p)]

    def url(path: str) -> str:
        return f"{base}/pictures/{quote(theme.name, safe='')}/{theme.version}/{path[len('screenshots/'):]}"

    cover = next((p for p in pics if p.startswith("screenshots/cover.")), None)
    return {**({"cover": url(cover)} if cover else {}), "screenshots": [url(p) for p in pics if p != cover]}


def item(t: DemoTheme, base: str) -> Json:
    """The item of the real store (``summaryView`` + ``themeView``) for a theme."""
    manifest = json.loads(t.files["theme.json"].decode("utf-8"))
    return {
        "name": t.name, "shortName": t.theme_id, "kind": "site-theme", "title": t.title, "description": t.description, "category": "themes", "tags": ["demo"], "publisher": t.publisher,
        "official": False, "featured": False, "downloads": {"weekly": 0}, "latest": t.version, "compatible": not t.incompatible, "version": t.version,
        **({"reason": t.incompatible} if t.incompatible else {}), "updatedAt": "2026-12-31T00:00:00.000Z", "siteThemeApi": 1,
        "theme": {"id": t.theme_id, "name": t.title, "description": t.description, "api": 1, **_pictures_of(t, base), "engine": str(manifest.get("engine") or "1.0.0"), "hasScripts": len(t.scripts) > 0,
                  "schemes": _schemes_of(manifest), "colors": _colors_of(manifest), "counts": _counts_of(t.files), "validatedBy": "engine",
                  "scriptsReviewed": len(t.scripts) > 0 and t.scripts_reviewed, "scripts": t.scripts},
        "tarball": f"{base}/tarballs/{quote(t.name, safe='')}-{t.version}.tgz", "integrity": t.integrity, "size": len(t.tarball),
    }


class DemoThemeStore:
    """The running stand-in store: ``url`` is the address to give the server as its Plugin store (``http://localhost:<port>``); :meth:`close` ends it."""

    def __init__(self, server: http.server.ThreadingHTTPServer, url: str) -> None:
        self._server = server
        self.url = url

    def close(self) -> None:
        self._server.shutdown()
        self._server.server_close()


def start_demo_theme_store(port: int, themes_dir: str) -> DemoThemeStore:
    """Starts the stand-in store on 127.0.0.1:``port`` (a daemon thread).  ``themes_dir`` is the folder of the bundled theme packages."""
    if not os.path.isdir(themes_dir):
        raise FileNotFoundError(f"the demo theme store needs the bundled themes folder: {themes_dir}")
    base = f"http://localhost:{port}"
    themes = themes_from(themes_dir)
    api = "/api/v1/qd/marketplace"

    class Handler(http.server.BaseHTTPRequestHandler):
        def _send(self, status: int, body: bytes, content_type: str, extra: Optional[dict] = None) -> None:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            for k, x in (extra or {}).items():
                self.send_header(k, x)
            self.end_headers()
            self.wfile.write(body)

        def _json(self, status: int, body: Any) -> None:
            self._send(status, json.dumps(body).encode("utf-8"), "application/json")

        def do_GET(self) -> None:  # noqa: N802
            parts = urlsplit(self.path)
            query = {k: x[0] for k, x in parse_qs(parts.query).items()}
            tar = re.fullmatch(r"/tarballs/(.+)-(\d+\.\d+\.\d+)\.tgz", parts.path)
            if tar:
                theme = next((t for t in themes if t.name == unquote(tar.group(1)) and t.version == tar.group(2)), None)
                return self._send(200, theme.tarball, "application/gzip") if theme else self._json(404, {"error": "not found"})
            picture = re.fullmatch(r"/pictures/([^/]+)/(\d+\.\d+\.\d+)/([A-Za-z0-9._-]+)", parts.path)
            if picture:
                theme = next((t for t in themes if t.name == unquote(picture.group(1)) and t.version == picture.group(2)), None)
                content = theme.files.get(f"screenshots/{picture.group(3)}") if theme else None
                kind = "image/png" if picture.group(3).endswith(".png") else "image/webp" if picture.group(3).endswith(".webp") else "image/jpeg"
                return self._send(200, content, kind, {"Cache-Control": "public, max-age=3600"}) if content is not None else self._json(404, {"error": "not found"})
            if parts.path == f"{api}/plugins":
                if query.get("kind") != "site-theme":
                    return self._json(200, {"items": [], "total": 0, "page": 1, "pageSize": 24})
                needle = (query.get("query") or query.get("q") or "").lower()
                found = [t for t in themes if needle in f"{t.name} {t.title} {t.description}".lower()]
                size = min(100, max(1, _int(query.get("size") or query.get("pageSize"), 24)))
                page = max(1, _int(query.get("page"), 1))
                return self._json(200, {"items": [item(t, base) for t in found[(page - 1) * size:page * size]], "total": len(found), "page": page, "pageSize": size})
            if parts.path == f"{api}/resolve":
                name = (query.get("name") or "").lower()
                return self._json(200, {"matches": [item(t, base) for t in themes if t.name == name or t.theme_id == name] if query.get("kind") == "site-theme" else []})
            return self._json(404, {"error": "not found"})

        def log_message(self, *args: Any) -> None:
            return None

    server = http.server.ThreadingHTTPServer(("127.0.0.1", port), Handler)
    threading.Thread(target=server.serve_forever, name="demo-theme-store", daemon=True).start()
    return DemoThemeStore(server, base)


def _int(value: Any, default: int) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default
