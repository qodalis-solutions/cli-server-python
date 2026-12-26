"""The event outbox (contract section 7): written in the caller's transaction, relayed in order, kept while the transport refuses, one relay at a time."""

from __future__ import annotations

import asyncio
import os
import sqlite3

import pytest

from qodalis_cli.services.cli_event_bus import CliEventBus
from qodalis_cli_databases import CliDatabases, CliMigrationDatabaseOptions, CliMigrationRunner, postgres_connection, sqlite_connection
from qodalis_cli_server_abstractions import CliEventAudience, CliEventPublishOptions

# One xdist worker runs the whole file (run the suite with ``-n N --dist loadgroup``): the PostgreSQL relay takes an advisory lock of the whole database: two workers running these tests at once make relay_once answer 0 for the one that lost it.
pytestmark = pytest.mark.xdist_group("events-outbox")

PG = os.environ.get("QCLI_TEST_POSTGRES")


async def transaction(connection, fn, commit: bool = True) -> None:
    async with connection.session() as db:
        await db.exec("BEGIN IMMEDIATE" if db.dialect == "sqlite" else "BEGIN")
        try:
            await fn(db)
            await db.exec("COMMIT" if commit else "ROLLBACK")
        except BaseException:
            await db.exec("ROLLBACK")
            raise


class Relay:
    def __init__(self, publish) -> None:
        self.publish = publish


async def sqlite_open():
    db = sqlite3.connect(":memory:", check_same_thread=False)

    async def cleanup() -> None:
        db.close()

    return sqlite_connection(db), "Qcli", cleanup


async def postgres_open():
    import asyncpg

    pool = await asyncpg.create_pool(PG, min_size=1, max_size=8)
    prefix = f"T{os.urandom(3).hex()}"

    async def cleanup() -> None:
        for table in ("EventOutbox", "MigrationRuns", "Migrations"):
            await pool.execute(f'DROP TABLE IF EXISTS "{prefix}{table}"')
        await pool.close()

    return postgres_connection(pool), prefix, cleanup


OPENERS = [pytest.param(sqlite_open, id="sqlite")] + ([pytest.param(postgres_open, id="postgres")] if PG else [])


class Rig:
    def __init__(self, open_, relay) -> None:
        self.open_, self.relay = open_, relay

    async def __aenter__(self) -> "Rig":
        self.connection, self.prefix, self.cleanup = await self.open_()
        self.databases = CliDatabases()
        self.databases.add(CliMigrationRunner("main", CliMigrationDatabaseOptions(self.connection, table_prefix=self.prefix)))
        self.databases.set_event_relay(self.relay)
        self.outbox = self.databases.outbox("main", relay_ms=3_600_000)
        await self.outbox.ready()
        return self

    async def __aexit__(self, *exc) -> None:
        self.databases.dispose()
        await self.cleanup()

    async def rows(self) -> int:
        async with self.connection.session() as db:
            return int((await db.query(f'SELECT COUNT(*) AS n FROM "{self.prefix}EventOutbox"'))[0]["n"])


@pytest.mark.parametrize("open_", OPENERS)
async def test_the_event_is_published_when_the_transaction_commits_and_not_when_it_rolls_back_the_row_is_deleted_after(open_):
    bus = CliEventBus()
    bus.trust("orders", ["o:committed", "o:rolled-back"])
    seen: list = []
    bus.subscribe("o:*", lambda e: seen.append(e))
    await bus.start()
    async with Rig(open_, Relay(lambda t, d, a, o: bus.publish_durable(t, d, a, o))) as rig:
        await transaction(rig.connection, lambda db: rig.outbox.enqueue(db, "o:rolled-back", {"n": 1}), commit=False)
        assert await rig.outbox.relay_once() == 0 and await rig.rows() == 0
        ids: list[str] = []

        async def committed(db) -> None:
            ids.append(await rig.outbox.enqueue(db, "o:committed", {"n": 2}, CliEventAudience(user_id="u1"), CliEventPublishOptions(source="orders", correlation_id="c1")))

        await transaction(rig.connection, committed)
        assert await rig.rows() == 1 and seen == []
        assert await rig.outbox.relay_once() == 1 and await rig.rows() == 0
        assert len(seen) == 1
        e = seen[0]
        assert (e.id, e.type, e.source, e.correlation_id, e.data) == (ids[0], "o:committed", "orders", "c1", {"n": 2})
    await bus.stop()


