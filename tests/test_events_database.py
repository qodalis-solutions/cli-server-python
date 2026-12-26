"""The database events transport (contract sections 5 and 17): two copies with different instance ids on one database, on SQLite (two handles on one file) and,
when ``QCLI_TEST_POSTGRES`` is set, on PostgreSQL (two pools)."""

from __future__ import annotations

import asyncio
import os
import shutil
import sqlite3
import tempfile
from datetime import datetime, timezone
from typing import Any, Callable

import pytest

from qodalis_cli.services.cli_event_bus import CliEventBus
from qodalis_cli_databases import postgres_connection, sqlite_connection
from qodalis_cli_events_database import EVENTS_TABLES, DatabaseEventTransport
from qodalis_cli_server_abstractions import CliEventPublishOptions, CliEventSubscribeOptions
from qodalis_cli_server_abstractions.events import CliEvent, CliEventGroup, CliEventTransportHost, create_cli_event

PG = os.environ.get("QCLI_TEST_POSTGRES")

FAST = dict(poll_ms=25, batch_window_ms=5, group_cache_ms=0, retry_delay=lambda n: 30, stop_wait_ms=100, refresh_ms=60_000)


async def until(condition: Callable[[], Any], seconds: float = 8.0) -> None:
    end = asyncio.get_running_loop().time() + seconds
    while True:
        value = condition()
        if asyncio.iscoroutine(value):
            value = await value
        if value:
            return
        if asyncio.get_running_loop().time() > end:
            raise AssertionError("timed out waiting for the condition")
        await asyncio.sleep(0.01)


class Backend:
    async def open(self):  # -> (connections, prefix, cleanup)
        raise NotImplementedError


class SqliteBackend(Backend):
    async def open(self):
        directory = tempfile.mkdtemp(prefix="qcli-events-")
        path = os.path.join(directory, "events.db")
        first = sqlite3.connect(path, check_same_thread=False, timeout=10)
        first.execute("PRAGMA journal_mode = WAL")
        second = sqlite3.connect(path, check_same_thread=False, timeout=10)

        async def cleanup() -> None:
            first.close()
            second.close()
            shutil.rmtree(directory, ignore_errors=True)

        return (sqlite_connection(first), sqlite_connection(second)), "Qcli", cleanup


class PostgresBackend(Backend):
    async def open(self):
        import asyncpg

        pools = [await asyncpg.create_pool(PG, min_size=1, max_size=8), await asyncpg.create_pool(PG, min_size=1, max_size=8)]
        prefix = f"T{os.urandom(3).hex()}"

        async def cleanup() -> None:
            for table in [*reversed(EVENTS_TABLES), "ScheduledEvents", "MigrationRuns", "Migrations"]:
                await pools[0].execute(f'DROP TABLE IF EXISTS "{prefix}{table}"')
            for pool in pools:
                await pool.close()

        return (postgres_connection(pools[0]), postgres_connection(pools[1])), prefix, cleanup


BACKENDS = [pytest.param(SqliteBackend(), id="sqlite")]
if PG:
    BACKENDS.append(pytest.param(PostgresBackend(), id="postgres"))


class Copy:
    def __init__(self, transport: DatabaseEventTransport, id_: str) -> None:
        self.transport, self.id = transport, id_
        self.received: list[CliEvent] = []
        self.logs: list[str] = []
        self.health: list[str] = []
        #: What the transport told the bus about its deliveries (the event stats, contract 27.1): ``(group, outcome, event type, error)``.
        self.observed: list[tuple] = []


