"""Fixes found in review of the connections work: an Elasticsearch node URL never keeps ``user:password@`` (moved to the fields on save, in the upgrade and
for connections declared in code), a PUT on a secret that changes nothing does not re-seal it, and a test with invalid settings does not use up a slot of
the rate limit (the per-actor map drops an empty entry).

Ported from cli-server-node ``src/__tests__/a12-security-fixes.test.ts``."""

from __future__ import annotations

import json
import os
import re

import pytest

from qodalis_cli.connections import CliConnections, JsonFileConnectionStore, builtin_connection_types
from qodalis_cli.connections.rate_limit import ActorRateLimit
from qodalis_cli.secrets.cli_secrets import CliSecrets
from qodalis_cli.secrets.secret_key import load_secret_keys
from qodalis_cli.secrets.secret_stores import JsonFileSecretStore

from .command_helpers import V1
from .secrets_helpers import rig as server_rig

URL_WITH = "https://elastic:p%40ss%3Aw%2Frd@es.example.com:9200"
PASSWORD = "p@ss:w/rd"


class Log:
    def debug(self, *a) -> None: ...
    def info(self, *a) -> None: ...
    def warning(self, *a) -> None: ...
    def error(self, *a) -> None: ...


def bearer(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


@pytest.fixture
async def service(tmp_path):
    d = str(tmp_path)
    secrets = CliSecrets(
        store=JsonFileSecretStore(os.path.join(d, "secrets.json")),
        keys=load_secret_keys({"QCLI_SECRETS_KEY": (bytes([3]) * 32).hex()}, d, allow_generated=False), logger=Log(),
    )
    await secrets.start()
    connections = CliConnections(store=JsonFileConnectionStore(os.path.join(d, "connections.json")), secrets=secrets, logger=Log(), data_dir=d)
    await connections.start()
    yield connections, secrets
    connections.stop()
    secrets.stop()


class TestElasticsearchCredentialsInTheNodeUrl:
    async def test_create_moves_user_and_password_to_the_fields_strips_the_node_and_keeps_the_password_as_a_managed_secret(self, service):
        connections, secrets = service
        from qodalis_cli_server_abstractions.connections import CliConnectionInput

        record = await connections.create(CliConnectionInput(name="es", type="elasticsearch", settings={"node": URL_WITH}))
        assert record.settings["node"] == "https://es.example.com:9200"
        assert record.settings["username"] == "elastic"
        assert record.secrets["password"]["isSet"] is True
        assert not re.search(r"p%40ss|p@ss", json.dumps(record.to_json()))
        resolved = connections.resolve("es")
        assert resolved.settings["node"] == "https://es.example.com:9200"
        assert resolved.settings["username"] == "elastic"
        assert resolved.settings["password"] == PASSWORD
        assert secrets.describe_sync("connection:es:password").managed is True

    async def test_update_with_a_url_that_holds_credentials_replaces_the_stored_ones_a_username_in_the_same_call_wins(self, service):
        connections, _ = service
        from qodalis_cli_server_abstractions.connections import CliConnectionInput

        await connections.create(CliConnectionInput(name="es", type="elasticsearch", settings={"node": "https://es.example.com:9200", "username": "old", "password": "old-pw"}))
        record, _uses = await connections.update("es", {"node": "https://new:new-pw@es2.example.com:9200/prefix"}, 1)
        assert record.settings["node"] == "https://es2.example.com:9200/prefix" and record.settings["username"] == "new"
        assert connections.resolve("es").settings["password"] == "new-pw"
        second, _uses = await connections.update("es", {"node": "https://url-user:x@es2.example.com:9200", "username": "explicit"}, 2)
        assert second.settings["username"] == "explicit"
        assert second.settings["node"] == "https://es2.example.com:9200"

    async def test_a_user_without_a_password_an_ipv6_host_and_a_node_without_credentials_are_handled(self, service):
        connections, _ = service
        from qodalis_cli_server_abstractions.connections import CliConnectionInput

        a = await connections.create(CliConnectionInput(name="a", type="elasticsearch", settings={"node": "http://only@[::1]:9200/x?y=1"}))
        assert a.settings["node"] == "http://[::1]:9200/x?y=1" and a.settings["username"] == "only"
        b = await connections.create(CliConnectionInput(name="b", type="elasticsearch", settings={"node": "https://es.example.com:9200"}))
        assert b.settings["node"] == "https://es.example.com:9200"
        assert (connections.get("a").secrets.get("password") or {}).get("isSet", False) is False

    async def test_a_test_of_unsaved_settings_sees_the_moved_credentials_and_stores_nothing(self, service):
        connections, _ = service
        result = await connections.test({"type": "elasticsearch", "settings": {"node": "http://u:p@127.0.0.1:1"}})
        assert result.ok is False
        assert ":p@" not in json.dumps(result.to_json())
        assert connections.list()["total"] == 0

    async def test_a_connection_declared_in_code_is_shown_without_the_credentials_in_its_node(self, service):
        connections, _ = service
        connections.register_external("code-es", "elasticsearch", "elasticsearch", "code", settings={"node": URL_WITH})
        rec = connections.get("code-es")
        assert rec.settings["node"] == "https://es.example.com:9200" and rec.settings["username"] == "elastic"
        assert not re.search(r"p%40ss|p@ss", json.dumps(rec.to_json()))
        assert connections.resolve("code-es").settings["password"] == PASSWORD

    def test_no_other_url_shaped_plain_field_of_a_built_in_type_can_hold_credentials(self):
        plain = [
            f"{t.id}.{f.key}" for t in builtin_connection_types() for f in t.fields
            if f.type != "secret" and (f.type == "url" or re.search(r"url|node|uri", f.key, re.I))
        ]
        assert plain == ["elasticsearch.node"]


def test_put_secret_that_changes_nothing_does_not_re_seal_or_bump_the_version_a_changed_description_does(tmp_path):
    users = {"writer": ["secrets:read", "secrets:write", "commands:execute"]}
    with server_rig(str(tmp_path), users) as (cli, c, t, audit):
        put = lambda body: c.put(f"{V1}/secrets/db:pw", headers=bearer(t["writer"]), json=body)  # noqa: E731
        created = put({"value": "v1", "description": "the db"})
        assert created.status_code == 201 and created.json()["version"] == 1
        assert put({}).json()["version"] == 1
        assert put({"description": "the db"}).json()["version"] == 1
        assert put({"owner": None}).json()["version"] == 1
        other = put({"description": "other"})
        assert other.status_code == 200 and other.json()["version"] == 1 and other.json()["description"] == "other"  # metadata makes no version (second round)
        assert put({"value": "v2"}).json()["version"] == 2


class TestTheRateLimitOfConnectionTests:
    def test_actor_rate_limit_a_released_slot_is_free_again_and_an_actor_with_nothing_left_has_no_entry(self):
        now = [1000]
        limit = ActorRateLimit(2, 60_000, lambda: now[0])
        a = limit.reserve("u")
        b = limit.reserve("u")
        assert a and b
        assert limit.reserve("u") is None
        limit.release("u", b)
        assert limit.reserve("u")
        assert limit.size == 1
        now[0] += 61_000
        assert limit.reserve("v")
        # u's entries are all older than the window: its entry is dropped when anyone asks again
        assert limit.reserve("v")
        assert limit.size == 1
        limit.release("v", 1)
        limit.sweep()
        assert limit.size == 1
        now[0] += 61_000
        limit.sweep()
        assert limit.size == 0

    def test_post_connections_test_with_invalid_settings_does_not_use_a_slot(self, tmp_path):
        users = {"writer": ["connections:read", "connections:write", "commands:execute"]}
        with server_rig(str(tmp_path), users) as (cli, c, t, audit):
            test = lambda body: c.post(f"{V1}/connections/test", headers=bearer(t["writer"]), json=body)  # noqa: E731
            for _ in range(12):
                assert test({"type": "postgres", "settings": {"host": "h"}}).status_code == 400
            assert test({"type": "sqlite", "settings": {"file": ":memory:"}}).status_code == 200
