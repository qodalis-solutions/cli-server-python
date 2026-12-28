"""The secrets service, second round: typed secrets, versions and restore, keepVersions, a store written by the first round, rekey over the history, an
unreadable history entry, and no value in anything the service lets out."""

from __future__ import annotations

import base64
import json
import os

import pytest

from qodalis_cli.secrets.cli_secrets import CliSecrets
from qodalis_cli.secrets.secret_crypto import seal_secret
from qodalis_cli.secrets.secret_key import CliSecretKeys, load_secret_keys
from qodalis_cli.secrets.secret_stores import JsonFileSecretStore
from qodalis_cli_server_abstractions import (
    CliSecretPut,
    CliSecretRecord,
    SecretFieldsError,
    SecretNotFoundError,
    SecretTooLargeError,
    SecretTypeChangeError,
    SecretVersionConflictError,
)

FIXTURE = os.path.join(os.path.dirname(__file__), "fixtures", "2026-12-28-connections-and-secrets-vectors.json")


class Log:
    def __init__(self) -> None:
        self.messages: list[str] = []

    def debug(self, message, *args) -> None:
        self.messages.append(str(message) % args if args else str(message))

    info = warning = error = debug


def keys_of(byte: int, tmp: str, previous: int | None = None) -> CliSecretKeys:
    env = {"QCLI_SECRETS_KEY": (bytes([byte]) * 32).hex()}
    if previous is not None:
        env["QCLI_SECRETS_KEY_PREVIOUS"] = (bytes([previous]) * 32).hex()
    return load_secret_keys(env, tmp, allow_generated=False)


@pytest.fixture
def file(tmp_path):
    return str(tmp_path / "secrets.json")


@pytest.fixture
def made(tmp_path, file):
    services: list[CliSecrets] = []

    def make(**options) -> CliSecrets:
        options.setdefault("store", JsonFileSecretStore(file))
        options.setdefault("keys", keys_of(1, str(tmp_path)))
        options.setdefault("logger", Log())
        service = CliSecrets(**options)
        services.append(service)
        return service

    yield make
    for service in services:
        service.stop()


def stored(file):
    with open(file, encoding="utf-8") as f:
        return json.load(f)


def raw(file):
    with open(file, encoding="utf-8") as f:
        return f.read()


