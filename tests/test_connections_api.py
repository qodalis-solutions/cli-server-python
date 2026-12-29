"""The connections API (``/api/v1/qcli/connections``): permissions, status codes, shapes, the picker route, tests with their rate limit, audit, no secret in any body.

Ported from cli-server-node ``src/__tests__/connections-api.test.ts``."""

from __future__ import annotations

import json
import time
from urllib.parse import quote

from qodalis_cli import CliServerOptions, create_cli_server
from qodalis_cli_server_abstractions.connections import CliConnectionTesterResult, CliConnectionUse

from .command_helpers import V1
from .secrets_helpers import rig

C = f"{V1}/connections"
PASSWORD = "p@ss:w/rd?#%-secret"
USERS = {
    "reader": ["connections:read", "commands:execute"],
    "writer": ["connections:read", "connections:write", "commands:execute"],
    "cfg": ["config:read"],
    "dataadmin": ["data:admin"],
    "nobody": ["commands:execute", "admin:access"],
}


def settings(**extra):
    return {"host": "db.example.com", "database": "app", "username": "app", "password": PASSWORD, **extra}


def bearer(token):
    return {"Authorization": f"Bearer {token}"}


class Api:
    """``api.get/post/put/delete(url, token, json)``; every body is kept to check that no password is in one."""

    def __init__(self, client):
        self.client = client
        self.bodies: list[str] = []

    def call(self, method, url, token=None, body=None):
        res = self.client.request(method, f"{C}{url}", headers=bearer(token) if token else {}, **({"json": body} if body is not None else {}))
        self.bodies.append(res.text)
        return res

    def get(self, url, token=None):
        return self.call("GET", url, token)

    def post(self, url, token=None, body=None):
        return self.call("POST", url, token, body)

    def put(self, url, token=None, body=None):
        return self.call("PUT", url, token, body)

    def delete(self, url, token=None):
        return self.call("DELETE", url, token)


def test_permissions_reads_need_connections_read_writes_connections_write_anonymous_is_401(tmp_path):
    with rig(str(tmp_path), USERS) as (cli, c, t, audit):
        api = Api(c)
        assert api.get("").status_code == 401
        for url in ("", "/types", "/x"):
            assert api.get(url, t["nobody"]).status_code == 403
        assert api.get("", t["reader"]).status_code == 200
        assert api.get("/types", t["reader"]).status_code == 200
        assert api.post("", t["reader"], {"name": "a", "type": "sqlite", "settings": {"file": "a.db"}}).status_code == 403
        assert api.post("/test", t["reader"], {"type": "sqlite", "settings": {"file": "a.db"}}).status_code == 403
        assert api.put("/a/default", t["reader"]).status_code == 403
        assert api.delete("/a", t["reader"]).status_code == 403
        assert api.post("", t["writer"], {"name": "a", "type": "sqlite", "settings": {"file": "a.db"}}).status_code == 201


def test_types_is_a_plain_array_id_title_kind_dialect_fields_as_data_testable(tmp_path):
    with rig(str(tmp_path), USERS) as (cli, c, t, audit):
        api = Api(c)

        async def ok(connection):
            return CliConnectionTesterResult(ok=True)

        cli.builder.add_connection_tester("redis", ok)
        res = api.get("/types", t["reader"])
        assert isinstance(res.json(), list)
        by_id = {x["id"]: x for x in res.json()}
        postgres = by_id["postgres"]
        assert (postgres["id"], postgres["title"], postgres["kind"], postgres["dialect"], postgres["testable"]) == ("postgres", "PostgreSQL", "sql", "postgres", False)
        assert postgres["fields"][0] == {"key": "host", "label": "Host", "description": "", "type": "string", "default": None, "validation": {"required": True}, "placeholder": "db.example.com", "endpoint": True}
        assert next(f for f in postgres["fields"] if f["key"] == "password")["type"] == "secret"
        assert by_id["redis"]["testable"] is True
        assert "dialect" not in by_id["mongodb"]


