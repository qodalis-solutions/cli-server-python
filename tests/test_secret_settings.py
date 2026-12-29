"""Secret settings kept in the vault as references: writes, reads, shared references, clearing, a lost secret, plain-text scan and migration."""

from __future__ import annotations

import json
import os
from typing import Any, Optional

import pytest
from fastapi.testclient import TestClient

from qodalis_server import QdServerOptions, create_qd_server
from qodalis_server.config import QdConfigRegistry, QdConfigService
from qodalis_server.secrets.qd_secrets import QdSecrets
from qodalis_server.secrets.secret_key import QdSecretKeys, load_secret_keys
from qodalis_server.secrets.secret_settings import (
    create_config_secret_resolver,
    find_plain_text_settings,
    migrate_plain_text_settings,
    settings_using,
)
from qodalis_server.secrets.secret_stores import ConfigStoreSecretStore, JsonFileSecretStore
from qodalis_server_abstractions import QdSecretSetOptions
from qodalis_server_abstractions.config import (
    QdConfigError,
    QdConfigSectionDefinition,
    QdConfigSettingDefinition,
    QdStoredConfigProvider,
    InMemoryConfigStore,
    qd_config_context,
)

from .command_helpers import V1, add_users, protect

CTX = qd_config_context(None, "api")
LITERAL = "literal-api-key-123"


class Log:
    def debug(self, *a: Any) -> None: ...
    def info(self, *a: Any) -> None: ...
    def warning(self, *a: Any) -> None: ...
    def error(self, *a: Any) -> None: ...


def keys_of(byte: int, directory: str) -> QdSecretKeys:
    return load_secret_keys({"QD_SECRETS_KEY": (bytes([byte]) * 32).hex()}, directory, None, allow_generated=False)


def billing():
    applied: list[Any] = []
    provider = QdStoredConfigProvider(
        id="billing", title="Billing",
        sections=[QdConfigSectionDefinition(id="invoices", settings=[
            QdConfigSettingDefinition(key="apiKey", type="secret", required=True, apply=lambda v: applied.append(v)),
            QdConfigSettingDefinition(key="other", type="secret"),
            QdConfigSettingDefinition(key="dueDays", type="number", default=30),
        ])],
    )
    return provider, applied


class Rig:
    pass


async def rig(directory: str, secret_store: Any = None, keys: Optional[QdSecretKeys] = None, before: Any = None) -> Rig:
    r = Rig()
    r.config_store = InMemoryConfigStore()
    if before is not None:
        await before(r.config_store)
    r.registry = QdConfigRegistry()
    r.registry.set_store(r.config_store)
    r.provider, r.applied = billing()
    r.registry.add(r.provider)
    r.registry.start()
    await r.registry.ready()
    r.secrets = QdSecrets(store=secret_store or JsonFileSecretStore(os.path.join(directory, "secrets.json")), keys=keys or keys_of(1, directory), logger=Log())
    await r.secrets.start()
    r.registry.set_secret_resolver(create_config_secret_resolver(r.secrets))
    r.secrets.add_usage_provider(lambda name: settings_using(r.registry, name))
    r.service = QdConfigService(r.registry)

    async def entry(key: str = "apiKey") -> dict[str, Any]:
        return next(e for e in (await r.service.get("billing", CTX))["sections"][0]["entries"] if e["key"] == key)

    async def set_(changes: dict[str, Any]) -> Any:
        return await r.service.update("billing", "invoices", {"changes": changes}, CTX)

    r.entry, r.set = entry, set_
    return r


async def test_a_literal_is_stored_as_a_reference_the_value_sits_in_the_vault_as_a_managed_secret_and_value_returns_the_literal(tmp_path):
    r = await rig(str(tmp_path))
    await r.set({"apiKey": LITERAL})
    assert (await r.config_store.read("billing", "invoices")).values["apiKey"] == "secret://config:billing:invoices:apiKey"
    info = await r.secrets.describe("config:billing:invoices:apiKey")
    assert (info.owner, info.managed, info.readable) == (None, True, True)
    assert r.secrets.get_sync("config:billing:invoices:apiKey") == LITERAL
    assert r.provider.value("invoices", "apiKey") == LITERAL
    assert r.applied[-1] == LITERAL
    assert LITERAL not in json.dumps((await r.config_store.read("billing", "invoices")).values)
    r.secrets.stop()


async def test_the_api_entry_has_value_null_and_is_set_true_and_no_secret_ref_for_a_managed_secret(tmp_path):
    r = await rig(str(tmp_path))
    await r.set({"apiKey": LITERAL})
    entry = await r.entry()
    assert (entry["value"], entry["isSet"], entry["sensitive"]) == (None, True, True)
    assert "secretRef" not in entry
    assert LITERAL not in json.dumps(entry)
    untouched = await r.entry("other")
    assert (untouched["value"], untouched["isSet"]) == (None, False)
    assert "secretRef" not in untouched
    r.secrets.stop()


