"""Shared helpers of the setup wizard tests: a probe server plugin installed as ``pip install --target`` leaves it (its
module, its ``.dist-info`` and a ``qodalis.json``), whose ``create_plugin`` asks for settings in two sections and writes
what it got to ``values.json`` of the server's data directory."""

from __future__ import annotations

import json
import os
import sys
from typing import Any, Optional

PROBE_NAME = "probe"
PROBE_PACKAGE = "acme-server-plugin-probe"
PROBE_MODULE = "acme_server_plugin_probe"
PROBE_VERSION = "1.0.0"

PROBE_CODE = '''
import json, os
from qodalis_server_abstractions.config import QdConfigSectionDefinition, QdConfigSettingDefinition, QdConfigValidation

async def create_plugin(context):
    main = await context.settings(sections=[
        QdConfigSectionDefinition(id="main", title="Main", settings=[
            QdConfigSettingDefinition(key="region", type="string", default="", required=True, validation=QdConfigValidation(pattern="^[a-z]{2}$"), mutable=True),
            QdConfigSettingDefinition(key="days", type="number", default=1, validation=QdConfigValidation(min=1, max=9), mutable=True),
            QdConfigSettingDefinition(key="apiKey", type="secret", default=None, mutable=True),
        ]),
        QdConfigSectionDefinition(id="other", title="Other", settings=[
            QdConfigSettingDefinition(key="color", type="string", default="red", mutable=True),
        ]),
    ])
    if not main.value("main", "region"):
        return context.needs_configuration(["main.region"])
    key = main.value("main", "apiKey")
    resolved = await context.secrets.resolve(str(key)) if key else None
    with open(os.path.join(context.server_data_dir, "values.json"), "w") as f:
        json.dump({"region": main.value("main", "region"), "days": main.value("main", "days"),
                   "color": main.value("other", "color"), "key": resolved}, f)
    return None
'''

PROBE_MANIFEST: dict[str, Any] = {
    "order": 50,
    "config": {"entries": [
        {"key": "region", "type": "string", "default": "", "required": True, "validation": {"pattern": "^[a-z]{2}$"}},
        {"key": "days", "type": "number", "default": 1, "validation": {"min": 1, "max": 9}},
        {"key": "apiKey", "type": "secret", "default": None},
        {"key": "color", "type": "string", "default": "red"},
    ], "needsConfiguration": True},
}


def plugins_dir(data_dir: str) -> str:
    return os.path.join(data_dir, "server-plugins")


def write_probe(
    data_dir: str, manifest: Optional[dict[str, Any]] = PROBE_MANIFEST, code: str = PROBE_CODE, *, record: Optional[dict[str, Any]] = None,
    name: str = PROBE_NAME, package: str = PROBE_PACKAGE, module: str = PROBE_MODULE,
) -> None:
    """The probe plugin installed in ``<data dir>/server-plugins`` and listed in ``installed.json``."""
    directory = plugins_dir(data_dir)
    os.makedirs(os.path.join(directory, module), exist_ok=True)
    with open(os.path.join(directory, module, "__init__.py"), "w") as f:
        f.write("")
    with open(os.path.join(directory, module, "plugin.py"), "w") as f:
        f.write(code)
    if manifest is not None:
        with open(os.path.join(directory, module, "qodalis.json"), "w") as f:
            json.dump(manifest, f)
    info = os.path.join(directory, f"{module}-{PROBE_VERSION}.dist-info")
    os.makedirs(info, exist_ok=True)
    with open(os.path.join(info, "METADATA"), "w") as f:
        f.write(f"Metadata-Version: 2.1\nName: {package}\nVersion: {PROBE_VERSION}\nSummary: A probe\n")
    with open(os.path.join(info, "entry_points.txt"), "w") as f:
        f.write(f"[qodalis_server.plugins]\n{name} = {module}.plugin:create_plugin\n")
    files = [f"{module}/__init__.py", f"{module}/plugin.py"] + ([f"{module}/qodalis.json"] if manifest is not None else [])
    with open(os.path.join(info, "RECORD"), "w") as f:
        f.write("".join(f"{n},,\n" for n in files))
    records = [{
        "name": name, "package": package, "version": PROBE_VERSION, "integrity": "sha256-test",
        "installedAt": "2026-12-30T10:00:00.000Z", "installedBy": "admin", **(record or {}),
    }]
    with open(os.path.join(directory, "installed.json"), "w") as f:
        json.dump({"plugins": records}, f)


