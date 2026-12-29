"""A choice value is checked against the whole list of its provider, not against the first 50 of an answer filtered by the value.

Ported from server-node ``src/__tests__/config-choices-exact.test.ts``."""

from __future__ import annotations

import pytest

from qodalis_server import QdServerOptions, create_qd_server
from qodalis_server_abstractions.config import (
    QdConfigChoice, QdConfigError, QdConfigSectionDefinition, QdConfigSettingDefinition, QdStoredConfigProvider, qd_config_context,
)
from qodalis_server_abstractions.config.config_types import QdConfigCaller

# 120 values; the 100th is `item`, which every other value contains, so q=item matches all 120 and a cap of 50 would hide it
ITEMS = [QdConfigChoice(value="item" if i == 99 else f"item-{i}") for i in range(120)]
API = qd_config_context(None, "api")


def rig(with_has: bool, permission: str | None = None):
    asked: list[str] = []

    def provider(request):
        q = request.q
        asked.append(f"list:{q or ''}")
        return [c for c in ITEMS if not q or q in c.value]

    def has(value, request):
        asked.append(f"has:{value}")
        return any(c.value == value for c in ITEMS)

    def configure(b):
        options: dict = {}
        if with_has:
            options["has"] = has
        if permission:
            options["permission"] = permission
        b.add_choice_provider("many", provider, options)
        b.add_config_provider(QdStoredConfigProvider(
            id="pick", title="Pick",
            sections=[QdConfigSectionDefinition(id="main", settings=[
                QdConfigSettingDefinition(key="one", type="string", choices={"provider": "many"}),
                QdConfigSettingDefinition(key="some", type="string[]", choices={"provider": "many"}),
            ])],
        ))

    cli = create_qd_server(QdServerOptions(configure=configure))

    async def update(changes, ctx=API):
        return await cli.builder.config.update("pick", "main", {"changes": changes}, ctx)

    return update, asked, cli


async def _err(coro):
    with pytest.raises(QdConfigError) as e:
        await coro
    return e.value


async def test_an_uncapped_scan_finds_the_100th_value_and_refuses_an_unknown_one():
    update, _, _ = rig(False)
    assert (await update({"one": "item"}))["applied"] == ["one"]
    assert (await update({"some": ["item", "item-119"]}))["applied"] == ["some"]
    err = await _err(update({"one": "item-999"}))
    assert err.status == 400
    assert list(err.errors.keys()) == ["one"]


async def test_a_provider_with_has_is_asked_for_the_exact_value_and_nothing_else():
    update, asked, _ = rig(True)
    assert (await update({"one": "item"}))["applied"] == ["one"]
    assert asked == ["has:item"]
    err = await _err(update({"one": "nope"}))
    assert err.status == 400
    assert asked == ["has:item", "has:nope"]


@pytest.mark.parametrize("with_has", [False, True])
async def test_a_caller_without_the_providers_permission_is_refused(with_has):
    update, _, _ = rig(with_has, "choices:read")
    lacking = qd_config_context(QdConfigCaller(user_name="u", permissions=("config:write",)), "api")
    assert (await _err(update({"one": "item"}, lacking))).status == 400
    holder = qd_config_context(QdConfigCaller(user_name="u", permissions=("config:write", "choices:read")), "api")
    assert (await update({"one": "item"}, holder))["applied"] == ["one"]
