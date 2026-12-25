"""The RabbitMQ events transport (contract section 6, signed messages 3A.5): a topic exchange, a durable queue per group with retry queues (TTL and
dead-lettering back to the group queue) and a dead queue, an exclusive queue per copy for the broadcast.  Messages are CloudEvents 1.0 documents signed with
an HMAC; an unsigned or foreign message is never delivered."""

from __future__ import annotations

import asyncio
import inspect
import logging
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Callable, Optional

from qodalis_cli_server_abstractions.events import (
    DEFAULT_EVENT_PARALLEL,
    EVENT_HANDLER_TIMEOUT_MS,
    EVENT_RETRY_DELAYS_MS,
    CliEvent,
    CliEventAudience,
    CliEventDeadLetter,
    CliEventGroup,
    CliEventGroupStats,
    CliEventTransportHost,
    CliEventTransportStats,
    cli_event_pattern_matches,
)

from .codec import (
    ATTEMPTS_HEADER,
    CLOUDEVENTS_CONTENT_TYPE,
    ERROR_HEADER,
    FAILED_AT_HEADER,
    SIGNATURE_HEADER,
    binding_key,
    decode_event,
    encode_event,
    routing_key,
    sign,
    valid_signature,
)

__all__ = ["RETRY_SUFFIXES", "RabbitEventTransport"]

logger = logging.getLogger("qodalis_cli_events_rabbitmq")

#: The names of the four retry queues, by the delay they hold a failed delivery.
RETRY_SUFFIXES = ("5s", "30s", "3m", "18m")
MAX_LISTED_DEAD = 200
MAX_ERROR_CHARS = 2000


def _cut(err: Any) -> str:
    return (str(err) or err.__class__.__name__)[:MAX_ERROR_CHARS]


#: How far ahead of this clock a broadcast may be stamped (clock skew between copies).
BROADCAST_FUTURE_SKEW_MS = 60_000
#: Broadcasts waiting for this copy's subscribers; beyond it a broadcast is dropped and counted.
MAX_PENDING_BROADCASTS = 10_000
#: How long one broadcast subscriber may take.
BROADCAST_HANDLER_SECONDS = 30.0


def broadcast_age_problem(age_ms: float, max_age_ms: float) -> Optional[str]:
    """Why a signed broadcast is not delivered by its ``time``: too old (a replay), or stamped in the future beyond the clock skew; ``None`` when it is fresh."""
    if not age_ms <= max_age_ms:
        return "old"
    if age_ms < -BROADCAST_FUTURE_SKEW_MS:
        return "future"
    return None


def _attempts_of(msg: Any) -> int:
    """The attempts a message has had; a header that is missing or not a whole number counts as 0 (the publisher may be hostile)."""
    try:
        return max(0, int((getattr(msg, "headers", None) or {}).get(ATTEMPTS_HEADER) or 0))
    except (TypeError, ValueError):
        return 0


@dataclass(eq=False)
class _Runtime:
    group: CliEventGroup
    channel: Any = None
    consumer_tag: Optional[str] = None
    queue: Any = None
    in_flight: int = 0
    buffer: list = field(default_factory=list)
    batch_running: bool = False
    drain_scheduled: bool = False
    last_delivered_at: Optional[str] = None