def test_implicit_uses_are_listed_in_get_name_implicit_true_left_out_of_the_list_counts_and_do_not_block_delete_without_force(tmp_path):
    with rig(str(tmp_path), USERS) as (cli, c, t, audit):
        api = Api(c)
        api.post("", t["writer"], {"name": "main", "type": "sqlite", "settings": {"file": "a.db"}})
        api.post("", t["writer"], {"name": "next", "type": "sqlite", "settings": {"file": "b.db"}})
        use = CliConnectionUse(kind="setting", provider="data-explorer", section="settings", key="database", implicit=True)
        cli.builder.connections.add_usage_provider(lambda n: [use] if n == "main" else [])
        listed = api.get("?q=main", t["reader"]).json()
        assert listed["items"][0]["usedBy"] == {"total": 0, "settings": 0, "sources": 0}
        assert api.get("/main", t["reader"]).json()["usedBy"] == [{"kind": "setting", "provider": "data-explorer", "section": "settings", "key": "database", "implicit": True}]
        assert api.delete("/main", t["writer"]).status_code == 200
        assert api.get("/next", t["reader"]).json()["isDefault"] is True


def test_post_creates_201_get_list_is_paged_with_used_by_counts_get_name_has_used_by_as_an_array(tmp_path):
    with rig(str(tmp_path), USERS) as (cli, c, t, audit):
        api = Api(c)
        created = api.post("", t["writer"], {"name": "main", "type": "postgres", "description": "orders", "settings": settings()})
        assert created.status_code == 201
        body = created.json()
        assert (body["name"], body["type"], body["kind"], body["description"], body["isDefault"], body["origin"], body["version"]) == ("main", "postgres", "sql", "orders", True, "stored", 1)
        assert body["settings"] == {"host": "db.example.com", "port": 5432, "database": "app", "username": "app", "ssl": "off"}
        assert body["secrets"] == {"password": {"isSet": True}, "connectionString": {"isSet": False}}
        assert "password" not in body["settings"]
        cli.builder.connections.add_usage_provider(lambda n: [
            CliConnectionUse(kind="setting", provider="p", section="s", key="k", requires_restart=True), CliConnectionUse(kind="source", source="orders"),
        ] if n == "main" else [])
        api.post("", t["writer"], {"name": "other", "type": "sqlite", "settings": {"file": "o.db"}})
        listed = api.get("?size=1&page=1", t["reader"]).json()
        assert listed["total"] == 2 and listed["items"][0]["name"] == "main"
        assert listed["items"][0]["usedBy"] == {"total": 2, "settings": 1, "sources": 1}
        assert "defaultInCode" not in listed["items"][0]
        assert api.get("?size=0", t["reader"]).status_code == 400
        assert api.get("?kind=redis", t["reader"]).json()["total"] == 0
        one = api.get("/main", t["reader"])
        assert one.json()["usedBy"] == [{"kind": "setting", "provider": "p", "section": "s", "key": "k", "requiresRestart": True}, {"kind": "source", "source": "orders"}]
        assert api.get("/ghost", t["reader"]).json()["code"] == "not_found"
        assert api.get("/bad%20name", t["reader"]).status_code == 400


def test_errors_carry_error_code_fields_invalid_400_exists_409_version_conflict_409(tmp_path):
    with rig(str(tmp_path), USERS) as (cli, c, t, audit):
        api = Api(c)
        invalid = api.post("", t["writer"], {"name": "a", "type": "postgres", "settings": {"port": "abc"}})
        assert invalid.status_code == 400
        body = invalid.json()
        assert body["code"] == "invalid" and isinstance(body["error"], str)
        assert body["fields"]["host"] == "is required" and body["fields"]["database"] == "is required" and isinstance(body["fields"]["port"], str)
        assert "name" in api.post("", t["writer"], {"name": "none", "type": "sqlite", "settings": {"file": "a.db"}}).json()["fields"]
        assert "type" in api.post("", t["writer"], {"name": "a", "type": "nonsense", "settings": {}}).json()["fields"]
        assert api.post("", t["writer"], {"settings": {}}).status_code == 400
        assert api.post("", t["writer"], {"name": "a", "type": "sqlite", "settings": {"file": "a.db"}}).status_code == 201
        dup = api.post("", t["writer"], {"name": "a", "type": "sqlite", "settings": {"file": "a.db"}})
        assert dup.status_code == 409 and dup.json()["code"] == "exists"
        stale = api.put("/a", t["writer"], {"settings": {"file": "b.db"}, "expectedVersion": 9})
        assert stale.status_code == 409 and stale.json()["code"] == "version_conflict"


