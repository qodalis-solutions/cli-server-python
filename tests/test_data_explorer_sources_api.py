"""The sources admin API (``/api/qcli/data-explorer/admin/sources``, ``/source-types``) with real SQLite files: contract, permissions, paging, errors, no secret in any body.

Ported from cli-server-node ``src/__tests__/data-explorer-sources-api.test.ts``."""

from __future__ import annotations

import os
import shutil
import tempfile
from typing import Any

import httpx
import pytest
import pytest_asyncio
from fastapi.testclient import TestClient

from qodalis_cli import CliServerOptions, create_cli_server
from qodalis_cli_data_explorer_sql.sql_provider import SqlDataExplorerProvider
from qodalis_cli_server_abstractions import DataExplorerLanguage, DataExplorerOutputFormat, DataExplorerProviderOptions
from qodalis_cli_server_abstractions.config import CliConfigSettingDefinition, CliConfigValidation
from qodalis_cli_server_abstractions.connections import CliConnectionInput
from qodalis_cli_server_abstractions.data_explorer_sources import DataExplorerSourceType

from .command_helpers import V1, add_users, protect
from .data_explorer_sources_helpers import DE, make_sqlite, new_folder, stop_server

USERS = {
    "querier": ["data:query"],
    "admin": ["data:query", "data:admin", "config:read"],
    "onlyadmin": ["data:admin"],
    "conn": ["connections:read", "config:read"],
}


def sqlite_type() -> DataExplorerSourceType:
    async def check(provider: Any) -> None:
        return None

    return DataExplorerSourceType(
        type="sqlite", title="SQLite", connection_types=["sqlite"], language=DataExplorerLanguage.SQL, dialect="sqlite", kind="relational",
        default_output_format=DataExplorerOutputFormat.TABLE,
        settings=[CliConfigSettingDefinition(key="masking", label="Masking", type="enum", validation=CliConfigValidation(options=["strict", "results", "off"]))],
        create=lambda connection, source: SqlDataExplorerProvider(str(connection.settings["file"])), check=check,
    )


class Api:
    """The anonymous-admin server over httpx (async), with a real sqlite connection ``app``."""

    def __init__(self, cli: Any, folder: str, file: str) -> None:
        self.cli, self.dir, self.file = cli, folder, file
        self.client = httpx.AsyncClient(transport=httpx.ASGITransport(app=cli.app), base_url="http://testserver")

    async def call(self, method: str, url: str, body: Any = None, token: str | None = None) -> httpx.Response:
        headers = {"Authorization": f"Bearer {token}"} if token else {}
        return await self.client.request(method, f"{DE}{url}", headers=headers, **({"json": body} if body is not None else {}))


@pytest_asyncio.fixture
async def api():
    folder = new_folder("api-")
    file = make_sqlite(folder)
    cli = create_cli_server(CliServerOptions(data_dir=folder, allow_anonymous_admin=True, configure=lambda b: b.add_data_explorer_source_type(sqlite_type())))
    await cli.server_plugins.ready()
    await cli.builder.connections.create(CliConnectionInput(name="app", type="sqlite", settings={"file": file}))
    made = Api(cli, folder, file)
    yield made
    await made.client.aclose()
    stop_server(cli)
    shutil.rmtree(folder, ignore_errors=True)


# --- /source-types -------------------------------------------------------------------------------------------------------------------------------


async def test_source_types_is_a_plain_array_of_the_installed_types_with_their_settings(api):
    res = await api.call("GET", "/source-types")
    assert res.status_code == 200
    body = res.json()
    assert len(body) == 1
    assert list(body[0])[:6] == ["type", "title", "connectionTypes", "language", "dialect", "kind"]
    assert {k: body[0][k] for k in ("type", "title", "connectionTypes", "language", "dialect", "kind")} == {
        "type": "sqlite", "title": "SQLite", "connectionTypes": ["sqlite"], "language": "sql", "dialect": "sqlite", "kind": "relational",
    }
    assert body[0]["settings"][0]["key"] == "masking" and body[0]["settings"][0]["type"] == "enum"


async def test_the_routes_are_mounted_when_only_a_source_type_exists(api):
    assert (await api.call("GET", "/sources")).json() == []


# --- the admin routes ----------------------------------------------------------------------------------------------------------------------------


