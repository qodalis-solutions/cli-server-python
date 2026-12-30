"""The manifest a server plugin package ships (``<import package>/qodalis.json``, declared as package data): the
settings it declares (``config.entries``), its ``order`` and the optional ``setup`` block of the setup wizard.  The
same JSON object Node plugins have under ``qodalis`` in ``package.json``.  A package without the file has no manifest
(today's behaviour: no setup).  Read at install (from the wheel) and afterwards from the installed package; a file
larger than 256 KiB, malformed JSON or a value that is not an object is ignored and logged, never an install failure."""

from __future__ import annotations

import json
import logging
import zipfile
from typing import Any, Optional

from qodalis_server_abstractions.plugin_setup import QD_PLUGIN_MANIFEST_FILE, QD_PLUGIN_MANIFEST_MAX_BYTES

logger = logging.getLogger("qd-admin")


def parse_manifest_bytes(data: bytes, where: str) -> Optional[dict[str, Any]]:
    """The manifest in ``data``, or ``None`` (logged) when it is too large, not JSON or not an object."""
    if len(data) > QD_PLUGIN_MANIFEST_MAX_BYTES:
        logger.warning("%s: %s is larger than %d bytes: ignored", where, QD_PLUGIN_MANIFEST_FILE, QD_PLUGIN_MANIFEST_MAX_BYTES)
        return None
    try:
        value = json.loads(data.decode("utf-8"))
    except (ValueError, UnicodeDecodeError) as exc:
        logger.warning("%s: %s is not readable JSON: %s", where, QD_PLUGIN_MANIFEST_FILE, exc)
        return None
    if not isinstance(value, dict):
        logger.warning("%s: %s is not a JSON object: ignored", where, QD_PLUGIN_MANIFEST_FILE)
        return None
    return value


def import_package_of(entry_value: str) -> Optional[str]:
    """The top-level import package of an entry point value (``qd_hello.plugin:create_plugin`` -> ``qd_hello``)."""
    module = entry_value.split(":", 1)[0].strip()
    top = module.split(".", 1)[0].strip()
    return top or None


def manifest_of_wheel(archive: zipfile.ZipFile, entry_values: list[str], where: str) -> Optional[dict[str, Any]]:
    """The manifest in a wheel: ``<import package>/qodalis.json`` of the package the plugin entry point names."""
    for value in entry_values:
        top = import_package_of(value)
        if top is None:
            continue
        name = f"{top}/{QD_PLUGIN_MANIFEST_FILE}"
        try:
            info = archive.getinfo(name)
        except KeyError:
            continue
        try:
            with archive.open(info) as f:
                data = f.read(QD_PLUGIN_MANIFEST_MAX_BYTES + 1)
        except Exception as exc:  # noqa: BLE001  (BadZipFile, zlib.error, RuntimeError, ...: an install never fails because of the manifest)
            logger.warning("%s: %s cannot be read (%s): ignored", where, QD_PLUGIN_MANIFEST_FILE, exc)
            return None
        if len(data) > QD_PLUGIN_MANIFEST_MAX_BYTES:
            logger.warning("%s: %s is larger than %d bytes: ignored", where, QD_PLUGIN_MANIFEST_FILE, QD_PLUGIN_MANIFEST_MAX_BYTES)
            return None
        return parse_manifest_bytes(data, where)
    return None


def manifest_of_distribution(dist: Any, group: str, where: str) -> Optional[dict[str, Any]]:
    """The manifest of an installed distribution (its plugin entry point's import package), read from disk."""
    for entry in dist.entry_points.select(group=group):
        top = import_package_of(entry.value)
        if top is None:
            continue
        try:
            path = dist.locate_file(f"{top}/{QD_PLUGIN_MANIFEST_FILE}")
            if not path.is_file():
                continue
            with open(path, "rb") as f:
                data = f.read(QD_PLUGIN_MANIFEST_MAX_BYTES + 1)
            if len(data) > QD_PLUGIN_MANIFEST_MAX_BYTES:
                logger.warning("%s: %s is larger than %d bytes: ignored", where, QD_PLUGIN_MANIFEST_FILE, QD_PLUGIN_MANIFEST_MAX_BYTES)
                return None
            return parse_manifest_bytes(data, where)
        except Exception as exc:  # noqa: BLE001
            logger.warning("%s: %s cannot be read (%s): ignored", where, QD_PLUGIN_MANIFEST_FILE, exc)
            continue
    return None
