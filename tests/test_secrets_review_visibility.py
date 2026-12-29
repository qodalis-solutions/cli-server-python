"""Security review, second round: no path tells a hidden secret from a missing one (access check, import preview, activity), the mount summaries follow the
rules of the vault, ``owner`` is a rules change, and ``name@env`` is no reference (findings 3, 5, 6, 7, 8).  Ported from cli-server-node
``src/__tests__/secrets-review-visibility.test.ts``."""

from __future__ import annotations

import json
import time
import urllib.parse
from typing import Any

import pytest
from qodalis_cli.secrets.secret_access import SecretPerson
from qodalis_cli.secrets.secrets_transfer import build_restore
from qodalis_cli_server_abstractions import (
    CliSecretBackendCapabilities,
    CliSecretBackendHealth,
    CliSecretBackendItem,
    CliSecretPut,
    CliSecretSetOptions,
    ICliSecretBackend,
    SecretForbiddenError,
)
from qodalis_cli_server_abstractions.config import CliConfigSettingDefinition

from .command_helpers import V1
from .secrets_helpers import rig

USERS = {
    "reader": ["secrets:read", "secrets:write", "commands:execute"],
    "inner": ["secrets:read", "commands:execute"],
    "outsider": ["secrets:read", "secrets:write", "commands:execute"],
    "writer": ["secrets:read", "secrets:write", "commands:execute"],
    "ruler": ["secrets:read", "secrets:write", "commands:execute"],
    "admin": ["secrets:read", "secrets:write", "secrets:reveal", "secrets:admin", "commands:execute"],
}


class FakeBackend(ICliSecretBackend):
    id = "fake"
    title = "Fake vault"
    capabilities = CliSecretBackendCapabilities(write=False, versions=False, list=True)

    def __init__(self) -> None:
        D = CliConfigSettingDefinition
        self.settings = [
            D(key="address", label="Address", type="string", default="", endpoint=True, validation={"required": True}),
            D(key="token", label="Token", type="secret", default=None, validation={"required": True}),
        ]

    def connect(self, settings: dict[str, Any], context: Any) -> Any:
        class Client:
            async def health(self):
                return CliSecretBackendHealth(ok=True)

            async def list(self, prefix):
                return [CliSecretBackendItem(name="one", type="text", value="mounted-value-1")]

            async def get(self, name):
                return CliSecretBackendItem(name=name, type="text", value="mounted-value-1") if name == "one" else None

        return Client()


class Rig:
    def __init__(self, cli, client, tokens, audit):
        self.cli, self.client, self.tokens, self.audit = cli, client, tokens, audit

    def call(self, method: str, url: str, who: str, body: Any = None):
        return self.client.request(method.upper(), f"{V1}/secrets{url}", headers={"Authorization": f"Bearer {self.tokens[who]}"}, **({} if body is None else {"json": body}))


@pytest.fixture
def r(tmp_path):
    with rig(str(tmp_path), USERS) as (cli, client, tokens, audit):
        cli.builder.add_secret_backend(FakeBackend())
        g = Rig(cli, client, tokens, audit)
        for name, value in [("/prod/db", "prod-db-value-1"), ("/prod/locked", "prod-locked-value-1"), ("/prod/inner/s", "prod-inner-value-1"), ("/prod/db2", "prod-db2-value-1"), ("/open/shared", "open-shared-value-1")]:
            assert g.call("put", name, "admin", {"value": value}).status_code == 201
        assert g.call("put", "/-/folders/prod", "admin", {"rules": [
            {"subject": {"kind": "group", "id": "readers"}, "actions": ["read"]}, {"subject": {"kind": "user", "id": "writer"}, "actions": ["write"]},
            {"subject": {"kind": "user", "id": "ruler"}, "actions": ["admin"]}]}).status_code == 200
        assert g.call("put", "/-/folders/prod/inner", "admin", {"rules": [{"subject": {"kind": "group", "id": "inners"}, "actions": ["read"]}]}).status_code == 200
        # `prod/locked` has rules of its own and takes nothing from the folders: only the group readers see it
        assert g.call("put", "/prod/locked/-/rules", "admin", {"rules": [{"subject": {"kind": "group", "id": "readers"}, "actions": ["read"]}], "inherit": False}).status_code == 200
        yield g