@pytest.mark.parametrize("open_", OPENERS)
async def test_rows_relay_in_the_order_they_were_enqueued_and_stay_while_the_transport_refuses(open_):
    published: list[str] = []
    state = {"refuse": True}

    async def publish(type_, data, audience, options) -> None:
        if state["refuse"]:
            raise RuntimeError("broker down")
        published.append(type_)

    async with Rig(open_, Relay(publish)) as rig:
        async def enqueue_five(db) -> None:
            for i in range(5):
                await rig.outbox.enqueue(db, f"o:n{i}")

        await transaction(rig.connection, enqueue_five)
        assert await rig.outbox.relay_once() == 0 and await rig.rows() == 5
        state["refuse"] = False
        assert await rig.outbox.relay_once() == 5
        assert published == ["o:n0", "o:n1", "o:n2", "o:n3", "o:n4"] and await rig.rows() == 0


@pytest.mark.parametrize("open_", OPENERS)
async def test_a_partial_refusal_deletes_only_the_relayed_rows(open_):
    published: list[str] = []

    async def publish(type_, data, audience, options) -> None:
        if type_ == "o:bad":
            raise RuntimeError("refused")
        published.append(type_)

    async with Rig(open_, Relay(publish)) as rig:
        async def three(db) -> None:
            for t in ("o:a", "o:bad", "o:c"):
                await rig.outbox.enqueue(db, t)

        await transaction(rig.connection, three)
        assert await rig.outbox.relay_once() == 2
        assert published == ["o:a", "o:c"] and await rig.rows() == 1


async def test_a_row_the_bus_refuses_for_good_is_removed_and_counted_a_plugins_handle_stamps_its_own_source():
    from qodalis_cli.events import CliEventCatalog
    from qodalis_cli_server_abstractions import CliEventDeclaration

    catalog = CliEventCatalog()
    catalog.add("orders", [CliEventDeclaration("o:mine", "mine", "Orders", audience="authenticated")])
    bus = CliEventBus(catalog=lambda: catalog)
    await bus.start()
    seen: list = []
    bus.subscribe("*", lambda e: seen.append((e.type, e.source)))
    async with Rig(sqlite_open, Relay(lambda t, d, a, o: bus.publish_durable(t, d, a, o, True))) as rig:
        handle = rig.outbox.for_source("orders")

        async def rows(db) -> None:
            await handle.enqueue(db, "o:mine", {}, None, CliEventPublishOptions(source="somebody-else"))
            await rig.outbox.enqueue(db, "o:mine", {}, None, CliEventPublishOptions(source="thief"))

        await transaction(rig.connection, rows)
        await rig.outbox.relay_once()
        assert seen == [("o:mine", "orders")]
        assert await rig.rows() == 0 and rig.outbox.refused == 1
    await bus.stop()


@pytest.mark.skipif(not PG, reason="QCLI_TEST_POSTGRES is not set")
async def test_a_second_copy_relaying_while_the_first_holds_the_lock_publishes_nothing_each_row_is_published_once():
    import asyncpg

    pools = [await asyncpg.create_pool(PG, min_size=1, max_size=6), await asyncpg.create_pool(PG, min_size=1, max_size=6)]
    prefix = f"T{os.urandom(3).hex()}"
    published: list[str] = []
    gate = asyncio.Event()

    def make(index: int, slow: bool):
        databases = CliDatabases()
        databases.add(CliMigrationRunner("main", CliMigrationDatabaseOptions(postgres_connection(pools[index]), table_prefix=prefix)))

        async def publish(type_, data, audience, options) -> None:
            if slow:
                await gate.wait()
            published.append(f"{index}:{type_}")

        databases.set_event_relay(Relay(publish))
        return databases, databases.outbox("main", relay_ms=3_600_000)

    first_db, first = make(0, True)
    second_db, second = make(1, False)
    try:
        await first.ready()
        await second.ready()
        await pools[0].execute(f'INSERT INTO "{prefix}EventOutbox" ("Id","Type","DataJson","AudienceJson","OptionsJson","CreatedAt") VALUES (\'1\',\'o:one\',\'{{}}\',\'{{}}\',\'{{}}\',\'2026-12-25T10:00:00.000Z\')')
        slow_run = first.relay_once()
        await asyncio.sleep(0.3)
        # the first copy holds the lock inside its publish: the second finds it taken
        assert await second.relay_once() == 0 and published == []
        gate.set()
        assert await slow_run == 1 and published == ["0:o:one"]
        assert await second.relay_once() == 0
    finally:
        first_db.dispose()
        second_db.dispose()
        for table in ("EventOutbox", "MigrationRuns", "Migrations"):
            await pools[0].execute(f'DROP TABLE IF EXISTS "{prefix}{table}"')
        for pool in pools:
            await pool.close()