class Rig:
    def __init__(self, backend: Backend, extra: dict) -> None:
        self.backend, self.extra = backend, extra
        self.copies: list[Copy] = []
        self.cleanup: Callable | None = None

    async def __aenter__(self) -> "Rig":
        self.connections, self.prefix, self.cleanup = await self.backend.open()
        return self

    async def __aexit__(self, *exc: Any) -> None:
        for copy in self.copies:
            try:
                await copy.transport.stop()
            except Exception:  # noqa: BLE001
                pass
        if self.cleanup:
            await self.cleanup()

    def transport(self, index: int, **options: Any) -> DatabaseEventTransport:
        return DatabaseEventTransport(self.connections[index], table_prefix=self.prefix, **{**FAST, **self.extra, **options})

    async def make(self, index: int, id_: str, deliver_with: Callable | None = None, **options: Any) -> Copy:
        copy = Copy(self.transport(index, **options), id_)

        async def deliver(event: CliEvent) -> None:
            if deliver_with is not None:
                await deliver_with(event)
            else:
                copy.received.append(event)

        host = CliEventTransportHost(instance_id=id_, deliver_broadcast=deliver, log_warn=lambda m, *a: copy.logs.append(f"warn: {m}"), log_error=lambda m, *a: copy.logs.append(f"error: {m}"),
                                     health_ok=lambda: copy.health.append("ok"), health_failing=lambda m: copy.health.append(f"failing: {m}"),
                                     observe=lambda g, outcome, e, error=None: copy.observed.append((g, outcome, e.type, error)))
        await copy.transport.ready()
        await copy.transport.start(host)
        self.copies.append(copy)
        return copy

    async def count(self, base: str, where: str = "") -> int:
        async with self.connections[0].session() as db:
            rows = await db.query(f'SELECT COUNT(*) AS n FROM "{self.prefix}{base}"{where}')
            return int(rows[0]["n"])


def event(type_: str, n: int = 0, id_: str | None = None) -> CliEvent:
    return create_cli_event(type_, {"n": n}, None, CliEventPublishOptions(source="test", id=id_))


def group(name: str, pattern: str, handler: Callable, max_attempts: int = 5, **kw: Any) -> CliEventGroup:
    return CliEventGroup(name=name, pattern=pattern, max_attempts=max_attempts, handler=handler, source="test", **kw)




@pytest.mark.parametrize("backend", BACKENDS)
async def test_a_broadcast_subscriber_of_each_copy_sees_an_event_published_by_the_other_and_not_its_own_copy_twice(backend):
    async with Rig(backend, {}) as rig:
        a, b = await rig.make(0, "copy-a"), await rig.make(1, "copy-b")
        await a.transport.publish([event("t:from-a")])
        await until(lambda: len(b.received) == 1)
        await b.transport.publish([event("t:from-b")])
        await until(lambda: len(a.received) == 1)
        await asyncio.sleep(0.15)
        assert [e.type for e in b.received] == ["t:from-a"] and [e.type for e in a.received] == ["t:from-b"]
        assert (b.received[0].source, b.received[0].hops, b.received[0].data) == ("test", 0, {"n": 0})


@pytest.mark.parametrize("backend", BACKENDS)
async def test_a_group_of_both_copies_delivers_each_event_once_in_total(backend):
    async with Rig(backend, {}) as rig:
        a, b = await rig.make(0, "copy-a"), await rig.make(1, "copy-b")
        handled: list[tuple[str, str]] = []
        await a.transport.add_group(group("test.work", "t:*", lambda e: handled.append(("a", e.id))))
        await b.transport.add_group(group("test.work", "t:*", lambda e: handled.append(("b", e.id))))
        events = [event("t:job", i) for i in range(30)]
        await asyncio.gather(*[a.transport.publish([e]) for e in events[:15]], *[b.transport.publish([e]) for e in events[15:]])
        await until(lambda: len(handled) >= 30)
        await asyncio.sleep(0.2)
        assert len(handled) == 30 and len({h[1] for h in handled}) == 30
        stats = await a.transport.stats()
        assert (stats.name, stats.durable, stats.instances) == ("database", True, 2)
        g = stats.groups[0]
        assert (g.group, g.pattern, g.source, g.pending, g.in_flight, g.dead) == ("test.work", "t:*", "test", 0, 0, 0) and g.last_delivered_at


