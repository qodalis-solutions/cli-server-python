"""The class of every tool of a server with all the plugins that load here: the table in the vectors file (``toolClasses``), which the three servers
share.  The classes come from ``QdTools.classify``, the same call the assistant's approval rules use.  Ported from the Node ``tool-classes.test.ts``.

The Python server is compared on the tools it registers: a tool the vectors have and Python has not (``plugins_*``: the plugin tools of the admin plugin,
not ported yet) and a tool Python has and the vectors have not (see ``PYTHON_ONLY``) are listed by the last test, never hidden."""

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

#: Tools of the vectors that the Python server does not have yet: their task is not ported (the admin plugin's ``plugins_*`` tools).
NODE_ONLY = {
    "plugins_info", "plugins_install", "plugins_installed", "plugins_plan", "plugins_remove", "plugins_search",
    "plugins_settings_get", "plugins_settings_set", "plugins_update",
}
#: Tools only Python has: a command with a value that has sub-commands is a tool here (``value_required`` is ``False``, an optional value), a menu on Node.
PYTHON_ONLY = {
    "cache", "content", "content_articles", "content_comments", "content_sources", "events", "flows", "jobs", "jobs_definitions", "messaging",
    "messaging_suppress", "messaging_templates", "notifications", "reports", "reports_blocks", "reports_datasets", "reports_params", "reports_schedule",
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


async def test_keeps_every_effect_out_of_read(classes: dict[str, str]) -> None:
    for name in ("http_get", "http_post", "secrets_mount-test", "messaging_send", "fs_write", "events_types"):
        assert classes[name] != "read", name


async def test_every_tool_python_has_is_classed_as_in_the_vectors_file(classes: dict[str, str]) -> None:
    shared = {name: cls for name, cls in classes.items() if name in EXPECTED}
    assert len(shared) > 380
    assert shared == {name: EXPECTED[name] for name in shared}


async def test_the_tools_python_lacks_and_the_ones_only_python_has_are_the_known_ones(classes: dict[str, str]) -> None:
    assert sorted(set(EXPECTED) - set(classes)) == sorted(NODE_ONLY | {"shell_read", "shell_run", "shell_start", "shell_stop"} - set(classes))
    assert sorted(set(classes) - set(EXPECTED)) == sorted(PYTHON_ONLY)
