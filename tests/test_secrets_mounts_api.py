"""The mount routes and commands (spec 1b.8/1b.9a): permissions, status codes, pages, tests with a rate limit, no value or credential in any answer or audit entry.

Ported from cli-server-node ``src/__tests__/secrets-mounts-api.test.ts``."""

from __future__ import annotations

import json
import os

from fastapi.testclient import TestClient

from qodalis_cli import CliServerOptions, create_cli_server

from .command_helpers import V1, run_command, sub_permissions
from .secrets_helpers import rig
from .secrets_mount_helpers import FakeBackend

TOKEN = "tok-api-secret-0001"
VALUE = "db-password-in-the-backend-77"
USERS = {
    "reader": ["secrets:read", "commands:execute"],
    "writer": ["secrets:read", "secrets:write", "commands:execute"],
    "admin": ["secrets:read", "secrets:write", "secrets:reveal", "secrets:admin", "commands:execute"],
}
BODY = {"id": "prod", "path": "vault/prod", "backend": "fake", "settings": {"address": "https://v.example", "token": TOKEN}, "description": "Production vault"}
S = f"{V1}/secrets"


def backend() -> FakeBackend:
    b = FakeBackend(versions=False)
    b.set("db/password", type="text", value=VALUE)
    b.set("app/config", type="keyvalue", fields={"host": "db.internal"})
    return b


def options(tmp_path, fake: FakeBackend) -> CliServerOptions:
    def configure(b):
        b.add_secret_backend(fake)
        b.add_secret_mount("fromcode", {"path": "codevault", "backend": "fake", "settings": {"address": "a", "token": TOKEN}})

    return CliServerOptions(data_dir=str(tmp_path), secrets={"mount_test_rate_limit": {"max": 3, "window_ms": 60_000}}, configure=configure)


class Api:
    def __init__(self, c, t, audit, fake):
        self.c, self.t, self.audit, self.fake = c, t, audit, fake

    def call(self, method, url, who, body=None):
        return self.c.request(method.upper(), f"{S}{url}", headers={"Authorization": f"Bearer {self.t[who]}"} if who else {}, **({} if body is None else {"json": body}))

    def audited(self) -> str:
        return " ".join(f"{e.event} {e.details}" for e in self.audit.entries)


def with_rig(tmp_path):
    fake = backend()
    return rig(str(tmp_path), USERS, options(tmp_path, fake)), fake


