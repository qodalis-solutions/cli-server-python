"""Groups are the queues on the RabbitMQ transport (contract 28 and 30): rate, pause (consumer cancel, a config store with one entry per group, the
``events:group-changed`` announcement), purge of the queue and its retry queues, replay all with a limit, and delayed events in a database.  They need a broker:
``QCLI_TEST_RABBITMQ`` (see test_events_rabbitmq.py)."""

from __future__ import annotations

import asyncio
import os
import shutil
import sqlite3
import tempfile
from datetime import datetime, timedelta, timezone
from typing import Any

import pytest

from qodalis_cli.services.cli_event_bus import CliEventBus, CliEventScheduleError
from qodalis_cli_databases import DatabaseScheduledEventStore, create_scheduled_events_table
from qodalis_cli_events_rabbitmq import RabbitEventTransport
from qodalis_cli_events_rabbitmq.plugin import group_state_store
from qodalis_cli_server_abstractions import CliEventPublishOptions, CliEventSubscribeOptions
from qodalis_cli_server_abstractions.events import CliEvent

from .test_events_database import sqlite_connection
from .test_events_rabbitmq import FAST, SECRET, URL, Broker, event, until

pytestmark = [pytest.mark.xdist_group("events-rabbitmq"), pytest.mark.skipif(not URL, reason="QCLI_TEST_RABBITMQ is not set")]


@pytest.fixture
async def broker():
    b = Broker()
    yield b
    await b.close()


class SharedStore:
    """A durable store of paused groups two copies share (what the config store is on a shared drive)."""

    durable = True

    def __init__(self) -> None:
        self.paused: set = set()
        self.writes = 0

    async def read(self) -> list:
        return sorted(self.paused)

    async def set(self, group: str, paused: bool) -> None:
        self.writes += 1
        (self.paused.add if paused else self.paused.discard)(group)


class MemoryStore(SharedStore):
    durable = False


async def stats_of(copy: Any, name: str) -> Any:
    return next(g for g in (await copy.transport.stats()).groups if g.group == name)


async def test_a_rate_of_5_per_second_starts_five_deliveries_at_once_and_the_rest_at_that_pace_none_lost(broker):
    a = await broker.make("copy-a")
    handled: list = []
    await a.transport.add_group(broker.group("q.rate", "t:*", lambda e: handled.append(e.data["n"]), rate_per_second=5))
    await a.transport.publish([event("t:job", i) for i in range(10)])
    await until(lambda: len(handled) >= 5)
    assert len(handled) <= 6
    await until(lambda: len(handled) == 10, 8)
    assert sorted(handled) == list(range(10))
    assert (await stats_of(a, "q.rate")).dead == 0


async def test_pause_cancels_the_consumer_events_wait_in_the_queue_resume_delivers_another_copy_follows_the_store_and_the_announcement(broker):
    store = SharedStore()
    a = await broker.make("copy-a", group_states=store)
    b = await broker.make("copy-b", group_states=store)
    got_a: list = []
    got_b: list = []
    await a.transport.add_group(broker.group("q.work", "t:*", lambda e: got_a.append(e.data["n"])))
    await b.transport.add_group(broker.group("q.work", "t:*", lambda e: got_b.append(e.data["n"])))
    assert await a.transport.set_group_state("q.work", "paused") == {"durable": True}
    assert store.paused == {"q.work"}
    await asyncio.sleep(0.4)  # the announcement reaches copy b
    await a.transport.publish([event("t:job", i) for i in range(4)])
    await asyncio.sleep(0.5)
    assert got_a == [] and got_b == []
    assert (await stats_of(a, "q.work")).pending == 4
    assert (await stats_of(a, "q.work")).state == "paused"
    await a.transport.set_group_state("q.work", "running")
    await until(lambda: len(got_a) + len(got_b) == 4)
    assert (await stats_of(a, "q.work")).state in (None, "running")


async def test_without_a_shared_store_the_pause_is_in_this_process_and_the_answer_says_durable_false(broker):
    a = await broker.make("copy-a", group_states=MemoryStore())
    b = await broker.make("copy-b")
    await a.transport.add_group(broker.group("q.work", "t:*", lambda e: None))
    assert await a.transport.set_group_state("q.work", "paused") == {"durable": False}
    assert await b.transport.set_group_state("q.work", "paused") == {"durable": False}


