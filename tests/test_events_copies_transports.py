"""Two copies over a real shared transport see each other's heartbeat (contract 29.1): the database transport (SQLite, and PostgreSQL when
``QCLI_TEST_POSTGRES`` is set) and RabbitMQ (``QCLI_TEST_RABBITMQ``)."""

from __future__ import annotations

import socket

import pytest

from qodalis_cli.events import CliEventCatalog
from qodalis_cli.events.copies import CopiesService, CopiesSource
from qodalis_cli.events.core_declarations import CORE_EVENT_DECLARATIONS
from qodalis_cli.events.remote_logs import RemoteLogs
from qodalis_cli.services.cli_event_bus import CliEventBus
from qodalis_cli_admin.events import ADMIN_EVENTS
from qodalis_cli_events_rabbitmq import RabbitEventTransport
from qodalis_cli_server_abstractions import CliEventSubscribeOptions

from .test_events_database import BACKENDS, FAST, Rig, until
from .test_events_rabbitmq import FAST as RABBIT_FAST, SECRET, URL, Broker, Copy as BrokerCopy

xdist = pytest.mark.xdist_group("events-copies-transports")


def catalog() -> CliEventCatalog:
    found = CliEventCatalog()
    found.add("core", CORE_EVENT_DECLARATIONS)
    found.add("qodalis-cli-server-plugin-admin", ADMIN_EVENTS)
    return found


class Node:
    """One copy: its bus, its copies service and a log sink."""

    def __init__(self, transport, name: str, plugins: list[str]) -> None:
        shared = catalog()
        self.bus = CliEventBus(catalog=lambda: shared, instance_id=name, transport=transport)
        self.copies = CopiesService(self.bus, CopiesSource(
            version="1.0.0", plugins=lambda: plugins, runs=lambda: {"jobs": True, "flows": None, "outbox": None}, failing=lambda: [],
            status=lambda: {"cpu": 1.5, "cores": 2, "memory": 64.0}, host=f"host-{name}",
        ), heartbeat_seconds=0.2)
        self.lines: list = []
        self.logs = RemoteLogs(self.bus, lambda: self.lines.append)

    async def start(self) -> None:
        await self.bus.start()
        self.bus.subscribe("t:*", lambda e: None, CliEventSubscribeOptions(group="q.copies", source="test"))
        self.copies.start()
        self.logs.start()

    async def stop(self) -> None:
        self.logs.stop()
        await self.copies.stop()
        await self.bus.stop()


async def see_each_other(a: Node, b: Node) -> None:
    await until(lambda: len(a.copies.copies()) == 2 and len(b.copies.copies()) == 2)
    other = a.copies.copies()[1]
    assert other["instanceId"] == b.bus.instance_id and other["self"] is False and other["host"] == f"host-{b.bus.instance_id}"
    assert other["plugins"] == ["jobs@1.0.0", "flows@1.0.0"] and other["status"] == {"cpu": 1.5, "cores": 2, "memory": 64.0}
    assert other["runs"]["groups"] == ["q.copies"]
    rows = {g["group"]: g for g in await a.bus.list_groups()}
    assert rows["q.copies"]["consumers"] == 2
    # a warning of one copy reaches the other copy's logs with the copy's name
    await a.bus.publish("log:entry", {"level": "ERROR", "message": "disk full", "source": "app"})
    await until(lambda: len(b.lines) == 1)
    assert b.lines[0]["copy"] == socket.gethostname() and b.lines[0]["instanceId"] == a.bus.instance_id and b.lines[0]["message"] == "disk full"
    assert a.lines == []


@xdist
@pytest.mark.parametrize("backend", BACKENDS)
async def test_two_copies_over_the_database_transport_see_each_others_heartbeat_consumers_and_forwarded_logs(backend):
    async with Rig(backend, {}) as rig:
        transports = [rig.transport(0), rig.transport(1)]
        for transport in transports:
            await transport.ready()
        a, b = Node(transports[0], "copy-a", ["jobs@1.0.0", "flows@1.0.0"]), Node(transports[1], "copy-b", ["jobs@1.0.0", "flows@1.0.0"])
        try:
            await a.start()
            await b.start()
            await see_each_other(a, b)
        finally:
            await a.stop()
            await b.stop()


@xdist
@pytest.mark.skipif(not URL, reason="QCLI_TEST_RABBITMQ is not set")
async def test_two_copies_over_rabbitmq_see_each_others_heartbeat_consumers_and_forwarded_logs():
    broker = Broker()
    nodes: list[Node] = []
    try:
        for name in ("copy-a", "copy-b"):
            transport = RabbitEventTransport(URL, SECRET, exchange=broker.exchange, **RABBIT_FAST)
            broker.copies.append(BrokerCopy(transport, name))
            broker.queues.append(f"{broker.exchange}.q.copies")
            nodes.append(Node(transport, name, ["jobs@1.0.0", "flows@1.0.0"]))
        for node in nodes:
            await node.start()
        await see_each_other(*nodes)
    finally:
        for node in nodes:
            await node.stop()
        await broker.close()
