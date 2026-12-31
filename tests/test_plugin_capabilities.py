"""Capabilities a plugin declares (``QD_PLUGIN_CAPABILITIES``; Node: ``plugin-capabilities.test.ts``): read from the entry, recorded by the loader and shown in the plugins'
states and the installed list; the site plugin refuses the block pack of a loaded plugin that did not declare what it does (``site-blocks``, and ``visitor-scripts`` for a
pack with scripts), and does not check a plugin the loader did not load."""

from __future__ import annotations

import os
import sys
from typing import Any, Optional

import pytest
from fastapi import APIRouter
from fastapi.testclient import TestClient

from qodalis_server import QdServerOptions, create_qd_server
from qodalis_server_abstractions import (
    QD_PLUGIN_CAPABILITIES,
    QdPluginEntryInfo,
    is_plugin_capability,
    normalize_plugin_capabilities,
    normalize_plugin_dependencies,
    plugin_capability_fields,
)
from qodalis_server_site import plugin as site_entry
from qodalis_server_weather import plugin as weather_entry

from .server_plugin_helpers import forget_fixture_modules


@pytest.fixture(autouse=True)
def _clean_modules():
    forget_fixture_modules()
    yield
    forget_fixture_modules()


def pack(pack_id: str, js: bool) -> dict:
    return {
        "id": pack_id, "name": pack_id,
        "blocks": [{"type": f"{pack_id}:box", "name": "Box", "category": "content", "template": "blocks/box.html", "fields": [{"name": "title", "label": "Title", "type": "string"}]}],
        **({"js": ["js/box.js"]} if js else {}),
        "files": [{"path": "blocks/box.html", "content": '<div class="box">{{title}}</div>'}, *([{"path": "js/box.js", "content": "void 0;"}] if js else [])],
    }


class Registering:
    """A plugin that registers a block pack when the server mounts it (what the weather plugin does)."""

    def __init__(self, plugin_id: str, js: bool, outcome: dict) -> None:
        self.prefix = f"/api/v1/qd/{plugin_id}"
        self.router = APIRouter()
        self._id, self._js, self._outcome = plugin_id, js, outcome

    def on_mount(self, server: Any) -> None:
        services = server.builder.plugin_services
        blocks = services.get("site.blocks") if services.has("site.blocks") else None
        self._outcome["result"] = blocks.register(pack(self._id, self._js), self._id)


def entry_of(plugin_id: str, capabilities: Optional[list[str]], outcome: dict, js: bool) -> Any:
    def create_plugin(context: Any) -> Any:
        return Registering(plugin_id, js, outcome)

    create_plugin.plugin = QdPluginEntryInfo(id=plugin_id, package=f"acme-server-plugin-{plugin_id}", version="1.0.0", title=plugin_id, capabilities=capabilities)
    create_plugin.order = 80
    return create_plugin


def boot(tmp_path: Any, configure: Any) -> Any:
    files = os.path.join(str(tmp_path), "files")
    os.makedirs(files, exist_ok=True)
    from qodalis_server_filesystem.providers.os_provider import OsFileStorageProvider, OsProviderOptions

    def with_files(b: Any) -> None:
        b.set_file_storage_provider(OsFileStorageProvider(OsProviderOptions(allowed_paths=[os.path.realpath(files)])))
        configure(b)

    result = create_qd_server(QdServerOptions(data_dir=str(tmp_path / "data"), allow_anonymous_admin=True, configure=with_files))
    with TestClient(result.app):
        pass
    return result


def test_are_a_closed_documented_list_normalising_keeps_the_known_ones_sorted_and_the_record_fields_carry_them():
    assert sorted(QD_PLUGIN_CAPABILITIES) == ["outbound-http", "public-routes", "site-blocks", "visitor-scripts"]
    assert all(isinstance(text, str) and text for text in QD_PLUGIN_CAPABILITIES.values())
    assert is_plugin_capability("site-blocks") is True
    assert is_plugin_capability("root") is False
    assert is_plugin_capability(None) is False
    assert normalize_plugin_capabilities({"capabilities": ["visitor-scripts", "nope", "site-blocks", "site-blocks"]}, None) == ["site-blocks", "visitor-scripts"]
    # the entry's field wins over the package's (a later source wins), a dict and an object are both read
    assert normalize_plugin_capabilities({"capabilities": ["public-routes"]}, {"capabilities": ["site-blocks"]}) == ["site-blocks"]
    assert normalize_plugin_capabilities({"capabilities": ["public-routes"]}, QdPluginEntryInfo(id="a", package="b")) == ["public-routes"]
    assert normalize_plugin_capabilities({"capabilities": ["public-routes"]}, QdPluginEntryInfo(id="a", package="b", capabilities=["outbound-http"])) == ["outbound-http"]
    assert normalize_plugin_capabilities({}, None) == []
    assert normalize_plugin_capabilities({"capabilities": "site-blocks"}) == []
    assert plugin_capability_fields(["site-blocks"]) == {"capabilities": ["site-blocks"]}
    assert plugin_capability_fields([]) == {}
    # the dependency contract keeps its four fields
    assert sorted(normalize_plugin_dependencies({"capabilities": ["site-blocks"]})) == ["optional", "provides", "requires", "requiresCapability"]