class TestTheMountRoutes:
    def test_lists_the_backends_with_their_fields_and_what_they_can_do_a_code_mount_is_listed_read_only(self, tmp_path):
        ctx, fake = with_rig(tmp_path)
        with ctx as (cli, c, t, audit):
            a = Api(c, t, audit, fake)
            backends = a.call("get", "/-/backends", "reader").json()
            assert backends[0]["id"] == "fake" and backends[0]["title"] == "Fake vault" and backends[0]["capabilities"] == {"write": True, "versions": False, "list": True}
            assert [[f["key"], f["type"]] for f in backends[0]["fields"]] == [["address", "string"], ["token", "secret"]]
            listed = a.call("get", "/-/mounts", "reader").json()
            assert listed["total"] == 1
            m = listed["items"][0]
            assert (m["id"], m["origin"], m["state"], m["count"], m["path"]) == ("fromcode", "code", "ok", 2, "codevault")
            assert TOKEN not in json.dumps(listed)

    def test_creates_201_shows_lists_a_page_updates_refreshes_and_removes_a_mount_its_secrets_appear_in_the_vault_and_leave_with_it(self, tmp_path):
        ctx, fake = with_rig(tmp_path)
        with ctx as (cli, c, t, audit):
            a = Api(c, t, audit, fake)
            created = a.call("post", "/-/mounts", "admin", BODY)
            assert created.status_code == 201
            body = created.json()
            for key, value in {"id": "prod", "path": "vault/prod", "backend": "fake", "origin": "stored", "state": "ok", "count": 2, "writable": True, "refreshSeconds": 300, "version": 1}.items():
                assert body[key] == value, key
            assert body["secrets"] == {"token": {"isSet": True}} and body["settings"] == {"address": "https://v.example"}
            assert TOKEN not in json.dumps(body)
            assert a.call("get", "/-/mounts/prod", "reader").json()["id"] == "prod"
            page = a.call("get", "/-/mounts?page=1&size=1", "reader").json()
            assert page["total"] == 2 and len(page["items"]) == 1
            listed = a.call("get", "?folder=vault/prod", "reader").json()
            assert [i["name"] for i in listed["items"]] == ["vault/prod/app/config", "vault/prod/db/password"]
            assert VALUE not in json.dumps(listed)
            overview = a.call("get", "/overview", "reader").json()
            assert any(m["id"] == "prod" and m["path"] == "vault/prod" and m["backend"] == "fake" and m["state"] == "ok" and m["count"] == 2 for m in overview["mounts"])
            folder = next(f for f in a.call("get", "/folders", "reader").json() if f["path"] == "vault/prod")
            assert folder["count"] == 2 and folder["mount"] == "prod"
            upd = a.call("put", "/-/mounts/prod", "admin", {"description": "Prod", "refreshSeconds": 60, "expectedVersion": 1})
            assert upd.status_code == 200
            assert (upd.json()["description"], upd.json()["refreshSeconds"], upd.json()["version"]) == ("Prod", 60, 2)
            assert a.call("put", "/-/mounts/prod", "admin", {"description": "x", "expectedVersion": 1}).status_code == 409
            refreshed = a.call("post", "/-/mounts/prod/refresh", "admin").json()
            assert refreshed["id"] == "prod" and refreshed["state"] == "ok"
            assert a.call("delete", "/-/mounts/prod", "admin").json() == {"deleted": True}
            assert a.call("get", "/-/mounts/prod", "reader").status_code == 404
            assert a.call("get", "/vault/prod/db/password", "reader").status_code == 404
            text = a.audited()
            assert "secrets.mount.create" in text
            for secret in (TOKEN, VALUE):
                assert secret not in text

    def test_needs_secrets_read_to_look_and_secrets_admin_to_change(self, tmp_path):
        ctx, fake = with_rig(tmp_path)
        with ctx as (cli, c, t, audit):
            a = Api(c, t, audit, fake)
            assert a.call("get", "/-/mounts", None).status_code == 401
            for method, url, body in [("post", "/-/mounts", BODY), ("post", "/-/mounts/test", {"backend": "fake", "settings": {}}), ("post", "/-/mounts/fromcode/refresh", None),
                                      ("post", "/-/mounts/fromcode/test", None), ("delete", "/-/mounts/fromcode", None)]:
                assert a.call(method, url, "writer", body).status_code == 403, url
            assert a.call("delete", "/-/mounts/fromcode", "admin").json()["code"] == "read_only_origin"

    def test_an_anonymous_caller_of_a_server_without_sign_in_is_refused_the_mount_routes_that_change_anything(self, tmp_path):
        fake = backend()
        cli = create_cli_server(CliServerOptions(data_dir=str(tmp_path), configure=lambda b: b.add_secret_backend(fake)))
        with TestClient(cli.app) as c:
            assert c.post(f"{S}/-/mounts", json=BODY).status_code == 403
            assert c.post(f"{S}/-/mounts/test", json={"backend": "fake", "settings": {"address": "a", "token": TOKEN}}).status_code == 403
            assert c.get(f"{S}/-/mounts").status_code == 200

    def test_validates_a_field_problem_is_400_with_fields_a_path_over_another_mount_or_over_builtin_secrets_is_409_a_bad_id_is_400(self, tmp_path):
        ctx, fake = with_rig(tmp_path)
        with ctx as (cli, c, t, audit):
            a = Api(c, t, audit, fake)
            missing = a.call("post", "/-/mounts", "admin", {**BODY, "settings": {"address": "x"}})
            assert missing.status_code == 400
            assert missing.json()["code"] == "invalid" and missing.json()["fields"] == {"token": "is required"}
            assert "unknown" in a.call("post", "/-/mounts", "admin", {**BODY, "backend": "nope"}).json()["fields"]["backend"]
            assert a.call("post", "/-/mounts", "admin", {**BODY, "path": "codevault/inner"}).json()["code"] == "overlaps"
            assert a.call("put", "/team/db", "writer", {"value": "abc12345"}).status_code == 201
            assert a.call("post", "/-/mounts", "admin", {**BODY, "path": "team"}).json()["code"] == "not_empty"
            assert a.call("post", "/-/mounts", "admin", {**BODY, "id": "bad id"}).status_code == 400
            assert a.call("get", "/-/mounts/bad%20id", "reader").status_code == 400
            assert a.call("get", "/-/mounts?page=0", "reader").status_code == 400

    def test_tests_before_saving_and_after_the_message_holds_no_credential_the_tests_are_rate_limited_429_a_field_problem_gives_the_slot_back(self, tmp_path):
        ctx, fake = with_rig(tmp_path)
        with ctx as (cli, c, t, audit):
            a = Api(c, t, audit, fake)
            post = lambda b: a.call("post", "/-/mounts/test", "admin", b)  # noqa: E731
            # a body that fails validation ran nothing: its slot is given back (three tests are allowed in this rig)
            for _ in range(4):
                assert post({"backend": "fake", "settings": {}}).status_code == 400
            ok = post({"backend": "fake", "settings": {"address": "a", "token": TOKEN}})
            assert ok.status_code == 200
            body = ok.json()
            assert body["ok"] is True and body["serverVersion"] == "1.2.3" and body["secrets"] == 2
            fake.fail = "permission denied"
            bad = post({"backend": "fake", "settings": {"address": "a", "token": TOKEN}}).json()
            assert bad["ok"] is False and "permission denied" in bad["message"] and TOKEN not in bad["message"]
            saved = a.call("post", "/-/mounts/fromcode/test", "admin")
            assert saved.status_code == 200 and saved.json()["ok"] is False and TOKEN not in saved.json()["message"]
            limited = post({"backend": "fake", "settings": {"address": "a", "token": TOKEN}})
            assert limited.status_code == 429
            assert limited.json()["code"] == "rate_limited" and isinstance(limited.json()["retryAfterSeconds"], int)

    def test_a_mounted_secret_can_be_revealed_audited_written_through_when_the_backend_writes_and_refuses_what_the_backend_cannot_do_with_409(self, tmp_path):
        ctx, fake = with_rig(tmp_path)
        with ctx as (cli, c, t, audit):
            a = Api(c, t, audit, fake)
            assert a.call("post", "/-/mounts", "admin", BODY).status_code == 201
            reveal = a.call("post", "/vault/prod/db/password/-/reveal", "admin", {"reason": "checking it"})
            assert reveal.status_code == 200 and reveal.json() == {"value": VALUE}
            assert VALUE not in a.audited()
            put = a.call("put", "/vault/prod/new/one", "writer", {"value": "brand-new-value-1"})
            assert put.status_code == 201
            assert (put.json()["name"], put.json()["mount"], put.json()["readable"]) == ("vault/prod/new/one", "prod", True)
            assert fake.items["new/one"].value == "brand-new-value-1"
            assert [c_ for c_ in fake.calls if c_.startswith("put")] == ["put new/one"]
            for method, url, who, body in [
                ("get", "/vault/prod/db/password/-/versions", "reader", None),
                ("post", "/vault/prod/db/password/-/versions/1/restore", "writer", None),
                ("put", "/vault/prod/db/password/-/rules", "admin", {"rules": []}),
                ("post", "/folders/vault/prod/db/-/rename", "admin", {"to": "vault/prod/data"}),
            ]:
                r = a.call(method, url, who, body)
                assert r.status_code == 409, url
                assert r.json()["code"] == "mounted", url
            assert a.call("delete", "/vault/prod/new/one", "writer").json() == {"deleted": True}
            assert "new/one" not in fake.items
            # a read-only mount answers 409 to a write
            assert a.call("put", "/-/mounts/prod", "admin", {"readOnly": True, "expectedVersion": 1}).status_code == 200
            assert a.call("put", "/vault/prod/db/password", "writer", {"value": "changed-12345"}).json()["code"] == "mounted"