@pytest.mark.parametrize("backend", BACKENDS)
async def test_the_transport_tells_the_bus_what_happened_to_each_delivery_for_the_event_stats(backend):
    async with Rig(backend, {}) as rig:
        a = await rig.make(0, "copy-a")

        def broken(e: CliEvent) -> None:
            raise RuntimeError("boom")

        await a.transport.add_group(group("test.fail", "f:*", broken, 2))
        await a.transport.add_group(group("test.fine", "f:*", lambda e: None, 2))
        await a.transport.publish([event("f:one")])
        await until(lambda: _dead(a.transport, 1))
        await until(lambda: ("test.fine", "delivered", "f:one", None) in a.observed)
        assert [o[1] for o in a.observed if o[0] == "test.fail"] == ["failed", "retried", "failed", "dead"]
        assert all(o[3] == "boom" for o in a.observed if o[1] == "failed")
        assert [o[1] for o in a.observed if o[0] == "test.fine"] == ["delivered"]


@pytest.mark.parametrize("backend", BACKENDS)
async def test_a_handler_that_fails_is_retried_and_dead_lettered_after_max_attempts_replay_delivers_it_again_discard_deletes_it(backend):
    async with Rig(backend, {}) as rig:
        a = await rig.make(0, "copy-a")
        state = {"calls": 0, "broken": True}

        def handler(e: CliEvent) -> None:
            state["calls"] += 1
            if state["broken"]:
                raise RuntimeError("boom " * 1000)

        await a.transport.add_group(group("test.fail", "f:*", handler, 3))
        e = event("f:one")
        await a.transport.publish([e])
        await until(lambda: _dead(a.transport, 1))
        assert state["calls"] == 3
        letters, total = await a.transport.dead_letters("test.fail", 1, 20)
        assert total == 1 and (letters[0].id, letters[0].group, letters[0].attempts, letters[0].event.type, letters[0].event.data) == (e.id, "test.fail", 3, "f:one", {"n": 0})
        assert len(letters[0].error) == 2000
        assert any(line.startswith("error:") and "dead letter" in line for line in a.logs)
        state["broken"] = False
        assert await a.transport.replay("test.fail", [e.id]) == 1
        await until(lambda: _replayed(a.transport, state))
        assert (await a.transport.dead_letters("test.fail", 1, 20))[1] == 0
        state["broken"] = True
        await a.transport.publish([event("f:two")])
        await until(lambda: _dead(a.transport, 1))
        assert await a.transport.discard("test.fail") == 1
        assert (await a.transport.dead_letters("test.fail", 1, 20))[1] == 0
        assert await a.transport.replay("test.fail") == 0


async def _dead(transport: DatabaseEventTransport, n: int) -> bool:
    return (await transport.stats()).groups[0].dead == n


async def _replayed(transport: DatabaseEventTransport, state: dict) -> bool:
    return state["calls"] == 4 and (await transport.stats()).groups[0].pending == 0


@pytest.mark.parametrize("backend", BACKENDS)
async def test_a_claim_whose_copy_dies_the_lease_runs_out_is_delivered_again_by_another_copy(backend):
    async with Rig(backend, {"lease_ms": 250}) as rig:
        a = await rig.make(0, "copy-a")
        seen_a: list[str] = []
        seen_b: list[str] = []

        async def hang(e: CliEvent) -> None:
            seen_a.append(e.id)
            await asyncio.Event().wait()

        await a.transport.add_group(group("test.lease", "l:*", hang))
        e = event("l:one")
        await a.transport.publish([e])
        await until(lambda: len(seen_a) == 1)
        # the copy dies holding the claim: it stops (its handler is cut), the delivery stays leased
        await a.transport.stop()
        b = await rig.make(1, "copy-b")
        await b.transport.add_group(group("test.lease", "l:*", lambda ev: seen_b.append(ev.id)))
        await until(lambda: len(seen_b) == 1, 8)
        assert seen_b == [e.id]
        await until(lambda: _pending(b.transport, 0))


