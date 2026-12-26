"""``events:group-changed`` on RabbitMQ (contract 28.2): a pause made through one bus is applied at once by a second bus instance on the same broker, which has
no shared store to read it from, and the group delivers again after the resume."""

from __future__ import annotations

import asyncio

import pytest

from qodalis_cli.events import CliEventCatalog
from qodalis_cli.events.core_declarations import CORE_EVENT_DECLARATIONS
from qodalis_cli.services.cli_event_bus import CliEventBus
from qodalis_cli_events_rabbitmq import RETRY_SUFFIXES, RabbitEventTransport
from qodalis_cli_server_abstractions import CliEventSubscribeOptions

from .test_events_rabbitmq import FAST, SECRET, URL, Broker, Copy, until

pytestmark = [pytest.mark.xdist_group("events-rabbitmq"), pytest.mark.skipif(not URL, reason="QCLI_TEST_RABBITMQ is not set")]


async def test_a_pause_through_one_bus_is_applied_by_a_second_bus_from_the_announcement_alone_and_resume_delivers():
    broker = Broker()
    broker.queues += [f"{broker.exchange}.paused.q.work", f"{broker.exchange}.q.work", f"{broker.exchange}.q.work.dead", *[f"{broker.exchange}.q.work.retry.{s}" for s in RETRY_SUFFIXES]]
    catalog = CliEventCatalog()
    catalog.add("core", CORE_EVENT_DECLARATIONS)
    got: dict[str, list] = {"a": [], "b": []}
    buses: dict[str, CliEventBus] = {}
    try:
        for name in ("a", "b"):
            # the pause lives in the broker (a marker queue), the announcement only makes the second bus read it at once
            transport = RabbitEventTransport(URL, SECRET, exchange=broker.exchange, **FAST)
            broker.copies.append(Copy(transport, f"copy-{name}"))
            bus = CliEventBus(catalog=lambda: catalog, instance_id=f"copy-{name}", transport=transport)
            bus.subscribe("t:*", lambda e, n=name: got[n].append(e.id), CliEventSubscribeOptions(group="q.work", source="test"))
            await bus.start()
            buses[name] = bus
        a, b = buses["a"], buses["b"]

        async def state_of(bus: CliEventBus) -> str:
            return next(g["state"] for g in await bus.list_groups() if g["group"] == "q.work")

        answer = await a.set_group_state("q.work", "paused")
        assert answer["state"] == "paused" and answer["durable"] is True

        async def b_paused() -> bool:
            return await state_of(b) == "paused"
        await until(b_paused)
        assert b._transport._paused == {"q.work"}
        for i in range(4):
            await a.publish("t:job", {"n": i})
        await asyncio.sleep(0.6)
        assert got["a"] == [] and got["b"] == []
        await a.set_group_state("q.work", "running")


        async def b_running() -> bool:
            return await state_of(b) == "running"
        await until(b_running)
        await until(lambda: len(got["a"]) + len(got["b"]) == 4)
    finally:
        for bus in buses.values():
            await bus.stop()
        await broker.close()
