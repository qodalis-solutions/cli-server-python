"""The consumers of connections: the SQL consumers (``database`` is a ``connection`` setting of kind sql), cache-redis and events-rabbitmq (a new
``connection`` setting, then the environment variable, then the default), their upgrade from the old settings, and each plugin without the connections service.

Ported from cli-server-node ``src/__tests__/plugin-connections.test.ts``.  Node's users-postgres rows are not ported: Python has no users-postgres plugin."""

from __future__ import annotations

import json
import os
from types import SimpleNamespace
from typing import Any

import pytest

from qodalis_cli import CliServerOptions, create_cli_server
from qodalis_cli_cache_redis import plugin as cache_redis_entry
from qodalis_cli_content import plugin as content_entry
from qodalis_cli_data_explorer import plugin as data_explorer_entry
from qodalis_cli_databases import plugin as databases_entry
from qodalis_cli_events_database import plugin as events_database_entry
from qodalis_cli_events_rabbitmq import plugin as events_rabbitmq_entry
from qodalis_cli_flows import plugin as flows_entry
from qodalis_cli_jobs import plugin as jobs_entry
from qodalis_cli_messaging import plugin as messaging_entry
from qodalis_cli_reports import plugin as reports_entry
from qodalis_cli_server_abstractions import InMemoryConfigStore
from qodalis_cli_server_abstractions.config import CliConfigSectionDefinition, CliStoredConfigProvider
from qodalis_cli_tasks import plugin as tasks_entry
from qodalis_cli_users import plugin as users_entry

NOW = "2026-12-28T00:00:00.000Z"


class Log:
    def debug(self, *a: Any) -> None: ...
    def info(self, *a: Any) -> None: ...
    def warning(self, *a: Any) -> None: ...
    def error(self, *a: Any) -> None: ...


@pytest.fixture
def dir_(tmp_path, monkeypatch):
    monkeypatch.delenv("QCLI_CACHE_REDIS_URL", raising=False)
    monkeypatch.delenv("QCLI_RABBITMQ_URL", raising=False)
    monkeypatch.delenv("QCLI_CACHE_BACKEND", raising=False)
    return str(tmp_path)


@pytest.fixture
def servers():
    made: list[Any] = []
    yield made
    for cli in made:
        try:
            for conn in cli.builder.plugin_services.get("databases").sql_connections() if cli.builder.plugin_services.has("databases") else []:
                pass
            if cli.builder.plugin_services.has("databases"):
                cli.builder.plugin_services.get("databases").dispose()
        except Exception:  # noqa: BLE001
            pass
        if cli.builder.secrets is not None:
            cli.builder.secrets.stop()
        if cli.builder.connections is not None:
            cli.builder.connections.stop()


def file(dir_: str, name: str) -> str:
    return os.path.join(dir_, name)


def sqlite(dir_: str, name: str) -> dict[str, Any]:
    return {"name": name, "type": "sqlite", "kind": "sql", "settings": {"file": file(dir_, f"{name}.db")}, "secrets": {}, "version": 1, "createdAt": NOW, "updatedAt": NOW}


def plain(name: str, type_: str, settings: dict[str, Any]) -> dict[str, Any]:
    return {"name": name, "type": type_, "kind": "sql" if type_ == "postgres" else type_, "settings": settings, "secrets": {}, "version": 1, "createdAt": NOW, "updatedAt": NOW}


def seed(dir_: str, connections: dict[str, Any] | None = None, settings: dict[str, dict[str, Any]] | None = None) -> None:
    if connections is not None:
        with open(file(dir_, "connections.json"), "w", encoding="utf-8") as f:
            json.dump({"format": 1, "items": connections["items"], "defaults": connections.get("defaults", {}), "upgraded": connections.get("upgraded", [])}, f)
    if settings:
        with open(file(dir_, "plugin-settings.json"), "w", encoding="utf-8") as f:
            json.dump({id_: {"settings": {"values": values, "version": 1}} for id_, values in settings.items()}, f)


def stored_settings(dir_: str, id_: str) -> dict[str, Any]:
    with open(file(dir_, "plugin-settings.json"), encoding="utf-8") as f:
        return json.load(f).get(id_, {}).get("settings", {}).get("values", {})


async def boot(dir_: str, servers: list[Any], configure: Any, **extra: Any) -> Any:
    cli = create_cli_server(CliServerOptions(data_dir=dir_, allow_anonymous_admin=True, configure=configure, **extra))
    servers.append(cli)
    await cli.server_plugins.ready()
    return cli


def opened(cli: Any) -> list[str]:
    return [c.name for c in cli.builder.plugin_services.get("databases").sql_connections() if c.opened]


def status(cli: Any, name: str) -> str | None:
    return next((s.to_dict()["status"] for s in cli.server_plugins.states() if s.name == name), None)


# --- the SQL consumers ------------------------------------------------------------------------------------------------------------------------------

SQL = [
    # id, provider, entry, optional, what an empty setting meant, the plugins that come first
    ("content", "content", content_entry, True, "none", [databases_entry, jobs_entry]),
    ("messaging", "messaging", messaging_entry, True, "none", [databases_entry, jobs_entry]),
    ("jobs", "jobs-definitions", jobs_entry, True, "none", [databases_entry]),
    ("flows", "flows", flows_entry, True, "none", [databases_entry, jobs_entry]),
    ("reports", "reports", reports_entry, True, "none", [databases_entry, jobs_entry]),
    ("tasks", "tasks", tasks_entry, False, "main", [users_entry, databases_entry, jobs_entry]),
    ("events-database", "events-database", events_database_entry, False, "main", [databases_entry]),
]
IDS = [row[0] for row in SQL]