async def _pending(transport: DatabaseEventTransport, n: int) -> bool:
    return (await transport.stats()).groups[0].pending == n


@pytest.mark.parametrize("backend", BACKENDS)
async def test_a_copy_runs_at_most_parallel_deliveries_of_a_group_at_once_default_10(backend):
    async with Rig(backend, {}) as rig:
        a = await rig.make(0, "copy-a")
        state = {"active": 0, "peak": 0, "finished": 0}

        async def slow(e: CliEvent) -> None:
            state["active"] += 1
            state["peak"] = max(state["peak"], state["active"])
            await asyncio.sleep(0.06)
            state["active"] -= 1
            state["finished"] += 1

        await a.transport.add_group(group("test.default", "p:*", slow))
        await a.transport.publish([event("p:n", i) for i in range(40)])
        await until(lambda: state["finished"] == 40)
        assert state["peak"] == 10
        state.update(peak=0, finished=0)
        await a.transport.add_group(group("test.wide", "w:*", slow, parallel=40))
        await a.transport.publish([event("w:n", i) for i in range(40)])
        await until(lambda: state["finished"] == 40)
        assert state["peak"] > 20


@pytest.mark.parametrize("backend", BACKENDS)
async def test_a_batch_group_gets_what_is_claimed_in_one_call_one_call_at_a_time_per_copy_a_failing_call_retries_every_event(backend):
    async with Rig(backend, {}) as rig:
        a = await rig.make(0, "copy-a")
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

        await a.transport.add_group(group("test.batch", "q:*", lambda e: None, batch=(20, handler)))
        await a.transport.publish([event("q:n", i) for i in range(50)])
        await until(lambda: _batch_done(a.transport, calls), 10)
        assert state["overlap"] is False and max(calls) <= 20 and calls[0] == 20
        assert sum(calls) == 70
        assert (await a.transport.stats()).groups[0].dead == 0


async def _batch_done(transport: DatabaseEventTransport, calls: list) -> bool:
    return sum(calls) >= 70 and (await transport.stats()).groups[0].pending == 0


@pytest.mark.parametrize("backend", BACKENDS)
async def test_publishing_one_id_twice_stores_it_once_and_delivers_it_once_an_event_no_group_takes_is_not_stored(backend):
    async with Rig(backend, {}) as rig:
        a = await rig.make(0, "copy-a")
        handled: list[str] = []
        await a.transport.add_group(group("test.once", "o:*", lambda e: handled.append(e.id)))
        e = event("o:one", 0, "same-id")
        await a.transport.publish([e])
        await a.transport.publish([e])
        await a.transport.publish([e, e])
        await until(lambda: len(handled) >= 1)
        await asyncio.sleep(0.15)
        assert handled == ["same-id"] and await rig.count("Events") == 1
        await a.transport.publish([event("nobody:cares")])
        assert await rig.count("Events") == 1


@pytest.mark.parametrize("backend", BACKENDS)
async def test_a_publish_resolves_when_its_batch_committed_and_a_burst_is_stored_whole(backend):
    async with Rig(backend, {"batch_window_ms": 20}) as rig:
        a = await rig.make(0, "copy-a")
        await a.transport.add_group(group("test.burst", "b:*", lambda e: None))
        await asyncio.gather(*[a.transport.publish([event("b:n", i)]) for i in range(250)])
        await until(lambda: _burst(a.transport, rig))


async def _burst(transport: DatabaseEventTransport, rig: Rig) -> bool:
    return (await transport.stats()).groups[0].pending == 0 and await rig.count("Events", " WHERE \"Type\" = 'b:n'") == 250