class TestTypedSecrets:
    async def test_a_login_keeps_its_field_names_in_the_record_its_password_is_the_default_value_and_a_field_is_read_with_hash(self, made, file):
        s = made()
        await s.start()
        info = await s.put("prod/db", CliSecretPut(type="login", fields={"username": "ann", "password": "hunter2-hunter2", "url": "https://db.test"}))
        assert (info.name, info.type, info.fields, info.version, info.readable) == ("prod/db", "login", ["username", "password", "url"], 1, True)
        assert s.get_sync("prod/db") == "hunter2-hunter2"
        assert s.get_sync("prod/db", "username") == "ann"
        assert s.resolve_sync("secret://prod/db#url") == "https://db.test"
        assert s.resolve_sync("secret://prod/db#nope") is None
        assert s.resolve_sync("secret://prod/db") == "hunter2-hunter2"
        assert await s.resolve("secret://prod/db#username") == "ann"
        text = raw(file)
        assert "hunter2" not in text and "ann" not in text
        item = stored(file)["items"][0]
        assert item["format"] == 2 and item["type"] == "login" and item["fields"] == ["username", "password", "url"]

    async def test_a_json_secret_is_read_by_dot_path_a_keyvalue_by_key_a_file_and_a_certificate_carry_their_public_part(self, made, file):
        s = made()
        await s.start()
        await s.put("cfg/app", CliSecretPut(type="json", fields={"$": {"smtp": {"user": "u", "port": 587}, "list": [1, "x"]}}))
        assert s.resolve_sync("secret://cfg/app#smtp.user") == "u"
        assert s.resolve_sync("secret://cfg/app#smtp.port") == "587"
        assert s.resolve_sync("secret://cfg/app#list.1") == "x"
        assert s.get_sync("cfg/app") == '{"smtp":{"user":"u","port":587},"list":[1,"x"]}'
        assert (await s.describe("cfg/app")).fields == ["smtp", "list"]
        await s.put("env/prod", CliSecretPut(type="keyvalue", fields={"A": "1", "b.c": "2"}))
        assert s.resolve_sync("secret://env/prod#b.c") == "2"
        file1 = await s.put("files/hello", CliSecretPut(type="file", fields={"content": "aGVsbG8=", "fileName": "hello.txt", "contentType": "text/plain"}))
        assert file1.file == {"fileName": "hello.txt", "contentType": "text/plain", "size": 5}
        assert s.resolve_sync("secret://files/hello#content") == "aGVsbG8="
        with open(FIXTURE, encoding="utf-8") as f:
            certs = json.load(f)["secretFields"]["certificates"]
        cert = await s.put("tls/site", CliSecretPut(type="certificate", fields={"certificate": certs["a"]["certificate"], "privateKey": certs["a"]["privateKey"]}))
        assert cert.certificate["subject"] == "C=SE, O=Qodalis, CN=vault.example.test"
        import re
        assert re.fullmatch(r"[0-9A-F]{2}(:[0-9A-F]{2}){31}", cert.certificate["fingerprint256"])
        # the parsed part is in the record in the clear, the key is not
        assert "PRIVATE KEY" not in raw(file)
        assert next(i for i in stored(file)["items"] if i["name"] == "tls/site")["certificate"]["subject"] == "C=SE, O=Qodalis, CN=vault.example.test"

    async def test_an_update_changes_the_fields_it_names_keeps_the_others_and_removes_a_field_set_to_null(self, made):
        s = made()
        await s.start()
        await s.put("l", CliSecretPut(type="login", fields={"username": "ann", "password": "one-one-one"}))
        v2 = await s.put("l", CliSecretPut(fields={"password": "two-two-two"}))
        assert v2.version == 2
        assert s.get_sync("l", "username") == "ann"
        assert s.get_sync("l") == "two-two-two"
        v3 = await s.put("l", CliSecretPut(fields={"username": None}))
        assert (v3.version, v3.fields) == (3, ["password"])
        assert s.get_sync("l", "username") is None
        with pytest.raises(SecretFieldsError):
            await s.put("l", CliSecretPut(fields={"password": None}))
        assert s.get_sync("l") == "two-two-two"

    async def test_a_type_cannot_change_a_stale_expected_version_conflicts_a_value_over_the_limit_is_too_large_bad_fields_name_the_field(self, made):
        s = made()
        await s.start()
        await s.put("l", CliSecretPut(type="login", fields={"password": "abc-abc-abc"}))
        with pytest.raises(SecretTypeChangeError):
            await s.put("l", CliSecretPut(type="text", value="x"))
        with pytest.raises(SecretTypeChangeError):
            await s.set("l", "x")
        with pytest.raises(SecretVersionConflictError):
            await s.put("l", CliSecretPut(fields={"password": "new-new-new"}, expected_version=7))
        assert s.get_sync("l") == "abc-abc-abc"
        with pytest.raises(SecretTooLargeError):
            await s.put("big", CliSecretPut(type="text", value="a" * 65537))
        with pytest.raises(SecretFieldsError) as bad:
            await s.put("bad", CliSecretPut(type="login", fields={"token": "x"}))
        assert "token" in bad.value.fields
        for name, put in (("new/one", CliSecretPut(description="no content on a new secret")), ("status", CliSecretPut(value="x")), ("a/-/b", CliSecretPut(value="x"))):
            with pytest.raises(Exception) as err:
                await s.put(name, put)
            assert err.value.code == "invalid", name


