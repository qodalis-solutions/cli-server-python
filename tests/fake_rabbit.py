"""A fake ``aio_pika`` for the RabbitMQ transport tests that need no broker.  It models what the transport depends on: marker and group queues that exist in the
"broker", passive declares that answer 404 for a missing queue, consumers that are started and cancelled, and the robust channel's habit of remembering the queues
declared on it (``_queues``, declared again on a reconnect) unless ``robust=False``; only ``RobustChannel.queue_delete`` forgets one, the raw underlay channel does not
(aio-pika 10.2.7, ``robust_channel.py``)."""

from __future__ import annotations

import asyncio
from typing import Any, Optional


class _NotFound(Exception):
    reply_code = 404


class FakeBroker:
    def __init__(self, paused: tuple = ()) -> None:
        self.queues: set = set(paused)
        self.consumers: list = []  # (tag, queue name)
        self.channels: list = []
        self._tag = 0
        #: When set, a passive declare decides its answer at once and then waits for the gate (a read that began earlier and ends later).
        self.gate: Optional[asyncio.Event] = None

    def group_consumers(self, suffix: str) -> int:
        return len([c for c in self.consumers if c[1].endswith(suffix)])

    @property
    def driver(self) -> Any:
        broker = self

        class Driver:
            @staticmethod
            async def connect_robust(_url: str) -> "FakeConnection":
                return FakeConnection(broker)

        return Driver()


class _Underlay:
    def __init__(self, broker: FakeBroker) -> None:
        self.broker = broker

    async def queue_delete(self, name: str, **_: Any) -> None:
        self.broker.queues.discard(name)

    async def queue_purge(self, name: str) -> Any:
        return type("Purged", (), {"message_count": 0})()


class FakeQueue:
    def __init__(self, channel: "FakeChannel", name: str) -> None:
        self.channel, self.name = channel, name

    async def bind(self, *_: Any, **__: Any) -> None:
        return None

    async def consume(self, _callback: Any, no_ack: bool = False) -> str:
        await asyncio.sleep(0.02)
        broker = self.channel.broker
        broker._tag += 1
        tag = f"tag{broker._tag}"
        broker.consumers.append((tag, self.name))
        return tag

    async def cancel(self, tag: str) -> None:
        self.channel.broker.consumers[:] = [c for c in self.channel.broker.consumers if c[0] != tag]


class FakeChannel:
    def __init__(self, broker: FakeBroker, robust: bool) -> None:
        self.broker = broker
        #: What a robust channel would declare again after a reconnect.
        self._queues: dict = {}
        self.robust = robust
        self.closed = False

    async def set_qos(self, **_: Any) -> None:
        return None

    async def declare_exchange(self, *_: Any, **__: Any) -> Any:
        return type("Exchange", (), {"publish": staticmethod(lambda *a, **k: asyncio.sleep(0))})()

    async def declare_queue(self, name: Optional[str] = None, *, durable: bool = False, exclusive: bool = False, passive: bool = False, auto_delete: bool = False,
                            arguments: Any = None, timeout: Any = None, robust: bool = True) -> FakeQueue:
        assert name is not None
        if passive:
            exists = name in self.broker.queues
            if self.broker.gate is not None:
                await self.broker.gate.wait()
            else:
                await asyncio.sleep(0.003)
            if not exists and ".paused." in name:
                raise _NotFound(name)
            return FakeQueue(self, name)
        if not exclusive:
            self.broker.queues.add(name)
        queue = FakeQueue(self, name)
        if self.robust and robust:
            self._queues.setdefault(name, set()).add(queue)
        return queue

    async def queue_delete(self, name: str, **_: Any) -> None:
        self._queues.pop(name, None)
        self.broker.queues.discard(name)

    async def get_underlay_channel(self) -> _Underlay:
        return _Underlay(self.broker)

    async def close(self) -> None:
        self.closed = True


class FakeConnection:
    def __init__(self, broker: FakeBroker) -> None:
        self.broker = broker
        self.close_callbacks: set = set()
        self.reconnect_callbacks: set = set()
        self.connected = None

    async def channel(self, publisher_confirms: bool = False) -> FakeChannel:
        # The first two channels of the transport (publisher, admin) are robust, like aio-pika's own
        channel = FakeChannel(self.broker, robust=True)
        self.broker.channels.append(channel)
        return channel

    async def close(self) -> None:
        return None
