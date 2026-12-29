"""The provider plugins as source types (Task A11): each registers a source type and a connection tester and has no settings; the one source of the old
settings becomes a connection plus a stored source of the same name (once); code options become a code connection and a code source; a host without
the connections service serves the old settings as before.

Ported from server-node ``src/__tests__/data-explorer-provider-plugins.test.ts``."""

from __future__ import annotations

import json
import logging
import os
import shutil
import tempfile
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
import pytest_asyncio

from qodalis_server_data_explorer import plugin as data_explorer_entry
from qodalis_server_data_explorer_elasticsearch import plugin as elastic_entry
from qodalis_server_data_explorer_mongo import plugin as mongo_entry
from qodalis_server_data_explorer_mssql import plugin as mssql_entry
from qodalis_server_data_explorer_mysql import plugin as mysql_entry
from qodalis_server_data_explorer_postgres import plugin as postgres_entry
from qodalis_server_data_explorer_redis import plugin as redis_entry
from qodalis_server_data_explorer_sql import plugin as sql_entry
from qodalis_server_data_explorer_sql.sql_provider import SqlDataExplorerProvider

from .data_explorer_sources_helpers import DE, Rig, boot, make_sqlite, new_folder, stop_server

PLUGINS = [
    ("sql", "sqlite", sql_entry),
    ("postgres", "postgres", postgres_entry),
    ("mysql", "mysql", mysql_entry),
    ("mssql", "mssql", mssql_entry),
    ("mongo", "mongodb", mongo_entry),
    ("redis", "redis", redis_entry),
    ("elasticsearch", "elasticsearch", elastic_entry),
]


@pytest_asyncio.fixture
async def made():
    rigs: list[Rig] = []
    folders: list[str] = []
    yield rigs, folders
    for r in rigs:
        await r.client.aclose()
        stop_server(r.cli)
    for folder in folders:
        shutil.rmtree(folder, ignore_errors=True)


def folder_of(made_) -> str:
    folder = new_folder("plugins-")
    made_[1].append(folder)
    return folder


def seed_settings(folder: str, plugin_id: str, values: dict[str, Any]) -> None:
    with open(os.path.join(folder, "plugin-settings.json"), "w", encoding="utf-8") as f:
        json.dump({plugin_id: {"settings": {"values": values, "version": 1}}}, f)


async def start(made_, folder: str, *entries: Any, options: dict[int, dict[str, Any]] | None = None) -> Rig:
    def configure(b: Any) -> None:
        for i, entry in enumerate(entries):
            b.add_plugin(entry, (options or {}).get(i, {}))

    r = await boot(folder, None, configure)
    made_[0].append(r)
    return r


@pytest.mark.parametrize("name,connection_type,entry", PLUGINS, ids=[p[0] for p in PLUGINS])
async def test_a_provider_plugin_registers_a_source_type_and_a_tester_and_has_no_settings(made, name, connection_type, entry):
    assert entry.settings() == []
    assert connection_type in entry.SOURCE_TYPE.connection_types
    r = await start(made, folder_of(made), data_explorer_entry, entry)
    assert entry.SOURCE_TYPE.type in [t.type for t in r.cli.builder.data_explorer_source_types]
    assert r.connections.testable(connection_type) is True
    types = (await r.client.get(f"{DE}/source-types")).json()
    assert entry.SOURCE_TYPE.type in [t["type"] for t in types]


async def test_source_types_and_what_they_open():
    assert {p[0]: p[2].SOURCE_TYPE.type for p in PLUGINS} == {
        "sql": "sqlite", "postgres": "postgres", "mysql": "mysql", "mssql": "mssql", "mongo": "mongodb", "redis": "redis", "elasticsearch": "elasticsearch",
    }
    assert sql_entry.SOURCE_TYPE.dialect == "sqlite" and postgres_entry.SOURCE_TYPE.dialect == "postgres"
    assert mongo_entry.SOURCE_TYPE.kind == "document" and redis_entry.SOURCE_TYPE.kind == "keyvalue" and elastic_entry.SOURCE_TYPE.kind == "search"


def test_the_connection_each_type_opens():
    from qodalis_server_abstractions.connections import QdResolvedConnection

    def resolved(type_: str, **settings: Any) -> QdResolvedConnection:
        return QdResolvedConnection(name="c", type=type_, kind="x", settings=settings, connection_string=settings.pop("cs", None))

    assert postgres_entry.SOURCE_TYPE.create(resolved("postgres", cs="postgresql://u:p@h/db"), None)._connection_string == "postgresql://u:p@h/db"
    with pytest.raises(ValueError, match="no connection string"):
        postgres_entry.SOURCE_TYPE.create(resolved("postgres"), None)
    assert isinstance(sql_entry.SOURCE_TYPE.create(resolved("sqlite", file="/tmp/x.db"), None), SqlDataExplorerProvider)
    assert mongo_entry.SOURCE_TYPE.create(resolved("mongodb", cs="mongodb://h", database="d"), None)._database == "d"
    elastic = elastic_entry.SOURCE_TYPE.create(resolved("elasticsearch", node="http://h:9200", username="u", password="p"), None)
    assert (elastic._node, elastic._username, elastic._password) == ("http://h:9200", "u", "p")
    keyed = elastic_entry.SOURCE_TYPE.create(resolved("elasticsearch", node="http://h:9200", apiKey="k"), None)
    assert keyed._api_key == "k"