class RabbitEventTransport:
    """``ICliEventTransport`` over RabbitMQ (``aio-pika``)."""

    name = "rabbitmq"
    durable = True

    def __init__(self, url: str, secret: str, *, exchange: str = "qcli.events.default", prefetch: int = DEFAULT_EVENT_PARALLEL,
                 retry_delays_ms: tuple = tuple(EVENT_RETRY_DELAYS_MS), handler_timeout_ms: float = EVENT_HANDLER_TIMEOUT_MS, publish_timeout_ms: float = 10_000,
                 stop_wait_ms: float = 10_000, max_broadcast_age_ms: float = 5 * 60_000, driver: Any = None) -> None:
        if not url:
            raise ValueError("events-rabbitmq: the broker url is required")
        if not secret or len(secret) < 32:
            raise ValueError("events-rabbitmq: the secret must be at least 32 characters")
        self.url, self.secret, self.exchange_name, self.prefetch = url, secret, exchange or "qcli.events.default", prefetch
        self.retry_delays = retry_delays_ms
        self.handler_timeout_ms, self.publish_timeout_ms, self.stop_wait_ms, self.max_broadcast_age_ms = handler_timeout_ms, publish_timeout_ms, stop_wait_ms, max_broadcast_age_ms
        #: The part of ``aio_pika`` the transport uses (``connect_robust(url)``), so a test may bring its own.
        self._driver = driver
        self._host: Optional[CliEventTransportHost] = None
        self._connection: Any = None
        self._publisher: Any = None
        self._admin: Any = None
        self._exchange: Any = None
        self._instance_channel: Any = None
        self._instance_consumer: Any = None
        self._groups: dict[str, _Runtime] = {}
        self._running: set = set()
        self._stopped = False
        self._tasks: set = set()
        self._broadcasts: asyncio.Queue = asyncio.Queue(MAX_PENDING_BROADCASTS)
        self._broadcast_worker: Optional[asyncio.Task] = None
        #: Broadcast messages dropped for a bad signature (counted, never delivered).
        self.dropped_broadcasts = 0

    # -- names --------------------------------------------------------------------------------------------------------------

    def _group_queue(self, group: str) -> str:
        return f"{self.exchange_name}.{group}"

    def _retry_queue(self, group: str, index: int) -> str:
        return f"{self._group_queue(group)}.retry.{RETRY_SUFFIXES[index]}"

    def _dead_queue(self, group: str) -> str:
        return f"{self._group_queue(group)}.dead"

    def _instance_queue(self) -> str:
        assert self._host is not None
        return f"{self.exchange_name}.instance.{self._host.instance_id}"

    # -- connection ---------------------------------------------------------------------------------------------------------

    def _aio_pika(self) -> Any:
        if self._driver is not None:
            return self._driver
        import aio_pika

        return aio_pika

    async def start(self, host: CliEventTransportHost) -> None:
        self._host = host
        self._stopped = False
        try:
            await self._open()
        except Exception as err:  # noqa: BLE001
            message = f"the events broker is not reachable: {_cut(err)}"
            host.log_warn(message)
            host.health_failing(message)
            await self._close_connection()
            # The robust connection keeps trying; the first connection is retried here until it works
            self._tasks.add(asyncio.get_running_loop().create_task(self._connect_until_up()))

    async def _connect_until_up(self) -> None:
        delay = 1.0
        while not self._stopped and self._connection is None:
            await asyncio.sleep(delay)
            delay = min(delay * 2, 30.0)
            try:
                await self._open()
                return
            except Exception as err:  # noqa: BLE001
                if self._host:
                    self._host.log_warn(f"the events broker is not reachable: {_cut(err)}")
                await self._close_connection()

    async def _open(self) -> None:
        pika = self._aio_pika()
        connection = await pika.connect_robust(self.url)
        self._connection = connection
        connection.close_callbacks.add(self._on_closed)
        connection.reconnect_callbacks.add(self._on_reconnected)
        self._publisher = await connection.channel(publisher_confirms=True)
        self._admin = await connection.channel()
        self._exchange = await self._publisher.declare_exchange(self.exchange_name, "topic", durable=True)
        await self._open_instance_queue(connection)
        for runtime in list(self._groups.values()):
            await self._attach(runtime)
        if self._host:
            self._host.health_ok()

    def _on_closed(self, *_: Any) -> None:
        if not self._stopped and self._host:
            self._host.health_failing("the events broker connection closed")

    def _on_reconnected(self, *_: Any) -> None:
        if not self._stopped and self._host:
            self._host.health_ok()

    async def _close_connection(self) -> None:
        connection, self._connection = self._connection, None
        self._publisher = self._admin = self._exchange = None
        if connection is not None:
            try:
                await connection.close()
            except Exception:  # noqa: BLE001
                pass

    def _require(self) -> None:
        connected = getattr(self._connection, "connected", None)  # a robust connection says whether it is up while it reconnects
        if self._connection is None or self._publisher is None or self._exchange is None or (connected is not None and hasattr(connected, "is_set") and not connected.is_set()):
            raise RuntimeError("the events broker is not connected")

    async def stop(self) -> None:
        self._stopped = True
        for task in list(self._tasks):
            task.cancel()
        if self._broadcast_worker is not None:
            self._broadcast_worker.cancel()
            self._running.discard(self._broadcast_worker)
        for runtime in list(self._groups.values()):
            await self._cancel(runtime)
        if self._running:
            await asyncio.wait(list(self._running), timeout=self.stop_wait_ms / 1000)
        await asyncio.gather(*self._tasks, return_exceptions=True)
        for runtime in list(self._groups.values()):
            runtime.channel = runtime.queue = runtime.consumer_tag = None
        await self._close_connection()

    async def idle(self) -> None:
        while True:
            others = [t for t in self._running if t is not self._broadcast_worker]
            if not others and self._broadcasts.empty():
                return
            if others:
                await asyncio.gather(*others, return_exceptions=True)
            else:
                await asyncio.sleep(0.01)

    def _track(self, coroutine: Any) -> "asyncio.Task":
        task = asyncio.get_running_loop().create_task(coroutine)
        self._running.add(task)
        task.add_done_callback(self._running.discard)
        return task

    # -- publishing ---------------------------------------------------------------------------------------------------------

    def _message(self, body: bytes, *, message_id: Optional[str], app_id: Optional[str], headers: dict, timestamp: Optional[datetime] = None) -> Any:
        pika = self._aio_pika()
        return pika.Message(body=body, delivery_mode=pika.DeliveryMode.PERSISTENT, message_id=message_id, app_id=app_id, content_type=CLOUDEVENTS_CONTENT_TYPE,
                            timestamp=timestamp, headers=headers)

    async def publish(self, events: list) -> None:
        self._require()
        assert self._host is not None and self._exchange is not None
        timeout = self.publish_timeout_ms / 1000

        async def one(event: CliEvent) -> None:
            body = encode_event(event)
            try:
                stamp = datetime.fromisoformat(event.timestamp.replace("Z", "+00:00"))
            except ValueError:
                stamp = None
            message = self._message(body, message_id=event.id, app_id=self._host.instance_id, headers={SIGNATURE_HEADER: sign(self.secret, body)}, timestamp=stamp)
            try:
                await self._exchange.publish(message, routing_key=routing_key(event.type), timeout=timeout)
            except asyncio.TimeoutError:
                raise RuntimeError(f"the events broker did not confirm within {timeout:g} seconds") from None

        await asyncio.gather(*[one(e) for e in events])

    async def _to_queue(self, queue: str, msg: Any, headers: dict) -> None:
        """A message to a queue through the default exchange (retry, dead, replay), keeping its body and signature."""
        self._require()
        merged = {**_without_death_history(dict(msg.headers or {})), **headers}
        message = self._message(bytes(msg.body), message_id=msg.message_id, app_id=msg.app_id, headers=merged)
        try:
            await self._publisher.default_exchange.publish(message, routing_key=queue, timeout=self.publish_timeout_ms / 1000)
        except asyncio.TimeoutError:
            raise RuntimeError("the events broker did not confirm") from None

    # -- the broadcast queue of this copy -----------------------------------------------------------------------------------

    async def _open_instance_queue(self, connection: Any) -> None:
        assert self._host is not None
        channel = await connection.channel()
        self._instance_channel = channel
        queue = await channel.declare_queue(self._instance_queue(), exclusive=True, auto_delete=True, durable=False)
        await queue.bind(self.exchange_name, routing_key="#")

        async def on_message(msg: Any) -> None:
            if msg.app_id == self._host.instance_id:  # type: ignore[union-attr]
                return
            body = bytes(msg.body)
            if not valid_signature(self.secret, body, (msg.headers or {}).get(SIGNATURE_HEADER)):
                self.dropped_broadcasts += 1
                self._host.log_warn(f"a broadcast event with a bad signature was dropped ({self.dropped_broadcasts} so far)")  # type: ignore[union-attr]
                return
            event = decode_event(body)
            if event is None:
                return
            # The signature covers the body, including its ``time``, and nothing else is fresh: a signed message older than 5 minutes is a replay
            try:
                age = datetime.now(timezone.utc).timestamp() * 1000 - datetime.fromisoformat(event.timestamp.replace("Z", "+00:00")).timestamp() * 1000
            except ValueError:
                age = float("inf")
            problem = broadcast_age_problem(age, self.max_broadcast_age_ms)
            if problem is not None:
                self.dropped_broadcasts += 1
                what = f"older than {self.max_broadcast_age_ms / 1000:g} seconds" if problem == "old" else "stamped in the future"
                self._host.log_warn(f"a broadcast event {what} was dropped ({self.dropped_broadcasts} dropped so far)")  # type: ignore[union-attr]
                return
            # In order, one at a time, with a bound: a slow subscriber makes the queue grow only to a limit, beyond it a broadcast is dropped and counted
            try:
                self._broadcasts.put_nowait(event)
            except asyncio.QueueFull:
                self.dropped_broadcasts += 1
                self._host.log_warn(f"a broadcast event was dropped: {MAX_PENDING_BROADCASTS} wait for the subscribers ({self.dropped_broadcasts} dropped so far)")  # type: ignore[union-attr]

        if self._broadcast_worker is None or self._broadcast_worker.done():
            self._broadcast_worker = self._track(self._deliver_broadcasts())
        self._instance_consumer = await queue.consume(on_message, no_ack=True)

    async def _deliver_broadcasts(self) -> None:
        while True:
            event = await self._broadcasts.get()
            try:
                await asyncio.wait_for(self._host.deliver_broadcast(event), BROADCAST_HANDLER_SECONDS)  # type: ignore[union-attr]
            except asyncio.CancelledError:
                raise
            except Exception as err:  # noqa: BLE001
                self._host.log_warn(f"a broadcast subscriber failed for {event.type}: {_cut(err)}")  # type: ignore[union-attr]

    # -- groups -------------------------------------------------------------------------------------------------------------

    async def add_group(self, group: CliEventGroup) -> None:
        known = self._groups.get(group.name)
        if known is not None:
            await self._detach(known)
        runtime = _Runtime(group)
        self._groups[group.name] = runtime
        if self._connection is not None:
            await self._attach(runtime)

    async def remove_group(self, name: str) -> None:
        runtime = self._groups.pop(name, None)
        if runtime is not None:
            await self._detach(runtime)

    async def _cancel(self, runtime: _Runtime) -> None:
        if runtime.queue is not None and runtime.consumer_tag:
            try:
                await runtime.queue.cancel(runtime.consumer_tag)
            except Exception:  # noqa: BLE001
                pass

    async def _detach(self, runtime: _Runtime) -> None:
        channel = runtime.channel
        await self._cancel(runtime)
        runtime.channel = runtime.queue = runtime.consumer_tag = None
        runtime.buffer = []
        if channel is not None:
            try:
                await channel.close()
            except Exception:  # noqa: BLE001
                pass

    async def _attach(self, runtime: _Runtime) -> None:
        """Declares the queues of a group and starts consuming its queue."""
        group = runtime.group
        self._require()
        queue_name = self._group_queue(group.name)
        admin = self._admin
        queue = await admin.declare_queue(queue_name, durable=True)
        await queue.bind(self.exchange_name, routing_key=binding_key(group.pattern))
        for i in range(len(RETRY_SUFFIXES)):
            await admin.declare_queue(self._retry_queue(group.name, i), durable=True,
                                      arguments={"x-message-ttl": int(self.retry_delays[i]), "x-dead-letter-exchange": "", "x-dead-letter-routing-key": queue_name})
        await admin.declare_queue(self._dead_queue(group.name), durable=True)
        channel = await self._connection.channel()
        runtime.channel = channel
        await channel.set_qos(prefetch_count=group.batch[0] if group.batch else (group.parallel or self.prefetch or DEFAULT_EVENT_PARALLEL))
        consume_queue = await channel.declare_queue(queue_name, durable=True)
        runtime.queue = consume_queue

        async def on_message(msg: Any) -> None:
            await self._on_group_message(runtime, msg)

        runtime.consumer_tag = await consume_queue.consume(on_message, no_ack=False)

    async def _on_group_message(self, runtime: _Runtime, msg: Any) -> None:
        body = bytes(msg.body)
        if not valid_signature(self.secret, body, (msg.headers or {}).get(SIGNATURE_HEADER)):
            self._track(self._dead_raw(runtime, msg, "bad signature"))
            return
        event = decode_event(body)
        if event is None:
            self._track(self._dead_raw(runtime, msg, "not a CloudEvents message"))
            return
        # A binding can match more than the pattern: what does not match is acknowledged and dropped
        if not cli_event_pattern_matches(event.type, runtime.group.pattern):
            await self._safely(msg.ack())
            return
        if runtime.group.batch:
            runtime.buffer.append((msg, event))
            self._schedule_drain(runtime)
            return
        self._track(self._deliver(runtime, msg, event))

    @staticmethod
    async def _safely(awaitable: Any) -> None:
        try:
            await awaitable
        except Exception:  # noqa: BLE001
            pass  # the channel is gone: the broker delivers the message again

    async def _with_timeout(self, call: Callable[[], Any]) -> None:
        async def run() -> None:
            result = call()
            if inspect.isawaitable(result):
                await result

        try:
            await asyncio.wait_for(run(), timeout=self.handler_timeout_ms / 1000)
        except asyncio.TimeoutError:
            raise RuntimeError(f"the handler took more than {self.handler_timeout_ms / 1000:g} seconds") from None

    def _observe(self, group: str, outcome: str, event: CliEvent, error: Optional[str] = None) -> None:
        """Tells the bus what happened to a delivery (the event stats, contract 27.1); never waits and never fails a delivery."""
        observe = self._host.observe if self._host else None
        if observe is None:
            return
        try:
            observe(group, outcome, event, error)
        except Exception:  # noqa: BLE001
            pass

    async def _deliver(self, runtime: _Runtime, msg: Any, event: CliEvent) -> None:
        runtime.in_flight += 1
        try:
            try:
                await self._with_timeout(lambda: runtime.group.handler(event))
            except asyncio.CancelledError:
                raise
            except Exception as err:  # noqa: BLE001
                await self._failed(runtime, msg, event, err)
                return
            await self._safely(msg.ack())
            runtime.last_delivered_at = _now()
            self._observe(runtime.group.name, "delivered", event)
        finally:
            runtime.in_flight -= 1

    def _schedule_drain(self, runtime: _Runtime) -> None:
        if runtime.drain_scheduled:
            return
        runtime.drain_scheduled = True

        def fire() -> None:
            runtime.drain_scheduled = False
            self._track(self._drain(runtime))

        # What arrived in this turn is one batch; the handler never waits for more
        asyncio.get_running_loop().call_soon(fire)

    async def _drain(self, runtime: _Runtime) -> None:
        """One call of a batch group's handler with what is ready (at most ``max_batch``); one at a time."""
        max_batch, batch_handler = runtime.group.batch  # type: ignore[misc]
        if runtime.batch_running or not runtime.buffer:
            return
        taken = runtime.buffer[:max_batch]
        del runtime.buffer[:max_batch]
        runtime.batch_running = True
        runtime.in_flight += len(taken)
        try:
            try:
                await self._with_timeout(lambda: batch_handler([e for _, e in taken]))
            except asyncio.CancelledError:
                raise
            except Exception as err:  # noqa: BLE001
                # The call fails as a whole: every event of it goes to its retry queue, each counting an attempt
                await asyncio.gather(*[self._failed(runtime, m, e, err) for m, e in taken])
            else:
                for m, _ in taken:
                    await self._safely(m.ack())
                runtime.last_delivered_at = _now()
                for _, e in taken:
                    self._observe(runtime.group.name, "delivered", e)
        finally:
            runtime.batch_running = False
            runtime.in_flight -= len(taken)
            if runtime.buffer:
                self._schedule_drain(runtime)

    async def _failed(self, runtime: _Runtime, msg: Any, event: CliEvent, err: BaseException) -> None:
        """A failed delivery is republished (confirmed) to the retry queue of its attempt, or to the dead queue, then acknowledged."""
        attempts = _attempts_of(msg) + 1
        error = _cut(err)
        headers = {ATTEMPTS_HEADER: attempts, ERROR_HEADER: error, FAILED_AT_HEADER: _now()}
        group = runtime.group
        self._observe(group.name, "failed", event, error)
        self._observe(group.name, "dead" if attempts >= group.max_attempts else "retried", event)
        try:
            if attempts >= group.max_attempts:
                await self._to_queue(self._dead_queue(group.name), msg, headers)
                if self._host:
                    self._host.log_error(f"event {event.type} ({event.id}) is a dead letter of {group.name}: {error}")
            else:
                await self._to_queue(self._retry_queue(group.name, min(attempts, len(RETRY_SUFFIXES)) - 1), msg, headers)
            await self._safely(msg.ack())
        except Exception as republish_error:  # noqa: BLE001
            # The broker did not take it: it stays with the broker and is delivered again
            if self._host:
                self._host.log_warn(f"could not move the failed delivery of {event.type} to its retry queue: {republish_error}")
            # Not at once: a publisher channel that is down would make this a hot redelivery loop
            await asyncio.sleep(1.0)
            await self._safely(msg.nack(requeue=True))

    async def _dead_raw(self, runtime: _Runtime, msg: Any, error: str) -> None:
        """A message that is not ours to deliver goes to the group's dead queue with the reason."""
        # A message that cannot be parsed is always settled (contract 23): an attempts header that is not a number counts as 0
        attempts = _attempts_of(msg)
        try:
            await self._to_queue(self._dead_queue(runtime.group.name), msg, {ATTEMPTS_HEADER: attempts, ERROR_HEADER: error, FAILED_AT_HEADER: _now()})
            await self._safely(msg.ack())
            if self._host:
                self._host.log_warn(f"a message for {runtime.group.name} went to its dead queue: {error}")
        except Exception:  # noqa: BLE001
            await self._safely(msg.nack(requeue=True))

    # -- stats and dead letters ---------------------------------------------------------------------------------------------

    async def _count(self, name: str) -> int:
        # The channel's own declare_queue caches a queue it declared before (with its old count): ask the broker on the underlying channel
        underlay = await self._admin.get_underlay_channel()
        return (await underlay.queue_declare(name, passive=True)).message_count

    async def stats(self) -> CliEventTransportStats:
        groups: list[CliEventGroupStats] = []
        for runtime in sorted(self._groups.values(), key=lambda r: r.group.name):
            group = runtime.group
            pending = dead = 0
            if self._admin is not None:
                try:
                    pending = await self._count(self._group_queue(group.name))
                    for i in range(len(RETRY_SUFFIXES)):
                        pending += await self._count(self._retry_queue(group.name, i))
                    dead = await self._count(self._dead_queue(group.name))
                except Exception as err:  # noqa: BLE001
                    if self._host:
                        self._host.log_warn(f"reading the queues of {group.name} failed: {err}")
            groups.append(CliEventGroupStats(group=group.name, pattern=group.pattern, source=group.source, pending=pending, in_flight=runtime.in_flight, dead=dead,
                                             last_delivered_at=runtime.last_delivered_at))
        return CliEventTransportStats(name=self.name, durable=True, groups=groups)

    async def _hold_dead(self, group: str, limit: int) -> Optional[tuple]:
        """The dead queue's messages, held unacknowledged on a channel of their own (closing it puts them back)."""
        if self._connection is None:
            raise RuntimeError("the events broker is not connected")
        channel = await self._connection.channel()
        try:
            queue = await channel.declare_queue(self._dead_queue(group), durable=True, passive=True)
        except Exception:  # noqa: BLE001
            # the queue does not exist (no copy ever subscribed this group)
            try:
                await channel.close()
            except Exception:  # noqa: BLE001
                pass
            return None
        total = queue.declaration_result.message_count
        messages: list = []
        while len(messages) < min(total, limit):
            nxt = await queue.get(no_ack=False, fail=False)
            if nxt is None:
                break
            messages.append(nxt)
        return channel, messages, total

    @staticmethod
    def _id_of(msg: Any) -> str:
        event = decode_event(bytes(msg.body))
        return event.id if event else (msg.message_id or "")

    async def dead_letters(self, group: str, page: int, size: int) -> tuple:
        held = await self._hold_dead(group, MAX_LISTED_DEAD)
        if held is None:
            return [], 0
        channel, messages, total = held
        try:
            letters: list[CliEventDeadLetter] = []
            for msg in messages:
                headers = msg.headers or {}
                event = decode_event(bytes(msg.body)) or CliEvent(id=msg.message_id or str(uuid.uuid4()), type="unknown", source="unknown", timestamp=_now(), data={},
                                                                audience=CliEventAudience(), hops=0)
                letters.append(CliEventDeadLetter(id=event.id, group=group, event=event, attempts=int(headers.get(ATTEMPTS_HEADER) or 0), error=str(headers.get(ERROR_HEADER) or ""),
                                                  failed_at=str(headers.get(FAILED_AT_HEADER) or "")))
            letters.sort(key=lambda d: d.failed_at, reverse=True)
            start = max(0, (page - 1) * size)
            return letters[start:start + size], total
        finally:
            try:
                await channel.close()
            except Exception:  # noqa: BLE001
                pass

    async def replay(self, group: str, ids: Optional[list] = None) -> int:
        # A group queue that does not exist would swallow the message: look first
        if self._connection is None:
            raise RuntimeError("the events broker is not connected")
        probe = await self._connection.channel()
        try:
            await probe.declare_queue(self._group_queue(group), durable=True, passive=True)
        except Exception:  # noqa: BLE001
            return 0
        finally:
            try:
                await probe.close()
            except Exception:  # noqa: BLE001
                pass

        async def act(msg: Any) -> None:
            headers = {**(msg.headers or {}), ATTEMPTS_HEADER: 0}
            headers.pop(ERROR_HEADER, None)
            headers.pop(FAILED_AT_HEADER, None)
            await self._to_queue(self._group_queue(group), _Raw(msg, headers), {ATTEMPTS_HEADER: 0})

        return await self._settle(group, ids, act)

    async def discard(self, group: str, ids: Optional[list] = None) -> int:
        async def nothing(_msg: Any) -> None:
            return None

        return await self._settle(group, ids, nothing)

    async def _settle(self, group: str, ids: Optional[list], act: Callable[[Any], Any]) -> int:
        """Takes the chosen dead letters (all when ``ids`` is omitted), does ``act`` for each and acknowledges it; the rest go back."""
        held = await self._hold_dead(group, 10_000)
        if held is None:
            return 0
        channel, messages, _total = held
        wanted = set(ids) if ids is not None else None
        done = 0
        try:
            for msg in messages:
                if wanted is not None and self._id_of(msg) not in wanted:
                    continue
                try:
                    await act(msg)
                    await msg.ack()
                    done += 1
                except Exception as err:  # noqa: BLE001
                    if self._host:
                        self._host.log_warn(f"could not settle a dead letter of {group}: {err}")
        finally:
            try:
                await channel.close()
            except Exception:  # noqa: BLE001
                pass
        return done


class _Raw:
    """A message with other headers (what ``replay`` publishes)."""

    def __init__(self, msg: Any, headers: dict) -> None:
        self.body, self.message_id, self.app_id, self.headers = msg.body, msg.message_id, msg.app_id, headers


def _without_death_history(headers: dict) -> dict:
    """The broker's own ``x-death`` bookkeeping of a retry round trip is not carried on."""
    return {k: v for k, v in headers.items() if not (k == "x-death" or k.startswith("x-first-death") or k == "x-last-death-reason")}


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")