@pytest.mark.parametrize("backend", BACKENDS)
async def test_pending_deliveries_survive_a_restart_a_new_transport_on_the_same_database_delivers_them(backend):
    async with Rig(backend, {}) as rig:
        a = await rig.make(0, "copy-a")
        await a.transport.add_group(group("test.durable", "d:*", lambda e: None))
        # this copy stops consuming; the group and the event stay
        await a.transport.remove_group("test.durable")
        e = event("d:one")
        await a.transport.publish([e])
        g = (await a.transport.stats()).groups[0]
        assert (g.group, g.pending) == ("test.durable", 1)
        await a.transport.stop()
        handled: list[str] = []
        b = await rig.make(1, "copy-b")
        await b.transport.add_group(group("test.durable", "d:*", lambda ev: handled.append(ev.id)))
        await until(lambda: len(handled) == 1)
        assert handled == [e.id]


@pytest.mark.parametrize("backend", BACKENDS)
async def test_retention_deletes_old_events_that_no_delivery_needs_and_keeps_a_dead_letters_event(backend):
    now = {"ms": datetime(2026, 12, 25, 10, tzinfo=timezone.utc).timestamp() * 1000}
    async with Rig(backend, {"clock": lambda: datetime.fromtimestamp(now["ms"] / 1000, tz=timezone.utc), "retention_hours": 72, "lease_ms": 120_000}) as rig:
        a = await rig.make(0, "copy-a")
        ok: list[str] = []

        def bad(e: CliEvent) -> None:
            raise RuntimeError("no")

        await a.transport.add_group(group("test.keep", "k:ok", lambda e: ok.append(e.id)))
        await a.transport.add_group(group("test.dead", "k:bad", bad, 1))
        await a.transport.publish([event("k:ok"), event("k:bad")])
        await until(lambda: _kept(a.transport, ok))
        await a.transport.idle()
        assert await rig.count("Events") == 2
        now["ms"] += 71 * 3_600_000
        await a.transport.run_retention()
        assert await rig.count("Events") == 2
        now["ms"] += 2 * 3_600_000
        await a.transport.run_retention()
        # the delivered event is gone, the dead letter keeps its event
        assert await rig.count("Events") == 1
        assert (await a.transport.dead_letters("test.dead", 1, 10))[0][0].event.type == "k:bad"


async def _kept(transport: DatabaseEventTransport, ok: list) -> bool:
    return len(ok) == 1 and next(g for g in (await transport.stats()).groups if g.group == "test.dead").dead == 1


@pytest.mark.parametrize("backend", BACKENDS)
async def test_instance_groups_of_dead_copies_are_removed_with_their_deliveries_a_copy_that_stops_removes_its_own(backend):
    now = {"ms": datetime(2026, 12, 25, 10, tzinfo=timezone.utc).timestamp() * 1000}
    async with Rig(backend, {"clock": lambda: datetime.fromtimestamp(now["ms"] / 1000, tz=timezone.utc), "instance_ttl_ms": 120_000}) as rig:
        a, b = await rig.make(0, "copy-a"), await rig.make(1, "copy-b")
        await a.transport.publish([event("x:one")])
        await until(lambda: len(b.received) == 1)
        assert await rig.count("EventGroups", " WHERE \"Kind\" = 'instance'") == 2
        # B "dies": it is not seen for three minutes while A shows it is alive
        await b.transport.stop()
        dead = await rig.make(1, "copy-dead")
        await dead.transport.stop()
        await a.transport.publish([event("x:two")])
        now["ms"] += 3 * 60_000
        await a.transport.maintain()
        assert await rig.count("EventGroups", " WHERE \"Kind\" = 'instance'") == 1
        assert await rig.count("EventDeliveries", " WHERE \"GroupName\" LIKE 'instance.%' AND \"GroupName\" <> 'instance.copy-a'") == 0
        await a.transport.stop()
        assert await rig.count("EventGroups", " WHERE \"Kind\" = 'instance'") == 0


@pytest.mark.parametrize("backend", BACKENDS)
async def test_two_copies_subscribing_one_group_with_different_patterns_logged_once_each_keeps_its_own_stats_list_the_group_once(backend):
    async with Rig(backend, {}) as rig:
        a, b = await rig.make(0, "copy-a"), await rig.make(1, "copy-b")
        await a.transport.add_group(group("test.pattern", "p:*", lambda e: None))
        await b.transport.add_group(group("test.pattern", "q:*", lambda e: None))
        assert len([line for line in b.logs if "test.pattern" in line]) == 1
        assert len([g for g in (await a.transport.stats()).groups if g.group == "test.pattern"]) == 1


