"""Helpers of the site theme tests: the ten themes of the engine repository (``site-engine/themes/<id>``) packed as ``.zip`` with the plugin's own writer,
optionally changed, and a server with the site plugin whose bundled themes folder is chosen."""

from __future__ import annotations

import json
import os
import shutil
import tempfile
from pathlib import Path
from typing import Any, Callable, Optional

from qodalis_server_site.theme_zip import write_zip

from .site_helpers import ADMIN, Api, Harness, start_site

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
