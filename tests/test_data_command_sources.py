"""``data sources list|types|add|set|rm`` through the real execute route, on a protected server: the sources admin API as commands (``data:admin`` is checked).

Ported from cli-server-node ``src/__tests__/data-command-sources.test.ts``."""

from __future__ import annotations

import json
from typing import Any

import pytest
from fastapi.testclient import TestClient

from qodalis_cli import CliServerOptions, create_cli_server
from qodalis_cli_data_explorer import plugin as data_explorer_entry

from .command_helpers import V1, add_users, protect, run_command
from .data_explorer_sources_helpers import make_sqlite, stop_server
from .test_data_explorer_sources_api import sqlite_type


@pytest.fixture
def rig(tmp_path):
    folder = str(tmp_path)
    file = make_sqlite(folder)

    def configure(b: Any) -> None:
        b.add_plugin(data_explorer_entry, {})
        b.add_data_explorer_source_type(sqlite_type())

    cli = create_cli_server(CliServerOptions(data_dir=folder, configure=configure))
    protect(cli)
    with TestClient(cli.app) as client:
        tokens = add_users(client, {"querier": ["commands:execute", "data:query"], "admin": ["commands:execute", "data:query", "data:admin"]})
        root = {"Authorization": f"Bearer {tokens['root']}"}
        assert client.post(f"{V1}/connections", headers=root, json={"name": "app", "type": "sqlite", "settings": {"file": file}}).status_code == 201

        def run(line: str, who: str = "admin") -> Any:
            return run_command(client, cli, line, tokens[who])

        yield run
    stop_server(cli)


def test_add_list_set_query_and_rm_as_an_administrator(rig):
    added = rig("data sources add main --connection app --type sqlite --max-rows 50 --timeout 5000 --json")
    assert added.exit_code == 0, added.plain
    body = json.loads(added.text)
    for key, value in {"name": "main", "type": "sqlite", "connection": "app", "readOnly": True, "maxRows": 50, "timeoutMs": 5000, "state": "ready", "origin": "stored"}.items():
        assert body[key] == value, key

    listed = json.loads(rig("data sources list --json").text)
    assert listed["total"] == 1 and listed["items"][0]["name"] == "main"
    assert "main" in rig("data sources list").plain

    changed = rig("data sources set main --read-write --max-rows 10 --json")
    assert changed.exit_code == 0, changed.plain
    updated = json.loads(changed.text)
    assert (updated["readOnly"], updated["maxRows"], updated["timeoutMs"], updated["version"]) == (False, 10, 5000, 2)

    ran = rig('data query main "select count(*) as n from t" --json')
    assert ran.exit_code == 0, ran.plain
    assert "sqlite" in rig("data sources types").plain
    assert "main" in rig("data sources").plain

    removed = rig("data sources rm main --json")
    assert removed.exit_code == 0
    assert json.loads(removed.text) == {"deleted": True}
    assert rig("data sources rm main").exit_code == 1


def test_refuses_a_mistake_with_exit_1_or_2_and_names_the_field(rig):
    assert rig("data sources add main").exit_code == 2
    missing = rig("data sources add main --connection nope")
    assert missing.exit_code == 1
    assert "connection" in missing.plain.lower()
    assert rig("data sources add main --connection app --max-rows abc").exit_code == 2
    assert rig("data sources add main --connection app --nope 1").exit_code == 2
    assert rig("data sources add main --connection app").exit_code == 0
    assert rig("data sources add main --connection app").exit_code == 1


def test_needs_data_admin_to_change_anything_data_query_lists_the_sources_it_may_use(rig):
    rig("data sources add main --connection app")
    for line in ("data sources add x --connection app", "data sources set main --max-rows 3", "data sources rm main", "data sources types", "data sources list"):
        r = rig(line, "querier")
        assert r.exit_code == 1, line
        assert "data:admin" in r.plain, line
    own = rig("data sources", "querier")
    assert own.exit_code == 0
    assert "main" in own.plain