def test_put_returns_the_record_and_restart_needed_a_key_left_out_is_kept_null_clears_secret_ref_points(tmp_path):
    with rig(str(tmp_path), USERS) as (cli, c, t, audit):
        api = Api(c)
        api.post("", t["writer"], {"name": "main", "type": "postgres", "settings": settings()})
        use = CliConnectionUse(kind="setting", provider="p", section="s", key="k", requires_restart=True)
        cli.builder.connections.add_usage_provider(lambda n: [use])
        put = api.put("/main", t["writer"], {"settings": {"host": "other.example.com", "password": PASSWORD}, "expectedVersion": 1})
        assert put.status_code == 200
        body = put.json()
        assert (body["name"], body["version"], body["settings"]["host"], body["secrets"]["password"]) == ("main", 2, "other.example.com", {"isSet": True})
        assert body["restartNeeded"] == [{"kind": "setting", "provider": "p", "section": "s", "key": "k", "requiresRestart": True}]
        assert cli.builder.secrets.get_sync("connection:main:password") == PASSWORD
        c.portal.call(lambda: cli.builder.secrets.set("shared:pw", "shared-password-1"))
        ref = api.put("/main", t["writer"], {"settings": {"password": {"secretRef": "shared:pw"}}, "expectedVersion": 2})
        assert ref.json()["secrets"]["password"] == {"isSet": True, "secretRef": "shared:pw"}
        bad = api.put("/main", t["writer"], {"settings": {"password": {"secretRef": "missing"}}, "expectedVersion": 3}).json()
        # a writer who is not an administrator hears the one message of every refusal
        assert bad["code"] == "invalid" and bad["fields"]["password"] == "that secret does not exist or you may not use it"
        cleared = api.put("/main", t["writer"], {"settings": {"password": None}, "expectedVersion": 3})
        assert cleared.json()["secrets"]["password"] == {"isSet": False}
        assert api.put("/ghost", t["writer"], {"settings": {}}).status_code == 404


def test_delete_409_in_use_with_the_users_unless_force_true_404_when_missing(tmp_path):
    with rig(str(tmp_path), USERS) as (cli, c, t, audit):
        api = Api(c)
        api.post("", t["writer"], {"name": "main", "type": "sqlite", "settings": {"file": "a.db"}})
        cli.builder.connections.add_usage_provider(lambda n: [CliConnectionUse(kind="source", source="orders")])
        blocked = api.delete("/main", t["writer"])
        assert blocked.status_code == 409
        assert blocked.json()["code"] == "in_use" and blocked.json()["usedBy"] == [{"kind": "source", "source": "orders"}]
        assert api.delete("/main?force=true", t["writer"]).json() == {"deleted": True}
        assert api.delete("/main", t["writer"]).status_code == 404