def forget_probe_modules() -> None:
    for m in [m for m in sys.modules if m == PROBE_MODULE or m.startswith(PROBE_MODULE + ".")]:
        del sys.modules[m]
    sys.path[:] = [p for p in sys.path if not p.endswith("server-plugins")]


def values_of(data_dir: str) -> Optional[dict[str, Any]]:
    path = os.path.join(data_dir, "values.json")
    if not os.path.isfile(path):
        return None
    with open(path) as f:
        return json.load(f)


# ---------------------------------------------------------------------------------------------------- the Plugin store's wheel

SETUP_CODE = '''
import json, os
from qodalis_server_abstractions.config import QdConfigConnectionDeclaration, QdConfigSettingDefinition, QdConfigValidation

async def create_plugin(context):
    s = await context.settings(settings=[
        QdConfigSettingDefinition(key="cache", type="connection", connection=QdConfigConnectionDeclaration(kind="redis", optional=True)),
        QdConfigSettingDefinition(key="apiKey", type="secret", required=True),
        QdConfigSettingDefinition(key="region", type="string", required=True, validation=QdConfigValidation(pattern="^[a-z]{2}$")),
        QdConfigSettingDefinition(key="days", type="number", default=3, validation=QdConfigValidation(min=1, max=9)),
        QdConfigSettingDefinition(key="debug", type="boolean", default=False, advanced=True),
    ])
    if not s.value("settings", "region"):
        return context.needs_configuration(["settings.region"])
    return None
'''

SETUP_ENTRIES: list[dict[str, Any]] = [
    {"key": "cache", "type": "connection", "default": None, "connection": {"kind": "redis", "optional": True}},
    {"key": "apiKey", "type": "secret", "default": None, "sensitive": True, "required": True},
    {"key": "region", "type": "string", "default": None, "required": True, "validation": {"pattern": "^[a-z]{2}$"}},
    {"key": "days", "type": "number", "default": 3, "validation": {"min": 1, "max": 9}},
    {"key": "debug", "type": "boolean", "default": False, "advanced": True},
]

SETUP_BLOCK: dict[str, Any] = {
    "intro": "Probe needs a region.", "intros": {"ro": "Probe are nevoie de o regiune."}, "docs": "https://example.com/probe",
    "permissions": [{"name": "probe:read", "description": "See probe", "groups": ["viewers", "ghosts"]}],
}


def probe_manifest(entries: Optional[list[dict[str, Any]]] = None, setup: Optional[dict[str, Any]] = None, **more: Any) -> dict[str, Any]:
    return {"config": {"entries": SETUP_ENTRIES if entries is None else entries}, **({"setup": setup} if setup is not None else {}), **more}


def make_probe_wheel(
    version: str = PROBE_VERSION, *, manifest: Optional[dict[str, Any]] = None, code: str = SETUP_CODE, name: str = PROBE_NAME,
    package: str = PROBE_PACKAGE, manifest_bytes: Optional[bytes] = None,
) -> bytes:
    """A wheel of a plugin whose import package ships ``qodalis.json`` (``manifest``; raw ``manifest_bytes`` for a broken one)."""
    import io
    import zipfile

    module = package.replace("-", "_")
    info = f"{module}-{version}.dist-info"
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as z:
        z.writestr(f"{module}/__init__.py", "")
        z.writestr(f"{module}/plugin.py", code)
        names = [f"{module}/__init__.py", f"{module}/plugin.py"]
        if manifest_bytes is not None or manifest is not None:
            z.writestr(f"{module}/qodalis.json", manifest_bytes if manifest_bytes is not None else json.dumps(manifest))
            names.append(f"{module}/qodalis.json")
        z.writestr(f"{info}/METADATA", f"Metadata-Version: 2.1\nName: {package}\nVersion: {version}\nSummary: A probe\n")
        z.writestr(f"{info}/entry_points.txt", f"[qodalis_server.plugins]\n{name} = {module}.plugin:create_plugin\n")
        z.writestr(f"{info}/WHEEL", "Wheel-Version: 1.0\nGenerator: tests\nRoot-Is-Purelib: true\nTag: py3-none-any\n")
        names += [f"{info}/METADATA", f"{info}/entry_points.txt", f"{info}/WHEEL", f"{info}/RECORD"]
        z.writestr(f"{info}/RECORD", "\n".join(f"{n},," for n in names) + "\n")
    return out.getvalue()
