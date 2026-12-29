"""Environments of secrets (spec 1b.6): the fixture (names, keys, envelopes with the AAD of an environment, resolution, the known list) and the service."""

from __future__ import annotations

import os
from typing import Any, Optional

import pytest

from qodalis_cli.secrets.cli_secrets import CliSecrets
from qodalis_cli.secrets.secret_crypto import open_secret, seal_secret, secret_kid
from qodalis_cli.secrets.secret_environments import parse_known_environments
from qodalis_cli.secrets.secret_key import load_secret_keys
from qodalis_cli.secrets.secret_stores import ConfigStoreSecretStore, JsonFileSecretStore
from qodalis_cli_server_abstractions import (
    CliSecretFilter,
    CliSecretPut,
    CliSecretRecord,
    ICliSecretStore,
    InMemoryConfigStore,
    SecretUnreadableError,
    is_valid_secret_environment,
    secret_key,
    split_secret_key,
)

from .secrets_core_helpers import KEY, Log, code_of, fixture, make_vault

ENV = fixture()["secretEnvironments"]
CRYPTO = fixture()["crypto"]


def record_of(r: dict, with_environment: bool = True) -> CliSecretRecord:
    return CliSecretRecord(name=r["name"], environment=r.get("environment") if with_environment else None, owner=None, managed=False, version=r["version"], created_at="", updated_at="", rotated_at="",
                           kid=r["kid"], wrapped_key=r["wrappedKey"], value=r["value"])


class TestTheFixture:
    def test_environment_names(self):
        for name in ENV["names"]["valid"]:
            assert is_valid_secret_environment(name), name
        for name in ENV["names"]["invalid"]:
            assert not is_valid_secret_environment(name), name

    def test_keys(self):
        for k in ENV["keys"]:
            assert secret_key(k["name"], k["environment"]) == k["key"]
            expected = {"name": k["name"], **({"environment": k["environment"]} if k["environment"] else {})}
            assert split_secret_key(k["key"]) == expected

    def test_envelopes_byte_for_byte_opened_with_the_aad_of_their_key_never_as_the_base_or_another_environment(self):
        master = bytes.fromhex(CRYPTO["masterKey"])
        keys = {secret_kid(master): master}
        for r in ENV["records"]:
            chunks = [bytes.fromhex(r["dataKey"]), bytes.fromhex(r["wrapIv"]), bytes.fromhex(r["valueIv"])]
            sealed = seal_secret(secret_key(r["name"], r.get("environment")), r["version"], r["plain"], master, lambda n: chunks.pop(0))
            assert (sealed.kid, sealed.wrapped_key, sealed.value) == (r["kid"], r["wrappedKey"], r["value"])
            assert open_secret(record_of(r), keys) == r["plain"]
            if r.get("environment"):
                with pytest.raises(SecretUnreadableError):
                    open_secret(record_of(r, False), keys)
                other = record_of(r)
                other.environment = "other"
                with pytest.raises(SecretUnreadableError):
                    open_secret(other, keys)

    def test_a_record_of_a_store_written_without_environments_opens_as_the_base_with_unchanged_ciphertext(self):
        master = bytes.fromhex(CRYPTO["masterKey"])
        rec = CRYPTO["records"][0]
        assert open_secret(CliSecretRecord.from_json(rec), {secret_kid(master): master}) == rec["plain"]

    def test_the_known_list(self):
        for c in ENV["known"]["cases"]:
            assert parse_known_environments(c["setting"], c["environment"]) == c["expect"], c


class MemoryStore(ICliSecretStore):
    """A store that holds what it is given (records sealed by the test, some under a key the server does not know)."""

    shared = False

    def __init__(self) -> None:
        self.items: dict[str, CliSecretRecord] = {}

    async def list(self):
        return list(self.items.values())

    async def get(self, key):
        return self.items.get(key)

    async def put(self, record, expected_version=None):
        self.items[secret_key(record.name, record.environment)] = record

    async def delete(self, key):
        return self.items.pop(key, None) is not None


class TestResolution:
    @pytest.mark.parametrize("case", ENV["resolution"]["cases"], ids=[c["name"] for c in ENV["resolution"]["cases"]])
    async def test_case(self, case, tmp_path):
        master, stranger = bytes([1]) * 32, bytes([9]) * 32
        store = MemoryStore()
        for row in case["stored"]:
            parts = split_secret_key(row["key"])
            sealed = seal_secret(row["key"], 1, row["plain"], master if row["readable"] else stranger)
            store.items[row["key"]] = CliSecretRecord(name=parts["name"], environment=parts.get("environment"), owner=None, managed=False, version=1, created_at="2026-12-28T00:00:00.000Z",
                                                      updated_at="2026-12-28T00:00:00.000Z", rotated_at="2026-12-28T00:00:00.000Z", kid=sealed.kid, wrapped_key=sealed.wrapped_key, value=sealed.value)
        s = make_vault(str(tmp_path), store=store, environment=case["environment"])
        await s.start()
        assert s.get_sync(case["secret"]) == case["expect"]
        assert s.resolve_sync(f"secret://{case['secret']}") == case["expect"]
        s.stop()


