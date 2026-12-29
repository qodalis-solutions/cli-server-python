"""Form hints on setting definitions: visible_when and required, rows (items), the connection type's syntax, and entries without hints.

Ported from server-node ``src/__tests__/config-form-hints.test.ts``."""

from __future__ import annotations

import pytest

from qodalis_server.config import QdConfigRegistry, QdConfigService
from qodalis_server_abstractions.config import (
    QdConfigConnectionDeclaration,
    QdConfigError,
    QdConfigItems,
    QdConfigSectionDefinition,
    QdConfigSettingDefinition,
    QdConfigValidation,
    QdConfigVisibleWhen,
    QdStoredConfigProvider,
    InMemoryConfigStore,
    qd_config_context,
    validate_qd_config_value,
)

CTX = qd_config_context(None, "api")


def hosts() -> list[QdConfigSettingDefinition]:
    return [
        QdConfigSettingDefinition(key="name", type="string", required=True, validation=QdConfigValidation(min=2, pattern="^[a-z]+$")),
        QdConfigSettingDefinition(key="endpoint", type="url"),
        QdConfigSettingDefinition(key="tlsVerify", type="boolean", default=True),
    ]


class Rig:
    def __init__(self, provider, service) -> None:
        self.provider, self.service = provider, service

    async def update(self, changes):
        return await self.service.update("hints", "main", {"changes": changes}, CTX)

    async def entries(self):
        return {e["key"]: e for e in (await self.service.get("hints", CTX))["sections"][0]["entries"]}


async def rig(settings, **service_options) -> Rig:
    registry = QdConfigRegistry()
    registry.set_store(InMemoryConfigStore())
    provider = QdStoredConfigProvider(id="hints", title="Hints", sections=[QdConfigSectionDefinition(id="main", settings=settings)])
    registry.add(provider)
    registry.start()
    await registry.ready()
    return Rig(provider, QdConfigService(registry, **service_options))


@pytest.mark.parametrize("when,shown,hidden", [
    (QdConfigVisibleWhen(key="mode", equals="remote"), "remote", "local"),
    (QdConfigVisibleWhen(key="mode", in_=["remote", "proxy"]), "proxy", "local"),
    (QdConfigVisibleWhen(key="mode", not_empty=True), "x", ""),
], ids=["equals", "in", "notEmpty"])
async def test_a_required_setting_hidden_by_the_condition_is_not_in_missing_required(when, shown, hidden):
    r = await rig([
        QdConfigSettingDefinition(key="mode", type="string", default=hidden),
        QdConfigSettingDefinition(key="token", type="string", required=True, visible_when=when),
    ])
    assert r.provider.missing_required() == []
    await r.update({"mode": shown})
    assert r.provider.missing_required() == ["main.token"]
    await r.update({"mode": None if hidden == "" else hidden})
    assert r.provider.missing_required() == []


async def test_a_hidden_setting_keeps_its_stored_value_on_an_update_of_another_key():
    r = await rig([
        QdConfigSettingDefinition(key="mode", type="string", default="remote"),
        QdConfigSettingDefinition(key="token", type="string", visible_when={"key": "mode", "equals": "remote"}),
    ])
    await r.update({"token": "abc"})
    await r.update({"mode": "local"})
    assert r.provider.value("main", "token") == "abc"
    assert (await r.entries())["token"]["visibleWhen"] == {"key": "mode", "equals": "remote"}


def listing() -> QdConfigSettingDefinition:
    return QdConfigSettingDefinition(key="hosts", type="json", items=QdConfigItems(fields=hosts()))


def keyed() -> QdConfigSettingDefinition:
    return QdConfigSettingDefinition(key="byName", type="json", items=QdConfigItems(fields=hosts(), key_field="name"))


async def _error(r, changes) -> QdConfigError:
    with pytest.raises(QdConfigError) as err:
        await r.update(changes)
    assert err.value.status == 400
    return err.value


