"""The RabbitMQ events transport (contract sections 6, 3A.5 and 17).  The codec tests need no broker; the rest run when ``QCLI_TEST_RABBITMQ`` is set, e.g.
``docker run --rm -d -p 55674:5672 rabbitmq:4`` and ``QCLI_TEST_RABBITMQ=amqp://guest:guest@localhost:55674``.  Every test uses an exchange of its own."""

from __future__ import annotations

import asyncio
import json
import os
from datetime import datetime, timedelta, timezone

import pytest

from qodalis_cli.services.cli_event_bus import CliEventBus
from qodalis_cli_events_rabbitmq import RETRY_SUFFIXES, SIGNATURE_HEADER, RabbitEventTransport, binding_key, decode_event, encode_event, routing_key, sign, valid_signature
from qodalis_cli_events_rabbitmq.codec import ATTEMPTS_HEADER
from qodalis_cli_server_abstractions import CliEventAudience, CliEventPublishOptions, CliEventSubscribeOptions
from qodalis_cli_server_abstractions.events import CliEvent, CliEventGroup, CliEventTransportHost, create_cli_event

# One xdist worker runs the whole file (run the suite with ``-n N --dist loadgroup``): the reconnect test closes every connection of the broker (rabbitmqctl
# close_all_connections), which cuts the tests that run at that moment on another worker.
pytestmark = pytest.mark.xdist_group("events-rabbitmq")

URL = os.environ.get("QCLI_TEST_RABBITMQ")
SECRET = "a-secret-that-is-at-least-32-characters-long"


async def until(condition, seconds: float = 10.0) -> None:
    end = asyncio.get_running_loop().time() + seconds
    while True:
        value = condition()
        if asyncio.iscoroutine(value):
            value = await value
        if value:
            return
        if asyncio.get_running_loop().time() > end:
            raise AssertionError("timed out waiting for the condition")
        await asyncio.sleep(0.02)


def test_routing_and_binding_keys():
    assert routing_key("job:completed") == "job.completed"
    assert (binding_key("*"), binding_key("job:*"), binding_key("job:completed")) == ("#", "job.#", "job.completed")


def test_an_event_is_a_cloudevents_document_with_the_qcli_extensions_and_comes_back_whole():
    event = create_cli_event("demo:ping", {"note": "hi"}, CliEventAudience(user_id="u1"), CliEventPublishOptions(source="demo", correlation_id="c1", causation_id="p1", hops=2))
    doc = json.loads(encode_event(event))
    assert doc["specversion"] == "1.0" and doc["id"] == event.id and doc["source"] == "qcli/demo" and doc["qcliaudience"] == {"userId": "u1"}
    assert (doc["qclicorrelationid"], doc["qclicausationid"], doc["qclihops"], doc["data"]) == ("c1", "p1", 2, {"note": "hi"})
    assert decode_event(encode_event(event)) == event
    assert decode_event(b"not json") is None and decode_event(b'{"specversion":"0.3"}') is None


def test_the_signature_is_the_hex_hmac_sha256_of_the_body_a_changed_body_a_wrong_key_or_a_malformed_header_fail():
    body = encode_event(create_cli_event("a:b", {}))
    signature = sign(SECRET, body)
    assert len(signature) == 64
    assert valid_signature(SECRET, body, signature) is True
    assert valid_signature(SECRET, body + b" ", signature) is False
    assert valid_signature("another-secret-that-is-also-32-characters!!", body, signature) is False
    assert valid_signature(SECRET, body, "zz") is False and valid_signature(SECRET, body, None) is False


def test_decodes_strictly_a_time_a_source_of_ours_and_a_whole_hop_count_are_required():
    base = {"specversion": "1.0", "id": "e1", "type": "a:b", "source": "qcli/test", "time": "2026-01-01T00:00:00.000Z", "data": {}}

    def decode(doc: dict):
        return decode_event(json.dumps(doc).encode())

    event = decode(base)
    assert (event.id, event.source, event.hops) == ("e1", "test", 0)
    assert decode({k: v for k, v in base.items() if k != "time"}) is None
    for bad in ({"source": "somebody-else"}, {"source": "qcli/"}, {"qclihops": 1.5}, {"qclihops": -1}, {"qclihops": "2"}, {"data": [1]}):
        assert decode({**base, **bad}) is None
    assert decode({**base, "qclihops": 2}).hops == 2