def test_default_moves_it_a_kind_fixed_in_code_is_409_default_in_code_and_code_records_are_read_only(tmp_path):
    with rig(str(tmp_path), USERS) as (cli, c, t, audit):
        api = Api(c)
        api.post("", t["writer"], {"name": "a", "type": "sqlite", "settings": {"file": "a.db"}})
        api.post("", t["writer"], {"name": "b", "type": "sqlite", "settings": {"file": "b.db"}})
        moved = api.put("/b/default", t["writer"]).json()
        assert moved["name"] == "b" and moved["isDefault"] is True
        assert api.put("/ghost/default", t["writer"]).status_code == 404
        cli.builder.add_connection("host", type="redis", settings={"host": "cache", "password": "plain-literal-1"}, default=True)
        api.post("", t["writer"], {"name": "r2", "type": "redis", "settings": {"host": "r2"}})
        fixed = api.put("/r2/default", t["writer"])
        assert fixed.status_code == 409 and fixed.json()["code"] == "default_in_code"
        items = {i["name"]: i for i in api.get("?kind=redis", t["reader"]).json()["items"]}
        assert (items["host"]["origin"], items["host"]["isDefault"], items["host"]["defaultInCode"]) == ("code", True, True)
        assert "defaultInCode" not in items["r2"]
        ro = api.put("/host", t["writer"], {"settings": {}, "expectedVersion": 1})
        assert ro.status_code == 409 and ro.json()["code"] == "read_only_origin"
        assert api.delete("/host", t["writer"]).json()["code"] == "read_only_origin"


def test_choices_work_with_connections_read_config_read_or_data_admin_alone_403_with_none_kind_and_types_filter_plain_array(tmp_path):
    with rig(str(tmp_path), USERS) as (cli, c, t, audit):
        api = Api(c)
        api.post("", t["writer"], {"name": "a", "type": "postgres", "description": "orders", "settings": {"host": "h", "database": "d"}})
        api.post("", t["writer"], {"name": "b", "type": "mysql", "settings": {"host": "h", "database": "d"}})
        api.post("", t["writer"], {"name": "r", "type": "redis", "settings": {"host": "r"}})
        for token in (t["reader"], t["cfg"], t["dataadmin"]):
            res = api.get("/choices", token)
            assert res.status_code == 200 and isinstance(res.json(), list) and len(res.json()) == 3
        assert api.get("/choices", t["nobody"]).status_code == 403
        assert api.get("/choices", None).status_code == 401
        sql = api.get("/choices?kind=sql", t["cfg"]).json()
        assert [x["name"] for x in sql] == ["a", "b"]
        assert sql[0] == {"name": "a", "type": "postgres", "kind": "sql", "description": "orders", "isDefault": True}
        assert [x["name"] for x in api.get("/choices?types=mysql,redis", t["cfg"]).json()] == ["b", "r"]


def test_tests_answer_200_with_ok_true_or_false_a_name_takes_the_stored_secrets_the_limit_is_429(tmp_path):
    with rig(str(tmp_path), USERS) as (cli, c, t, audit):
        api = Api(c)
        seen: list[str] = []

        async def tester(conn):
            seen.append(conn.connection_string or "")
            if conn.settings.get("host") == "down.example.com":
                return CliConnectionTesterResult(ok=False, message=f"no route to {conn.connection_string}")
            return CliConnectionTesterResult(ok=True, server_version="16.1")

        cli.builder.add_connection_tester("postgres", tester)
        api.post("", t["writer"], {"name": "main", "type": "postgres", "settings": settings()})
        stored = api.post("/main/test", t["writer"])
        assert stored.status_code == 200
        assert stored.json()["ok"] is True and stored.json()["serverVersion"] == "16.1" and isinstance(stored.json()["latencyMs"], (int, float))
        unsaved = api.post("/test", t["writer"], {"type": "postgres", "name": "main", "settings": {"host": "down.example.com", "database": "app", "username": "app", "password": PASSWORD}})
        assert unsaved.status_code == 200 and unsaved.json()["ok"] is False
        assert quote(PASSWORD, safe="!*'()") in seen[-1]
        assert PASSWORD not in unsaved.json()["message"] and quote(PASSWORD, safe="!*'()") not in unsaved.json()["message"]
        assert api.post("/ghost/test", t["writer"]).status_code == 404
        invalid = api.post("/test", t["writer"], {"type": "postgres", "settings": {"host": "h"}})
        assert invalid.status_code == 400 and "database" in invalid.json()["fields"]
        last = 0
        for _ in range(12):
            r = api.post("/main/test", t["writer"])
            last = r.status_code
            if r.status_code == 429:
                assert r.json()["code"] == "rate_limited"
                break
        assert last == 429
        # the limit is per caller
        assert api.post("/main/test", t["root"]).status_code == 200


