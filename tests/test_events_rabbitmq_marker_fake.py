"""The pause marker is not remembered by the client (contract 34), on a fake ``aio_pika`` (no broker needed)."""

from __future__ import annotations

import pytest

from qodalis_cli_events_rabbitmq import RabbitEventTransport
from qodalis_cli_server_abstractions.events import CliEventGroup

from .fake_rabbit import FakeBroker

SECRET = "a-secret-that-is-at-least-32-characters-long"


class Host:
    instance_id = "a"

    def log_warn(self, *_): ...
    def log_error(self, *_): ...
    def health_ok(self): ...
    def health_failing(self, *_): ...
    async def deliver_broadcast(self, _event): ...


async def started(broker: FakeBroker) -> RabbitEventTransport:
    transport = RabbitEventTransport("amqp://x", SECRET, exchange="qx", driver=broker.driver, state_refresh_ms=1_000_000)
    await transport.start(Host())
    await transport.add_group(CliEventGroup(name="test.work", pattern="t:*", max_attempts=3, source="test", handler=lambda e: None))
    return transport


def marker_stored(transport: RabbitEventTransport) -> list:
    return [name for name in transport._admin._queues if ".paused." in name]


async def test_after_a_pause_and_a_resume_the_admin_channel_holds_no_marker_to_declare_again_on_a_reconnect():
    broker = FakeBroker()
    transport = await started(broker)
    await transport.set_group_state("test.work", "paused")
    assert "qx.paused.test.work" in broker.queues
    await transport.set_group_state("test.work", "running")
    assert "qx.paused.test.work" not in broker.queues
    assert marker_stored(transport) == []
    await transport.stop()


async def test_the_same_when_another_copy_resumed():
    broker = FakeBroker()
    transport = await started(broker)
    await transport.set_group_state("test.work", "paused")
    assert marker_stored(transport) == []  # not even while paused: a reconnect then would only recreate what is there
    broker.queues.discard("qx.paused.test.work")  # another copy deleted the marker
    await transport.set_group_state("test.work", "running")
    assert marker_stored(transport) == []
    await transport.stop()


# -- one consumer per group (contract 34) ---------------------------------------------------------------------------------------


import asyncio  # noqa: E402

from qodalis_cli_server_abstractions.events import create_cli_event  # noqa: E402


def consumers(broker: FakeBroker) -> int:
    return broker.group_consumers("test.work")


async def test_two_overlapping_refreshes_leave_one_consumer_and_a_pause_cancels_it():
    broker = FakeBroker()
    t = await started(broker)
    assert consumers(broker) == 1
    await t.set_group_state("test.work", "paused")
    assert consumers(broker) == 0
    broker.queues.discard("qx.paused.test.work")
    announcement = create_cli_event("events:group-changed", {"group": "test.work", "state": "paused"})
    await asyncio.gather(t._refresh_states(), t._apply_announcement(announcement))
    assert consumers(broker) == 1  # the broker says running: the announcement's own "paused" is not applied
    broker.queues.add("qx.paused.test.work")
    await t._refresh_states()
    assert consumers(broker) == 0
    await t.stop()


async def test_a_refresh_that_began_before_this_copys_pause_does_not_resume_it():
    broker = FakeBroker()
    t = await started(broker)
    broker.gate = asyncio.Event()
    refresh = asyncio.ensure_future(t._refresh_states())
    await asyncio.sleep(0.01)
    pause = asyncio.ensure_future(t.set_group_state("test.work", "paused"))
    await asyncio.sleep(0.08)
    broker.gate.set()
    broker.gate = None
    await asyncio.gather(refresh, pause)
    assert consumers(broker) == 0 and "test.work" in t._paused
    await t.stop()


async def test_a_refresh_that_began_before_this_copys_resume_does_not_pause_it_again():
    broker = FakeBroker(paused=("qx.paused.test.work",))
    t = await started(broker)
    assert consumers(broker) == 0
    broker.gate = asyncio.Event()
    refresh = asyncio.ensure_future(t._refresh_states())
    await asyncio.sleep(0.01)
    resume = asyncio.ensure_future(t.set_group_state("test.work", "running"))
    await asyncio.sleep(0.08)
    broker.gate.set()
    broker.gate = None
    await asyncio.gather(refresh, resume)
    assert consumers(broker) == 1 and "test.work" not in t._paused
    await t.stop()
