"""Helpers of the site theme tests: the ten themes of the engine repository (``site-engine/themes/<id>``) packed as ``.zip`` with the plugin's own writer,
optionally changed, and a server with the site plugin whose bundled themes folder is chosen."""

from __future__ import annotations

import base64
import hashlib
import json
import os
import shutil
import tempfile
from pathlib import Path
from typing import Any, Callable, Optional

from qodalis_server_site.theme_zip import write_zip

from .site_helpers import ADMIN, Api, Harness, fake_build_site, start_site

HERE = Path(__file__).resolve()
#: The engine repository: ``$QD_SITE_ENGINE``, or the ``site-engine`` folder beside the workspace (or beside the worktrees' folder).
ENGINE_REPO = next((c for c in ([Path(os.environ["QD_SITE_ENGINE"])] if os.environ.get("QD_SITE_ENGINE") else []) + [HERE.parents[up] / "site-engine" for up in (2, 3)]
                   if (c / "themes" / "harbor" / "theme.json").is_file()), None)
HAS_ENGINE_THEMES = ENGINE_REPO is not None
SKIP_WITHOUT_ENGINE = "the engine repository (site-engine/themes) is not beside the workspace; set QD_SITE_ENGINE"
BUNDLED_DIR = HERE.parents[1] / "plugins" / "site" / "qodalis_server_site" / "bundled_themes"
HAS_PACKED_THEMES = BUNDLED_DIR.is_dir() and len(list(BUNDLED_DIR.glob("*.zip"))) == 10
SKIP_WITHOUT_PACKS = "the packed themes are missing: run plugins/site/scripts/pack_themes.py"


def folder_files(directory: Path, prefix: str = "") -> list[dict]:
    """The files of a theme folder as ``theme pack`` reads them: hidden entries, ``node_modules`` and ``*.zip`` are left out."""
    out: list[dict] = []
    for entry in sorted(directory.iterdir(), key=lambda p: p.name):
        if entry.name.startswith(".") or entry.name == "node_modules" or entry.name.endswith(".zip"):
            continue
        if entry.is_dir():
            out.extend(folder_files(entry, f"{prefix}{entry.name}/"))
        else:
            out.append({"path": f"{prefix}{entry.name}", "content": entry.read_bytes()})
    return out


def pack_theme(theme_id: str, edit: Optional[Callable[[list, dict], None]] = None) -> bytes:
    """A theme of the engine repo as a packed ``.zip``, optionally changed: ``edit(files, manifest)`` may change the files (and the manifest) before packing."""
    assert ENGINE_REPO is not None
    files = folder_files(ENGINE_REPO / "themes" / theme_id)
    manifest = json.loads(next(f for f in files if f["path"] == "theme.json")["content"].decode("utf-8"))
    if edit:
        edit(files, manifest)
    at = next(i for i, f in enumerate(files) if f["path"] == "theme.json")
    files[at] = {"path": "theme.json", "content": json.dumps(manifest, indent=2)}
    return write_zip(files)


def with_version(version: str) -> Callable[[list, dict], None]:
    """Changes the version in both ``theme.json`` and ``package.json``, as the reader wants them to agree."""

    def edit(files: list, manifest: dict) -> None:
        manifest["version"] = version
        at = next(i for i, f in enumerate(files) if f["path"] == "package.json")
        package = json.loads(files[at]["content"].decode("utf-8"))
        package["version"] = version
        files[at] = {"path": "package.json", "content": json.dumps(package, indent=2)}

    return edit


def edit_json(files: list, path: str, change: Callable[[Any], Any]) -> None:
    """Changes a JSON file of a package in place (``change`` returns the new value)."""
    f = next(x for x in files if x["path"] == path)
    f["content"] = json.dumps(change(json.loads(bytes(f["content"]).decode("utf-8")))).encode("utf-8")


def bundle_dir(packs: dict[str, bytes]) -> str:
    """A temporary folder with the given packed themes (``<id>-<version>.zip`` -> bytes); remove it with :func:`remove_dir`."""
    directory = tempfile.mkdtemp(prefix="qd-bundled-")
    for name, data in packs.items():
        (Path(directory) / name).write_bytes(data)
    return directory


def remove_dir(directory: str) -> None:
    shutil.rmtree(directory, ignore_errors=True)


def start_themes(kind: str = "memory", bundled: Any = False, **kw: Any) -> Harness:
    """A server with the site plugin on a store of ``kind``; ``bundled``: the folder of packed themes (default: none, so a test starts empty)."""
    configure = kw.pop("configure", None)

    def both(builder: Any) -> None:
        builder.set_bundled_themes_dir(bundled)
        if configure:
            configure(builder)

    return start_site(kind, configure=both, **kw)