async def test_create_201_get_list_paged_with_q_update_with_expected_version_delete_and_the_source_answers_queries(api):
    created = await api.call("POST", "/admin/sources", {"name": "orders", "description": "Orders", "connection": "app", "maxRows": 10})
    assert created.status_code == 201
    body = created.json()
    for key, value in {"name": "orders", "type": "sqlite", "connection": "app", "description": "Orders", "origin": "stored", "state": "ready", "version": 1,
                       "readOnly": True, "timeoutMs": 30000, "maxRows": 10}.items():
        assert body[key] == value, key
    assert list(body)[:4] == ["name", "description", "type", "connection"]
    assert isinstance(body["createdAt"], str) and body["updatedAt"] == body["createdAt"]
    query = (await api.call("POST", "/execute", {"source": "orders", "query": "select a from t order by a"})).json()
    assert query["success"] is True and query["rows"] == [[1], [2]]

    assert (await api.call("POST", "/admin/sources", {"name": "extra", "connection": "app"})).status_code == 201
    listed = (await api.call("GET", "/admin/sources?page=1&size=1")).json()
    assert listed["total"] == 2 and len(listed["items"]) == 1
    assert [s["name"] for s in (await api.call("GET", "/admin/sources?q=ord")).json()["items"]] == ["orders"]

    got = (await api.call("GET", "/admin/sources/orders")).json()
    assert (got["name"], got["version"]) == ("orders", 1)
    put = await api.call("PUT", "/admin/sources/orders", {"description": "More", "maxRows": 1, "expectedVersion": 1})
    assert put.status_code == 200
    updated = put.json()
    assert (updated["description"], updated["maxRows"], updated["version"], updated["connection"]) == ("More", 1, 2, "app")
    assert (await api.call("POST", "/execute", {"source": "orders", "query": "select a from t"})).json()["truncated"] is True

    gone = await api.call("DELETE", "/admin/sources/orders")
    assert gone.status_code == 200 and gone.json() == {"deleted": True}
    again = (await api.call("POST", "/execute", {"source": "orders", "query": "select 1"})).json()
    assert (again["success"], again["errorCode"]) == (False, "unknown_source")
    assert (await api.call("DELETE", "/admin/sources/orders")).status_code == 404


async def test_a_put_keeps_the_optional_fields_it_does_not_name_and_null_clears_them(api):
    await api.call("POST", "/admin/sources", {"name": "r", "connection": "app", "masking": "results", "maskColumns": ["b"], "requiredPermissions": ["data:x"]})
    put = (await api.call("PUT", "/admin/sources/r", {"description": "d", "expectedVersion": 1})).json()
    assert (put["masking"], put["maskColumns"], put["requiredPermissions"]) == ("results", ["b"], ["data:x"])
    assert put["description"] == "d" and put["connection"] == "app"
    cleared = (await api.call("PUT", "/admin/sources/r", {"masking": None, "maskColumns": None, "expectedVersion": 2})).json()
    for key in ("masking", "maskColumns"):
        assert key not in cleared, key
    assert cleared["requiredPermissions"] == ["data:x"]


async def test_errors_400_invalid_with_fields_409_exists_409_version_conflict_404_not_found_409_read_only_origin(api):
    api.cli.builder.add_data_explorer_provider(
        SqlDataExplorerProvider(":memory:"), DataExplorerProviderOptions(name="coded", description="Code", language=DataExplorerLanguage.SQL),
    )
    bad = await api.call("POST", "/admin/sources", {"name": "x y", "connection": "nope", "timeoutMs": -1})
    assert bad.status_code == 400
    body = bad.json()
    assert body["code"] == "invalid" and isinstance(body["error"], str)
    assert {"name", "connection", "timeoutMs"} <= set(body["fields"])
    assert (await api.call("POST", "/admin/sources", {"name": "one", "connection": "app"})).status_code == 201
    dup = await api.call("POST", "/admin/sources", {"name": "one", "connection": "app"})
    assert dup.status_code == 409 and dup.json()["code"] == "exists"
    assert (await api.call("POST", "/admin/sources", {"name": "coded", "connection": "app"})).json()["code"] == "exists"
    conflict = await api.call("PUT", "/admin/sources/one", {"description": "x", "expectedVersion": 7})
    assert conflict.status_code == 409 and conflict.json()["code"] == "version_conflict"
    assert (await api.call("PUT", "/admin/sources/one", {"description": "x"})).status_code == 400
    missing = await api.call("GET", "/admin/sources/ghost")
    assert missing.status_code == 404 and missing.json()["code"] == "not_found"
    readonly = await api.call("PUT", "/admin/sources/coded", {"description": "x", "expectedVersion": 1})
    assert readonly.status_code == 409 and readonly.json()["code"] == "read_only_origin"
    assert (await api.call("DELETE", "/admin/sources/coded")).json()["code"] == "read_only_origin"
    coded = (await api.call("GET", "/admin/sources/coded")).json()
    assert (coded["origin"], coded["state"], coded["connection"]) == ("code", "ready", "")


