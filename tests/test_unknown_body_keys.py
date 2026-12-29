"""A key the request does not take is a 400 that names it, never a silent success: ``{name, type, settings, secrets: {password}}`` used to create the connection
without the password and answer 201.  Port of the Node unknown-body-keys tests."""

from __future__ import annotations

import os
import shutil
import sqlite3
import tempfile
from contextlib import contextmanager

from fastapi.testclient import TestClient

from qodalis_cli import CliServerOptions, create_cli_server
from qodalis_cli_server_abstractions.connections import CliConnectionInput

from .command_helpers import V1, add_users, protect
from .test_data_explorer_sources_api import sqlite_type


@contextmanager
def rig():
    folder = tempfile.mkdtemp(prefix="qcli-unknown-keys-")
    file = os.path.join(folder, "app.db")
    sqlite3.connect(file).execute("create table t(a integer)").connection.close()
    cli = create_cli_server(CliServerOptions(data_dir=folder, configure=lambda b: b.add_data_explorer_source_type(sqlite_type())))
    protect(cli)
    try:
        with TestClient(cli.app) as client:
            tokens = add_users(client, {"admin": ["secrets:read", "secrets:write", "secrets:reveal", "secrets:admin", "connections:read", "connections:write", "data:admin", "data:query", "commands:execute"]})

            def call(method, url, body=None):
                return client.request(method.upper(), url, headers={"Authorization": f"Bearer {tokens['admin']}"}, **({} if body is None else {"json": body}))

            yield cli, call, file, client
    finally:
        shutil.rmtree(folder, ignore_errors=True)


def refused(res, key):
    body = res.json()
    assert res.status_code == 400, res.text
    assert body["code"] == "invalid"
    assert key in (body.get("fields") or {})
    assert key in str(body["error"])
    assert body["fields"][key] == "is not a field of this request"


class TestConnections:
    def test_post_with_a_key_the_route_does_not_take_answers_400_and_creates_nothing(self):
        with rig() as (cli, call, file, _c):
            res = call("post", f"{V1}/connections", {"name": "main", "type": "sqlite", "settings": {"file": file}, "secrets": {"password": {"value": "pw-12345678"}}})
            refused(res, "secrets")
            assert cli.builder.connections.get("main") is None

    def test_put_and_the_unsaved_test_refuse_them_too(self):
        with rig() as (cli, call, file, c):
            c.portal.call(lambda: cli.builder.connections.create(CliConnectionInput(name="main", type="sqlite", settings={"file": file})))
            refused(call("put", f"{V1}/connections/main", {"settings": {"file": file}, "secrets": {}}), "secrets")
            refused(call("post", f"{V1}/connections/test", {"type": "sqlite", "settings": {"file": file}, "bogus": 1}), "bogus")

    def test_the_keys_of_the_contract_still_work(self):
        with rig() as (_cli, call, file, _c):
            assert call("post", f"{V1}/connections", {"name": "main", "type": "sqlite", "description": "d", "settings": {"file": file}, "default": False}).status_code == 201
            got = call("get", f"{V1}/connections/main").json()
            assert call("put", f"{V1}/connections/main", {"description": "e", "settings": {"file": file}, "expectedVersion": got["version"]}).status_code == 200


class TestMounts:
    def test_create_update_and_test_refuse_an_unknown_key(self):
        with rig() as (_cli, call, _file, _c):
            m = f"{V1}/secrets/-/mounts"
            refused(call("post", m, {"path": "ext", "backend": "hashicorp-vault", "settings": {}, "secrets": {}}), "secrets")
            refused(call("put", f"{m}/nope", {"description": "x", "bogus": True}), "bogus")
            refused(call("post", f"{m}/test", {"backend": "hashicorp-vault", "settings": {}, "bogus": True}), "bogus")


class TestDataSources:
    def test_create_and_update_refuse_an_unknown_key(self):
        with rig() as (_cli, call, _file, _c):
            s = "/api/qcli/data-explorer/admin/sources"
            refused(call("post", s, {"name": "s", "connection": "app", "type": "sqlite", "maskingg": "strict"}), "maskingg")
            refused(call("put", f"{s}/s", {"expectedVersion": 1, "maskingg": "strict"}), "maskingg")
            refused(call("post", f"{s}/test", {"connection": "app", "bogus": 1}), "bogus")


class TestSecrets:
    def test_the_write_routes_refuse_an_unknown_key(self):
        with rig() as (cli, call, _file, _c):
            s = f"{V1}/secrets"
            refused(call("put", f"{s}/a/b", {"value": "some-value-123", "bogus": 1}), "bogus")
            assert cli.builder.secrets.describe_sync("a/b") is None
            assert call("put", f"{s}/a/b", {"value": "some-value-123"}).status_code == 201
            refused(call("post", f"{s}/a/b/-/rotate", {"value": "other-value-12", "bogus": 1}), "bogus")
            refused(call("put", f"{s}/a/b/-/rules", {"rules": [], "bogus": 1}), "bogus")
            refused(call("put", f"{s}/-/folders/a", {"description": "x", "bogus": 1}), "bogus")
            refused(call("post", f"{s}/-/folders/a/rename", {"to": "z", "bogus": 1}), "bogus")
            refused(call("post", f"{s}/import", {"format": "env", "content": "A=1", "bogus": 1}), "bogus")
            refused(call("post", f"{s}/import/preview", {"format": "env", "content": "A=1", "bogus": 1}), "bogus")
            refused(call("post", f"{s}/export", {"passphrase": "a-long-passphrase-123", "bogus": 1}), "bogus")
            refused(call("post", f"{s}/restore", {"file": "x", "passphrase": "y", "bogus": 1}), "bogus")
            refused(call("post", f"{s}/restore/preview", {"file": "x", "passphrase": "y", "bogus": 1}), "bogus")
            assert cli.builder.secrets.describe_sync("a/b").version == 1