def upload_to(a: Api, path: str, data: bytes, name: str = "theme.zip") -> Any:
    return a.client.post(f"{ADMIN}{path}", files={"file": (name, data, "application/zip")})


# ---------------------------------------------------------------------------------------------------------------- building a site with a theme

ASSET_TYPES = {"js": "text/javascript", "css": "text/css", "png": "image/png", "jpg": "image/jpeg", "jpeg": "image/jpeg", "webp": "image/webp", "gif": "image/gif",
               "avif": "image/avif", "svg": "image/svg+xml", "woff2": "font/woff2"}
BINARY_EXTENSIONS = ("png", "jpg", "jpeg", "webp", "gif", "avif", "woff2")
SANDBOX = "sandbox; default-src 'none'; style-src 'unsafe-inline'"


def digest(raw: bytes) -> str:
    """The first 20 hex characters of the SHA-256 of the bytes: the hash in the name of a built theme file."""
    return hashlib.sha256(raw).hexdigest()[:20]


def built_theme_files(bundle: dict) -> list[dict]:
    """What the engine builds of the theme a bundle carries (the bundle as the API sent it: binary files are base64): its scripts, stylesheets, pictures and fonts as
    ``/assets/theme.<hash>.<ext>``, the binary ones with ``encoding: base64``."""
    theme = bundle.get("theme")
    if not theme:
        return []
    out: list[dict] = []
    for js in theme.get("js", []):
        out.append({"path": f"/assets/theme.{digest(js['content'].encode('utf-8'))}.js", "contentType": "text/javascript", "content": js["content"]})
    for css in theme.get("css", []):
        out.append({"path": f"/assets/theme.{digest(css.encode('utf-8'))}.css", "contentType": "text/css", "content": css})
    seen: set[str] = set()
    for f in theme.get("files", []):
        ext = f["path"].rsplit(".", 1)[-1].lower()
        if ext not in ASSET_TYPES or ext in ("js", "css"):
            continue
        raw = base64.b64decode(f["content"]) if f.get("encoding") == "base64" else f["content"].encode("utf-8")
        path = f"/assets/theme.{digest(raw)}.{ext}"
        if path in seen:
            continue
        seen.add(path)
        if ext in BINARY_EXTENSIONS:
            out.append({"path": path, "contentType": ASSET_TYPES[ext], "content": base64.b64encode(raw).decode("ascii"), "encoding": "base64"})
        else:
            out.append({"path": path, "contentType": ASSET_TYPES[ext], "content": raw.decode("utf-8")})
    return out


def themed_build(bundle: dict, on_404: bool = True) -> dict:
    """The fake engine's build plus the theme's files, and a ``<script src defer>`` tag for each of the theme's scripts at the end of every page (the 404 page too
    unless ``on_404`` is false)."""
    built = fake_build_site(bundle)
    extra = built_theme_files(bundle)
    base = bundle["site"]["basePath"]
    tags = "".join(f'<script src="{base}{f["path"]}" defer></script>' for f in extra if f["path"].endswith(".js"))
    files = []
    for f in built["files"]:
        if f["contentType"] == "text/html" and tags and (on_404 or f["path"] != "/404"):
            content = f["content"]
            f = {**f, "content": content.replace("</body>", tags + "</body>") if "</body>" in content else content + tags}
        files.append(f)
    return {**built, "files": [*files, *extra]}


def upload_build(a: Api, site_id: str, made: dict, built: dict, pages: list, **extra: Any) -> Any:
    """``POST /versions`` with a build of the bundle ``made`` (the answer of ``/bundle``)."""
    return a.post(f"/sites/{site_id}/versions", {"stamp": made["stamp"], "publish": pages, "unpublish": [], "files": built["files"], "routes": built["routes"], **extra})


def publish_themed(a: Api, site_id: str, pages: list, edit: Optional[Callable[[list], list]] = None, on_404: bool = True) -> Any:
    """The client path of publishing a themed site: bundle, build (the fake engine with the theme), upload.  ``edit`` may change the built files first."""
    res = a.post(f"/sites/{site_id}/bundle", {"publish": pages, "unpublish": []})
    assert res.status_code == 200, res.text
    made = res.json()
    built = themed_build(made["bundle"], on_404)
    if edit:
        built = {**built, "files": edit(built["files"])}
    return upload_build(a, site_id, made, built, pages)