async def test_secret_ref_stores_the_reference_value_resolves_it_and_the_entry_shows_secret_ref(tmp_path):
    r = await rig(str(tmp_path))
    await r.secrets.set("shared-x", "the-shared-value")
    await r.set({"apiKey": {"secretRef": "shared-x"}})
    assert (await r.config_store.read("billing", "invoices")).values["apiKey"] == "secret://shared-x"
    assert r.provider.value("invoices", "apiKey") == "the-shared-value"
    entry = await r.entry()
    assert (entry["value"], entry["isSet"], entry["secretRef"]) == (None, True, "shared-x")
    assert settings_using(r.registry, "shared-x") == [{"kind": "setting", "provider": "billing", "section": "invoices", "key": "apiKey"}]
    assert len(r.secrets.usages("shared-x")) == 1
    r.secrets.stop()


async def test_a_secret_ref_to_a_missing_managed_or_plugin_owned_secret_is_a_400_on_that_key(tmp_path):
    r = await rig(str(tmp_path))
    await r.set({"other": LITERAL})
    await r.secrets.set("mine", "plugin-owned-value", QdSecretSetOptions(owner="some-plugin"))
    for name in ("nope", "config:billing:invoices:other", "mine"):
        with pytest.raises(QdConfigError) as caught:
            await r.set({"apiKey": {"secretRef": name}})
        assert caught.value.status == 400
        assert list((caught.value.errors or {}).keys()) == ["apiKey"]
    with pytest.raises(QdConfigError) as bad:
        await r.set({"apiKey": {"secretRef": "no spaces allowed"}})
    assert bad.value.status == 400
    r.secrets.stop()


async def test_clearing_deletes_the_managed_secret_and_leaves_a_shared_one(tmp_path):
    r = await rig(str(tmp_path))
    await r.set({"apiKey": LITERAL})
    await r.set({"apiKey": None})
    assert await r.secrets.describe("config:billing:invoices:apiKey") is None
    assert "apiKey" not in (await r.config_store.read("billing", "invoices")).values
    await r.secrets.set("shared-x", "the-shared-value")
    await r.set({"apiKey": {"secretRef": "shared-x"}})
    await r.set({"apiKey": None})
    assert r.secrets.get_sync("shared-x") == "the-shared-value"
    # from a literal to a shared secret drops the managed one
    await r.set({"apiKey": LITERAL})
    await r.set({"apiKey": {"secretRef": "shared-x"}})
    assert await r.secrets.describe("config:billing:invoices:apiKey") is None
    r.secrets.stop()


async def test_a_reference_to_a_deleted_or_unreadable_secret_reads_as_empty_not_set_and_missing_required_lists_the_key(tmp_path):
    r = await rig(str(tmp_path))
    await r.secrets.set("shared-x", "the-shared-value")
    await r.set({"apiKey": {"secretRef": "shared-x"}})
    assert r.provider.missing_required() == []
    await r.secrets.delete("shared-x")
    assert r.provider.value("invoices", "apiKey") is None
    assert r.provider.missing_required() == ["invoices.apiKey"]
    entry = await r.entry()
    assert (entry["isSet"], entry["secretRef"]) == (False, "shared-x")

    # a record sealed under a key this server does not have
    file = str(tmp_path / "lost.json")
    lost = QdSecrets(store=JsonFileSecretStore(file), keys=keys_of(7, str(tmp_path)), logger=Log())
    await lost.start()
    await lost.set("shared-y", "sealed-under-seven")
    lost.stop()
    r2 = await rig(str(tmp_path), JsonFileSecretStore(file), keys_of(8, str(tmp_path)))
    assert (await r2.secrets.list())["items"][0].readable is False
    await r2.config_store.write("billing", "invoices", {"apiKey": "secret://shared-y"}, None)
    r2.registry.move_provider("billing", r2.config_store)
    await r2.registry.ready()
    assert r2.provider.value("invoices", "apiKey") is None
    assert r2.provider.missing_required() == ["invoices.apiKey"]
    r.secrets.stop()
    r2.secrets.stop()