def test_the_loader_records_what_the_weather_plugin_declares_and_its_block_pack_is_accepted(tmp_path):
    result = boot(tmp_path, lambda b: (b.add_plugin(site_entry), b.add_plugin(weather_entry)))
    states = {s.name: s for s in result.server_plugins.states()}
    assert states["weather"].status == "loaded"
    assert states["weather"].capabilities == ["outbound-http", "public-routes", "site-blocks", "visitor-scripts"]
    assert states["weather"].to_dict()["capabilities"] == ["outbound-http", "public-routes", "site-blocks", "visitor-scripts"]
    assert "capabilities" not in states["site"].to_dict()
    installed = next(p for p in result.builder.installed_plugins if p.plugin_id == "weather")
    assert installed.to_dict()["capabilities"] == ["outbound-http", "public-routes", "site-blocks", "visitor-scripts"]
    blocks = result.builder.plugin_services.get("site.blocks")
    assert blocks.has("weather") is True
    assert result.server_plugins.capabilities_of("weather") == ["outbound-http", "public-routes", "site-blocks", "visitor-scripts"]
    # a plugin the loader did not load is not known to it
    assert result.server_plugins.capabilities_of("elsewhere") is None


def test_a_loaded_plugin_whose_pack_has_scripts_but_did_not_declare_visitor_scripts_is_refused_naming_it_without_scripts_site_blocks_is_enough(tmp_path):
    no_scripts: dict = {}
    no_blocks: dict = {}
    nothing: dict = {}
    ok: dict = {}
    result = boot(tmp_path, lambda b: (
        b.add_plugin(site_entry),
        b.add_plugin(entry_of("shopa", ["site-blocks"], no_scripts, True)),
        b.add_plugin(entry_of("shopb", [], no_blocks, False)),
        b.add_plugin(entry_of("shopc", ["site-blocks"], ok, False)),
        b.add_plugin(entry_of("shopd", None, nothing, True)),
    ))
    assert no_scripts["result"]["ok"] is False
    error = no_scripts["result"]["errors"][0]
    assert error["code"] == "capability_missing" and "visitor-scripts" in error["message"] and "site-blocks" not in error["message"]
    assert no_blocks["result"]["errors"][0]["code"] == "capability_missing" and "site-blocks" in no_blocks["result"]["errors"][0]["message"]
    # no declaration at all: both are missing
    both = nothing["result"]["errors"][0]
    assert both["code"] == "capability_missing" and "visitor-scripts, site-blocks" in both["message"]
    assert ok["result"]["ok"] is True
    blocks = result.builder.plugin_services.get("site.blocks")
    assert [blocks.has("shopa"), blocks.has("shopb"), blocks.has("shopc"), blocks.has("shopd")] == [False, False, True, False]


def test_a_plugin_the_loader_did_not_load_is_not_checked_the_hosts_own_code_may_register_any_pack(tmp_path):
    result = boot(tmp_path, lambda b: b.add_plugin(site_entry))
    blocks = result.builder.plugin_services.get("site.blocks")
    assert blocks.register(pack("hostcode", True), "hostcode")["ok"] is True
    assert blocks.register(pack("hostother", False))["ok"] is True


def test_the_scaffold_of_the_loader_state_survives_a_restart_without_the_field_for_a_plugin_that_declares_none(tmp_path):
    outcome: dict = {}
    result = boot(tmp_path, lambda b: (b.add_plugin(site_entry), b.add_plugin(entry_of("plainx", None, outcome, False))))
    state = next(s for s in result.server_plugins.states() if s.name == "plainx")
    assert state.capabilities is None and "capabilities" not in state.to_dict()


def test_a_plugin_that_declares_none_has_no_capabilities_field_in_its_state(tmp_path):
    outcome: dict = {}
    result = boot(tmp_path, lambda b: (b.add_plugin(site_entry), b.add_plugin(entry_of("plainx", None, outcome, False))))
    state = next(s for s in result.server_plugins.states() if s.name == "plainx")
    assert state.capabilities is None and "capabilities" not in state.to_dict()