async def test_test_answers_ok_level_message_server_version_latency_a_missing_connection_is_ok_false(api):
    ok = await api.call("POST", "/admin/sources/test", {"connection": "app"})
    assert ok.status_code == 200
    assert ok.json()["ok"] is True and isinstance(ok.json()["latencyMs"], (int, float))
    missing = await api.call("POST", "/admin/sources/test", {"connection": "ghost", "type": "sqlite"})
    assert missing.status_code == 200
    assert missing.json()["ok"] is False and isinstance(missing.json()["message"], str) and "latencyMs" in missing.json()
    assert (await api.call("POST", "/admin/sources/test", {})).status_code == 400


async def test_a_deleted_connection_leaves_the_source_in_error_in_the_list_200_never_a_500(api):
    assert (await api.call("POST", "/admin/sources", {"name": "one", "connection": "app"})).status_code == 201
    await api.cli.builder.connections.delete("app", force=True)
    listed = await api.call("GET", "/admin/sources")
    assert listed.status_code == 200
    item = listed.json()["items"][0]
    assert (item["name"], item["state"]) == ("one", "error") and "app" in item["message"]


async def test_get_sources_items_carry_type_and_origin(api):
    await api.call("POST", "/admin/sources", {"name": "one", "connection": "app"})
    items = (await api.call("GET", "/sources")).json()
    assert len(items) == 1 and (items[0]["name"], items[0]["type"], items[0]["origin"]) == ("one", "sqlite", "stored")


async def test_the_choice_provider_data_sources_lists_the_sources_with_the_type_as_badge_for_data_admin_or_data_query(api):
    await api.call("POST", "/admin/sources", {"name": "one", "connection": "app"})
    from qodalis_cli_server_abstractions.config import CliConfigChoiceRequest

    async def asking(*held: str) -> Any:
        caller = type("C", (), {"has_permission": staticmethod(lambda p: p in held)})()
        items, _total = await api.cli.builder.choices.list("data-sources", CliConfigChoiceRequest(params={}, caller=caller))
        return items

    assert [(c.value, c.badge) for c in await asking("data:admin")] == [("one", "sqlite")]
    assert [c.value for c in await asking("data:query")] == ["one"]
    assert await asking("files:read") == []


async def test_never_leaks_a_password_or_connection_string_in_any_body(api):
    await api.cli.builder.connections.create(CliConnectionInput(
        name="pg", type="postgres", settings={"host": "db.example.com", "database": "app", "username": "u", "password": "p@ss:w/rd?#%-secret"},
    ))
    bodies = [
        (await api.call("POST", "/admin/sources", {"name": "pgs", "connection": "pg", "type": "sqlite"})).text,
        (await api.call("GET", "/admin/sources")).text,
        (await api.call("POST", "/admin/sources/test", {"connection": "pg"})).text,
        (await api.call("GET", "/sources")).text,
    ]
    for text in bodies:
        assert "p@ss" not in text and "postgres://" not in text


# --- permissions on a protected server -----------------------------------------------------------------------------------------------------------


def test_permissions_data_admin_is_needed_data_query_alone_is_403_anonymous_is_401(tmp_path):
    folder = str(tmp_path)
    file = make_sqlite(folder)
    cli = create_cli_server(CliServerOptions(data_dir=folder, configure=lambda b: b.add_data_explorer_source_type(sqlite_type())))
    protect(cli)
    with TestClient(cli.app) as client:
        tokens = add_users(client, USERS)
        root = {"Authorization": f"Bearer {tokens['root']}"}
        assert client.post(f"{V1}/connections", headers=root, json={"name": "app", "type": "sqlite", "settings": {"file": file}}).status_code == 201

        def call(method: str, url: str, token: str | None = None, body: Any = None) -> httpx.Response:
            headers = {"Authorization": f"Bearer {tokens[token]}"} if token else {}
            return client.request(method, f"{DE}{url}", headers=headers, **({"json": body} if body is not None else {}))

        assert call("GET", "/admin/sources").status_code == 401
        assert call("GET", "/admin/sources", "querier").status_code == 403
        assert call("POST", "/admin/sources", "querier", {"name": "a", "connection": "app"}).status_code == 403
        assert call("POST", "/admin/sources/test", "querier", {"connection": "app"}).status_code == 403
        assert call("DELETE", "/admin/sources/x", "querier").status_code == 403
        assert call("GET", "/admin/sources", "admin").status_code == 200
        # the prefix keeps needing data:query
        assert call("GET", "/admin/sources", "onlyadmin").status_code == 403
        assert call("GET", "/source-types", "querier").status_code == 200
    stop_server(cli)
