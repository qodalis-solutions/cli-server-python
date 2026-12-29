"""The steps of the first start after the upgrade from 3.0.0 that need no database: refuse an old configuration, move the data folder, and reinstall
the official server plugins that were installed at run time.  (The tables are renamed by the migration runner, the Redis settings keys by their
store: see ``qodalis_server.upgrade.table_renames`` and ``QdRedisConfigStore.upgrade_old_keys``.)  Each step is idempotent and logs one line."""

from __future__ import annotations

import json
import logging
import os
import sys
from collections.abc import Awaitable, Callable, Mapping
from importlib import metadata
from typing import Any, Optional

from qodalis_server_abstractions.events import OFFICIAL_PLUGIN_IDS

from .old_variables import old_variables

__all__ = ["QdUpgradeRefused", "move_data_folder", "pre_start_upgrade", "refuse_old_configuration", "reinstall_official_plugins"]

logger = logging.getLogger("qd.upgrade")

#: The data folder of 3.0.0 and earlier, next to where the default ``qd-data`` resolves.
OLD_DEFAULT_DATA_DIR = "qcli-data"
DEFAULT_DATA_DIR = "qd-data"
#: What the plugins this server installed at run time declare: the entry-point group of 3.0.0.  A plugin that has only this group was built for the old names.
OLD_PLUGIN_ENTRY_GROUP = "qodalis_cli.plugins"
NEW_PLUGIN_ENTRY_GROUP = "qodalis_server.plugins"
OLD_PLUGIN_PACKAGE_PREFIX = "qodalis-cli-server-plugin-"
NEW_PLUGIN_PACKAGE_PREFIX = "qodalis-server-plugin-"
#: The notification key of a plugin built for 3.0: one per plugin, resolved when it is gone.
THIRD_PARTY_NOTIFICATION_PREFIX = "upgrade:plugin:"


class QdUpgradeRefused(SystemExit):
    """The server cannot start until the operator changes something; ``message`` says what.  A ``SystemExit`` (status 2): nothing was opened and no
    file was created."""

    def __init__(self, message: str) -> None:
        super().__init__(2)
        self.message = message

    def __str__(self) -> str:
        return self.message


def refuse_old_configuration(env: Optional[Mapping[str, str]] = None, stream: Any = None) -> None:
    """Exits (``QdUpgradeRefused``) before anything is opened when an old variable is set, naming each one and its new name.  The server never falls back
    to a default while an old variable is present."""
    found = old_variables(env)
    if not found:
        return
    lines = [f"{old} is no longer read; set {new}" for old, new in found]
    message = "This server (3.1) does not read the variables of 3.0:\n  " + "\n  ".join(lines) + "\nRename them and start again."
    print(message, file=stream or sys.stderr)
    raise QdUpgradeRefused(message)


def move_data_folder(data_dir: Optional[str] = None, env: Optional[Mapping[str, str]] = None, cwd: Optional[str] = None) -> Optional[tuple[str, str]]:
    """When the default data folder was used (no ``data_dir``, no ``QD_DATA_DIR``), ``qd-data`` does not exist and ``qcli-data`` does where the default
    resolves, renames it to ``qd-data``.  Both existing exits (``QdUpgradeRefused``) naming both.  Returns ``(old, new)`` when it moved, else ``None``."""
    env = os.environ if env is None else env
    if data_dir or env.get("QD_DATA_DIR"):
        return None
    base = cwd or os.getcwd()
    old, new = os.path.join(base, OLD_DEFAULT_DATA_DIR), os.path.join(base, DEFAULT_DATA_DIR)
    if not os.path.isdir(old):
        return None
    if os.path.exists(new):
        message = f"Both data folders exist: {old} (3.0) and {new}. Move or remove one of them; the server does not merge them."
        print(message, file=sys.stderr)
        raise QdUpgradeRefused(message)
    os.rename(old, new)
    logger.info("moved the data folder %s to %s", old, new)
    return old, new


def pre_start_upgrade(data_dir: Optional[str] = None, env: Optional[Mapping[str, str]] = None, cwd: Optional[str] = None) -> Optional[tuple[str, str]]:
    """The steps that run before the server opens anything: the old variables are refused, then the data folder moves."""
    refuse_old_configuration(env)
    return move_data_folder(data_dir, env, cwd)


def _records(plugins_dir: str) -> list[dict[str, Any]]:
    path = os.path.join(plugins_dir, "installed.json")
    try:
        with open(path, encoding="utf-8") as f:
            plugins = json.load(f).get("plugins")
    except (OSError, ValueError):
        return []
    return [r for r in plugins if isinstance(r, dict)] if isinstance(plugins, list) else []