class TestVersions:
    async def test_a_change_of_the_value_makes_version_n_plus_1_and_moves_the_replaced_envelope_to_the_history(self, made, file):
        s = made()
        await s.start()
        await s.set("k", "value-one-one")
        before = stored(file)["items"][0]
        assert before.get("history", []) == []
        meta = await s.put("k", CliSecretPut(description="about k"))
        assert (meta.version, meta.description) == (1, "about k")
        assert (await s.put("k", CliSecretPut(value="value-one-one"))).version == 1
        assert (await s.set("k", "value-one-one")).version == 1
        v2 = await s.put("k", CliSecretPut(value="value-two-two", comment="rotated by hand", by="ann"))
        assert v2.version == 2
        after = stored(file)["items"][0]
        assert len(after["history"]) == 1
        h = after["history"][0]
        assert (h["version"], h["kid"], h["wrappedKey"], h["value"], h["fields"]) == (1, before["kid"], before["wrappedKey"], before["value"], [])
        assert "value-one-one" not in json.dumps(after)

    async def test_keeps_at_most_keep_versions_newest_first_0_keeps_none(self, made, file):
        s = made(keep_versions=lambda: 3)
        await s.start()
        for i in range(1, 8):
            await s.set("k", f"value-number-{i}")
        assert [h["version"] for h in stored(file)["items"][0]["history"]] == [6, 5, 4]
        assert [v.version for v in (await s.versions("k"))["items"]] == [7, 6, 5, 4]
        s.stop()
        os.remove(file)
        none = made(keep_versions=lambda: 0)
        await none.start()
        await none.set("k", "value-number-1")
        await none.set("k", "value-number-2")
        assert stored(file)["items"][0].get("history", []) == []
        assert [v.version for v in (await none.versions("k"))["items"]] == [2]

    async def test_the_default_is_10_and_a_value_outside_0_to_50_is_clamped(self, made, file):
        s = made()
        await s.start()
        for i in range(1, 15):
            await s.set("k", f"value-number-{i}")
        assert len(stored(file)["items"][0]["history"]) == 10
        s.stop()
        os.remove(file)
        big = made(keep_versions=lambda: 500)
        await big.start()
        for i in range(1, 56):
            await big.set("k", f"value-number-{i}")
        assert len(stored(file)["items"][0]["history"]) == 50

    async def test_lists_who_and_when_which_version_is_current_the_fields_and_which_fields_changed_never_a_value(self, made):
        s = made()
        await s.start()
        await s.put("l", CliSecretPut(type="login", fields={"username": "ann", "password": "pass-pass-pass"}, by="ann", comment="first"))
        await s.put("l", CliSecretPut(fields={"password": "pass-pass-two"}, by="bob"))
        await s.put("l", CliSecretPut(fields={"url": "https://x.test"}, by="bob", comment="added a url"))
        result = await s.versions("l")
        items = [v.to_dict() for v in result["items"]]
        assert result["total"] == 3
        assert items[0] == {**items[0], "version": 3, "current": True, "createdBy": "bob", "comment": "added a url", "fields": ["username", "password", "url"], "changedFields": ["url"], "readable": True}
        assert (items[1]["version"], items[1]["current"], items[1]["createdBy"], items[1]["fields"], items[1]["changedFields"]) == (2, False, "bob", ["username", "password"], ["password"])
        assert (items[2]["version"], items[2]["createdBy"], items[2]["comment"], items[2]["changedFields"]) == (1, "ann", "first", ["username", "password"])
        assert all(isinstance(v["createdAt"], str) for v in items)
        text = json.dumps(items)
        assert "pass-pass" not in text and "https://x.test" not in text
        assert [v.version for v in (await s.versions("l", page=2, size=2))["items"]] == [1]

    async def test_reveals_an_old_version_and_restores_it_as_a_new_version_with_a_comment(self, made):
        s = made()
        await s.start()
        await s.put("l", CliSecretPut(type="login", fields={"username": "ann", "password": "old-old-old"}))
        await s.put("l", CliSecretPut(fields={"password": "new-new-new"}))
        assert await s.reveal_version("l", 1) == "old-old-old"
        assert await s.reveal_version("l", 1, "username") == "ann"
        assert await s.reveal_version("l", 2) == "new-new-new"
        from qodalis_cli_server_abstractions import CliSecretSetOptions
        restored = await s.restore("l", 1, CliSecretSetOptions(by="cid"))
        assert restored.version == 3
        assert s.get_sync("l") == "old-old-old"
        top = (await s.versions("l"))["items"][0]
        assert (top.version, top.current, top.created_by, top.comment) == (3, True, "cid", "restored from v1")
        with pytest.raises(SecretNotFoundError):
            await s.reveal_version("l", 9)
        with pytest.raises(SecretNotFoundError):
            await s.restore("l", 9)
        # restoring what is already current makes no version
        assert (await s.restore("l", 3)).version == 3

    async def test_deletes_a_version_from_the_history_but_not_the_current_one(self, made):
        s = made()
        await s.start()
        for i in range(1, 4):
            await s.set("k", f"value-number-{i}")
        await s.delete_version("k", 2)
        assert [v.version for v in (await s.versions("k"))["items"]] == [3, 1]
        with pytest.raises(Exception) as cur:
            await s.delete_version("k", 3)
        assert cur.value.code == "invalid"
        with pytest.raises(SecretNotFoundError):
            await s.delete_version("k", 2)
        assert s.get_sync("k") == "value-number-3"

    async def test_an_unreadable_history_entry_is_listed_as_such_can_be_deleted_and_never_blocks_the_current_value(self, made, file):
        s = made()
        await s.start()
        for i in range(1, 4):
            await s.set("k", f"value-number-{i}")
        s.stop()
        data = stored(file)
        data["items"][0]["history"][0]["value"] = base64.b64encode(bytes([7]) * 40).decode()
        with open(file, "w", encoding="utf-8") as f:
            json.dump(data, f)
        again = made()
        await again.start()
        assert again.get_sync("k") == "value-number-3"
        assert [(v.version, v.readable) for v in (await again.versions("k"))["items"]] == [(3, True), (2, False), (1, True)]
        with pytest.raises(Exception) as err:
            await again.reveal_version("k", 2)
        assert err.value.code == "tampered"
        await again.delete_version("k", 2)
        assert [v.version for v in (await again.versions("k"))["items"]] == [3, 1]

    async def test_rekey_wraps_the_data_keys_of_the_history_under_the_current_key_too(self, made, file, tmp_path):
        first = made()
        await first.start()
        await first.set("k", "value-number-1")
        await first.set("k", "value-number-2")
        first.stop()
        rotated = made(keys=keys_of(2, str(tmp_path), 1))
        await rotated.start()
        assert rotated.status().needs_rekey == 1
        assert await rotated.rekey() == {"rewrapped": 1, "unreadable": 0}
        record = stored(file)["items"][0]
        assert record["kid"] == rotated.status().kid
        assert record["history"][0]["kid"] == rotated.status().kid
        rotated.stop()
        only = made(keys=keys_of(2, str(tmp_path)))
        await only.start()
        assert only.get_sync("k") == "value-number-2"
        assert await only.reveal_version("k", 1) == "value-number-1"