async def test_items_an_array_whose_row_breaks_a_field_is_refused_with_the_row_index_and_key_a_valid_one_is_stored_unchanged():
    r = await rig([listing()])
    err = await _error(r, {"hosts": [{"name": "main", "endpoint": "https://a.example"}, {"name": "B"}]})
    assert err.errors["hosts"].startswith("[1].name: ")
    assert (await _error(r, {"hosts": [{"endpoint": "https://a.example"}]})).errors["hosts"] == "[0].name: is required"
    assert (await _error(r, {"hosts": [{"name": "ab", "nope": 1}]})).errors["hosts"] == "[0].nope: unknown field"
    assert (await _error(r, {"hosts": "x"})).errors["hosts"] == "must be a list of rows"
    rows = [{"name": "main", "endpoint": "https://a.example", "tlsVerify": False}, {"name": "other"}]
    await r.update({"hosts": rows})
    assert r.provider.value("main", "hosts") == rows


async def test_items_with_key_field_an_object_keyed_by_that_field_is_accepted_and_a_row_whose_key_differs_is_refused():
    r = await rig([keyed()])
    ok = {"main": {"endpoint": "https://a.example"}, "other": {"name": "other", "tlsVerify": False}}
    await r.update({"byName": ok})
    assert r.provider.value("main", "byName") == ok
    assert (await _error(r, {"byName": {"main": {"name": "other"}}})).errors["byName"] == "[main].name: must equal the key 'main'"
    assert (await _error(r, {"byName": {"X!": {}}})).errors["byName"].startswith("[X!].name: ")
    assert (await _error(r, {"byName": []})).errors["byName"] == "must be an object keyed by name"


async def test_the_entry_carries_the_item_fields_as_data_no_functions():
    first = hosts()[0]
    first.validate = lambda value: None
    first.apply = lambda value: None
    r = await rig([QdConfigSettingDefinition(key="hosts", type="json", items=QdConfigItems(fields=[first]))])
    entry = (await r.entries())["hosts"]
    field = entry["items"]["fields"][0]
    assert field["key"] == "name" and field["required"] is True
    assert "validate" not in field and "apply" not in field
    assert "function" not in str(entry) and "lambda" not in str(entry)


async def test_placeholder_unit_group_and_advanced_reach_the_api_a_setting_without_them_has_none_of_those_keys():
    r = await rig([
        QdConfigSettingDefinition(key="a", type="number", placeholder="30", unit="days", group="Limits", advanced=True),
        QdConfigSettingDefinition(key="b", type="number"),
    ])
    e = await r.entries()
    assert (e["a"]["placeholder"], e["a"]["unit"], e["a"]["group"], e["a"]["advanced"]) == ("30", "days", "Limits", True)
    for key in ("placeholder", "unit", "group", "advanced", "visibleWhen", "items", "choices", "connection", "resolved", "secretRef"):
        assert key not in e["b"]


class TestConnectionTypeSyntax:
    optional = QdConfigSettingDefinition(key="x", type="connection", connection=QdConfigConnectionDeclaration(optional=True))
    required = QdConfigSettingDefinition(key="x", type="connection", connection=QdConfigConnectionDeclaration(kind="sql"))

    def test_accepts_empty_and_a_name_and_none_whether_the_setting_is_optional_or_not(self):
        for value in ("", "main", "db-1.prod_a"):
            assert validate_qd_config_value(self.required, value) is None
        assert validate_qd_config_value(self.optional, "none") is None
        assert validate_qd_config_value(self.required, "none") is None
        assert "connection name" in validate_qd_config_value(self.required, "default")
        for bad in ("-x", "has space", "x" * 65, "a/b"):
            assert "connection name" in validate_qd_config_value(self.required, bad)
        assert validate_qd_config_value(self.required, 5) == "must be a connection name"

    async def test_is_checked_by_the_connections_hook_when_one_is_set_and_gets_resolved_in_the_entry(self):
        class Hook:
            def check(self, declaration, value):
                return None if value == "main" else f"no connection {value}"

            def resolve(self, declaration, value):
                return {"name": "main", "type": "postgres", "isDefault": False} if value == "main" else None

        r = await rig([QdConfigSettingDefinition(key="db", type="connection", connection=QdConfigConnectionDeclaration(kind="sql"))], connections=lambda: Hook())
        with pytest.raises(QdConfigError) as err:
            await r.service.update("hints", "main", {"changes": {"db": "ghost"}}, CTX)
        assert err.value.errors == {"db": "no connection ghost"}
        await r.update({"db": "main"})
        assert (await r.entries())["db"]["resolved"] == {"name": "main", "type": "postgres", "isDefault": False}