async def test_a_plain_literal_already_in_the_store_keeps_working_and_is_counted_migrate_moves_it_a_second_migrate_moves_0(tmp_path):
    async def before(store: InMemoryConfigStore) -> None:
        await store.write("billing", "invoices", {"apiKey": LITERAL, "other": "another-literal-1"}, None)

    r = await rig(str(tmp_path), before=before)
    assert r.provider.value("invoices", "apiKey") == LITERAL
    assert await find_plain_text_settings(r.registry) == [
        {"provider": "billing", "section": "invoices", "key": "apiKey"},
        {"provider": "billing", "section": "invoices", "key": "other"},
    ]
    assert await migrate_plain_text_settings(r.registry, r.secrets) == {"moved": 2, "failed": 0}
    assert (await r.config_store.read("billing", "invoices")).values["apiKey"] == "secret://config:billing:invoices:apiKey"
    assert r.provider.value("invoices", "apiKey") == LITERAL
    assert await find_plain_text_settings(r.registry) == []
    assert await migrate_plain_text_settings(r.registry, r.secrets) == {"moved": 0, "failed": 0}
    r.secrets.stop()


async def test_without_a_usable_vault_shared_store_generated_key_literals_are_stored_as_today_and_migrate_fails_them(tmp_path):
    vault_store = ConfigStoreSecretStore(InMemoryConfigStore())
    keys = load_secret_keys({}, str(tmp_path), None, allow_generated=False)
    r = await rig(str(tmp_path), vault_store, keys)
    assert r.secrets.status().writable is False
    await r.set({"apiKey": LITERAL})
    assert (await r.config_store.read("billing", "invoices")).values["apiKey"] == LITERAL
    assert r.provider.value("invoices", "apiKey") == LITERAL
    assert (await r.entry())["isSet"] is True
    assert await migrate_plain_text_settings(r.registry, r.secrets) == {"moved": 0, "failed": 1}
    r.secrets.stop()


async def test_a_stale_version_is_refused_before_the_vault_is_touched(tmp_path):
    r = await rig(str(tmp_path))
    await r.set({"dueDays": 10})
    with pytest.raises(QdConfigError) as caught:
        await r.service.update("billing", "invoices", {"changes": {"apiKey": LITERAL}, "version": "0"}, CTX)
    assert caught.value.status == 409
    assert await r.secrets.describe("config:billing:invoices:apiKey") is None
    r.secrets.stop()


def test_a_provider_registered_before_the_vault_gets_the_resolver_get_secrets_name_lists_the_settings_status_lists_plain_text_ones_migrate_moves_them(tmp_path):
    provider, _ = billing()
    cli = create_qd_server(QdServerOptions(data_dir=str(tmp_path), configure=lambda b: b.add_config_provider(provider)))
    protect(cli)
    with TestClient(cli.app) as c:
        tokens = add_users(c, {"admin": ["secrets:read", "secrets:write", "secrets:admin", "config:read", "config:write", "commands:execute"]})
        bearer = {"Authorization": f"Bearer {tokens['admin']}"}
        registry = cli.builder.config_registry

        async def plain_literal() -> None:
            # a literal written before the vault resolved it stays plain until migrated
            await provider.update("invoices", {"dueDays": 12}, None)
            store = registry.store_of(provider)
            await store.write("billing", "invoices", {"apiKey": "plain-literal-value"}, None)
            registry.move_provider("billing", store)
            await registry.ready()

        c.portal.call(plain_literal)
        status = c.get(f"{V1}/secrets/status", headers=bearer)
        assert status.status_code == 200
        assert status.json()["plainTextSettings"] == [{"provider": "billing", "section": "invoices", "key": "apiKey"}]
        migrated = c.post(f"{V1}/secrets/migrate", headers=bearer)
        assert (migrated.status_code, migrated.json()) == (200, {"moved": 1, "failed": 0})
        assert c.get(f"{V1}/secrets/status", headers=bearer).json()["plainTextSettings"] == []
        # a shared secret used by a setting
        assert c.put(f"{V1}/secrets/shared-x", headers=bearer, json={"value": "shared-secret-value"}).status_code == 201
        c.portal.call(lambda: cli.builder.config.update("billing", "invoices", {"changes": {"other": {"secretRef": "shared-x"}}}, CTX))
        one = c.get(f"{V1}/secrets/shared-x", headers=bearer).json()
        assert one["usedBy"] == [{"kind": "setting", "provider": "billing", "section": "invoices", "key": "other"}]
        listed = c.get(f"{V1}/secrets", headers=bearer).json()
        assert next(i for i in listed["items"] if i["name"] == "shared-x")["usedBy"] == {"settings": 1, "connections": 0}
        assert c.delete(f"{V1}/secrets/shared-x", headers=bearer).status_code == 409
        entries = c.portal.call(lambda: cli.builder.config.get("billing", CTX))["sections"][0]["entries"]
        entry = next(e for e in entries if e["key"] == "other")
        assert (entry["value"], entry["isSet"], entry["secretRef"]) == (None, True, "shared-x")