class TestTheStoredRecord:
    """The bytes a Node server writes: the keys of a record in the order of a JavaScript object that is spread and assigned."""

    async def test_a_new_record_has_the_keys_of_a_second_round_record_in_the_order_node_writes_them(self, made, file):
        s = made()
        await s.start()
        await s.put("prod/db", CliSecretPut(type="login", fields={"username": "ann", "password": "hunter2-hunter2"}, description="the db", by="ann", comment="first"))
        assert list(stored(file)["items"][0].keys()) == [
            "name", "owner", "managed", "createdAt", "updatedAt", "format", "type", "description", "version", "rotatedAt", "kid", "wrappedKey", "value", "fields",
            "versionBy", "versionComment",
        ]
        await s.put("prod/db", CliSecretPut(fields={"password": "hunter2-hunter3"}))
        # an update keeps the positions; the history is a new key at the end, the comment and the author of the replaced version are gone from the record
        assert list(stored(file)["items"][0].keys()) == [
            "name", "owner", "managed", "createdAt", "updatedAt", "format", "type", "description", "version", "rotatedAt", "kid", "wrappedKey", "value", "fields", "history",
        ]
        entry = stored(file)["items"][0]["history"][0]
        assert list(entry.keys()) == ["version", "kid", "wrappedKey", "value", "createdAt", "createdBy", "comment", "fields"]

    async def test_a_record_of_node_with_keys_this_version_does_not_know_keeps_them(self, made, file):
        s = made()
        await s.start()
        await s.set("k", "value-number-1")
        s.stop()
        data = stored(file)
        data["items"][0]["futureKey"] = {"a": 1}
        with open(file, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2)
        again = made()
        await again.start()
        await again.set("k", "value-number-2")
        assert stored(file)["items"][0]["futureKey"] == {"a": 1}