def _write_records(plugins_dir: str, records: list[dict[str, Any]]) -> None:
    path = os.path.join(plugins_dir, "installed.json")
    temp = f"{path}.upgrade.tmp"
    with open(temp, "w", encoding="utf-8") as f:
        f.write(json.dumps({"plugins": records}, indent=2, ensure_ascii=False) + "\n")
    os.replace(temp, path)


def _built_for_3_0(plugins_dir: str, package: str) -> bool:
    """A plugin installed in the plugins folder that declares the old entry-point group only."""
    dist = next(iter(metadata.distributions(name=package, path=[plugins_dir])), None)
    if dist is None:
        return False
    groups = {e.group for e in dist.entry_points}
    return OLD_PLUGIN_ENTRY_GROUP in groups and NEW_PLUGIN_ENTRY_GROUP not in groups


async def reinstall_official_plugins(
    plugins_dir: str,
    install: Optional[Callable[[str], Awaitable[Any]]] = None,
    uninstall: Optional[Callable[[str], Any]] = None,
    notify: Optional[Callable[[dict[str, Any]], Any]] = None,
) -> dict[str, list[str]]:
    """The plugins installed at run time (``<data_dir>/server-plugins/installed.json``).  An official one installed under its old package
    (``qodalis-cli-server-plugin-<id>``) is installed again under the new one with ``install(name)`` (the plugin store's install, which keeps its
    settings: they are stored by plugin id) and the old package is removed with ``uninstall(package)``; when the store cannot be reached the record stays
    and the next start tries again.  A third-party plugin built for the old entry-point group is left on disk, not loaded, and reported in one
    notification (key ``upgrade:plugin:<name>``).  Returns ``{"reinstalled": [...], "pending": [...], "third_party": [...]}`` (plugin names)."""
    out: dict[str, list[str]] = {"reinstalled": [], "pending": [], "third_party": []}
    if not os.path.isdir(plugins_dir):
        return out
    for record in _records(plugins_dir):
        package, name = str(record.get("package") or ""), str(record.get("name") or "")
        if not package or not name:
            continue
        if package.startswith(OLD_PLUGIN_PACKAGE_PREFIX) and package[len(OLD_PLUGIN_PACKAGE_PREFIX):] in OFFICIAL_PLUGIN_IDS:
            if install is None:
                out["pending"].append(name)
                continue
            try:
                await install(name)
            except Exception as exc:  # noqa: BLE001
                logger.warning("the official plugin %s could not be installed again under its new name (%s); the next start tries again", name, exc)
                out["pending"].append(name)
                continue
            if uninstall is not None:
                try:
                    uninstall(package)
                except Exception as exc:  # noqa: BLE001
                    # The plugin is installed under its new name: the old package left on disk is not loaded (old entry-point group); say so, carry on
                    logger.warning("the old package %s of the plugin %s could not be removed (%s); it stays on disk, not loaded", package, name, exc)
                    if notify is not None:
                        notify({
                            "key": f"{THIRD_PARTY_NOTIFICATION_PREFIX}{name}", "kind": "plugin", "severity": "warning",
                            "title": f"The old package of the plugin {name} was not removed",
                            "message": f"{name} runs as {NEW_PLUGIN_PACKAGE_PREFIX}{package[len(OLD_PLUGIN_PACKAGE_PREFIX):]}; {package} could not be removed ({exc}): remove it by hand.",
                            "link": "/plugins", "requiredPermission": "plugins:install", "data": {"plugin": name, "package": package},
                        })
            _write_records(plugins_dir, [r for r in _records(plugins_dir) if r.get("package") != package])
            logger.info("the plugin %s was installed again as %s", name, NEW_PLUGIN_PACKAGE_PREFIX + package[len(OLD_PLUGIN_PACKAGE_PREFIX):])
            out["reinstalled"].append(name)
        elif _built_for_3_0(plugins_dir, package):
            out["third_party"].append(name)
            if notify is not None:
                notify({
                    "key": f"{THIRD_PARTY_NOTIFICATION_PREFIX}{name}", "kind": "plugin", "severity": "warning",
                    "title": f"The plugin {name} is not loaded",
                    "message": f"{package} was built for server 3.0 and is not loaded: ask its author for a 3.1 version.",
                    "link": "/plugins", "requiredPermission": "plugins:install", "data": {"plugin": name, "package": package},
                })
    return out