async def test_the_transport_refuses_a_short_secret_and_publish_rejects_at_once_while_the_broker_is_down():
    with pytest.raises(ValueError, match="at least 32"):
        RabbitEventTransport("amqp://x", "short")
    health: list[str] = []
    transport = RabbitEventTransport("amqp://guest:guest@127.0.0.1:1", SECRET)

    async def deliver(event: CliEvent) -> None:
        return None

    await transport.start(CliEventTransportHost(instance_id="x", deliver_broadcast=deliver, log_warn=lambda *a: None, log_error=lambda *a: None,
                                                health_ok=lambda: health.append("ok"), health_failing=lambda m: health.append(f"failing: {m}")))
    try:
        with pytest.raises(RuntimeError, match="not connected"):
            await transport.publish([create_cli_event("a:b", {})])
        assert health[0].startswith("failing: the events broker is not reachable")
    finally:
        await transport.stop()


pytestmark_broker = pytest.mark.skipif(not URL, reason="QCLI_TEST_RABBITMQ is not set")


class Copy:
    def __init__(self, transport: RabbitEventTransport, id_: str) -> None:
        self.transport, self.id = transport, id_
        self.received: list[CliEvent] = []
        self.logs: list[str] = []
        self.health: list[str] = []


FAST = dict(retry_delays_ms=(120, 120, 120, 120), handler_timeout_ms=2000)


class Broker:
    def __init__(self) -> None:
        self.exchange = f"t{os.urandom(4).hex()}"
        self.copies: list[Copy] = []
        self.queues: list[str] = []

    async def make(self, id_: str, **options) -> Copy:
        transport = RabbitEventTransport(URL, SECRET, exchange=self.exchange, **{**FAST, **options})
        copy = Copy(transport, id_)

        async def deliver(event: CliEvent) -> None:
            copy.received.append(event)

        await transport.start(CliEventTransportHost(instance_id=id_, deliver_broadcast=deliver, log_warn=lambda m, *a: copy.logs.append(f"warn: {m}"),
                                                    log_error=lambda m, *a: copy.logs.append(f"error: {m}"), health_ok=lambda: copy.health.append("ok"),
                                                    health_failing=lambda m: copy.health.append(f"failing: {m}")))
        self.copies.append(copy)
        return copy

    def group(self, name: str, pattern: str, handler, max_attempts: int = 5, **extra) -> CliEventGroup:
        self.queues += [f"{self.exchange}.{name}", f"{self.exchange}.{name}.dead", *[f"{self.exchange}.{name}.retry.{s}" for s in RETRY_SUFFIXES]]
        return CliEventGroup(name=name, pattern=pattern, max_attempts=max_attempts, handler=handler, source="test", **extra)

    async def close(self) -> None:
        import aio_pika

        for copy in self.copies:
            try:
                await copy.transport.stop()
            except Exception:  # noqa: BLE001
                pass
        connection = await aio_pika.connect(URL)
        try:
            channel = await connection.channel()
            for queue in self.queues:
                try:
                    await channel.queue_delete(queue)
                except Exception:  # noqa: BLE001
                    channel = await connection.channel()
            await (await connection.channel()).exchange_delete(self.exchange)
        finally:
            await connection.close()


@pytest.fixture
async def broker():
    b = Broker()
    yield b
    await b.close()


def event(type_: str, n: int = 0) -> CliEvent:
    return create_cli_event(type_, {"n": n}, None, CliEventPublishOptions(source="test"))


@pytestmark_broker
async def test_a_broadcast_subscriber_of_each_copy_sees_an_event_published_by_the_other_and_not_its_own_copy_twice(broker):
    a, b = await broker.make("copy-a"), await broker.make("copy-b")
    await a.transport.publish([event("t:from-a")])
    await until(lambda: len(b.received) == 1)
    await b.transport.publish([event("t:from-b")])
    await until(lambda: len(a.received) == 1)
    await asyncio.sleep(0.2)
    assert [e.type for e in b.received] == ["t:from-a"] and [e.type for e in a.received] == ["t:from-b"]


@pytestmark_broker
async def test_a_group_of_both_copies_delivers_each_event_once_in_total(broker):
    a, b = await broker.make("copy-a"), await broker.make("copy-b")
    handled: list[tuple[str, str]] = []
    await a.transport.add_group(broker.group("test.work", "t:*", lambda e: handled.append(("a", e.id))))
    await b.transport.add_group(broker.group("test.work", "t:*", lambda e: handled.append(("b", e.id))))
    events = [event("t:job", i) for i in range(30)]
    await a.transport.publish(events[:15])
    await b.transport.publish(events[15:])
    await until(lambda: len(handled) >= 30)
    await asyncio.sleep(0.3)
    assert len(handled) == 30 and len({h[1] for h in handled}) == 30
    assert await until(lambda: _idle(a.transport)) is None


