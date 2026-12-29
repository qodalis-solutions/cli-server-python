"""The vault parts of import, export and restore (spec 1b.7): ``preview_put`` (what a write would do, nothing done), ``put_many`` (all or nothing, in the records, the
values and the store) and ``export_items`` (what an export holds); and the same three through a caller's view."""

from __future__ import annotations

import json
import os

import pytest

from qodalis_cli.secrets.cli_secrets import CliSecrets
from qodalis_cli.secrets.secret_access import SecretPerson
from qodalis_cli_server_abstractions import CliSecretError, CliSecretPut, SecretFieldsError, SecretForbiddenError, SecretNotFoundError, SecretTypeChangeError

from .secrets_core_helpers import code_of, make_vault

KEY2 = (bytes([2]) * 32).hex()


class Log:
    def __init__(self) -> None:
        self.messages: list[str] = []

    def debug(self, message, *args) -> None:
        self.messages.append(str(message) % args if args else str(message))

    info = warning = error = debug


async def vault_in(directory: str, **more) -> CliSecrets:
    s = make_vault(directory, **more)
    await s.start()
    return s


def text(value: str, **more) -> CliSecretPut:
    return CliSecretPut(type="text", value=value, **more)


def snapshot(s: CliSecrets) -> dict:
    return {"records": {k: r.to_json() for k, r in s._records.items()}, "values": dict(s._values)}


class TestPreviewPut:
    async def test_says_create_update_or_same_and_does_nothing(self, tmp_path):
        s = await vault_in(str(tmp_path))
        assert await s.preview_put("db", text("db-value-12345")) == {"action": "create", "type": "text", "fields": []}
        assert s.describe_sync("db") is None
        await s.put("db", text("db-value-12345"))
        before = snapshot(s)
        assert (await s.preview_put("db", text("db-value-12345")))["action"] == "same"
        assert (await s.preview_put("db", text("another-value-1")))["action"] == "update"
        assert (await s.preview_put("db", text("db-value-12345", description="Now described")))["action"] == "update"
        assert snapshot(s) == before
        assert s.describe_sync("db").version == 1

    async def test_the_fields_are_names_never_values(self, tmp_path):
        s = await vault_in(str(tmp_path))
        p = await s.preview_put("app", CliSecretPut(type="keyvalue", fields={"HOST": "h.example.com", "PASS": "pw-123456789"}))
        assert p == {"action": "create", "type": "keyvalue", "fields": ["HOST", "PASS"]}
        assert "pw-123456789" not in json.dumps(p) and "h.example.com" not in json.dumps(p)

    async def test_raises_what_the_put_would_raise(self, tmp_path):
        s = await vault_in(str(tmp_path))
        await s.put("typed", CliSecretPut(type="login", fields={"password": "pw-12345678"}))
        assert await code_of(s.preview_put("typed", text("a-text-value"))) == "type_change"
        assert await code_of(s.preview_put("a@nope", text("env-value-123"))) == "invalid"
        assert await code_of(s.preview_put("nobase@prod", text("env-value-123"))) == "no_base"
        with pytest.raises(SecretFieldsError):
            await s.preview_put("bad-login", CliSecretPut(type="login", fields={"nonsense": "x"}))
        await s.put("m", CliSecretPut(value="managed-value-1", managed=True))
        assert await code_of(s.preview_put("m", text("other-value-123"))) == "managed"