def sql_server(dir_, servers, row, seeded: dict[str, Any]):
    id_, provider, entry, _optional, _empty, before = row
    # The jobs plugin next to it would take the default connection too: it is kept out of the probe
    others = {"jobs-definitions": {"database": "none"}} if jobs_entry in before and id_ != "jobs" else {}
    seed(dir_, seeded.get("connections"), {**others, **seeded.get("settings", {})})

    def configure(b):
        for e in before:
            b.add_plugin(e, {"defaultAdminPassword": "rootpass1"} if e is users_entry else {})
        b.add_plugin(entry, {})

    return boot(dir_, servers, configure)


def two(dir_):
    return {"items": [sqlite(dir_, "a"), sqlite(dir_, "b")], "defaults": {"sql": "a"}}


@pytest.mark.parametrize("row", SQL, ids=IDS)
async def test_a_fresh_install_with_a_default_sql_connection_uses_it(dir_, servers, row):
    cli = await sql_server(dir_, servers, row, {"connections": two(dir_)})
    assert status(cli, row[0]) == "loaded"
    assert opened(cli) == ["a"]


@pytest.mark.parametrize("row", SQL, ids=IDS)
async def test_a_name_picks_that_connection(dir_, servers, row):
    cli = await sql_server(dir_, servers, row, {"connections": two(dir_), "settings": {row[1]: {"database": "b"}}})
    assert opened(cli) == ["b"]


@pytest.mark.parametrize("row", [r for r in SQL if r[3]], ids=[r[0] for r in SQL if r[3]])
async def test_none_keeps_the_storage_the_plugin_has_without_a_database(dir_, servers, row):
    cli = await sql_server(dir_, servers, row, {"connections": two(dir_), "settings": {row[1]: {"database": "none"}}})
    assert status(cli, row[0]) == "loaded"
    assert opened(cli) == []


@pytest.mark.parametrize("row", [r for r in SQL if r[3]], ids=[r[0] for r in SQL if r[3]])
async def test_an_install_upgraded_from_an_empty_setting_stays_without_a_database_the_value_becomes_none(dir_, servers, row):
    cli = await sql_server(dir_, servers, row, {"connections": two(dir_), "settings": {row[1]: {"database": ""}}})
    assert opened(cli) == []
    assert stored_settings(dir_, row[1])["database"] == "none"
    assert row[0] in cli.builder.connections.upgraded()


@pytest.mark.parametrize("row", [r for r in SQL if not r[3]], ids=[r[0] for r in SQL if not r[3]])
async def test_upgraded_from_an_empty_setting_it_uses_the_connection_main_its_old_default_name(dir_, servers, row):
    with_main = {"items": [sqlite(dir_, "other"), sqlite(dir_, "main")], "defaults": {"sql": "other"}}
    cli = await sql_server(dir_, servers, row, {"connections": with_main, "settings": {row[1]: {"database": ""}}})
    assert opened(cli) == ["main"]
    assert stored_settings(dir_, row[1])["database"] == "main"


@pytest.mark.parametrize("row", SQL, ids=IDS)
def test_the_setting_is_a_connection_of_kind_sql_no_longer_a_string(row):
    _id, _provider, entry, optional, empty, _before = row
    setting = next(s for s in entry.settings() if s.key == "database")
    assert setting.type == "connection"
    assert setting.connection.kind == "sql"
    assert bool(setting.connection.optional) == optional
    assert setting.connection.legacy["emptyMeans"] == empty
    assert setting.default is None


# --- data explorer saved queries --------------------------------------------------------------------------------------------------------------------


async def explorer(dir_, servers, settings=None):
    seed(dir_, two(dir_), {"data-explorer": settings} if settings else None)

    def configure(b):
        b.add_plugin(databases_entry, {})
        b.add_plugin(data_explorer_entry, {})

    cli = await boot(dir_, servers, configure)
    return cli, cli.builder.plugin_services.get("data-explorer.saved-queries")


async def test_data_explorer_a_fresh_install_keeps_saved_queries_in_the_default_database(dir_, servers):
    cli, store = await explorer(dir_, servers)
    assert store.kind == "database"
    await store.ready()
    assert opened(cli) == ["a"]


async def test_data_explorer_a_name_picks_that_connection(dir_, servers):
    cli, store = await explorer(dir_, servers, {"database": "b"})
    await store.ready()
    assert opened(cli) == ["b"]


async def test_data_explorer_none_keeps_them_in_a_file(dir_, servers):
    cli, store = await explorer(dir_, servers, {"database": "none"})
    assert store.kind != "database"
    assert opened(cli) == []


async def test_data_explorer_upgraded_from_an_empty_setting_stays_in_the_file_the_value_becomes_none(dir_, servers):
    _cli, store = await explorer(dir_, servers, {"database": ""})
    assert store.kind != "database"
    assert stored_settings(dir_, "data-explorer")["database"] == "none"


def test_data_explorer_database_is_a_connection_of_kind_sql_optional():
    setting = next(s for s in data_explorer_entry.settings() if s.key == "database")
    assert setting.type == "connection"
    assert setting.connection.kind == "sql" and setting.connection.optional
    assert setting.connection.legacy["emptyMeans"] == "none"