@pytest.mark.parametrize("backend", BACKENDS)
async def test_the_bus_over_the_database_transport_groups_and_broadcast_between_two_buses(backend):
    async with Rig(backend, {}) as rig:
        bus1 = CliEventBus(transport=rig.transport(0), instance_id="bus-1")
        bus2 = CliEventBus(transport=rig.transport(1), instance_id="bus-2")
        grouped: list[str] = []
        broadcast: list[str] = []
        bus1.subscribe("z:*", lambda e: grouped.append(f"1:{e.type}"), CliEventSubscribeOptions(group="test.bus"))
        bus2.subscribe("z:*", lambda e: grouped.append(f"2:{e.type}"), CliEventSubscribeOptions(group="test.bus"))
        bus2.subscribe("z:*", lambda e: broadcast.append(e.type))
        # one after the other: a copy that registers after a publish gets no broadcast of it
        await bus1.start()
        await bus2.start()
        try:
            await bus1.publish("z:hello", {"n": 1})
            await until(lambda: len(grouped) == 1 and len(broadcast) == 1)
            assert broadcast == ["z:hello"]
        finally:
            await bus1.stop()
            await bus2.stop()


async def test_one_bad_event_never_costs_a_batch_its_delivery_only_that_publish_is_refused():
    async with Rig(SqliteBackend(), {}) as rig:
        solo = await rig.make(0, "solo")
        received: list[str] = []
        await solo.transport.add_group(group("test.work", "t:*", lambda e: received.append(e.type), 3))
        good = lambda t: create_cli_event(t, {"n": 1}, None, CliEventPublishOptions(source="test"))  # noqa: E731
        bad = create_cli_event("t:bad", {"n": 1}, None, CliEventPublishOptions(source="test"))
        circular: dict = {}
        circular["self"] = circular  # json refuses a circular reference
        bad.data = circular
        results = await asyncio.gather(solo.transport.publish([good("t:one")]), solo.transport.publish([bad]), solo.transport.publish([good("t:two")]), return_exceptions=True)
        assert [isinstance(r, Exception) for r in results] == [False, True, False]
        await until(lambda: len(received) == 2)
        assert sorted(received) == ["t:one", "t:two"]


async def test_a_copy_another_copy_declared_dead_notices_its_instance_group_is_gone_at_its_next_heartbeat_and_registers_again():
    async with Rig(SqliteBackend(), {}) as rig:
        a, b = await rig.make(0, "copy-a"), await rig.make(1, "copy-b")
        await b.transport.publish([create_cli_event("t:before", {}, None, CliEventPublishOptions(source="test"))])
        await until(lambda: len(a.received) == 1)
        # The other copy removed A's instance group (and its deliveries) while A stalled
        async with rig.connections[1].session() as db:
            await db.query(f'DELETE FROM "{rig.prefix}EventGroups" WHERE "Kind" = \'instance\' AND "Name" LIKE \'%copy-a%\'')
        await b.transport.publish([create_cli_event("t:lost", {}, None, CliEventPublishOptions(source="test"))])
        await asyncio.sleep(0.15)
        assert [e.type for e in a.received] == ["t:before"]
        await a.transport.maintain()
        assert any(h.startswith("failing") and "registering again" in h for h in a.health)
        assert a.health[-1] == "ok"
        await b.transport.publish([create_cli_event("t:after", {}, None, CliEventPublishOptions(source="test"))])
        await until(lambda: "t:after" in [e.type for e in a.received])


