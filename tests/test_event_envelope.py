"""The event envelope (id, source, correlation, causation, hops) and its absence from the flat WebSocket message."""

from __future__ import annotations

import json
import re

from fastapi.testclient import TestClient

from qodalis_cli import CliServerOptions, create_cli_server
from qodalis_cli.services import CliEventBus
from qodalis_cli_server_abstractions import CliEvent, CliEventPublishOptions, cli_event_bus_with_source
from qodalis_cli_server_abstractions.plugin_entry import CliPluginEntryInfo

from .event_helpers import declare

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
    declare(result, "a:one", "authenticated", "n")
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


# ---------------------------------------------------------------------------
# The source of what a plugin publishes
# ---------------------------------------------------------------------------


class Probe:
    """A plugin result that serves no routes and keeps the bus it is handed (in ``on_mount``, as plugins do)."""

    prefix = "/api/v1/qcli/probe"
    cli_routes = False
    installed_plugin = {"id": "@x/probe", "name": "probe"}

    def __init__(self) -> None:
        from fastapi import APIRouter

        self.router = APIRouter()
        self.bus = None

    def on_mount(self, server) -> None:
        self.bus = server.event_bus


def mount_probe(probe_class=Probe):
    cli = create_cli_server(CliServerOptions(cli_routes=False))
    probe = probe_class()
    cli.mount_plugin(probe)
    return cli, probe, record(cli.event_bus)


async def test_an_event_a_plugin_publishes_carries_the_plugins_id_as_source():
    _cli, probe, events = mount_probe()
    await probe.bus.publish("probe:done", {"n": 1})
    assert (events[0].type, events[0].source, events[0].data) == ("probe:done", "@x/probe", {"n": 1})


async def test_a_plugin_cannot_name_another_source_its_own_id_is_stamped():
    _cli, probe, events = mount_probe()
    await probe.bus.publish("probe:done", {}, None, options=CliEventPublishOptions(source="other", hops=2))
    assert (events[0].source, events[0].hops) == ("@x/probe", 2)


async def test_the_hosts_bus_publishes_as_core():
    cli, _probe, events = mount_probe()
    await cli.event_bus.publish("host:done")
    assert events[0].source == "core"


async def test_subscribing_through_the_wrapped_bus_works_and_unsubscribes():
    base = CliEventBus()
    wrapped = cli_event_bus_with_source(base, "p")
    seen: list[CliEvent] = []
    off = wrapped.subscribe("a:*", lambda e: seen.append(e))
    await base.publish("a:one")
    await wrapped.publish("a:two")
    off()
    await wrapped.publish("a:three")
    assert [(e.type, e.source) for e in seen] == [("a:one", "core"), ("a:two", "p")]


async def test_a_plugin_with_a_set_event_bus_hook_receives_the_stamping_bus():
    class Hooked(Probe):
        def set_event_bus(self, bus) -> None:
            self.hooked = bus

    _cli, probe, events = mount_probe(Hooked)
    await probe.hooked.publish("probe:hooked")
    assert (events[0].type, events[0].source) == ("probe:hooked", "@x/probe")


async def test_a_plugin_added_in_code_gets_a_bus_that_stamps_its_package_at_create_plugin_time():
    got: list = []

    def entry(context):
        got.append(context.event_bus)
        return None

    entry.plugin = CliPluginEntryInfo(id="probe-entry", package="qcli-probe-entry", version="1.0.0")
    cli = create_cli_server(CliServerOptions(configure=lambda b: b.add_plugin(entry, {})))
    events = record(cli.event_bus)
    with TestClient(cli.app):
        pass
    assert got
    await got[0].publish("from:plugin")
    assert events[0].source == "qcli-probe-entry"


async def test_a_first_party_plugin_publishes_with_its_distribution_as_source():
    from qodalis_cli_jobs import CliJobsBuilder

    cli = create_cli_server()
    jobs = CliJobsBuilder().build()
    cli.mount_plugin(jobs)
    events = record(cli.event_bus)
    await jobs.scheduler.event_bus.publish("job:probe")
    await cli.event_bus.publish("host:probe")
    assert [(e.type, e.source) for e in events] == [("job:probe", "qodalis-cli-server-plugin-jobs"), ("host:probe", "core")]
