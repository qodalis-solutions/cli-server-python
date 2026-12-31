"""The class of every tool of a server with all the plugins that load here: the table in the vectors file (``toolClasses``), which the three servers
share.  The classes come from ``QdTools.classify``, the same call the assistant's approval rules use.  Ported from the Node ``tool-classes.test.ts``.

The Python server is compared on the tools it registers: a tool the vectors have and Python has not (none now) and the ten parent commands that do real work on their own (see ``PYTHON_ONLY``) are listed by the last test, never hidden."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Iterator

import pytest
from fastapi.testclient import TestClient

from qodalis_server.tools import QD_TOOLS_SERVICE

from .tool_classes_helpers import ADMINISTRATOR, full_server

VECTORS = Path(__file__).parent / "fixtures" / "2026-12-30-ai-assistant-vectors.json"
EXPECTED: dict[str, str] = json.loads(VECTORS.read_text(encoding="utf-8"))["toolClasses"]

#: Tools of the vectors that the Python server does not have: none since the admin plugin's ``plugins_*`` tools were ported.
NODE_ONLY: set[str] = set()
#: Tools only Python has: parent commands that do real work when called without a sub-command (they list something), so they stay tools of their own
#: (Node has no such tool).  Their class is the one of their mark: ``read`` where every sub-command reads, else ``change``.
PYTHON_ONLY = {
    "cache": "read", "site": "change", "events": "change", "flows": "change", "jobs": "change", "jobs_definitions": "change", "messaging": "change",
    "messaging_suppress": "change", "messaging_templates": "read", "notifications": "change", "reports": "change",
}


@pytest.fixture(scope="module")
def server() -> Iterator[Any]:
    result = full_server()
    with TestClient(result.app):
        yield result


@pytest.fixture(scope="module")
async def classes(server: Any) -> dict[str, str]:
    tools = server.builder.plugin_services.get(QD_TOOLS_SERVICE)
    names = sorted(t.name for t in await tools.list(ADMINISTRATOR))
    return {name: await tools.classify(ADMINISTRATOR, name, {}) for name in names}


def walk(processor: Any, path: list[str]) -> list[str]:
    bad = [" ".join(path)] if processor.read_only is False or processor.destructive is False or (processor.read_only and processor.destructive) else []
    for child in processor.processors or []:
        bad += walk(child, [*path, child.command])
    return bad


def test_no_command_opts_out_of_its_parent_mark_and_none_has_both_marks(server: Any) -> None:
    assert [bad for root in server.registry.processors for bad in walk(root, [root.command])] == []


async def test_flows_import_is_classed_by_its_overwrite_argument(server: Any) -> None:
    tools = server.builder.plugin_services.get(QD_TOOLS_SERVICE)
    if await tools.get(ADMINISTRATOR, "flows_import") is None:  # pragma: no cover - the flows plugin is part of the server
        pytest.skip("no flows_import")
    assert await tools.classify(ADMINISTRATOR, "flows_import", {"yaml": "x"}) == "change"
    assert await tools.classify(ADMINISTRATOR, "flows_import", {"yaml": "x", "overwrite": False}) == "change"
    assert await tools.classify(ADMINISTRATOR, "flows_import", {"yaml": "x", "overwrite": True}) == "destructive"


async def test_site_tools_exist_and_what_makes_a_site_public_or_runs_visitor_code_is_destructive(classes: dict[str, str]) -> None:
    for name in ("site_sites_list", "site_pages_list", "site_page_get", "site_blocks_catalog", "site_themes_list"):
        assert classes[name] == "read", name
    for name in ("site_page_create", "site_page_update", "site_theme_apply", "site_maintenance_set"):
        assert classes[name] == "change", name
    for name in ("site_publish", "site_script_set", "site_scripts_add", "site_pages_publish", "site_versions_activate", "site_sites_rm", "site_pages_rm"):
        assert classes[name] == "destructive", name


async def test_fs_move_and_fs_copy_are_classed_by_overwrite(server: Any) -> None:
    tools = server.builder.plugin_services.get(QD_TOOLS_SERVICE)
    for name in ("fs_move", "fs_copy"):
        assert await tools.classify(ADMINISTRATOR, name, {"from": ["/a"], "to": "/b"}) == "change", name
        assert await tools.classify(ADMINISTRATOR, name, {"from": ["/a"], "to": "/b", "overwrite": False}) == "change", name
        assert await tools.classify(ADMINISTRATOR, name, {"from": ["/a"], "to": "/b", "overwrite": True}) == "destructive", name
    assert await tools.classify(ADMINISTRATOR, "fs_rename", {"path": "/a", "name": "b"}) == "change"


async def test_a_person_on_the_site_page_gets_the_site_tools_listed_up_front(server: Any) -> None:
    from qodalis_server_ai.tool_list import MAX_LISTED_TOOLS, select_tools

    tools = server.builder.plugin_services.get(QD_TOOLS_SERVICE)
    visible = [{"name": t.name, "description": t.description, "inputSchema": t.input_schema, "provider": t.provider} for t in await tools.list(ADMINISTRATOR)]
    assert len(visible) > MAX_LISTED_TOOLS
    names = [t["name"] for t in select_tools(visible=visible, builtin=[], page_plugin="site", loaded=[])]
    site_tools = [t["name"] for t in visible if t["provider"] == "site"]
    assert len(site_tools) > 10 and "site_publish" in site_tools
    assert sorted(set(names)) == sorted({*site_tools, "server_info"})
    # another page does not pull them in
    assert not any(t["name"].startswith("site_") for t in select_tools(visible=visible, builtin=[], page_plugin="flows", loaded=[]))


async def test_keeps_every_effect_out_of_read(classes: dict[str, str]) -> None:
    for name in ("http_get", "http_post", "secrets_mount-test", "messaging_send", "fs_write", "events_types"):
        assert classes[name] != "read", name


async def test_every_tool_python_has_is_classed_as_in_the_vectors_file(classes: dict[str, str]) -> None:
    shared = {name: cls for name, cls in classes.items() if name in EXPECTED}
    assert len(shared) > 380
    assert shared == {name: EXPECTED[name] for name in shared}


async def test_the_tools_python_lacks_and_the_ones_only_python_has_are_the_known_ones(classes: dict[str, str]) -> None:
    assert sorted(set(EXPECTED) - set(classes)) == sorted(NODE_ONLY)
    assert sorted(set(classes) - set(EXPECTED)) == sorted(PYTHON_ONLY)
    assert {name: classes[name] for name in PYTHON_ONLY} == PYTHON_ONLY


def test_no_command_reads_where_the_vectors_say_it_changes_even_when_a_dedicated_tool_hides_it(server: Any) -> None:
    """A command tool shadowed by a tool of the same name (``content_sources_fetch``) is still offered when the endpoint's read-only mode filters
    the dedicated one out: its effective mark must never say ``read`` for what the vectors call ``change`` or ``destructive`` (a shadowed command unmarked is ``change``: hidden by the read-only mode, never wrongly offered)."""
    from qodalis_server.mcp.commands import command_tool_name, takes_value

    bad: list[str] = []

    def walk(processor: Any, path: list[str], inherited: str) -> None:
        path = [*path, processor.command]
        effective = "destructive" if processor.destructive else "read" if processor.read_only else inherited
        if not processor.processors or processor.parameters or takes_value(processor):
            expected = EXPECTED.get(command_tool_name(path))
            if expected is not None and effective == "read" and expected != "read":
                bad.append(f"{' '.join(path)}: {effective} < {expected}")
        for child in processor.processors or []:
            walk(child, path, effective)

    for root in server.registry.processors:
        walk(root, [], "change")
    assert bad == []


async def test_the_descriptions_that_steer_a_model(server: Any) -> None:
    tools = server.builder.plugin_services.get(QD_TOOLS_SERVICE)
    described = {t.name: t.description for t in await tools.list(ADMINISTRATOR)}
    assert described["flows_import"].startswith("Creates flows from YAML text (the usual way to create a flow): imports them as drafts, all or none")
    assert described["flows_action_save"].startswith("A custom action is a reusable step, not a flow (to create a flow use flows_import). ")
    assert described["plugins_installed"].endswith("The plugins built into this server's code are not listed here: server_info names every loaded plugin.")
    assert described["reports_create"].endswith("Read the guide topic reports and the columns of the data source (data tools) before you write the definition.")
    assert described["flows_save_draft"].startswith("Creates a flow")
    assert described["server_info"] == "Server version, capabilities, enabled features, loaded plugins and registered command names"
