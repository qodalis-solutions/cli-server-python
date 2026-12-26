"""The event catalog: declarations, GET /events/catalog, the ``events`` command and the permissions."""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any

import pytest
from fastapi import APIRouter
from fastapi.testclient import TestClient

from qodalis_cli import CliServerOptions, create_cli_server
from qodalis_cli.events import EVENTS_CATALOG_SERVICE, CliEventCatalog
from qodalis_cli_server_abstractions import CliEvent, CliEventDeclaration

from .command_helpers import V1, add_users, protect, run_command


def decl(type: str, **extra: Any) -> CliEventDeclaration:  # noqa: A002
    return CliEventDeclaration(type=type, description=extra.pop("description", f"{type} happened"), group="Test", **extra)


def bearer(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


@dataclass
class FakePlugin:
    """A plugin result that serves no CLI routes and declares events."""

    id: str
    events: list[CliEventDeclaration]
    cli_routes: bool = False
    router: APIRouter = field(default_factory=APIRouter)

    @property
    def prefix(self) -> str:
        return f"/api/v1/qcli/{self.id}"

    @property
    def installed_plugin(self) -> Any:
        return {"id": self.id, "name": self.id}


def test_sorts_by_type_and_q_matches_type_and_description_ignoring_case():
    catalog = CliEventCatalog()
    catalog.add("core", [decl("zeta:one"), decl("alpha:two", description="Disk is FULL"), decl("mid:three")])
    assert [e.type for e in catalog.all()] == ["alpha:two", "mid:three", "zeta:one"]
    assert [e.type for e in catalog.search("ZETA")] == ["zeta:one"]
    assert [e.type for e in catalog.search("full")] == ["alpha:two"]
    assert catalog.find("mid:three").source == "core"


def test_a_duplicate_declaration_of_one_type_from_two_sources_raises_naming_both():
    catalog = CliEventCatalog()
    catalog.add("plugin-a", [decl("x:done")])
    with pytest.raises(ValueError, match=r"x:done.*plugin-a.*plugin-b"):
        catalog.add("plugin-b", [decl("y:other"), decl("x:done")])
    assert catalog.find("y:other") is None
    catalog.add("plugin-a", [decl("x:done")])


def test_a_duplicate_declaration_of_one_type_from_two_sources_raises_at_mount():
    cli = create_cli_server(CliServerOptions(cli_routes=False))
    cli.mount_plugin(FakePlugin("first", [decl("dup:type")]))
    with pytest.raises(ValueError, match=r"dup:type.*first.*second"):
        cli.mount_plugin(FakePlugin("second", [decl("dup:type")]))


def test_a_plugin_mounted_with_events_is_in_the_catalog_service_under_its_id():
    cli = create_cli_server(CliServerOptions(cli_routes=False))
    cli.mount_plugin(FakePlugin("mine", [decl("mine:done")]))
    catalog = cli.event_catalog
    assert catalog.find("mine:done").source == "mine"


def test_catalog_pages_and_filters_by_q():
    cli = create_cli_server()
    cli.mount_plugin(FakePlugin("mine", [
        decl("mine:a"), decl("mine:b", description="Needle here", permission="mine:read", sample={"n": 1}), decl("mine:c"), decl("mine:d"), decl("mine:e"),
    ]))
    with TestClient(cli.app) as client:
        everything = client.get(f"{V1}/events/catalog?size=100")
        assert everything.status_code == 200
        types = [i["type"] for i in everything.json()["items"]]
        assert types == sorted(types)
        assert everything.json()["total"] == len(types)
        page = client.get(f"{V1}/events/catalog?page=2&size=2").json()
        assert len(page["items"]) == 2 and page["items"][0]["type"] == types[2]
        q = client.get(f"{V1}/events/catalog?q=NEEDLE")
        assert q.json() == {
            "items": [{"type": "mine:b", "description": "Needle here", "group": "Test", "source": "mine",
                       "audience": {"permission": "mine:read"}, "schema": {"type": "object", "properties": {"n": {"type": "number"}}},
                       "sample": {"n": 1}}],
            "total": 1,
        }
        assert client.get(f"{V1}/events/catalog?size=500").status_code == 400


def test_catalog_needs_events_read_on_a_protected_server():
    cli = create_cli_server()
    protect(cli)
    with TestClient(cli.app) as client:
        tokens = add_users(client, {"reader": ["events:read"], "other": ["jobs:read"]})
        assert client.get(f"{V1}/events/catalog").status_code == 401
        assert client.get(f"{V1}/events/catalog", headers=bearer(tokens["other"])).status_code == 403
        assert client.get(f"{V1}/events/catalog", headers=bearer(tokens["reader"])).status_code == 200
        assert client.get(f"{V1}/events/catalog", headers=bearer(tokens["root"])).status_code == 200


def test_the_three_permissions_are_in_the_permission_catalog_group_events():
    cli = create_cli_server()
    names = [p.name for p in cli.builder.permissions.all() if p.group == "Events"]
    assert names == ["events:read", "events:publish", "events:admin", "events:operate"]


# ---------------------------------------------------------------------------
# The events command
# ---------------------------------------------------------------------------


def test_events_command_filters_with_q_and_prints_json():
    cli = create_cli_server()
    cli.mount_plugin(FakePlugin("mine", [decl("mine:alpha"), decl("mine:beta")]))
    with TestClient(cli.app) as client:
        table = run_command(client, cli, "events catalog --q mine:al")
        assert table.status == 200
        assert "mine:alpha" in table.plain and "mine:beta" not in table.plain
        parsed = json.loads(run_command(client, cli, "events catalog --q mine: --json").text)
        assert [i["type"] for i in parsed["items"]] == ["mine:alpha", "mine:beta"]
        assert parsed["total"] == 2
        paged = json.loads(run_command(client, cli, "events catalog --q mine: --json --page 2 --size 1").text)
        assert [i["type"] for i in paged["items"]] == ["mine:beta"] and paged["total"] == 2


def test_events_publish_publishes_with_source_manual_and_the_catalog_entrys_audience():
    cli = create_cli_server()
    cli.mount_plugin(FakePlugin("mine", [decl("mine:secret", permission="mine:read", publishable=True), decl("mine:reserved")]))
    events: list[CliEvent] = []
    cli.event_bus.subscribe("*", lambda e: e.type != "command:executed" and events.append(e))
    with TestClient(cli.app) as client:
        assert run_command(client, cli, """events publish mine:secret --data '{"a":1}'""").exit_code == 0
        # a declared type that is not publishable belongs to its plugin: the command refuses it, nothing is published
        reserved = run_command(client, cli, "events publish mine:reserved")
        assert reserved.exit_code == 1 and "reserved" in reserved.text
        assert run_command(client, cli, "events publish command:executed").exit_code == 1
        assert run_command(client, cli, "events publish free:thing").exit_code == 0
        assert run_command(client, cli, "events publish nonsense").exit_code == 1
        assert run_command(client, cli, "events publish a:b --data '[1]'").exit_code == 1
    assert (events[0].type, events[0].source, events[0].data, events[0].audience.permission, events[0].hops) == (
        "mine:secret", "manual", {"a": 1}, "mine:read", 0,
    )
    assert (events[1].type, events[1].source) == ("free:thing", "manual") and events[1].audience.internal
    assert len(events) == 2


def test_events_publish_needs_events_publish():
    cli = create_cli_server()
    protect(cli)
    events: list[CliEvent] = []
    cli.event_bus.subscribe("x:*", lambda e: events.append(e))
    with TestClient(cli.app) as client:
        tokens = add_users(client, {
            "reader": ["commands:execute", "events:read"], "publisher": ["commands:execute", "events:publish"],
        })
        assert run_command(client, cli, "events publish x:y", tokens["reader"]).status == 403
        assert events == []
        assert run_command(client, cli, "events publish x:y", tokens["publisher"]).exit_code == 0
        assert len(events) == 1
        assert run_command(client, cli, "events catalog", tokens["reader"]).status == 200
        assert run_command(client, cli, "events catalog", tokens["publisher"]).status == 403


def test_events_publish_cannot_forge_user_deleted_or_any_event_another_plugin_declares():
    cli = create_cli_server()
    cli.mount_plugin(FakePlugin("users", [decl("user:deleted", permission="users:read")]))
    events: list[CliEvent] = []
    cli.event_bus.subscribe("user:*", lambda e: events.append(e))
    with TestClient(cli.app) as client:
        forged = run_command(client, cli, """events publish user:deleted --data '{"userId":"u1","username":"ann"}'""")
        assert forged.exit_code == 1 and "reserved" in forged.text
    assert events == []


def test_the_catalog_command_json_lists_a_type_the_caller_is_not_in_without_its_fields_and_tail_takes_at_most_20_patterns():
    import json as _json

    cli = create_cli_server()
    protect(cli)
    with TestClient(cli.app) as client:
        tokens = add_users(client, {"reader": ["events:read", "commands:execute"]})
        cli.event_catalog.add("test", [decl("secret:thing", audience={"permission": "secret:read"}, sample={"hidden": "x"}),
                                       decl("open:thing", audience="authenticated", sample={"shown": "y"})])
        parsed = _json.loads(run_command(client, cli, "events catalog --q thing --json", tokens["reader"]).text)
        rows = {r["type"]: r for r in parsed["items"]}
        assert "schema" not in rows["secret:thing"] and "sample" not in rows["secret:thing"]
        assert "schema" in rows["open:thing"]


def test_tail_refuses_more_than_20_patterns():
    import asyncio

    from qodalis_cli.processors.events_processor import EventsTailProcessor
    from qodalis_cli_server_abstractions import CliProcessCommand

    emitted: list = []
    tail = EventsTailProcessor(CliEventCatalog(), lambda: object())
    command = CliProcessCommand(command="tail", value=" ".join(f"a{i}:*" for i in range(21)), chain_commands=[], args={"_": [f"a{i}:*" for i in range(21)]}, data=None)
    assert asyncio.run(tail.handle_stream_async(command, emitted.append, asyncio.Event())) == 1
    assert "at most 20" in emitted[0]["value"]


def test_events_tail_resolves_its_caller_again_on_a_user_event_without_waiting_for_the_timer():
    import asyncio

    from qodalis_cli.processors.events_processor import EventsTailProcessor
    from qodalis_cli.services.cli_command_executor_service import command_auth
    from qodalis_cli_server_abstractions import CliProcessCommand

    async def scenario():
        emitted: list = []
        handlers: dict = {}

        class Bus:
            def subscribe(self, pattern, handler):
                handlers[pattern] = handler
                return lambda: None

        async def revalidate(auth):
            return None

        class Auth:
            class user:
                id, name = "u1", "ann"

            permissions = ["events:read"]
            session = None

        tail = EventsTailProcessor(CliEventCatalog(), lambda: Bus(), lambda: revalidate)
        tail.refresh_seconds = 3600
        command_auth.set(Auth())
        stop = asyncio.Event()
        command = CliProcessCommand(command="tail", value="", chain_commands=[], args={}, data=None)
        task = asyncio.ensure_future(tail.handle_stream_async(command, emitted.append, stop))
        await asyncio.sleep(0.05)
        handlers["user:*"](CliEvent(id="e", type="user:updated", timestamp="2026-12-25T10:00:00.000Z", data={}, source="users"))
        return await asyncio.wait_for(task, 2), emitted

    code, emitted = asyncio.run(scenario())
    assert code == 0 and any("session ended" in e["value"] for e in emitted)
