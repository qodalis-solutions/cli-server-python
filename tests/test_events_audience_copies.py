"""The declared audience is applied by the copy that delivers, from its own catalog (contract 21.1)."""

from __future__ import annotations

import asyncio

from fastapi.testclient import TestClient

from qodalis_cli import CliServerOptions, create_cli_server
from qodalis_cli.events import EVENTS_CATALOG_SERVICE, CliEventCatalog
from qodalis_cli.events.custom_types import CustomEventTypes
from qodalis_cli.services.cli_event_bus import CliEventBus
from qodalis_cli_server_abstractions import CliEvent, CliEventAudience, CliEventDeclaration, event_fields
from qodalis_cli_server_abstractions.events import create_cli_event, resolve_event_audience

from .command_helpers import V1


def copy(audience):
    catalog = CliEventCatalog()
    if audience is not None:
        catalog.add("test", [CliEventDeclaration("app:paid", "paid", "Test", audience=audience, schema=event_fields("n"))])
    bus = CliEventBus(catalog=lambda: catalog)
    seen: list[CliEvent] = []
    bus.subscribe("*", lambda e: seen.append(e))
    return bus, seen


def published_elsewhere(declared, published: CliEventAudience | None = None) -> CliEvent:
    event = create_cli_event("app:paid", {"n": 1})
    event.source = "custom"
    event.audience = resolve_event_audience(declared, published)
    return event


async def test_an_event_from_another_copy_is_delivered_to_the_audience_this_copy_declares():
    bus, seen = copy({"permission": "orders:read"})
    await bus._deliver_from_other_copy(published_elsewhere("authenticated"))
    assert seen[0].audience == CliEventAudience(permission="orders:read")


async def test_a_type_deleted_here_is_internal_here():
    bus, seen = copy(None)
    await bus._deliver_from_other_copy(published_elsewhere("authenticated"))
    assert seen[0].audience == CliEventAudience(internal=True)


async def test_the_publishers_narrowing_still_travels_users_permission_an_empty_list():
    bus, seen = copy("authenticated")
    await bus._deliver_from_other_copy(published_elsewhere("authenticated", CliEventAudience(user_ids=["u1", "u2"])))
    await bus._deliver_from_other_copy(published_elsewhere("authenticated", CliEventAudience(user_id="u3")))
    await bus._deliver_from_other_copy(published_elsewhere("authenticated", CliEventAudience(user_ids=[])))
    assert [e.audience.narrow for e in seen] == [{"userIds": ["u1", "u2"]}, {"userId": "u3"}, {"userIds": []}]


async def test_a_user_type_keeps_the_publishers_user():
    bus, seen = copy({"user": True})
    await bus._deliver_from_other_copy(published_elsewhere({"user": True}, CliEventAudience(user_id="u9")))
    assert seen[0].audience == CliEventAudience(user_id="u9")


BODY = {"type": "app:order.paid", "description": "Paid", "audience": "authenticated", "schema": {"type": "object", "properties": {"id": {"type": "string"}}}}


class SharedStore:
    """One config store two copies share (the shared database of a deployment)."""

    def __init__(self) -> None:
        self.values: dict = {}

    async def read(self, provider: str, section: str):
        from types import SimpleNamespace

        return SimpleNamespace(values=dict(self.values))

    async def write(self, provider: str, section: str, patch: dict) -> None:
        for k, v in patch.items():
            if v is None:
                self.values.pop(k, None)
            else:
                self.values[k] = v


async def test_a_type_created_narrowed_and_deleted_on_one_copy_is_created_narrowed_and_deleted_on_the_other_when_it_reloads():
    store = SharedStore()
    a, b = CliEventCatalog(), CliEventCatalog()
    types_a, types_b = CustomEventTypes(a, lambda: store), CustomEventTypes(b, lambda: store)
    await types_a.create(BODY, "ann")
    await types_b.load()
    assert b.find("app:order.paid").audience == "authenticated"
    await types_a.update("app:order.paid", {**BODY, "audience": "orders:read"}, "ann")
    await types_b.load()
    assert b.find("app:order.paid").audience == {"permission": "orders:read"}
    await types_a.remove("app:order.paid", "ann")
    await types_b.load()
    assert b.find("app:order.paid") is None


def test_a_change_announces_types_changed_and_the_server_reads_the_types_again_when_it_arrives_and_not_the_plugins_own_types():
    cli = create_cli_server(CliServerOptions(allow_anonymous_admin=True))
    catalog = cli.builder.plugin_services.get(EVENTS_CATALOG_SERVICE)
    seen: list[str] = []
    cli.event_bus.subscribe("events:types-changed", lambda e: seen.append("changed"))
    with TestClient(cli.app) as client:
        assert client.post(f"{V1}/events/types", json=BODY).status_code == 201
        assert seen == ["changed"]
        store = cli.builder.config_registry.default_store
        client.portal.call(lambda: store.write("events", "types", {"app:other": {"type": "app:other", "description": "x", "group": "Custom", "audience": "internal", "publishable": True}}))
        assert catalog.find("app:other") is None
        client.portal.call(lambda: cli.event_bus.publish("events:types-changed", {}))
        client.portal.call(lambda: asyncio.sleep(0.1))
        assert catalog.find("app:other") is not None
        assert catalog.find("events:types-changed").audience == "internal"
        # internal, not triggerable, and out of the history
        assert not any(e.type == "events:types-changed" for e in cli.event_bus.history())
