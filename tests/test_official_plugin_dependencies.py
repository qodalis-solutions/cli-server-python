"""The official plugins' dependency declarations: the load order of today's official set is the order before
dependencies existed (by ``order``, code first, then as added), whatever order they are added in; nothing is blocked
when all of them are there; the data explorer sources, public-api and portal only declare optional plugins."""

from __future__ import annotations

import importlib
import importlib.util
import os
import sys
import tomllib
from typing import Any

import pytest

from qodalis_server_abstractions import (
    QD_PLUGIN_LOAD_ORDER,
    QdPluginEntryInfo,
    resolve_plugin_dependencies,
    satisfies_plugin_version_range,
)

PLUGINS = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "plugins")


def official_set() -> list[dict[str, Any]]:
    """Every official plugin with an entry: its id, order, version and declarations."""
    nodes: list[dict[str, Any]] = []
    for name in sorted(os.listdir(PLUGINS)):
        pyproject = os.path.join(PLUGINS, name, "pyproject.toml")
        if not os.path.isfile(pyproject):
            continue
        with open(pyproject, "rb") as f:
            project = tomllib.load(f)["project"]
        entries = project.get("entry-points", {}).get("qodalis_server.plugins")
        if not entries:
            continue
        target = next(iter(entries.values()))
        module = import_entry(name, target.split(":")[0])
        info = getattr(module, "plugin", None)
        if not isinstance(info, QdPluginEntryInfo):
            continue
        order = getattr(module, "order", QD_PLUGIN_LOAD_ORDER.DEFAULT)
        nodes.append({
            "id": info.id, "version": project["version"], "order": order, "source": "code",
            "requires": info.requires, "optional": info.optional, "requiresCapability": info.requires_capability,
            "provides": info.provides,
        })
    return nodes


def import_entry(plugin_dir: str, module_name: str) -> Any:
    """A plugin's entry module: installed, or (a plugin this environment did not install, as in CI, or whose driver
    is missing) its entry file loaded on its own: an entry imports only the abstractions at module level."""
    try:
        return importlib.import_module(module_name)
    except ModuleNotFoundError:
        pass
    # Not installed: from the plugin's folder, when the package imports without its driver
    for root in (os.path.join(PLUGINS, plugin_dir), os.path.join(PLUGINS, plugin_dir, "src")):
        if os.path.isdir(os.path.join(root, module_name.split(".")[0])):
            sys.path.insert(0, root)
            try:
                return importlib.import_module(module_name)
            except ModuleNotFoundError:
                for loaded in [m for m in sys.modules if m.split(".")[0] == module_name.split(".")[0]]:
                    del sys.modules[loaded]
            finally:
                sys.path.remove(root)
    relative = os.path.join(*module_name.split(".")) + ".py"
    for root in (os.path.join(PLUGINS, plugin_dir), os.path.join(PLUGINS, plugin_dir, "src")):
        path = os.path.join(root, relative)
        if os.path.isfile(path):
            spec = importlib.util.spec_from_file_location(f"_official_entry_{plugin_dir.replace('-', '_')}", path)
            assert spec and spec.loader
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
            return module
    raise ModuleNotFoundError(module_name)


def legacy(nodes: list[dict[str, Any]]) -> list[str]:
    """The order before dependencies: by ``order``, stable."""
    return [n["id"] for n in sorted(nodes, key=lambda n: n["order"])]


def test_declare_only_what_was_verified_in_their_code():
    declared = {
        n["id"]: {k: n[k] for k in ("requires", "optional") if n[k]}
        for n in official_set()
        if n["requires"] or n["optional"] or n["requiresCapability"] or n["provides"]
    }
    source = {"optional": {"data-explorer": "*"}}
    ai_provider = {"requires": {"ai": "*"}}
    assert declared == {
        "ai": {"optional": {"databases": "*", "users": "*"}},
        "ai-anthropic": ai_provider,
        "ai-ollama": ai_provider,
        "ai-openai": ai_provider,
        "content": {"optional": {"databases": "*"}},
        "site": {"optional": {"databases": "*", "jobs": "*", "filesystem": "*"}},
        "data-explorer-elasticsearch": source,
        "data-explorer-mongo": source,
        "data-explorer-mssql": source,
        "data-explorer-mysql": source,
        "data-explorer-postgres": source,
        "data-explorer-redis": source,
        "identity": {"requires": {"users": "*"}},
        "jobs": {"optional": {"databases": "*"}},
        "identity-github": {"requires": {"identity": "*"}},
        "messaging": {"optional": {"databases": "*"}},
        "data-explorer-sql": source,
        "events-database": {"optional": {"databases": "*"}},
        "events-rabbitmq": {"optional": {"databases": "*"}},
        "flows": {"optional": {"databases": "*", "jobs": "*", "messaging": "*"}},
        "portal": {"optional": {"docs": "*", "public-api": "*"}},
        "public-api": {"optional": {"users": "*"}},
        "reports": {"optional": {"data-explorer": "*", "jobs": "*", "messaging": "*"}},
        "reports-pdf": {"requires": {"reports": "*"}},
        "reports-xlsx": {"requires": {"reports": "*"}},
        "tasks": {"requires": {"databases": "*", "users": "*"}, "optional": {"jobs": "*"}},
        "weather": {"optional": {"site": "*"}},
    }


@pytest.mark.parametrize("reverse", [False, True], ids=["as listed", "reversed"])
def test_load_in_the_same_order_as_before_in_any_order_added_nothing_blocked(reverse):
    nodes = official_set()
    if reverse:
        nodes.reverse()
    assert len(nodes) > 15
    resolution = resolve_plugin_dependencies(nodes)
    assert resolution.blocked == {}
    assert resolution.order == legacy(nodes)
    # The thresholds (CONFIG_STORE) see the same orders
    for n in nodes:
        assert resolution.effective_order[n["id"]] == n["order"], n["id"]


def test_at_the_repository_version_every_declared_range_accepts_every_official_plugin_and_none_is_incompatible():
    nodes = official_set()
    with open(os.path.join(os.path.dirname(PLUGINS), "pyproject.toml"), "rb") as f:
        root_version = tomllib.load(f)["project"]["version"]
    assert root_version == "3.6.1"
    for n in nodes:
        assert n["version"] == root_version, n["id"]

    def text(r: Any) -> str:
        value = r if isinstance(r, str) else (r.get("range") if isinstance(r, dict) else getattr(r, "range", None))
        return (value or "*").removeprefix("before:")

    ranges = [
        (f"{n['id']} -> {dep}", text(r))
        for n in nodes
        for group in (n["requires"], n["optional"])
        for dep, r in (group or {}).items()
    ]
    assert len(ranges) > 15
    for label, range_ in ranges:
        assert satisfies_plugin_version_range(root_version, range_), f"{label}: {range_}"
    resolution = resolve_plugin_dependencies(nodes)
    incompatible = [d for deps in resolution.blocked.values() for d in deps if d.get("status") == "incompatible"]
    assert incompatible == []
    assert resolution.blocked == {}


def test_the_official_set_loads_in_the_same_order_without_the_optional_plugins():
    # (the identity and tasks plugins require the users plugin: they go with it)
    nodes = [n for n in official_set() if n["id"] not in ("data-explorer", "users", "docs", "public-api", "identity", "identity-github", "tasks")]
    resolution = resolve_plugin_dependencies(nodes)
    assert resolution.blocked == {}
    assert resolution.order == legacy(nodes)
