"""Publishing (contract 21.3): limits in the bus, the server's time for hand-published events."""

from __future__ import annotations

from fastapi.testclient import TestClient

from qodalis_cli import CliServerOptions, create_cli_server
from qodalis_cli.events import EVENTS_CATALOG_SERVICE
from qodalis_cli_server_abstractions import CliEvent, CliEventDeclaration, CliEventPublishOptions, event_fields

from .command_helpers import V1, run_command

E = f"{V1}/events"


def server():
    cli = create_cli_server(CliServerOptions(allow_anonymous_admin=True))
    cli.builder.plugin_services.get(EVENTS_CATALOG_SERVICE).add("test", [
        CliEventDeclaration("demo:open", "open", "Demo", audience="authenticated", publishable=True, schema=event_fields("n")),
    ])
    seen: list[CliEvent] = []
    cli.event_bus.subscribe("*", lambda e: seen.append(e))
    return cli, seen


def demos(seen: list[CliEvent]) -> list[CliEvent]:
    return [e for e in seen if e.type.startswith("demo:")]


async def test_a_type_over_200_an_id_over_64_a_source_over_100_characters_and_data_over_256_kb_are_refused_nothing_is_delivered():
    cli, seen = server()
    bus = cli.event_bus
    await bus.publish("demo:" + "x" * 200, {})
    await bus.publish("demo:open", {"n": 1}, None, options=CliEventPublishOptions(id="i" * 65))
    await bus.publish("demo:open", {"n": 1}, None, options=CliEventPublishOptions(source="s" * 101))
    await bus.publish("demo:open", {"n": "x" * (256 * 1024 + 1)})
    cyclic: dict = {}
    cyclic["self"] = cyclic
    await bus.publish("demo:open", cyclic)
    assert demos(seen) == []
    await bus.publish("demo:open", {"n": 1}, None, options=CliEventPublishOptions(id="i" * 64))
    await bus.publish("demo:" + "y" * 194, {})
    assert 64 in [len(e.id) for e in seen]
    assert len(demos(seen)) == 2


def test_the_http_route_and_the_command_answer_invalid_event():
    cli, seen = server()
    with TestClient(cli.app) as client:
        res = client.post(f"{E}/publish", json={"type": "demo:" + "x" * 200, "data": {}})
        assert res.status_code == 400 and res.json()["code"] == "invalid_event"
        big = client.post(f"{E}/publish", json={"type": "demo:open", "data": {"n": "x" * (256 * 1024 + 1)}})
        assert big.status_code == 400 and big.json()["code"] == "invalid_event"
        cmd = run_command(client, cli, "events publish demo:" + "x" * 200)
        assert cmd.exit_code == 1 and "invalid_event" in cmd.plain
    assert demos(seen) == []


async def test_a_timestamp_in_the_data_is_honoured_from_server_code_only_when_it_is_iso_8601_otherwise_now():
    import time
    from datetime import datetime

    cli, seen = server()
    await cli.event_bus.publish("demo:open", {"n": 1, "timestamp": "2020-01-02T03:04:05.000Z"})
    await cli.event_bus.publish("demo:open", {"n": 2, "timestamp": "x" * 40})
    await cli.event_bus.publish("demo:open", {"n": 3, "timestamp": "yesterday"})
    assert seen[0].timestamp == "2020-01-02T03:04:05.000Z"
    before = time.time() - 1
    for e in seen[1:]:
        assert datetime.fromisoformat(e.timestamp.replace("Z", "+00:00")).timestamp() > before


def test_events_publish_and_the_http_route_take_the_servers_time_whatever_the_data_says():
    cli, seen = server()
    forged = "2020-01-02T03:04:05.000Z"
    with TestClient(cli.app) as client:
        assert client.post(f"{E}/publish", json={"type": "demo:open", "data": {"n": 1, "timestamp": forged}}).status_code == 201
        assert run_command(client, cli, f"""events publish demo:open --data '{{"n":2,"timestamp":"{forged}"}}'""").exit_code == 0
    opened = [e for e in seen if e.type == "demo:open"]
    assert len(opened) == 2 and all(e.timestamp != forged for e in opened)