class TestAHiddenSecretAndAMissingOneAnswerAlike:
    def test_access_check_the_same_answer_for_both_and_no_folder_the_caller_may_not_read_in_effective(self, r):
        q = lambda name, who: r.call("get", f"/-/access/check?name={urllib.parse.quote(name, safe='')}&subject=user:x&action=read", who)  # noqa: E731
        hidden, missing, missing_open = q("prod/locked", "outsider"), q("prod/nothing", "outsider"), q("open/nothing", "outsider")
        for res in (hidden, missing, missing_open):
            assert (res.status_code, res.json()["code"]) == (404, "not_found")
        inner = q("prod/inner/s", "inner")
        assert inner.status_code == 200
        assert "prod" not in inner.json()["effective"]
        assert "prod/inner" in inner.json()["effective"]
        access = r.call("get", "/prod/inner/s/-/access", "inner")
        assert "prod" not in access.json()["effective"]
        assert '"path": "prod"' not in json.dumps(access.json()["rules"]) and '"path":"prod"' not in json.dumps(access.json()["rules"])
        assert "prod" in q("prod/inner/s", "admin").json()["effective"]

    def test_import_preview_a_name_the_caller_may_create_reads_create_a_hidden_secret_that_has_the_name_reads_what_the_apply_step_does_a_refusal(self, r):
        preview = lambda name: r.call("post", "/import/preview", "writer", {"format": "json", "content": json.dumps({name: "imported-value-12"}), "folder": "prod", "keepNames": True})  # noqa: E731
        hidden = preview("locked").json()["items"][0]
        missing = preview("fresh").json()["items"][0]
        # The preview and the apply step use one decision: a row the apply step refuses is not previewed as ``create`` (a holder of ``write`` on the folder learns the name is taken; accepted)
        assert (missing["action"], missing.get("reason")) == ("create", None)
        assert (hidden["action"], hidden.get("reason")) == ("invalid", "you may not write here")
        rows = r.call("post", "/import/preview", "reader", {"format": "json", "content": json.dumps({"db": "imported-value-12", "fresh": "imported-value-13"}), "folder": "prod", "keepNames": True})
        assert [[x["action"], x.get("reason")] for x in rows.json()["items"]] == [["invalid", "you may not write here"], ["invalid", "you may not write here"]]


class TestTheMountSummariesFollowTheRulesOfTheVault:
    def test_a_person_without_rights_sees_no_mount_under_a_folder_they_may_not_read_and_no_address_credential_name_or_error(self, r):
        def mount(id_: str, folder: str) -> None:
            res = r.call("post", "/-/mounts", "admin", {"id": id_, "path": f"{folder}/{id_}", "backend": "fake", "settings": {"address": f"https://{id_}.internal.example", "token": "a-token-of-the-vault-1"}})
            assert res.status_code == 201, res.text

        mount("hidden", "prod")
        mount("shown", "open")
        admin_list = r.call("get", "/-/mounts", "admin").json()
        assert sorted(m["id"] for m in admin_list["items"]) == ["hidden", "shown"]
        assert "internal.example" in admin_list["items"][0]["settings"]["address"]
        listed = r.call("get", "/-/mounts", "outsider").json()
        assert [m["id"] for m in listed["items"]] == ["shown"] and listed["total"] == 1
        assert "internal.example" not in json.dumps(listed)
        assert listed["items"][0]["settings"] == {}
        assert listed["items"][0]["secrets"]["token"] == {"isSet": True}
        assert "lastError" not in listed["items"][0]
        assert r.call("get", "/-/mounts/hidden", "outsider").status_code == 404
        assert r.call("get", "/-/mounts/nothing", "outsider").status_code == 404
        assert r.call("get", "/-/mounts/hidden", "reader").status_code == 200
        assert r.call("get", "/-/mounts/shown", "outsider").status_code == 200
        overview = r.call("get", "/overview", "outsider").json()
        assert [m["id"] for m in overview["mounts"]] == ["shown"]
        assert sorted(m["id"] for m in r.call("get", "/overview", "admin").json()["mounts"]) == ["hidden", "shown"]
        assert overview["mounts"][0]["count"] == 1