class TestAStoreWrittenByTheFirstRound:
    async def test_loads_unchanged_reads_as_a_text_secret_and_is_rewritten_in_the_new_shape_only_on_its_first_change(self, made, file):
        sealed = seal_secret("db:password", 3, "old-first-round", bytes([1]) * 32)
        record = CliSecretRecord(
            name="db:password", description="the db", owner=None, managed=False, version=3, created_at="2026-12-01T00:00:00.000Z",
            updated_at="2026-12-02T00:00:00.000Z", rotated_at="2026-12-02T00:00:00.000Z", kid=sealed.kid, wrapped_key=sealed.wrapped_key, value=sealed.value,
        )
        with open(file, "w", encoding="utf-8") as f:
            f.write(json.dumps({"format": 1, "items": [record.to_json()]}, indent=2))
        before = raw(file)
        s = made()
        await s.start()
        assert s.get_sync("db:password") == "old-first-round"
        info = await s.describe("db:password")
        assert (info.type, info.fields, info.version, info.readable) == ("text", [], 3, True)
        await s.list()
        await s.put("db:password", CliSecretPut(description="the db"))
        assert raw(file) == before
        await s.put("db:password", CliSecretPut(description="the production db"))
        after_meta = stored(file)["items"][0]
        assert (after_meta["version"], after_meta["description"], after_meta["format"]) == (3, "the production db", 2)
        changed = await s.set("db:password", "a-new-value-now")
        assert changed.version == 4
        item = stored(file)["items"][0]
        assert (item["format"], item["type"], item["version"]) == (2, "text", 4)
        assert len(item["history"]) == 1
        assert await s.reveal_version("db:password", 3) == "old-first-round"


class TestNoValueLeavesTheService:
    async def test_not_in_a_list_an_info_a_version_list_an_error_message_or_the_logs(self, made):
        log = Log()
        s = made(logger=log)
        await s.start()
        secret = "zx9-top-secret-value-zx9"
        out = [
            (await s.put("a/b", CliSecretPut(type="login", fields={"username": "name-visible-user", "password": secret}))).to_dict(),
            (await s.put("a/b", CliSecretPut(fields={"password": f"{secret}-2"}))).to_dict(),
            [i.to_dict() for i in (await s.list())["items"]],
            [v.to_dict() for v in (await s.versions("a/b"))["items"]],
            (await s.describe("a/b")).to_dict(),
        ]
        errors: list[str] = []
        attempts = [
            lambda: s.put("a/b", CliSecretPut(type="text", value=secret)),
            lambda: s.put("a/b", CliSecretPut(fields={"token": secret})),
            lambda: s.put("x", CliSecretPut(type="login", fields={"password": 5})),
            lambda: s.restore("a/b", 99),
        ]
        for attempt in attempts:
            try:
                await attempt()
            except Exception as err:  # noqa: BLE001
                errors.append(f"{err} {json.dumps(getattr(err, 'fields', {}))}")
        everything = json.dumps(out) + "\n".join(errors) + "\n".join(log.messages)
        assert secret not in everything
        # user names are not secret, so a list may show a field's name but never any value
        assert "name-visible-user" not in json.dumps(out)