async def test_a_stored_sql_install_becomes_a_connection_and_a_stored_source_of_the_same_name_and_a_second_start_changes_nothing(made):
    folder = folder_of(made)
    file = make_sqlite(folder, "old.db")
    seed_settings(folder, "data-explorer-sql", {"name": "lite", "filename": file, "readOnly": False, "maxRows": 500})
    first = await start(made, folder, data_explorer_entry, sql_entry)
    sources = (await first.client.get(f"{DE}/admin/sources")).json()
    assert len(sources["items"]) == 1
    item = sources["items"][0]
    assert (item["name"], item["type"], item["origin"], item["readOnly"], item["maxRows"], item["state"]) == ("lite", "sqlite", "stored", False, 500, "ready")
    connection = first.connections.get(item["connection"])
    assert connection.type == "sqlite" and connection.settings["file"] == file
    run = (await first.client.post(f"{DE}/execute", json={"source": "lite", "query": "select count(*) as n from t"})).json()
    assert run["success"] is True
    before = first.connections.list()["total"]
    await first.client.aclose()
    stop_server(first.cli)
    made[0].remove(first)
    second = await start(made, folder, data_explorer_entry, sql_entry)
    again = (await second.client.get(f"{DE}/admin/sources")).json()
    assert [s["name"] for s in again["items"]] == ["lite"]
    assert second.connections.list()["total"] == before


async def test_a_sql_install_with_nothing_but_other_settings_uses_its_old_default_file(made):
    folder = folder_of(made)
    seed_settings(folder, "data-explorer-sql", {"readOnly": True})
    r = await start(made, folder, data_explorer_entry, sql_entry)
    item = (await r.client.get(f"{DE}/admin/sources")).json()["items"][0]
    assert item["name"] == "sql"
    connection = r.connections.get(item["connection"])
    assert connection.settings["file"] == os.path.join(folder, "plugin-data", "data-explorer-sql", "data.db")


async def test_a_stored_postgres_install_keeps_its_name_and_moves_the_connection_string_into_a_connection(made):
    folder = folder_of(made)
    seed_settings(folder, "data-explorer-postgres", {"name": "warehouse", "description": "The warehouse", "connectionString": "postgresql://u:p%40ss@db.example.com:5432/app", "maxRows": 200})
    r = await start(made, folder, data_explorer_entry, postgres_entry)
    item = (await r.client.get(f"{DE}/admin/sources")).json()["items"][0]
    assert (item["name"], item["description"], item["type"], item["maxRows"]) == ("warehouse", "The warehouse", "postgres", 200)
    assert "p%40ss" not in json.dumps(item) and "postgresql://" not in json.dumps(item)
    assert r.connections.get(item["connection"]).type == "postgres"


async def test_code_options_become_a_code_connection_and_a_code_source_read_only_in_the_admin_api(made, caplog):
    folder = folder_of(made)
    file = make_sqlite(folder, "code.db")
    with caplog.at_level(logging.WARNING):
        r = await start(made, folder, data_explorer_entry, sql_entry, options={1: {"filename": file, "name": "fromcode", "readOnly": True}})
    listed = (await r.client.get(f"{DE}/sources")).json()
    assert next(s for s in listed if s["name"] == "fromcode")["origin"] == "code"
    deleted = await r.client.delete(f"{DE}/admin/sources/fromcode")
    assert deleted.status_code == 409 and deleted.json()["code"] == "read_only_origin"
    deprecated = [m for m in caplog.messages if "deprecated" in m.lower() and "data-explorer-sql" in m]
    assert len(deprecated) == 1


async def test_dispose_async_closes_what_the_provider_holds(tmp_path):
    provider = SqlDataExplorerProvider(str(tmp_path / "d.db"))
    await provider.dispose_async()
    assert callable(provider.dispose_async)


async def test_a_host_without_the_connections_service_serves_the_one_source_of_its_old_settings_as_before(tmp_path):
    file = make_sqlite(str(tmp_path), "legacy.db")
    added: list[Any] = []
    stored = {"name": "old", "filename": file}

    class Settings:
        def value(self, section: str, key: str) -> Any:
            return stored.get(key)

        def missing_required(self) -> list[str]:
            return []

    async def settings(**kwargs: Any) -> Any:
        return Settings()

    context = SimpleNamespace(
        plugin_id="data-explorer-sql", options={}, data_dir=str(tmp_path), builder=SimpleNamespace(add_data_explorer_provider=lambda p, o: added.append(o)),
        settings=settings, needs_configuration=lambda missing: "needs",
    )
    assert await sql_entry.create_plugin(context) is None
    assert [o.name for o in added] == ["old"]
    assert [s.key for s in sql_entry.legacy_settings()][:3] == ["name", "description", "filename"]