def test_the_limit_is_exactly_10_per_minute_the_11th_is_refused(tmp_path):
    with rig(str(tmp_path), USERS) as (cli, c, t, audit):
        api = Api(c)

        async def ok(connection):
            return CliConnectionTesterResult(ok=True)

        cli.builder.add_connection_tester("sqlite", ok)
        api.post("", t["writer"], {"name": "a", "type": "sqlite", "settings": {"file": "a.db"}})
        assert [api.post("/a/test", t["writer"]).status_code for _ in range(11)] == [200] * 10 + [429]


def test_audit_create_update_delete_default_and_test_are_recorded_with_the_name_and_the_actor_never_a_value(tmp_path):
    with rig(str(tmp_path), USERS) as (cli, c, t, audit):
        api = Api(c)

        async def ok(connection):
            return CliConnectionTesterResult(ok=True)

        cli.builder.add_connection_tester("postgres", ok)
        api.post("", t["writer"], {"name": "main", "type": "postgres", "settings": settings()})
        api.post("", t["writer"], {"name": "two", "type": "postgres", "settings": settings()})
        api.put("/main", t["writer"], {"settings": {"host": "x.example.com", "password": PASSWORD}, "expectedVersion": 1})
        api.put("/two/default", t["writer"])
        api.post("/main/test", t["writer"])
        api.delete("/main", t["writer"])
        time.sleep(0.03)
        assert [f"{e.event}:{e.details}:{e.actor}" for e in audit.entries] == [
            "connections.create:main:writer", "connections.create:two:writer", "connections.update:main:writer",
            "connections.default:two:writer", "connections.test:main:writer", "connections.delete:main:writer",
        ]
        assert PASSWORD not in json.dumps([vars(e) for e in audit.entries], default=str)


def test_no_response_body_of_any_route_contains_the_password(tmp_path):
    with rig(str(tmp_path), USERS) as (cli, c, t, audit):
        api = Api(c)

        async def failing(conn):
            return CliConnectionTesterResult(ok=False, message=f"failed {conn.connection_string} password={PASSWORD}")

        cli.builder.add_connection_tester("postgres", failing)
        api.post("", t["writer"], {"name": "main", "type": "postgres", "settings": settings(connectionString=f"postgres://x:{PASSWORD}@h/d")})
        api.get("", t["writer"])
        api.get("/main", t["writer"])
        api.get("/choices", t["writer"])
        api.post("/main/test", t["writer"])
        api.put("/main", t["writer"], {"settings": {"host": "y", "password": PASSWORD}, "expectedVersion": 1})
        api.post("/test", t["writer"], {"type": "postgres", "settings": settings()})
        for body in api.bodies:
            assert PASSWORD not in body
            assert quote(PASSWORD, safe="!*'()") not in body


def test_an_unprotected_server_reads_are_open_writes_are_refused_unless_allow_anonymous_admin(tmp_path):
    from fastapi.testclient import TestClient

    closed = create_cli_server(CliServerOptions(data_dir=str(tmp_path / "closed")))
    with TestClient(closed.app) as c:
        assert c.get(f"{C}/types").status_code == 200
        assert c.post(C, json={"name": "a", "type": "sqlite", "settings": {"file": "a.db"}}).status_code == 403
    opened = create_cli_server(CliServerOptions(data_dir=str(tmp_path / "open"), allow_anonymous_admin=True))
    with TestClient(opened.app) as c:
        assert c.post(C, json={"name": "a", "type": "sqlite", "settings": {"file": "a.db"}}).status_code == 201