async def _idle(transport: RabbitEventTransport) -> bool:
    g = (await transport.stats()).groups[0]
    return g.pending == 0


@pytestmark_broker
async def test_a_failing_handler_is_retried_through_the_retry_queues_and_dead_lettered_after_max_attempts_replay_delivers_it_again_discard_deletes_it(broker):
    a = await broker.make("copy-a")
    state = {"fail": True}
    calls: list[float] = []

    def handler(e: CliEvent) -> None:
        calls.append(asyncio.get_running_loop().time())
        if state["fail"]:
            raise RuntimeError("x" * 2500)

    await a.transport.add_group(broker.group("test.retry", "t:*", handler, 3))
    sent = event("t:bad", 1)
    await a.transport.publish([sent])
    await until(lambda: _dead(a.transport, 1))
    assert len(calls) == 3
    # the retry delay held it back (120 ms each)
    assert calls[1] - calls[0] >= 0.1
    letters, total = await a.transport.dead_letters("test.retry", 1, 10)
    assert total == 1 and (letters[0].id, letters[0].group, letters[0].attempts, letters[0].event.type, letters[0].event.data) == (sent.id, "test.retry", 3, "t:bad", {"n": 1})
    assert len(letters[0].error) == 2000
    assert any(line.startswith("error:") and "dead letter" in line for line in a.logs)
    state["fail"] = False
    assert await a.transport.replay("test.retry", [sent.id]) == 1
    await until(lambda: len(calls) == 4)
    await until(lambda: _pending(a.transport, 0))
    assert (await a.transport.dead_letters("test.retry", 1, 10))[1] == 0
    state["fail"] = True
    second = event("t:bad", 2)
    await a.transport.publish([second])
    await until(lambda: _dead(a.transport, 1))
    assert await a.transport.discard("test.retry", [second.id]) == 1
    assert (await a.transport.stats()).groups[0].dead == 0
    assert await a.transport.replay("test.unknown", None) == 0


async def _dead(transport: RabbitEventTransport, n: int) -> bool:
    return (await transport.stats()).groups[0].dead == n


async def _pending(transport: RabbitEventTransport, n: int) -> bool:
    return (await transport.stats()).groups[0].pending == n


@pytestmark_broker
async def test_what_the_binding_matches_beyond_the_pattern_is_acknowledged_and_dropped(broker):
    a = await broker.make("copy-a")
    handled: list[str] = []
    await a.transport.add_group(broker.group("test.pattern", "a:*", lambda e: handled.append(e.type)))
    # routing key a.b.c matches the binding a.# but the type is not in the namespace a:
    await a.transport.publish([event("a.b:c"), event("a:real")])
    await until(lambda: len(handled) == 1)
    await asyncio.sleep(0.3)
    assert handled == ["a:real"]
    g = (await a.transport.stats()).groups[0]
    assert (g.pending, g.dead) == (0, 0)


@pytestmark_broker
async def test_a_message_with_a_bad_signature_or_a_body_that_is_no_cloudevents_goes_to_the_dead_queue_of_the_group_a_broadcast_one_is_dropped_and_counted(broker):
    import aio_pika

    a, b = await broker.make("copy-a"), await broker.make("copy-b")
    handled: list[str] = []
    await a.transport.add_group(broker.group("test.sig", "t:*", lambda e: handled.append(e.type)))
    connection = await aio_pika.connect(URL)
    try:
        channel = await connection.channel(publisher_confirms=True)
        exchange = await channel.get_exchange(broker.exchange)
        good = encode_event(event("t:signed"))

        async def send(key: str, body: bytes, signature: str) -> None:
            await exchange.publish(aio_pika.Message(body=body, delivery_mode=aio_pika.DeliveryMode.PERSISTENT, message_id="forged-1", app_id="attacker",
                                                    content_type="application/cloudevents+json", headers={SIGNATURE_HEADER: signature}), routing_key=key)

        await send("t.forged", good, "f" * 64)
        not_cloud = b'{"hello":"world"}'
        await send("t.plain", not_cloud, sign(SECRET, not_cloud))
        await send("t.signed", good, sign(SECRET, good))
        await until(lambda: _dead(a.transport, 2))
        await until(lambda: len(handled) == 1)
        assert handled == ["t:signed"]
        letters = (await a.transport.dead_letters("test.sig", 1, 10))[0]
        assert sorted(letter.error for letter in letters) == ["bad signature", "not a CloudEvents message"]
        await until(lambda: len(b.received) == 1)
        assert b.transport.dropped_broadcasts == 1 and b.received[0].type == "t:signed"
    finally:
        await connection.close()


