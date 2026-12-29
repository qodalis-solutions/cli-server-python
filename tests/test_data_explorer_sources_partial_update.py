"""A change of a stored source names what changes: a key that is absent stays as it was, ``None`` clears it.  Port of the Node
data-explorer-sources-partial-update tests."""

from __future__ import annotations

import shutil

import httpx
import pytest
import pytest_asyncio

from qodalis_cli import CliServerOptions, create_cli_server
from qodalis_cli_server_abstractions.connections import CliConnectionInput

from .data_explorer_sources_helpers import DE, make_sqlite, new_folder, stop_server
from .test_data_explorer_sources_api import sqlite_type

FULL = {
    "name": "main", "connection": "app", "type": "sqlite", "description": "the main one", "readOnly": False, "timeoutMs": 5000, "maxRows": 50,
    "masking": "strict", "maskColumns": ["email"], "dropColumns": ["ssn"], "allowedObjects": ["t"], "requiredPermissions": ["data:query"],
    "exportPermissions": ["data:export"], "audit": True,
}


@pytest_asyncio.fixture
async def call():
    folder = new_folder("partial-")
    file = make_sqlite(folder)
    cli = create_cli_server(CliServerOptions(data_dir=folder, allow_anonymous_admin=True, configure=lambda b: b.add_data_explorer_source_type(sqlite_type())))
    await cli.server_plugins.ready()
    await cli.builder.connections.create(CliConnectionInput(name="app", type="sqlite", settings={"file": file}))
    client = httpx.AsyncClient(transport=httpx.ASGITransport(app=cli.app), base_url="http://testserver")

    async def make(method, url, body=None):
        return await client.request(method, f"{DE}{url}", **({"json": body} if body is not None else {}))

    yield make
    await client.aclose()
    stop_server(cli)
    shutil.rmtree(folder, ignore_errors=True)


@pytest.mark.parametrize("key", ["masking", "maskColumns", "dropColumns", "allowedObjects", "requiredPermissions", "exportPermissions", "audit", "description", "readOnly", "timeoutMs", "maxRows"])
async def test_a_body_without_the_key_leaves_it_as_it_was(call, key):
    created = await call("POST", "/admin/sources", FULL)
    assert created.status_code == 201
    other = {"maxRows": 60} if key == "description" else {"description": "changed"}
    put = await call("PUT", "/admin/sources/main", {"expectedVersion": created.json()["version"], **other})
    assert put.status_code == 200
    got = (await call("GET", "/admin/sources/main")).json()
    assert got[key] == FULL[key]


async def test_null_clears_the_optional_blocks_one_by_one_and_leaves_the_others(call):
    created = await call("POST", "/admin/sources", FULL)
    put = await call("PUT", "/admin/sources/main", {"expectedVersion": created.json()["version"], "masking": None, "audit": None, "maskColumns": None})
    assert put.status_code == 200
    got = (await call("GET", "/admin/sources/main")).json()
    assert "masking" not in got and "audit" not in got and "maskColumns" not in got
    assert got["dropColumns"] == ["ssn"] and got["allowedObjects"] == ["t"] and got["requiredPermissions"] == ["data:query"] and got["exportPermissions"] == ["data:export"]
