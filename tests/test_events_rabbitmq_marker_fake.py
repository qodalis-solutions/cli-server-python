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