@pytest.mark.parametrize("backend", BACKENDS)
async def test_broadcasts_are_not_rationed_a_copy_whose_handlers_are_stuck_still_takes_every_pending_broadcast(backend):
    async with Rig(backend, {}) as rig:
        delivered: list[str] = []
        stuck = asyncio.Event()

        async def hold(e: CliEvent) -> None:
            delivered.append(e.id)
            await stuck.wait()  # every handler of the first ten never ends

        a = await rig.make(0, "copy-a")
        await rig.make(1, "copy-b", deliver_with=hold)
        await a.transport.publish([event("b:n", i) for i in range(40)])
        await until(lambda: len(delivered) == 40)
        stuck.set()


@pytest.mark.parametrize("backend", BACKENDS)
async def test_a_stopped_transport_refuses_a_publish_and_a_publish_still_waiting_for_its_batch_fails_when_the_copy_stops(backend):
    async with Rig(backend, {}) as rig:
        a = await rig.make(0, "copy-a", batch_window_ms=60_000)
        waiting = asyncio.ensure_future(a.transport.publish([event("s:waiting")]))
        await asyncio.sleep(0.03)
        await a.transport.stop()
        with pytest.raises(Exception, match="stop"):
            await waiting
        with pytest.raises(Exception, match="stop"):
            await a.transport.publish([event("s:late")])


@pytest.mark.parametrize("backend", BACKENDS)
async def test_a_busy_copy_still_takes_another_copys_broadcast_within_two_poll_intervals_the_poll_has_its_own_timer(backend):
    async with Rig(backend, {}) as rig:
        a = await rig.make(0, "copy-a", poll_ms=300)
        b = await rig.make(1, "copy-b", poll_ms=300)
        # B subscribes a group on every type, so each of its own publishes wakes its poll
        await b.transport.add_group(group("test.busy", "*", lambda e: None))
        stop = asyncio.Event()

        async def busy() -> None:
            n = 0
            while not stop.is_set():
                n += 1
                await b.transport.publish([event("busy:tick", n)])
                await asyncio.sleep(0.1)

        task = asyncio.ensure_future(busy())
        try:
            await asyncio.sleep(0.3)
            await a.transport.publish([event("t:from-a")])
            started = asyncio.get_running_loop().time()
            await until(lambda: any(e.type == "t:from-a" for e in b.received), seconds=3)
            assert asyncio.get_running_loop().time() - started < 0.9
        finally:
            stop.set()
            await task


@pytest.mark.parametrize("backend", BACKENDS)
async def test_stop_deletes_what_finished_before_it_waits_so_it_is_not_delivered_again_and_it_does_not_wait_the_full_time(backend):
    async with Rig(backend, {}) as rig:
        a = await rig.make(0, "copy-a", stop_wait_ms=10_000)
        handled: list[str] = []
        await a.transport.add_group(group("test.fin", "f:*", lambda e: handled.append(e.id)))
        await a.transport.publish([event("f:one")])
        await until(lambda: len(handled) == 1)
        loop = asyncio.get_running_loop()
        started = loop.time()
        await a.transport.stop()
        assert loop.time() - started < 3.0
        assert await rig.count("EventDeliveries", " WHERE \"GroupName\" = 'test.fin'") == 0


@pytest.mark.parametrize("backend", BACKENDS)
async def test_a_group_handler_never_gets_an_event_its_own_pattern_does_not_match_even_when_another_copys_pattern_is_in_the_row(backend):
    async with Rig(backend, {}) as rig:
        a = await rig.make(0, "copy-a")
        b = await rig.make(1, "copy-b")
        seen_a: list[str] = []
        seen_b: list[str] = []
        await a.transport.add_group(group("test.shared", "wide:*", lambda e: seen_a.append(e.type)))
        await b.transport.add_group(group("test.shared", "narrow:*", lambda e: seen_b.append(e.type)))
        await a.transport.publish([event("wide:one"), event("narrow:two")])
        await until(lambda: len(seen_a) + len(seen_b) >= 1)
        await asyncio.sleep(0.3)
        assert all(t.startswith("wide:") for t in seen_a) and all(t.startswith("narrow:") for t in seen_b)