async def test_a_pause_announcement_is_applied_from_its_own_data_with_a_memory_store_and_without_one(broker):
    for store in (MemoryStore(), None):
        broker.exchange = f"t{os.urandom(4).hex()}"
        a = await broker.make("copy-a", group_states=store)
        b = await broker.make("copy-b", group_states=store)
        got: list = []
        await b.transport.add_group(broker.group("q.work", "t:*", lambda e: got.append(e.data["n"])))
        await a.transport.set_group_state("q.work", "paused")
        await until(lambda: "q.work" in b.transport._paused)
        await a.transport.publish([event("t:job", 1)])
        await asyncio.sleep(0.4)
        assert got == []
        await a.transport.set_group_state("q.work", "running")
        await until(lambda: got == [1])


async def test_a_paused_group_stays_paused_for_a_copy_that_starts_later_and_each_group_is_one_entry_in_the_store(broker):
    store = SharedStore()
    a = await broker.make("copy-a", group_states=store)
    got: list = []
    await a.transport.add_group(broker.group("q.one", "t:*", lambda e: got.append(e.data["n"])))
    await a.transport.add_group(broker.group("q.two", "t:*", lambda e: None))
    await asyncio.gather(a.transport.set_group_state("q.one", "paused"), a.transport.set_group_state("q.two", "paused"))
    assert store.paused == {"q.one", "q.two"}
    b = await broker.make("copy-b", group_states=store, state_refresh_ms=100)
    await b.transport._refresh_states()
    await b.transport.add_group(broker.group("q.one", "t:*", lambda e: got.append(e.data["n"])))
    await a.transport.publish([event("t:job", 7)])
    await asyncio.sleep(0.4)
    assert got == []
    await a.transport.set_group_state("q.one", "running")
    await until(lambda: len(got) == 1)


async def test_the_group_state_store_keeps_one_config_entry_per_group_and_reads_them_back():
    values: dict = {}

    class Config:
        source = "file"

        async def read(self, plugin_id: str, section: str) -> Any:
            assert (plugin_id, section) == ("events-rabbitmq", "groups")

            class Read:
                pass

            result = Read()
            result.values = dict(values)  # type: ignore[attr-defined]
            return result

        async def write(self, plugin_id: str, section: str, changes: dict) -> None:
            for key, value in changes.items():
                if value is None:
                    values.pop(key, None)
                else:
                    values[key] = value

    store = group_state_store(Config(), "events-rabbitmq")
    assert store.durable is True
    await store.set("a.one", True)
    await store.set("b.two", True)
    assert values == {"paused.a.one": True, "paused.b.two": True}
    assert sorted(await store.read()) == ["a.one", "b.two"]
    await store.set("a.one", False)
    assert await store.read() == ["b.two"]
    assert group_state_store(type("M", (), {"source": "runtime", "read": Config.read, "write": Config.write})(), "events-rabbitmq").durable is False


async def test_pause_with_deliveries_the_broker_already_pushed_they_go_back_to_the_queue_and_no_attempt_is_counted(broker):
    a = await broker.make("copy-a", prefetch=10)
    release = asyncio.Event()
    started: list = []

    async def hold(e: CliEvent) -> None:
        started.append(e.data["n"])
        await release.wait()

    await a.transport.add_group(broker.group("q.work", "t:*", hold, parallel=1))
    await a.transport.publish([event("t:job", i) for i in range(5)])
    await until(lambda: len(started) == 1)
    await a.transport.set_group_state("q.work", "paused")
    await asyncio.sleep(0.4)
    release.set()
    await asyncio.sleep(0.6)
    assert started == [0]
    stats = await stats_of(a, "q.work")
    assert stats.pending == 4 and stats.dead == 0
    await a.transport.set_group_state("q.work", "running")
    await until(lambda: len(started) == 5)