async def test_a_failed_schema_check_is_tried_again_and_a_failed_cycle_is_logged_the_relay_never_stops_for_good(caplog):
    import logging

    published: list = []

    async def publish(t, d, a, o):
        published.append(t)

    async with Rig(sqlite_open, Relay(publish)) as rig:
        await transaction(rig.connection, lambda db: rig.outbox.enqueue(db, "o:one", {}))
        # the schema check failed once (a blip): the failure is not kept
        failed = asyncio.get_running_loop().create_future()
        failed.set_exception(RuntimeError("database blip"))
        rig.outbox._ready = failed
        with caplog.at_level(logging.WARNING):
            assert await rig.outbox.relay_once() == 1 and published == ["o:one"]
        # the loop logs a failing cycle and goes on
        rig.outbox.stop()
        rig.outbox.relay_ms = 20
        original = rig.outbox._cycle
        calls = {"n": 0}

        async def flaky() -> int:
            calls["n"] += 1
            if calls["n"] == 1:
                raise RuntimeError("cycle failed")
            return await original()

        rig.outbox._cycle = flaky  # type: ignore[method-assign]
        await transaction(rig.connection, lambda db: rig.outbox.enqueue(db, "o:two", {}))
        rig.outbox.start()
        for _ in range(100):
            if "o:two" in published:
                break
            await asyncio.sleep(0.05)
        assert "o:two" in published
        assert any("cycle failed" in r.getMessage() for r in caplog.records)


@pytest.mark.parametrize("open_", OPENERS)
async def test_delay_seconds_is_stored_as_an_absolute_time_a_row_relayed_after_it_goes_out_at_once_one_relayed_before_it_is_scheduled(open_):
    from datetime import datetime, timedelta, timezone

    bus = CliEventBus()
    bus.trust("orders", ["o:soon", "o:late"])
    seen: list = []
    bus.subscribe("o:*", lambda e: seen.append(e))
    await bus.start()
    async with Rig(open_, Relay(lambda t, d, a, o: bus.publish_durable(t, d, a, o))) as rig:
        async def enqueue(db) -> None:
            await rig.outbox.enqueue(db, "o:late", {"n": 1}, None, CliEventPublishOptions(source="orders"), 600)
            await rig.outbox.enqueue(db, "o:soon", {"n": 2}, None, CliEventPublishOptions(source="orders", id="due-id", not_before=(datetime.now(timezone.utc) - timedelta(seconds=5)).strftime("%Y-%m-%dT%H:%M:%S.000Z")))

        await transaction(rig.connection, enqueue)
        assert await rig.outbox.relay_once() == 2 and await rig.rows() == 0
        assert [e.type for e in seen] == ["o:soon"] and seen[0].id == "due-id"
        assert await bus.scheduled_counts() == {"o:late": 1}
        # a relay that ran twice for one row is done, not failed: the same id and time stores one row
        again = CliEventPublishOptions(source="orders", id="twice", not_before=(datetime.now(timezone.utc) + timedelta(seconds=300)).strftime("%Y-%m-%dT%H:%M:%S.000Z"))
        await bus.publish_durable("o:late", {"n": 1}, None, again)
        await bus.publish_durable("o:late", {"n": 1}, None, again)
        assert await bus.scheduled_counts() == {"o:late": 2}
    await bus.stop()


