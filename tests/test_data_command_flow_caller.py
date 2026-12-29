"""The ``data`` command run by a step of a flow: it runs as the step's identity (the permissions the flow was given, never the
ones of whoever saved it), and it stays out of the MCP command tools through ``expose_to_mcp``."""

from __future__ import annotations

import json
import sqlite3
from dataclasses import replace
from pathlib import Path
from typing import Any

from .data_explorer_fakes import opts

from qodalis_server import QdServerOptions, create_qd_server
from qodalis_server_data_explorer import plugin as data_explorer_entry
from qodalis_server_data_explorer.data_command import DataCommandProcessor
from qodalis_server_data_explorer_sql import SqlDataExplorerProvider
from qodalis_server_abstractions import COMMANDS_EXECUTOR_SERVICE, QdCaller, mark_flow_caller


def _server(tmp_path: Path) -> tuple[Any, Any, SqlDataExplorerProvider]:
    file = str(tmp_path / "flow.db")
    db = sqlite3.connect(file)
    db.executescript("CREATE TABLE notes (id INTEGER PRIMARY KEY, body TEXT); INSERT INTO notes (body) VALUES ('a'), ('b');")
    db.commit()
    db.close()
    provider = SqlDataExplorerProvider(file)

    def configure(b: Any) -> None:
        b.add_plugin(data_explorer_entry, {"savedQueries": "memory"})
        b.add_data_explorer_provider(provider, opts(name="lite", description="SQLite", dialect="sqlite"))

    cli = create_qd_server(QdServerOptions(configure=configure, data_dir=str(tmp_path / "data")))
    return cli, cli.builder.plugin_services.get(COMMANDS_EXECUTOR_SERVICE), provider


def _step(permissions: list[str]) -> QdCaller:
    return mark_flow_caller(QdCaller(user_id="nightly", user_name="nightly", permissions=permissions,
                                      flow={"id": "f1", "name": "nightly", "runId": "r1", "hops": 1}))


async def test_a_flow_step_runs_the_data_command_with_the_permissions_of_the_flow(tmp_path: Path) -> None:
    cli, executor, provider = _server(tmp_path)
    try:
        allowed = await executor.execute("data query lite select count(*) as n from notes --json", _step(["commands:execute", "data:query"]))
        assert allowed.exit_code == 0, executor.text(allowed)
        assert json.loads(executor.text(allowed))["rows"][0] in ([2], [{"n": 2}], {"n": 2})

        # The flow has no data:query: the command is refused before it runs, and so is a copy of the step's identity (an ordinary account)
        denied = await executor.execute("data sources", _step(["commands:execute"]))
        assert denied.exit_code == 1 and "data:query" in executor.text(denied)
        copy = replace(_step(["commands:execute"]))
        assert (await executor.execute("data sources", copy)).exit_code == 1
    finally:
        provider.dispose()


async def test_a_write_from_a_flow_step_is_not_run_by_the_first_call(tmp_path: Path) -> None:
    cli, executor, provider = _server(tmp_path)
    try:
        step = _step(["commands:execute", "data:query"])
        res = await executor.execute("data query lite delete from notes --json", step)
        assert res.exit_code in (1, 2), executor.text(res)  # a read-only source or a confirmation: never run
        check = await executor.execute("data query lite select count(*) as n from notes --json", step)
        assert json.loads(executor.text(check))["rows"][0] in ([2], [{"n": 2}], {"n": 2})
    finally:
        provider.dispose()


async def test_the_data_command_is_not_offered_as_an_mcp_command_tool(tmp_path: Path) -> None:
    cli, _executor, provider = _server(tmp_path)
    try:
        root = next(p for p in cli.registry.processors if p.command == "data")
        assert isinstance(root, DataCommandProcessor) and root.expose_to_mcp is False
        assert not hasattr(root, "served_by_mcp_tools")
    finally:
        provider.dispose()