async def test_purge_drops_the_group_queue_and_its_retry_queues_never_the_dead_letters_or_the_other_groups(broker):
    a = await broker.make("copy-a")
    release = asyncio.Event()

    async def fail(e: CliEvent) -> None:
        if e.type == "d:x":
            raise RuntimeError("no")
        await release.wait()
        raise RuntimeError("later")

    other: list = []
    await a.transport.add_group(broker.group("q.dead", "d:*", fail, 1))
    await a.transport.add_group(broker.group("q.work", "t:*", fail, 5, parallel=1))
    await a.transport.add_group(broker.group("q.other", "t:*", lambda e: other.append(1)))
    await a.transport.publish([event("d:x", 0)])
    await until(lambda: _is(stats_of(a, "q.dead"), "dead", 1))
    await a.transport.publish([event("t:job", i) for i in range(4)])
    await until(lambda: len(other) == 4)
    await asyncio.sleep(0.3)
    purged = await a.transport.purge_group("q.work")
    assert purged >= 3
    release.set()
    await asyncio.sleep(0.5)
    assert (await stats_of(a, "q.dead")).dead == 1


async def _is(awaitable: Any, field: str, value: Any) -> bool:
    return getattr(await awaitable, field) == value


async def test_replay_all_and_discard_all_take_at_most_the_limit_per_call(broker):
    a = await broker.make("copy-a")

    def fail(e: CliEvent) -> None:
        raise RuntimeError("no")

    await a.transport.add_group(broker.group("q.bad", "t:*", fail, 1))
    await a.transport.publish([event("t:job", i) for i in range(12)])
    await until(lambda: _is(stats_of(a, "q.bad"), "dead", 12))
    assert await a.transport.discard("q.bad", None, 5) == 5
    assert await a.transport.discard("q.bad", None, 5, "2000-01-01T00:00:00.000Z") == 0
    assert await a.transport.discard("q.bad", None, 5) == 5
    assert await a.transport.discard("q.bad", None, 5) == 2


class Delayed:
    """Two buses over one broker exchange and one SQLite table of delayed events."""

    def __init__(self) -> None:
        self.directory = tempfile.mkdtemp(prefix="qcli-rmq-")
        self.raw = [sqlite3.connect(os.path.join(self.directory, "s.db"), check_same_thread=False, timeout=10) for _ in range(2)]
        self.buses: list = []

    async def bus(self, broker: Broker, index: int, id_: str, with_store: bool = True) -> tuple:
        connection = sqlite_connection(self.raw[index])
        store = None
        if with_store:
            async with connection.session() as db:
                await create_scheduled_events_table(db)
            store = DatabaseScheduledEventStore(connection)
        transport = RabbitEventTransport(URL, SECRET, exchange=broker.exchange, scheduled_events=store, **FAST)
        bus = CliEventBus(transport=transport, instance_id=id_, scheduled_sweep_ms=3_600_000)
        got: list = []
        bus.subscribe("t:*", lambda e: got.append(e))
        await bus.start()
        self.buses.append(bus)
        return bus, got

    async def close(self) -> None:
        for bus in self.buses:
            await bus.stop()
        for raw in self.raw:
            raw.close()
        shutil.rmtree(self.directory, ignore_errors=True)


def iso(seconds: float) -> str:
    return (datetime.now(timezone.utc) + timedelta(seconds=seconds)).strftime("%Y-%m-%dT%H:%M:%S.000Z")


async def test_a_delayed_event_reaches_the_publishing_copy_and_the_other_copy_and_the_release_time_is_the_event_time(broker):
    d = Delayed()
    try:
        a, got_a = await d.bus(broker, 0, "copy-a")
        b, got_b = await d.bus(broker, 1, "copy-b")
        await asyncio.sleep(0.3)
        await a.schedule_event("t:later", {"n": 1}, None, CliEventPublishOptions(id="late-1", not_before=iso(1)))
        assert got_a == [] and got_b == []
        await asyncio.sleep(1.3)
        assert await b.sweep_scheduled() == 1
        await until(lambda: len(got_a) == 1 and len(got_b) == 1)
        assert got_a[0].id == "late-1" and got_a[0].requested_at < got_a[0].timestamp
    finally:
        await d.close()


async def test_without_a_database_for_it_a_delayed_publish_is_refused_409_delay_needs_database(broker):
    d = Delayed()
    try:
        bus, _ = await d.bus(broker, 0, "copy-a", with_store=False)
        with pytest.raises(CliEventScheduleError) as err:
            await bus.schedule_event("t:later", {}, None, CliEventPublishOptions(not_before=iso(60)))
        assert (err.value.status, err.value.code) == (409, "delay_needs_database")
    finally:
        await d.close()