class TestTheMountCommands:
    def test_declare_the_permission_of_their_routes(self, tmp_path):
        ctx, fake = with_rig(tmp_path)
        with ctx as (cli, c, t, audit):
            perms = sub_permissions(cli, "secrets")
            for name, expected in {"mounts": ["secrets:read"], "mount-backends": ["secrets:read"], "mount-add": ["secrets:admin"], "mount-test": ["secrets:admin"],
                                   "mount-refresh": ["secrets:admin"], "mount-rm": ["secrets:admin"]}.items():
                assert perms[name] == expected

    def test_add_a_credential_from_a_file_of_secrets_input_never_an_argument_list_test_refresh_and_remove_json_answers_what_the_api_answers(self, tmp_path):
        ctx, fake = with_rig(tmp_path)
        with ctx as (cli, c, t, audit):
            a = Api(c, t, audit, fake)
            os.makedirs(tmp_path / "secrets-input", exist_ok=True)
            (tmp_path / "secrets-input" / "vault-token").write_text(f"{TOKEN}\n")
            assert run_command(c, cli, "secrets mount-add vault/prod --backend fake --setting address=https://v.example --secret token=@vault-token", t["writer"]).status == 403
            added = run_command(c, cli, "secrets mount-add vault/prod --backend fake --id prod --setting address=https://v.example --secret token=@vault-token --json", t["admin"])
            info = json.loads(added.text)
            assert (info["id"], info["state"], info["count"]) == ("prod", "ok", 2)
            assert TOKEN not in added.text
            assert "never taken from an argument" in run_command(c, cli, "secrets mount-add vault/x --backend fake --secret token=plain-on-the-line --setting address=a", t["admin"]).plain
            listed = json.loads(run_command(c, cli, "secrets mounts --json", t["reader"]).text)
            assert sorted(m["id"] for m in listed["items"]) == ["fromcode", "prod"] and listed["total"] == 2
            assert '"fake"' in run_command(c, cli, "secrets mount-backends --json", t["reader"]).text
            assert json.loads(run_command(c, cli, "secrets mount-test prod --json", t["admin"]).text)["ok"] is True
            assert json.loads(run_command(c, cli, "secrets mount-refresh prod --json", t["admin"]).text)["state"] == "ok"
            assert "Removed" in run_command(c, cli, "secrets mount-rm prod", t["admin"]).plain
            assert "no mount" in run_command(c, cli, "secrets mount-rm prod", t["admin"]).plain
            text = a.audited()
            assert "secrets.mount.create" in text and TOKEN not in text