class TestTheService:
    async def test_an_environment_value_needs_its_base_shares_its_type_has_its_own_versions_and_expiry_and_is_listed_with_the_base_once(self, tmp_path):
        s = make_vault(str(tmp_path), environment="prod")
        await s.start()
        assert await code_of(s.put("db@prod", CliSecretPut(value="prod-value-1111"))) == "no_base"
        await s.put("db", CliSecretPut(type="login", fields={"username": "ann", "password": "base-password-1"}, description="main db"))
        assert await code_of(s.put("db@prod", CliSecretPut(value="text-not-login"))) == "invalid"
        created = await s.put("db@prod", CliSecretPut(fields={"username": "ann", "password": "prod-password-1"}, expires_at="2030-01-01T00:00:00Z"))
        assert (created.name, created.environment, created.type, created.version, created.description, created.expires_at) == ("db", "prod", "login", 1, "main db", "2030-01-01T00:00:00.000Z")
        await s.put("db@prod", CliSecretPut(fields={"password": "prod-password-2"}))
        assert (await s.describe("db@prod")).version == 2
        assert (await s.describe("db")).version == 1
        assert s.get_sync("db", "password") == "prod-password-2"
        listed = await s.list(CliSecretFilter())
        assert listed["total"] == 1
        assert (listed["items"][0].name, listed["items"][0].environments) == ("db", ["prod"])
        assert [v.version for v in (await s.versions("db@prod"))["items"]] == [2, 1]
        assert await s.reveal_version("db@prod", 1, "password") == "prod-password-1"
        await s.restore("db@prod", 1)
        assert s.get_sync("db", "password") == "prod-password-1"
        assert s.overview()["total"] == 1
        assert s.folders() == []
        s.stop()

    async def test_only_known_environments_the_setting_plus_the_current_one(self, tmp_path):
        s = make_vault(str(tmp_path), environment="qa", environments=lambda: ["dev", "prod"])
        await s.start()
        assert s.known_environments() == ["dev", "prod", "qa"]
        await s.set("a", "base-value-1111")
        assert await code_of(s.put("a@nope", CliSecretPut(value="x-value-123456"))) == "invalid"
        assert await code_of(s.put("a@Prod", CliSecretPut(value="x-value-123456"))) == "invalid"
        await s.put("a@dev", CliSecretPut(value="dev-value-1111"))
        s.stop()

    async def test_deleting_the_base_deletes_its_environment_values_deleting_an_environment_value_keeps_the_base(self, tmp_path):
        s = make_vault(str(tmp_path))
        await s.start()
        await s.set("a", "base-value-1111")
        await s.put("a@dev", CliSecretPut(value="dev-value-1111"))
        await s.put("a@prod", CliSecretPut(value="prod-value-111"))
        assert await s.delete("a@dev") is True
        assert (await s.describe("a")).environments == ["prod"]
        assert await s.delete("a") is True
        assert await s.describe("a@prod") is None
        s.stop()
        again = make_vault(str(tmp_path))
        await again.start()
        assert await again.list(CliSecretFilter()) == {"items": [], "total": 0}
        again.stop()

    async def test_two_servers_sharing_one_store_resolve_each_their_own_environment_and_a_write_on_one_is_seen_by_the_other(self, tmp_path):
        shared = InMemoryConfigStore()
        prod = make_vault(str(tmp_path), store=ConfigStoreSecretStore(shared), environment="prod")
        dev = make_vault(str(tmp_path), store=ConfigStoreSecretStore(shared), environment="dev")
        await prod.start()
        await dev.start()
        await prod.set("db", "base-value-1111")
        await prod.put("db@prod", CliSecretPut(value="prod-value-1111"))
        await prod.put("db@dev", CliSecretPut(value="dev-value-11111"))
        await dev.refresh()
        assert prod.get_sync("db") == "prod-value-1111"
        assert dev.get_sync("db") == "dev-value-11111"
        prod.stop()
        dev.stop()

    async def test_a_store_written_without_environments_is_read_as_the_base_and_a_change_to_another_secret_leaves_its_ciphertext_as_it_was(self, tmp_path):
        store = JsonFileSecretStore(os.path.join(str(tmp_path), "secrets.json"))
        first = make_vault(str(tmp_path), store=store)
        await first.start()
        await first.set("old", "old-value-11111")
        first.stop()
        before = await store.get("old")
        s = make_vault(str(tmp_path), store=store, environment="prod")
        await s.start()
        assert s.get_sync("old") == "old-value-11111"
        await s.set("new", "new-value-11111")
        after = await store.get("old")
        assert (after.kid, after.wrapped_key, after.value) == (before.kid, before.wrapped_key, before.value)
        assert after.environment is None
        s.stop()

    async def test_rekey_re_wraps_the_environment_records_too(self, tmp_path):
        first = make_vault(str(tmp_path), key=(bytes([5]) * 32).hex())
        await first.start()
        await first.set("db", "base-value-1111")
        await first.put("db@prod", CliSecretPut(value="prod-value-1111"))
        first.stop()
        nxt = CliSecrets(
            store=JsonFileSecretStore(os.path.join(str(tmp_path), "secrets.json")),
            keys=load_secret_keys({"QCLI_SECRETS_KEY": KEY, "QCLI_SECRETS_KEY_PREVIOUS": (bytes([5]) * 32).hex()}, str(tmp_path), allow_generated=False),
            logger=Log(), environment="prod",
        )
        await nxt.start()
        assert nxt.status().needs_rekey == 2
        assert (await nxt.rekey())["rewrapped"] == 2
        assert nxt.status().needs_rekey == 0
        assert nxt.get_sync("db") == "prod-value-1111"
        nxt.stop()