class TestTheOwnerOfASecretIsPartOfItsRules:
    def test_a_writer_cannot_hand_a_secret_to_a_plugin_someone_with_the_admin_right_or_secrets_admin_can_the_commands_and_the_import_follow(self, r):
        refused = r.call("put", "/prod/db2", "writer", {"value": "rewritten-value-12", "owner": "weather"})
        assert (refused.status_code, refused.json()["code"]) == (403, "forbidden")
        assert (r.cli.builder.secrets.describe_sync("prod/db2").owner or None) is None
        assert r.call("put", "/prod/new-owned", "writer", {"value": "new-owned-value-1", "owner": "weather"}).status_code == 403
        assert r.call("put", "/prod/db2", "writer", {"value": "rewritten-value-13"}).status_code == 200
        assert r.call("put", "/prod/db2", "writer", {"value": "rewritten-value-14", "owner": None}).status_code == 200
        assert r.call("put", "/prod/db2", "ruler", {"value": "rewritten-value-15", "owner": "weather"}).status_code == 200
        assert r.call("put", "/prod/db2", "admin", {"value": "rewritten-value-16", "owner": None}).status_code == 200
        vault = r.cli.builder.secrets
        as_writer = vault.for_caller(SecretPerson(user_name="writer", admin=False))

        async def code(coro):
            try:
                await coro
            except Exception as e:  # noqa: BLE001
                return type(e).__name__
            return "ok"

        call = r.client.portal.call
        assert call(lambda: code(as_writer.preview_put("prod/db2", CliSecretPut(value="preview-value-123", owner="weather")))) == "SecretForbiddenError"
        assert call(lambda: code(as_writer.put_many([("prod/db2", CliSecretPut(value="batch-value-1234", owner="weather"))]))) == "SecretForbiddenError"
        assert call(lambda: code(as_writer.set("prod/db2", "set-value-123456", CliSecretSetOptions(owner="weather")))) == "SecretForbiddenError"
        restored = call(lambda: build_restore(as_writer, [{"name": "prod/zz", "type": "text", "fields": {"value": "restored-value-12"}, "owner": "weather"}], "writer"))
        assert [row["action"] if isinstance(row, dict) else row.action for row in restored.rows] == ["invalid"]
        assert (vault.describe_sync("prod/db2").owner or None) is None


class TestTheActivityOfASecretHoldsOnlyItsOwnEntries:
    def test_another_secret_whose_name_starts_with_this_one_does_not_leak_into_it_an_old_entry_is_read_strictly(self, r):
        assert r.call("put", "/db", "admin", {"value": "team-db-value-1"}).status_code == 201
        assert r.call("put", "/db:prod", "admin", {"value": "team-db-prod-value-1"}).status_code == 201
        assert r.call("post", "/db/-/reveal", "admin", {"reason": "checking things"}).status_code == 200
        assert r.call("post", "/db:prod/-/reveal", "admin", {"reason": "checking prod"}).status_code == 200
        entries = r.call("get", "/db/-/activity?kind=audit", "admin").json()["items"]
        assert sorted(e["event"] for e in entries) == ["secrets.create", "secrets.reveal"]
        assert not any(e["details"].startswith("db:prod") for e in entries)
        from qodalis_cli.secrets.secrets_controller import secret_of_audit

        old = {"timestamp": int(time.time() * 1000), "event": "secrets.reveal", "username": "x", "actor": "x", "details": "db:prod: checking prod"}
        assert secret_of_audit(old) == "db:prod"
        assert secret_of_audit({**old, "details": "db: a reason"}) == "db"
        assert secret_of_audit({**old, "details": "db#field: a reason"}) == "db"
        assert secret_of_audit({**old, "event": "secrets.import", "details": "db: 1 created"}) is None
        assert r.call("get", "/prod/locked/-/activity", "outsider").status_code == 404
        creates = [a for a in r.audit.entries if getattr(a, "event", None) == "secrets.create"]
        assert creates and all(isinstance((getattr(a, "properties", None) or {}).get("secret"), str) for a in creates)


class TestANameWithAtIsNoReference:
    async def test_the_vault_a_consumer_a_plugin_and_the_person_view_do_not_resolve_name_at_env_by_reference(self, r):
        vault = r.cli.builder.secrets
        call = r.client.portal.call
        await_ = lambda coro: call(lambda: coro)  # noqa: E731
        await_(vault.set("app/key", "base-key-value-12"))
        await_(vault.put("app/key@prod", CliSecretPut(value="prod-key-value-12")))
        assert vault.get_sync("app/key@prod") is None
        assert vault.get_sync("app/key@prod", None, True) == "prod-key-value-12"
        assert vault.use("flow:f").get_sync("app/key@prod") is None
        assert vault.use("flow:f").resolve_sync("secret://app/key@prod") is None
        assert vault.scoped("weather").get_sync("app/key@prod") is None
        assert vault.scoped("weather").resolve_sync("secret://app/key@prod") is None
        assert vault.resolve_sync("secret://app/key@prod") is None



class TestAFolderBodyWithRulesNullChangesNoRules:
    def test_is_judged_like_a_body_without_rules_a_writer_may_change_the_description_and_the_rules_stay(self, r):
        put = r.call("put", "/-/folders/prod", "writer", {"description": "Production", "rules": None})
        assert put.status_code == 200, put.text
        assert len(next(f for f in r.cli.builder.secrets.folder_records() if f["path"] == "prod")["rules"]) == 3
        assert r.call("put", "/-/folders/prod", "writer", {"rules": []}).status_code == 403