class TestPutMany:
    async def test_writes_in_order_a_base_before_its_environment_values(self, tmp_path):
        s = await vault_in(str(tmp_path))
        out = await s.put_many([("api", text("api-base-value-1")), ("api@prod", text("api-prod-value-1")), ("other", text("other-value-12"))])
        assert [i.name for i in out] == ["api", "api", "other"]
        assert s.get_sync("api") == "api-base-value-1" and s.get_sync("api@prod", None, True) == "api-prod-value-1"
        assert (await s.put_many([])) == []

    async def test_a_value_that_is_refused_puts_back_the_ones_before_it(self, tmp_path):
        s = await vault_in(str(tmp_path))
        await s.put("keep", text("keep-value-123"))
        await s.put("typed", CliSecretPut(type="login", fields={"password": "pw-12345678"}))
        before = snapshot(s)
        on_disk = open(os.path.join(str(tmp_path), "secrets.json"), encoding="utf-8").read()
        with pytest.raises(SecretTypeChangeError):
            await s.put_many([("keep", text("keep-changed-1")), ("fresh", text("fresh-value-12")), ("typed", text("a-text-value"))])
        assert snapshot(s) == before
        assert s.get_sync("keep") == "keep-value-123" and s.describe_sync("fresh") is None
        assert open(os.path.join(str(tmp_path), "secrets.json"), encoding="utf-8").read() == on_disk
        again = await vault_in(str(tmp_path))
        assert again.get_sync("keep") == "keep-value-123" and again.describe_sync("fresh") is None
        again.stop()
        s.stop()

    async def test_a_store_that_fails_half_way_puts_back_records_values_and_the_store(self, tmp_path):
        s = await vault_in(str(tmp_path))
        await s.put("api", text("before-restore-1"))
        before = snapshot(s)
        on_disk = open(os.path.join(str(tmp_path), "secrets.json"), encoding="utf-8").read()
        original = s._store.put
        calls: list[int] = []

        async def failing(*args, **kwargs):
            calls.append(1)
            if len(calls) == 3:
                raise RuntimeError("disk full")
            return await original(*args, **kwargs)

        s._store.put = failing
        try:
            with pytest.raises(RuntimeError, match="disk full"):
                await s.put_many([("api", text("changed-value-12")), ("one", text("one-value-1234")), ("two", text("two-value-1234"))])
        finally:
            s._store.put = original
        assert snapshot(s) == before
        assert s.get_sync("api") == "before-restore-1" and s.describe_sync("api").version == 1
        assert s.describe_sync("one") is None and s.describe_sync("two") is None
        assert s.get_sync("api") == "before-restore-1"
        again = await vault_in(str(tmp_path))
        assert again.get_sync("api") == "before-restore-1" and again.describe_sync("one") is None
        again.stop()
        s.stop()
        assert json.loads(open(os.path.join(str(tmp_path), "secrets.json"), encoding="utf-8").read())["items"][0]["name"] == "api"
        assert json.loads(on_disk)["items"][0]["name"] == "api"

    async def test_a_new_environment_value_is_deleted_again_when_a_later_write_fails(self, tmp_path):
        s = await vault_in(str(tmp_path))
        await s.put("api", text("api-base-value-1"))
        with pytest.raises(CliSecretError, match="no secret zzz"):
            await s.put_many([("api@prod", text("api-prod-value-1")), ("zzz@prod", text("no-base-value-1"))])
        assert s.describe_sync("api@prod") is None
        assert [i.name for i in (await s.list())["items"]] == ["api"]
        s.stop()


