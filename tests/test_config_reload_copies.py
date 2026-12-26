"""Settings reach every copy (contract 35.2): a section saved on one copy is read again by the others on ``config:changed``.
Ported from cli-server-node ``config-reload-copies.test.ts``."""

from __future__ import annotations

import asyncio
import contextlib
import json
import uuid
from typing import Optional

import pytest
from fastapi.testclient import TestClient

from qodalis_cli_server_abstractions.config import (
    CliConfigSectionDefinition, CliConfigSettingDefinition, CliStoredConfigProvider, InMemoryConfigStore,
)

from .cache_copies_helpers import ANYONE, SharedStore, open_copy, until
from .events_copies_helpers import Hub

V1 = "/api/v1/qcli"


def billing(applied: list, boom_on: object = object()) -> CliStoredConfigProvider:
    def apply(value: object) -> None:
        if value == boom_on:
            raise RuntimeError("refused")
        applied.append(value)

    return CliStoredConfigProvider(id="billing", title="Billing", sections=[
        CliConfigSectionDefinition(id="invoices", settings=[CliConfigSettingDefinition(key="dueDays", type="number", default=30, apply=apply)]),
    ])


class Rig:
    def __init__(self) -> None:
        self.stack = contextlib.AsyncExitStack()
        self.hub = Hub()
        self.data = InMemoryConfigStore()


async def make(rig: "Rig", boom_on: object = object(), catch_up: Optional[dict] = None):
    store = SharedStore(rig.data)
    applied: list = []
    provider = billing(applied, boom_on)
    cli = await open_copy(rig.stack, rig.hub, config_store=store, providers=[provider], catch_up=catch_up)
    return type("Copy", (), {"cli": cli, "store": store, "provider": provider, "applied": applied})()


@pytest.fixture
async def rig():
    r = Rig()
    async with r.stack:
        yield r


async def settle(copies: list) -> None:
    """Waits until every copy saw a marker event published now, after the action under test: events arrive in the order they were published, so
    what an action did (or did not) is complete once the marker is there.  For the assertions that nothing happened (no sleep as proof)."""
    markers = {id(c): [] for c in copies}
    for c in copies:
        c.cli.event_bus.subscribe("config:changed", lambda e, key=id(c): markers[key].append(str(e.data.get("provider"))))
    marker = f"marker-{uuid.uuid4().hex}"
    await copies[0].cli.event_bus.publish("config:changed", {"provider": marker, "section": "m", "keys": []})
    await until(lambda: all(marker in markers[id(c)] for c in copies))


def failing(copy, service_id: str = "config:reload") -> bool:
    return any(s["id"] == service_id and s["state"] == "failing" for s in copy.cli.builder.service_health.state())


async def test_a_section_saved_on_a_is_seen_on_b_whose_apply_runs_and_a_does_not_reload_its_own_change(rig):
    a, b = await make(rig), await make(rig)
    await a.cli.config.update("billing", "invoices", {"changes": {"dueDays": 45}}, ANYONE)
    await until(lambda: b.provider.value("invoices", "dueDays") == 45)
    assert b.applied == [45]
    await settle([a, b])
    assert a.applied == [45] and a.provider.value("invoices", "dueDays") == 45


async def test_config_changed_carries_the_section_and_the_keys_never_the_values(rig):
    a = await make(rig)
    seen: list = []
    a.cli.event_bus.subscribe("config:changed", lambda e: seen.append(e.data))
    await a.cli.config.update("billing", "invoices", {"changes": {"dueDays": 77}}, ANYONE)
    await until(lambda: len(seen) == 1)
    assert seen[0]["provider"] == "billing" and seen[0]["section"] == "invoices" and seen[0]["keys"] == ["dueDays"]
    assert seen[0]["origin"] == a.cli.builder.instance_id
    # The value is nowhere in the event (``origin`` is a random id and ``version`` a counter: either can hold the digits by chance)
    assert "77" not in json.dumps({k: v for k, v in seen[0].items() if k not in ("origin", "version")})


async def test_a_section_that_cannot_be_read_keeps_its_old_value_warns_and_raises_config_reload_until_a_later_reload_works(rig, caplog):
    a, b = await make(rig), await make(rig)
    await a.cli.config.update("billing", "invoices", {"changes": {"dueDays": 40}}, ANYONE)
    await until(lambda: b.provider.value("invoices", "dueDays") == 40)
    b.store.broken = True
    await a.cli.config.update("billing", "invoices", {"changes": {"dueDays": 50}}, ANYONE)
    await until(lambda: failing(b))
    assert b.provider.value("invoices", "dueDays") == 40 and b.applied == [40]
    assert any("could not reload the setting section billing.invoices" in r.getMessage() for r in caplog.records)
    b.store.broken = False
    await a.cli.config.update("billing", "invoices", {"changes": {"dueDays": 60}}, ANYONE)
    await until(lambda: b.provider.value("invoices", "dueDays") == 60)
    assert next(s for s in b.cli.builder.service_health.state() if s["id"] == "config:reload")["state"] == "ok"


async def test_a_section_whose_apply_throws_keeps_its_old_value_and_fails_the_same_entry(rig):
    a, b = await make(rig), await make(rig, boom_on=99)
    await a.cli.config.update("billing", "invoices", {"changes": {"dueDays": 99}}, ANYONE)
    await until(lambda: failing(b))
    assert b.provider.value("invoices", "dueDays") == 30


async def test_own_events_are_ignored_and_an_event_without_origin_is_reloaded(rig):
    b = await make(rig)
    await rig.data.write("billing", "invoices", {"dueDays": 12}, None)
    await b.cli.event_bus.publish("config:changed", {"provider": "billing", "section": "invoices", "keys": ["dueDays"]})
    await until(lambda: b.provider.value("invoices", "dueDays") == 12)
    await rig.data.write("billing", "invoices", {"dueDays": 13}, None)
    await b.cli.event_bus.publish("config:changed", {"provider": "billing", "section": "invoices", "origin": b.cli.builder.instance_id})
    await settle([b])
    assert b.provider.value("invoices", "dueDays") == 12


async def test_the_reload_is_a_system_subscription_with_its_title_listed_on_every_copy(rig):
    b = await make(rig)
    subs = [s for s in b.cli.event_bus.subscriptions() if s.get("title") == "Reloads changed settings"]
    assert subs == [{"pattern": "config:changed", "source": "core", "title": "Reloads changed settings", "system": True}]
    body = TestClient(b.cli.app, base_url="http://localhost").get(f"{V1}/events/subscribers").json()
    items = body.get("items", body)
    assert any(i.get("title") == "Reloads changed settings" and i.get("system") is True for i in items)


async def test_a_failed_reload_is_tried_again_with_no_new_event_and_a_lost_config_changed_is_repaired_by_the_comparison_of_versions(rig):
    a, b = await make(rig), await make(rig, catch_up={"retry_base_ms": 20, "check_interval_ms": 40})
    b.store.broken = True
    await a.cli.config.update("billing", "invoices", {"changes": {"dueDays": 41}}, ANYONE)
    await until(lambda: failing(b))
    b.store.broken = False  # no other event: the retry reads it
    await until(lambda: b.provider.value("invoices", "dueDays") == 41)
    await until(lambda: next(s for s in b.cli.builder.service_health.state() if s["id"] == "config:reload")["state"] == "ok")
    # A write that no event announced (a lost announcement): the comparison finds it
    await rig.data.write("billing", "invoices", {"dueDays": 77})
    await until(lambda: b.provider.value("invoices", "dueDays") == 77)
    assert b.applied == [41, 77]