@pytestmark_broker
async def test_a_batch_group_the_handler_gets_what_is_ready_at_most_max_batch_one_call_at_a_time_and_a_failing_call_retries_every_event_of_it(broker):
    a = await broker.make("copy-a")
    calls: list[int] = []
    state = {"active": 0, "overlap": False, "fail_next": True}

    async def handler(events: list) -> None:
        state["active"] += 1
        if state["active"] > 1:
            state["overlap"] = True
        calls.append(len(events))
        await asyncio.sleep(0.03)
        state["active"] -= 1
        if state["fail_next"]:
            state["fail_next"] = False
            raise RuntimeError("whole batch fails")

    await a.transport.add_group(broker.group("test.batch", "t:*", lambda e: None, 5, batch=(20, handler)))
    await a.transport.publish([event("t:n", i) for i in range(50)])
    await until(lambda: _batches_done(a.transport, calls))
    assert state["overlap"] is False and max(calls) <= 20 and calls[0] > 0
    # the events of the failed call came back once
    assert sum(calls) == 50 + calls[0]
    assert (await a.transport.stats()).groups[0].dead == 0


async def _batches_done(transport: RabbitEventTransport, calls: list) -> bool:
    return bool(calls) and sum(calls) >= 50 + calls[0] and (await transport.stats()).groups[0].pending == 0


@pytestmark_broker
async def test_pending_deliveries_wait_in_the_broker_a_copy_started_later_handles_them(broker):
    a = await broker.make("copy-a")
    await a.transport.add_group(broker.group("test.keep", "t:*", lambda e: None))
    await a.transport.stop()
    b = await broker.make("copy-b")
    await b.transport.publish([event("t:late", 1), event("t:late", 2), event("t:late", 3)])
    handled: list[str] = []
    await b.transport.add_group(broker.group("test.keep", "t:*", lambda e: handled.append(e.type)))
    await until(lambda: len(handled) == 3)


