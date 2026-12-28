"""Commands that manage sources, connections and secrets follow the anonymous-admin rule of their routes: on a server with no sign-in, an anonymous caller is
refused ``data sources add|set|rm``, ``connections add|set|rm|default|test`` and ``secrets set|rm|reveal|rekey|migrate`` unless the host allows anonymous
administration (``allow_anonymous_admin``), with the message the route gives; the reading commands follow the rule of their routes (``connections`` and
``secrets`` reads are free, the sources routes all need ``data:admin``)."""

from __future__ import annotations

import os
from contextlib import contextmanager
from typing import Any, Iterator

import pytest
from fastapi.testclient import TestClient

from qodalis_cli import CliServerOptions, create_cli_server
from qodalis_cli_data_explorer import plugin as data_explorer_entry
from qodalis_cli_server_abstractions.connections import CliConnectionInput

from .command_helpers import V1, run_command
from .data_explorer_sources_helpers import make_sqlite, stop_server
from .test_data_explorer_sources_api import sqlite_type

DE = "/api/qcli/data-explorer"


@contextmanager
def anonymous_server(tmp_path: Any, allowed: bool) -> Iterator[tuple[Any, TestClient, Any]]:
    """A server with no sign-in: ``allowed`` is the host's ``allow_anonymous_admin``.  ``run(line)`` is a command line sent without a token."""
    folder = str(tmp_path)
    file = make_sqlite(folder)

    def configure(b: Any) -> None:
        b.add_plugin(data_explorer_entry, {})
        b.add_data_explorer_source_type(sqlite_type())

    cli = create_cli_server(CliServerOptions(data_dir=folder, allow_anonymous_admin=allowed, configure=configure, secrets={"key": bytes([9]) * 32}))
    with TestClient(cli.app) as client:
        # what the commands manage exists already (made through the services, which have no caller)
        client.portal.call(cli.builder.connections.create, CliConnectionInput(name="app", type="sqlite", settings={"file": file}))
        client.portal.call(cli.builder.secrets.set, "api-key", "value-1")
        try:
            yield cli, client, lambda line: run_command(client, cli, line)
        finally:
            stop_server(cli)


def refusal_of(client: TestClient, method: str, url: str, body: Any = None) -> str:
    """What the route says to the same anonymous caller."""
    res = client.request(method, url, **({"json": body} if body is not None else {}))
    assert res.status_code == 403, (url, res.status_code, res.text)
    return res.json()["error"]


# What manages things: (command line, the permission its route needs, the route that refuses the same caller)
MANAGING = [
    ("connections add other --type sqlite --set file=o.db", "connections:write", ("POST", f"{V1}/connections", {"name": "x", "type": "sqlite", "settings": {"file": "x.db"}})),
    ("connections set app --set file=n.db", "connections:write", ("PUT", f"{V1}/connections/app", {"settings": {"file": "n.db"}, "expectedVersion": 1})),
    ("connections rm app", "connections:write", ("DELETE", f"{V1}/connections/app", None)),
    ("connections default app", "connections:write", ("PUT", f"{V1}/connections/app/default", None)),
    ("connections test app", "connections:write", ("POST", f"{V1}/connections/app/test", None)),
    ("secrets set new-one --value v", "secrets:write", ("PUT", f"{V1}/secrets/new-one", {"value": "v"})),
    ("secrets rm api-key", "secrets:write", ("DELETE", f"{V1}/secrets/api-key", None)),
    ("secrets reveal api-key --reason because", "secrets:reveal", ("POST", f"{V1}/secrets/api-key/reveal", {"reason": "because"})),
    ("secrets rekey", "secrets:admin", ("POST", f"{V1}/secrets/rekey", None)),
    ("secrets migrate", "secrets:admin", ("POST", f"{V1}/secrets/migrate", None)),
    ("data sources add main --connection app --type sqlite", "data:admin", ("POST", f"{DE}/admin/sources", {"name": "main", "connection": "app", "type": "sqlite"})),
    ("data sources set main --max-rows 10", "data:admin", ("PUT", f"{DE}/admin/sources/main", {"maxRows": 10, "expectedVersion": 1})),
    ("data sources rm main", "data:admin", ("DELETE", f"{DE}/admin/sources/main", None)),
]


@pytest.mark.parametrize("line,permission,route", MANAGING, ids=[m[0] for m in MANAGING])
def test_a_managing_command_is_refused_to_an_anonymous_caller_with_the_message_of_its_route(tmp_path, line, permission, route):
    with anonymous_server(tmp_path, allowed=False) as (cli, client, run):
        said = refusal_of(client, route[0], route[1], route[2])
        assert permission in said
        done = run(line)
        assert done.exit_code == 1, done.plain
        assert said.split(": ", 1)[-1] in done.plain or said in done.plain, (said, done.plain)
        assert "value-1" not in done.plain


def test_nothing_changed_after_the_refusals(tmp_path):
    with anonymous_server(tmp_path, allowed=False) as (cli, client, run):
        for line, _, _ in MANAGING:
            run(line)
        names = [c.name for c in cli.builder.connections.list()["items"]]
        assert names == ["app"]
        assert cli.builder.connections.get("app").settings["file"].endswith("app.db")
        assert cli.builder.secrets.get_sync("api-key") == "value-1"
        assert cli.builder.secrets.get_sync("new-one") is None
        assert client.get(f"{V1}/connections").status_code == 200


def test_the_reading_commands_follow_the_rule_of_their_routes(tmp_path):
    with anonymous_server(tmp_path, allowed=False) as (cli, client, run):
        # connections and secrets reads are free to an anonymous caller (their routes say so) ...
        for line in ("connections list", "connections show app", "connections types", "connections", "secrets list", "secrets status", "secrets"):
            assert run(line).exit_code == 0, line
        assert client.get(f"{V1}/connections").status_code == 200
        assert client.get(f"{V1}/secrets").status_code == 200
        # ... the sources routes all need data:admin, so their reading commands are refused with the route's message
        said = refusal_of(client, "GET", f"{DE}/admin/sources")
        for line in ("data sources list", "data sources types"):
            done = run(line)
            assert done.exit_code == 1 and said.split(": ", 1)[-1] in done.plain, (line, done.plain)


@pytest.mark.parametrize("line", [m[0] for m in MANAGING if not m[0].startswith(("connections rm", "secrets rm", "data sources rm", "data sources set", "secrets rekey"))])
def test_the_host_that_allows_anonymous_administration_runs_them(tmp_path, line):
    with anonymous_server(tmp_path, allowed=True) as (cli, client, run):
        if line.startswith("data sources set"):
            run("data sources add main --connection app --type sqlite")
        done = run(line)
        assert done.exit_code == 0, (line, done.plain)


def test_with_anonymous_administration_allowed_the_whole_cycle_works(tmp_path):
    with anonymous_server(tmp_path, allowed=True) as (cli, client, run):
        assert run("data sources add main --connection app --type sqlite").exit_code == 0
        assert run("data sources set main --max-rows 10").exit_code == 0
        assert run("data sources rm main").exit_code == 0
        assert run("connections add other --type sqlite --set file=o.db").exit_code == 0
        assert run("connections rm other").exit_code == 0
        assert run("secrets set new-one --value v").exit_code == 0
        assert "v" in run("secrets reveal new-one --reason because").plain
        assert run("secrets rm new-one").exit_code == 0
        assert run("secrets migrate").exit_code == 0
        assert run("secrets rekey").exit_code == 0
        assert os.path.exists(str(tmp_path))