class TestExportItems:
    async def test_the_items_hold_the_values_in_the_order_of_the_node_export(self, tmp_path):
        s = await vault_in(str(tmp_path))
        await s.put("prod/db", CliSecretPut(type="login", fields={"username": "ann", "password": "db-password-1"}, description="Main database"))
        await s.put("prod/db", CliSecretPut(fields={"password": "db-password-2"}))
        await s.put("api-key", text("api-key-value-1", expires_at="2031-01-01T00:00:00.000Z", rotate_every_days=30, on_expiry="block"))
        await s.put("api-key@prod", text("api-key-prod-1"))
        out = s.export_items()
        assert out["skipped"] == 0
        assert [(i["name"], i.get("environment")) for i in out["items"]] == [("api-key", None), ("api-key", "prod"), ("prod/db", None)]
        base = out["items"][0]
        assert list(base) == ["name", "type", "fields", "owner", "expiresAt", "rotateEveryDays", "onExpiry", "version", "createdAt", "updatedAt", "rotatedAt"]
        assert base["fields"] == {"value": "api-key-value-1"} and base["rotateEveryDays"] == 30 and base["onExpiry"] == "block" and base["owner"] is None
        assert list(out["items"][1])[:3] == ["name", "environment", "type"]
        db = out["items"][2]
        assert db["fields"] == {"username": "ann", "password": "db-password-2"} and db["description"] == "Main database" and db["version"] == 2
        assert "history" not in db
        s.stop()

    async def test_history_only_when_asked_and_paths_keep_a_secret_or_what_is_below_a_folder(self, tmp_path):
        s = await vault_in(str(tmp_path))
        await s.put("prod/db", CliSecretPut(type="login", fields={"username": "ann", "password": "db-password-1"}, by="ann", comment="first"))
        await s.put("prod/db", CliSecretPut(fields={"password": "db-password-2"}))
        await s.put("prod2/x", text("x-value-123456"))
        await s.put("api-key", text("api-key-value-1"))
        with_history = s.export_items(["prod", "/api-key/"], True)["items"]
        assert [i["name"] for i in with_history] == ["api-key", "prod/db"]
        h = with_history[1]["history"]
        assert len(h) == 1 and h[0]["version"] == 1 and h[0]["fields"] == {"username": "ann", "password": "db-password-1"}
        assert h[0]["createdBy"] == "ann" and h[0]["comment"] == "first"
        assert list(h[0])[:3] == ["version", "fields", "createdAt"]
        assert "history" not in with_history[0]
        assert "history" not in s.export_items(["prod"], False)["items"][0]
        assert [i["name"] for i in s.export_items(["prod"])["items"]] == ["prod/db"]
        s.stop()

    async def test_managed_secrets_are_left_out_and_one_this_server_cannot_open_is_counted(self, tmp_path):
        s = await vault_in(str(tmp_path))
        await s.put("plain", text("plain-value-123"))
        await s.put("m", CliSecretPut(value="managed-value-1", managed=True))
        s.stop()
        other = await vault_in(str(tmp_path), key=KEY2)
        out = other.export_items()
        assert out["items"] == [] and out["skipped"] == 1
        other.stop()

    async def test_no_value_in_a_log_of_the_vault(self, tmp_path):
        log = Log()
        s = await vault_in(str(tmp_path), logger=log)
        await s.put("api", text("log-leak-value-1"))
        before = snapshot(s)
        await s.preview_put("api", text("log-leak-value-2"))
        await s.put_many([("api", text("log-leak-value-3")), ("b", text("log-leak-value-4"))])
        s.export_items(None, True)
        assert not [m for m in log.messages if "log-leak" in m]
        assert before["records"]["api"]["version"] == 1
        s.stop()


class TestThroughAView:
    async def test_a_caller_needs_write_on_every_item_before_the_first_is_written_and_exports_what_it_may_read(self, tmp_path):
        s = await vault_in(str(tmp_path))
        await s.put("open/a", text("open-a-value-12"))
        await s.put("closed/b", text("closed-b-value-1"))
        await s.put_folder("closed", {"rules": [{"subject": {"kind": "user", "id": "admin"}, "actions": ["admin"]}]})
        ann = s.for_caller(SecretPerson(user_id="u-1", user_name="ann", admin=False))
        assert [i["name"] for i in ann.export_items()["items"]] == ["open/a"]
        assert (await ann.preview_put("open/a", text("open-a-value-12")))["action"] == "same"
        with pytest.raises((SecretForbiddenError, SecretNotFoundError)):
            await ann.preview_put("closed/b", text("changed-value-12"))
        with pytest.raises((SecretForbiddenError, SecretNotFoundError)):
            await ann.put_many([("open/new", text("new-value-12345")), ("closed/b", text("changed-value-12"))])
        assert s.describe_sync("open/new") is None and s.get_sync("closed/b") == "closed-b-value-1"
        await ann.put_many([("open/new", text("new-value-12345"))])
        assert s.get_sync("open/new") == "new-value-12345"
        everything = s.for_caller(SecretPerson(admin=True))
        assert [i["name"] for i in everything.export_items()["items"]] == ["closed/b", "open/a", "open/new"]
        s.stop()