@pytestmark_broker
async def test_a_signed_broadcast_older_than_5_minutes_is_dropped_and_counted_a_fresh_one_arrives(broker):
    import aio_pika

    b = await broker.make("copy-b", max_broadcast_age_ms=5 * 60_000)
    connection = await aio_pika.connect(URL)
    try:
        channel = await connection.channel(publisher_confirms=True)
        exchange = await channel.get_exchange(broker.exchange)

        async def send(type_: str, time: str) -> None:
            body = encode_event(create_cli_event(type_, {"timestamp": time, "n": 1}, None, CliEventPublishOptions(source="test")))
            await exchange.publish(aio_pika.Message(body=body, delivery_mode=aio_pika.DeliveryMode.PERSISTENT, message_id=type_, app_id="copy-x",
                                                    content_type="application/cloudevents+json", headers={SIGNATURE_HEADER: sign(SECRET, body)}), routing_key=routing_key(type_))

        await send("t:old", (datetime.now(timezone.utc) - timedelta(minutes=6)).isoformat().replace("+00:00", "Z"))
        await send("t:fresh", datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"))
        await until(lambda: len(b.received) == 1)
        assert b.received[0].type == "t:fresh" and b.transport.dropped_broadcasts == 1
    finally:
        await connection.close()


@pytestmark_broker
async def test_the_bus_over_the_rabbitmq_transport_a_group_acts_once_across_two_buses_and_the_broadcast_reaches_the_other_bus(broker):
    bus1 = CliEventBus(transport=RabbitEventTransport(URL, SECRET, exchange=broker.exchange, **FAST), instance_id="bus-1")
    bus2 = CliEventBus(transport=RabbitEventTransport(URL, SECRET, exchange=broker.exchange, **FAST), instance_id="bus-2")
    broker.queues += [f"{broker.exchange}.test.bus", f"{broker.exchange}.test.bus.dead", *[f"{broker.exchange}.test.bus.retry.{s}" for s in RETRY_SUFFIXES]]
    grouped: list[str] = []
    broadcast: list[str] = []
    bus1.subscribe("z:*", lambda e: grouped.append(f"1:{e.type}"), CliEventSubscribeOptions(group="test.bus"))
    bus2.subscribe("z:*", lambda e: grouped.append(f"2:{e.type}"), CliEventSubscribeOptions(group="test.bus"))
    bus2.subscribe("z:*", lambda e: broadcast.append(e.type))
    await bus1.start()
    await bus2.start()
    try:
        await bus1.publish("z:hello", {"n": 1})
        await until(lambda: len(grouped) == 1 and len(broadcast) == 1)
        await asyncio.sleep(0.2)
        assert len(grouped) == 1 and broadcast == ["z:hello"]
    finally:
        await bus1.stop()
        await bus2.stop()


@pytest.mark.skipif(not (URL and os.environ.get("QCLI_TEST_RABBITMQ_CONTAINER")), reason="QCLI_TEST_RABBITMQ and QCLI_TEST_RABBITMQ_CONTAINER (the docker container's name) are not set")
async def test_the_connection_reconnects_publish_rejects_while_it_is_down_the_groups_consume_again_after(broker):
    import subprocess

    a = await broker.make("copy-a")
    handled: list[str] = []
    await a.transport.add_group(broker.group("test.reconnect", "t:*", lambda e: handled.append(e.type)))
    subprocess.run(["docker", "exec", os.environ["QCLI_TEST_RABBITMQ_CONTAINER"], "rabbitmqctl", "close_all_connections", "test"], capture_output=True, check=False)
    await asyncio.sleep(0.2)
    with pytest.raises(RuntimeError, match="not connected"):
        await a.transport.publish([event("t:down")])
    assert a.health[-1].startswith("failing")
    await until(lambda: a.health[-1] == "ok")
    await a.transport.publish([event("t:up")])
    await until(lambda: len(handled) == 1)
    assert handled == ["t:up"]


@pytestmark_broker
async def test_a_transport_that_stopped_refuses_a_publish_contract_22(broker):
    a = await broker.make("copy-a")
    await a.transport.stop()
    with pytest.raises(Exception):
        await a.transport.publish([event("t:late")])


@pytestmark_broker
async def test_an_unsigned_message_with_an_attempts_header_that_is_not_a_number_is_settled_and_the_group_keeps_consuming(broker):
    import aio_pika

    a = await broker.make("copy-a")
    handled: list[str] = []
    await a.transport.add_group(broker.group("test.hdr", "t:*", lambda e: handled.append(e.type), parallel=2))
    connection = await aio_pika.connect(URL)
    try:
        channel = await connection.channel(publisher_confirms=True)
        exchange = await channel.get_exchange(broker.exchange)
        for i in range(5):  # more than the group's prefetch: a message left unacknowledged would hold a slot for good
            await exchange.publish(aio_pika.Message(body=b"junk", headers={ATTEMPTS_HEADER: "x", SIGNATURE_HEADER: "f" * 64}), routing_key="t.junk")
        await until(lambda: _dead(a.transport, 5))
        await a.transport.publish([event("t:after")])
        await until(lambda: handled == ["t:after"])
    finally:
        await connection.close()


def test_a_broadcast_stamped_in_the_future_is_not_fresh_and_an_old_one_is_a_replay():
    from qodalis_cli_events_rabbitmq.transport import broadcast_age_problem

    assert broadcast_age_problem(1_000, 300_000) is None
    assert broadcast_age_problem(-30_000, 300_000) is None  # clock skew
    assert broadcast_age_problem(-3_600_000, 300_000) == "future"
    assert broadcast_age_problem(301_000, 300_000) == "old"


def test_decoding_refuses_a_time_that_is_not_iso_8601_and_hops_beyond_the_bound():
    from qodalis_cli_server_abstractions.events.wire import cloud_event_to_event

    good = {"specversion": "1.0", "id": "1", "type": "a:b", "time": "2026-12-25T10:00:00.000Z", "source": "qcli/x", "data": {}}
    assert cloud_event_to_event(good)[0] is not None
    assert cloud_event_to_event({**good, "time": "yesterday"})[0] is None
    assert cloud_event_to_event({**good, "time": "2026-12-25"})[0] is None
    assert cloud_event_to_event({**good, "qclihops": 2000})[0] is None
    assert cloud_event_to_event({**good, "qclihops": 16})[0] is not None