async def _durable_bus_without_a_store() -> CliEventBus:
    bus = CliEventBus()
    bus.trust("orders", ["o:soon", "o:late", "o:now"])
    await bus.start()
    bus._transport.durable = True  # as RabbitMQ without a database for delayed events: no store
    return bus


class BusRelay:
    """What the server wires: publishes through the bus and says whether delays are possible."""

    def __init__(self, bus: CliEventBus) -> None:
        self._bus = bus

    @property
    def delays_supported(self) -> bool:
        return self._bus.scheduled_store is not None

    async def publish(self, type_, data, audience, options) -> None:
        await self._bus.publish_durable(type_, data, audience, options)


@pytest.mark.parametrize("open_", OPENERS)
async def test_a_delayed_row_is_refused_at_enqueue_when_the_transport_has_no_store_or_the_data_is_over_16_kb(open_):
    bus = await _durable_bus_without_a_store()
    async with Rig(open_, BusRelay(bus)) as rig:
        with pytest.raises(ValueError, match="delay_needs_database"):
            await transaction(rig.connection, lambda db: rig.outbox.enqueue(db, "o:late", {}, None, CliEventPublishOptions(source="orders"), 60))
        assert await rig.rows() == 0
        await transaction(rig.connection, lambda db: rig.outbox.enqueue(db, "o:now", {}, None, CliEventPublishOptions(source="orders")))
        assert await rig.rows() == 1
    memory = CliEventBus()
    await memory.start()
    async with Rig(open_, BusRelay(memory)) as rig:
        with pytest.raises(ValueError, match="at most 16 KB"):
            await transaction(rig.connection, lambda db: rig.outbox.enqueue(db, "o:late", {"blob": "x" * 20_000}, None, CliEventPublishOptions(source="orders"), 60))
        await transaction(rig.connection, lambda db: rig.outbox.enqueue(db, "o:late", {"blob": "x" * 20_000}, None, CliEventPublishOptions(source="orders")))
    await bus.stop()
    await memory.stop()


@pytest.mark.parametrize("open_", OPENERS)
async def test_a_delayed_row_the_transport_will_refuse_for_good_does_not_block_the_rows_behind_it(open_):
    bus = await _durable_bus_without_a_store()
    seen: list = []
    bus.subscribe("o:*", lambda e: seen.append(e.type))
    # A row written before the transport lost its store (or by an older copy): enqueue could not know
    async with Rig(open_, Relay(lambda t, d, a, o: bus.publish_durable(t, d, a, o))) as rig:
        async def rows(db) -> None:
            await rig.outbox.enqueue(db, "o:late", {}, None, CliEventPublishOptions(source="orders"), 600)
            await rig.outbox.enqueue(db, "o:now", {}, None, CliEventPublishOptions(source="orders"))

        await transaction(rig.connection, rows)
        for _ in range(3):
            await rig.outbox.relay_once()
        assert seen == ["o:now"] and await rig.rows() == 0 and rig.outbox.refused == 1
    await bus.stop()


@pytest.mark.parametrize("open_", OPENERS)
async def test_a_delayed_row_the_full_store_cannot_take_waits_without_holding_up_the_rows_behind_it_and_goes_out_when_there_is_room(open_):
    from qodalis_cli.services.cli_event_bus import CliEventScheduleError

    published: list = []
    state = {"full": True}

    async def publish(type_, data, audience, options) -> None:
        if type_ == "o:late" and state["full"]:
            raise CliEventScheduleError(429, "too_many_scheduled", "100,000 events are scheduled already")
        published.append(type_)

    async with Rig(open_, Relay(publish)) as rig:
        async def rows(db) -> None:
            for t in ("o:late", "o:a", "o:b"):
                await rig.outbox.enqueue(db, t)

        await transaction(rig.connection, rows)
        assert await rig.outbox.relay_once() == 2
        assert published == ["o:a", "o:b"] and await rig.rows() == 1
        state["full"] = False
        assert await rig.outbox.relay_once() == 0  # still waiting: skipped for a while, not hammered
        for k in list(rig.outbox._deferred):
            rig.outbox._deferred[k] = 0.0
        assert await rig.outbox.relay_once() == 1 and published[-1] == "o:late" and await rig.rows() == 0
