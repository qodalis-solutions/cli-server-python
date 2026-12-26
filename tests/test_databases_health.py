"""Each database is in the health list from the start (``databases:<name>``): unknown until a session opened, failing when opening one failed (contract 37)."""

from __future__ import annotations

import sqlite3
from contextlib import asynccontextmanager

import pytest

from qodalis_cli import create_cli_server
from qodalis_cli_databases import CliDatabasesBuilder, CliMigrationDatabaseOptions, sqlite_connection


def _entry(cli, name: str = "main"):
    return next((s for s in cli.service_health.state() if s["id"] == f"databases:{name}"), None)


def _mount(connection):
    cli = create_cli_server()
    plugin = CliDatabasesBuilder().add_database("main", CliMigrationDatabaseOptions(connection)).build()
    cli.mount_plugin(plugin)
    return cli, plugin


async def test_the_database_is_listed_at_start_as_unknown_and_ok_after_its_first_session():
    cli, plugin = _mount(sqlite_connection(sqlite3.connect(":memory:", check_same_thread=False)))
    entry = _entry(cli)
    assert (entry["name"], entry["description"], entry["state"]) == ("Database: main", "SQLite", "unknown")
    await plugin.databases.overview()
    assert _entry(cli)["state"] == "ok"


async def test_a_connection_that_cannot_be_opened_fails_the_entry_a_query_that_fails_inside_a_session_does_not_and_the_next_session_restores_it():
    real = sqlite_connection(sqlite3.connect(":memory:", check_same_thread=False))
    down = [True]

    class Flaky:
        dialect = "sqlite"

        @asynccontextmanager
        async def session(self):
            if down[0]:
                raise ConnectionError("connection refused")
            async with real.session() as db:
                yield db

    cli, plugin = _mount(Flaky())
    connection = plugin.databases.database("main").options.connection
    with pytest.raises(ConnectionError):
        async with connection.session():
            pass
    entry = _entry(cli)
    assert (entry["state"], entry["lastError"]) == ("failing", "connection refused")
    assert "service:databases:main" in [i["id"] for i in (await cli.attention.get())["items"]]
    down[0] = False
    async with connection.session():
        pass
    assert _entry(cli)["state"] == "ok"
    with pytest.raises(ValueError):
        async with connection.session():
            raise ValueError("syntax error")
    assert _entry(cli)["state"] == "ok"


def test_the_entry_leaves_the_list_when_the_plugin_stops():
    cli, plugin = _mount(sqlite_connection(sqlite3.connect(":memory:", check_same_thread=False)))
    assert _entry(cli) is not None
    plugin.dispose()
    assert _entry(cli) is None
