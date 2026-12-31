"""Writes ``qodalis.json`` of every plugin that declares settings (or keeps a ``setup`` block), from the settings its entry (``plugin.py``) asks for: ``config``
(what the Plugin store shows before install and what the setup wizard reads, ``needsConfiguration`` for a required setting without a
default) and ``order`` (when the entry exports one) and ``capabilities`` (the entry's ``plugin``).  A hand-written ``setup`` block (the wizard's intro and permissions) stays as it is.
The file ships inside the wheel, in the plugin's import package.  ``python scripts/sync_plugin_config.py``; ``tests/test_plugin_config_manifest.py``
fails when a file is behind its entry.  The same as ``scripts/sync-plugin-config.ts`` of the Node server."""

from __future__ import annotations

import importlib
import json
import os
import sys
from typing import Any, Optional

ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "plugins")
FILE = "qodalis.json"
KEY_ORDER = ["order", "capabilities", "setup", "config"]


def plugin_packages() -> list[tuple[str, str, str]]:
    """``(plugin folder, import package, directory)`` of every plugin with an entry (``plugin.py``)."""
    out = []
    for name in sorted(os.listdir(ROOT)):
        folder = os.path.join(ROOT, name)
        if not os.path.isdir(folder):
            continue
        for package in sorted(os.listdir(folder)):
            directory = os.path.join(folder, package)
            if package.startswith("qodalis_server_") and os.path.isfile(os.path.join(directory, "plugin.py")):
                out.append((name, package, directory))
    return out


def expected_manifest(current: Optional[dict[str, Any]], entry: Any) -> Optional[dict[str, Any]]:
    """The file a package should have: ``None`` when the entry declares no settings and the file has no hand-written ``setup`` block."""
    from qodalis_server_abstractions.plugin_dependencies import normalize_plugin_capabilities
    from qodalis_server_abstractions.plugin_setup import qd_plugin_config_manifest

    settings = getattr(entry, "settings", None)
    config = qd_plugin_config_manifest(settings() if callable(settings) else [])
    nxt: dict[str, Any] = {k: v for k, v in (current or {}).items() if k not in ("order", "capabilities", "config")}
    order = getattr(entry, "order", None)
    if isinstance(order, (int, float)) and not isinstance(order, bool):
        nxt["order"] = order
    capabilities = normalize_plugin_capabilities(getattr(entry, "plugin", None))
    if capabilities:
        nxt["capabilities"] = capabilities
    if config["entries"]:
        nxt["config"] = config
    if "config" not in nxt and "setup" not in nxt and "capabilities" not in nxt:
        return None
    return _ordered(nxt)


def _ordered(block: dict[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key in [*KEY_ORDER, *block]:
        if key in block and key not in out:
            out[key] = block[key]
    return out


def read_current(directory: str) -> Optional[dict[str, Any]]:
    path = os.path.join(directory, FILE)
    if not os.path.isfile(path):
        return None
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def render(manifest: dict[str, Any]) -> str:
    return json.dumps(manifest, indent=2, ensure_ascii=False) + "\n"


def main() -> int:
    for name, package, directory in plugin_packages():
        entry = importlib.import_module(f"{package}.plugin")
        current = read_current(directory)
        manifest = expected_manifest(current, entry)
        path = os.path.join(directory, FILE)
        if manifest is None:
            if current is not None:
                os.remove(path)
            continue
        with open(path, "w", encoding="utf-8") as f:
            f.write(render(manifest))
        config = manifest.get("config", {"entries": []})
        print(f"{name}: {len(config['entries'])} settings{', needs configuration' if config.get('needsConfiguration') else ''}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
