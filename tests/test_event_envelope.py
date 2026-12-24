"""The event envelope (id, source, correlation, causation, hops) and its absence from the flat WebSocket message."""

from __future__ import annotations

import json
import re

from fastapi.testclient import TestClient

from qodalis_cli import create_cli_server
from qodalis_cli.services import CliEventBus
from qodalis_cli_server_abstractions import CliEvent, CliEventPublishOptions

UUID_V4 = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$")


def record(bus: CliEventBus) -> list[CliEvent]:
    events: list[CliEvent] = []
    bus.subscribe("*", lambda e: events.append(e))
    return events


async def test_publish_gives_every_event_a_uuid_id_source_core_and_hops_0():
    from qodalis_cli_server_abstractions import CliEventAudience

    bus = CliEventBus()
    events = record(bus)
    await bus.publish("a:one")
    await bus.publish("a:two", {"x": 1}, CliEventAudience(permission="p:read"))
    assert len(events) == 2
    for e in events:
        assert UUID_V4.match(e.id)
        assert e.source == "core"
        assert e.hops == 0
        assert e.correlation_id is None
        assert e.causation_id is None
    assert events[0].id != events[1].id


async def test_options_set_id_source_correlation_id_causation_id_and_hops():
    bus = CliEventBus()
    events = record(bus)
    await bus.publish(
        "a:one", {"x": 1}, None,
        options=CliEventPublishOptions(id="evt-1", source="flows", correlation_id="run-9", causation_id="evt-0", hops=3),
    )
    e = events[0]
    assert (e.id, e.source, e.correlation_id, e.causation_id, e.hops, e.data) == ("evt-1", "flows", "run-9", "evt-0", 3, {"x": 1})


async def test_ignores_a_hops_that_is_not_a_whole_number_of_0_or_more():
    bus = CliEventBus()
    events = record(bus)
    await bus.publish("a:one", {}, None, options=CliEventPublishOptions(hops=-2))
    await bus.publish("a:one", {}, None, options=CliEventPublishOptions(hops=1.5))
    await bus.publish("a:one", {}, None, options=CliEventPublishOptions(hops=True))
    assert [e.hops for e in events] == [0, 0, 0]


async def test_the_websocket_message_has_no_envelope_fields():
    bus = CliEventBus()
    events = record(bus)
    await bus.publish(
        "job:started", {"id": "payload-id", "source": "payload-source", "hops": "x"}, None,
        options=CliEventPublishOptions(id="evt-1", source="flows", correlation_id="c", causation_id="d", hops=2),
    )
    message = events[0].to_message()
    assert sorted(message) == ["hops", "id", "source", "timestamp", "type"]
    assert message["id"] == "payload-id" and message["source"] == "payload-source" and message["hops"] == "x"
    assert message["type"] == "job:started"
    assert "correlationId" not in message and "causationId" not in message
    assert "correlation_id" not in message and "causation_id" not in message


def test_the_events_socket_sends_the_flat_message_and_subscribers_get_the_envelope():
    result = create_cli_server()
    seen = record(result.event_bus)
    with TestClient(result.app) as client:
        with client.websocket_connect("/ws/v1/qcli/events") as ws:
            assert json.loads(ws.receive_text()) == {"type": "connected"}
            client.portal.call(
                lambda: result.event_bus.publish("a:one", {"n": 1}, None, options=CliEventPublishOptions(source="x")),
            )
            message = json.loads(ws.receive_text())
    assert sorted(message) == ["n", "timestamp", "type"]
    assert seen[0].source == "x" and seen[0].hops == 0
    assert UUID_V4.match(seen[0].id)
