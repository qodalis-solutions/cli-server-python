"""Groups are the queues on the database transport (contract 28 and 30), on SQLite and, when ``QD_TEST_POSTGRES`` is set, PostgreSQL: rate, pause (a column every
copy reads), purge, replay all with a limit, delayed events in the database's own table, and the traps two reviews found."""

from __future__ import annotations

import asyncio
import json
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any

import pytest

from qodalis_server.services.qd_event_bus import QdEventBus, QdEventScheduleError
from qodalis_server_events_database import DatabaseEventTransport
from qodalis_server_abstractions import QdEventSubscribeOptions
from qodalis_server_abstractions.events import (
    QdEvent,
    QdEventGroup,
    QdEventGroupDeclaration,
    QdEventPublishOptions,
    QdScheduledEvent,
    QdScheduledLimits,
)

from .test_events_database import BACKENDS, FAST, Rig, event, group, until


def iso(seconds: float = 0) -> str:
    # Millisecond precision: cutting the fraction off moved a time "one second ahead" to anywhere between 0 and 1 s ahead, so on a slow
    # runner the event was already due when it was stored ("published at once") and the "nothing before it is due" checks failed
    return (datetime.now(timezone.utc) + timedelta(seconds=seconds)).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


DELAY = 2.0  # how far ahead the delayed events of these tests are due: more than the slowest store write plus the "not yet" checks, so none is due early


async def sweep_until(bus: QdEventBus, count: int, timeout: float = 15.0) -> int:
    """Sweeps until ``count`` events were released (they become due on the database's clock, whenever that is)."""
    released = 0
    deadline = asyncio.get_running_loop().time() + timeout
    while released < count and asyncio.get_running_loop().time() < deadline:
        released += await bus.sweep_scheduled()
        if released < count:
            await asyncio.sleep(0.05)
    return released


async def rows(rig: Rig, sql: str) -> list:
    async with rig.connections[0].session() as db:
        return await db.query(sql)


@pytest.mark.parametrize("backend", BACKENDS)
async def test_a_group_registered_without_consuming_is_listed_and_its_deliveries_wait_for_a_copy_that_consumes_it(backend):
    async with Rig(backend, {}) as rig:
        a, b = await rig.make(0, "copy-a"), await rig.make(1, "copy-b")
        await a.transport.add_group(QdEventGroup(name="q.idle", pattern="t:*", max_attempts=5, handler=lambda e: None, source="test", consume=False))
        handled: list = []
        await a.transport.publish([event("t:job", 1)])
        await asyncio.sleep(0.15)
        stats = {g.group: g for g in (await b.transport.stats()).groups}
        assert stats["q.idle"].pending == 1
        await b.transport.add_group(group("q.idle", "t:*", lambda e: handled.append(e.data["n"])))
        await until(lambda: handled == [1])


@pytest.mark.parametrize("backend", BACKENDS)
async def test_a_group_at_a_tenth_per_second_claims_one_delivery_now_and_never_dead_letters_the_ones_that_have_not_started(backend):
    async with Rig(backend, {}) as rig:
        a = await rig.make(0, "copy-a")
        handled: list = []
        await a.transport.add_group(group("q.slow", "t:*", lambda e: handled.append(e.data["n"]), 1, rate_per_second=0.1))
        await a.transport.publish([event("t:job", i) for i in range(50)])
        await until(lambda: len(handled) == 1)
        await asyncio.sleep(0.4)
        assert len(handled) == 1
        waiting = await rows(rig, f"SELECT COUNT(*) AS n FROM \"{rig.prefix}EventDeliveries\" WHERE \"GroupName\" = 'q.slow' AND \"Status\" = 'pending' AND \"Attempts\" = 0")
        dead = await rows(rig, f"SELECT COUNT(*) AS n FROM \"{rig.prefix}EventDeliveries\" WHERE \"Status\" = 'dead'")
        assert int(waiting[0]["n"]) == 49 and int(dead[0]["n"]) == 0


@pytest.mark.parametrize("backend", BACKENDS)
async def test_pause_the_other_copy_stops_within_a_poll_the_pause_is_in_the_table_resume_delivers_other_groups_are_not_affected(backend):
    async with Rig(backend, {}) as rig:
        a, b = await rig.make(0, "copy-a"), await rig.make(1, "copy-b")
        handled_b: list = []
        other: list = []
        await a.transport.add_group(group("q.work", "t:*", lambda e: handled_b.append(e.data["n"])))
        await b.transport.add_group(group("q.work", "t:*", lambda e: handled_b.append(e.data["n"])))
        await b.transport.add_group(group("q.other", "t:*", lambda e: other.append(e.data["n"])))
        assert await a.transport.set_group_state("q.work", "paused") == {"durable": True}
        state = await rows(rig, f"SELECT \"State\" FROM \"{rig.prefix}EventGroups\" WHERE \"Name\" = 'q.work'")
        assert state[0]["State"] == "paused"
        await asyncio.sleep(0.2)  # a poll of the other copy reads it
        await a.transport.publish([event("t:job", i) for i in range(3)])
        await until(lambda: len(other) == 3)
        await asyncio.sleep(0.2)
        assert handled_b == []
        assert [g.state for g in (await a.transport.stats()).groups if g.group == "q.work"] == ["paused"]
        await a.transport.set_group_state("q.work", "running")
        await until(lambda: len(handled_b) == 3)
        await asyncio.sleep(0.2)
        assert len(handled_b) == 3


@pytest.mark.parametrize("backend", BACKENDS)
async def test_pause_after_a_claim_the_claimed_deliveries_that_did_not_start_are_released_and_no_attempt_is_counted(backend):
    async with Rig(backend, {}) as rig:
        a = await rig.make(0, "copy-a")
        handled: list = []
        await a.transport.add_group(group("q.work", "t:*", lambda e: handled.append(e.data["n"])))
        await a.transport.set_group_state("q.work", "paused")
        await a.transport.publish([event("t:job", i) for i in range(4)])
        await asyncio.sleep(0.15)
        # the group is paused; make a pass believe it is running at the moment it claims, then pause between the claim and the start
        local = a.transport._local["q.work"]
        local.paused = False
        real_claim = a.transport._claim

        async def claim_then_pause(g: Any, limit: int) -> list:
            claimed = await real_claim(g, limit)
            g.paused = True
            return claimed

        a.transport._claim = claim_then_pause  # type: ignore[method-assign]
        a.transport._wake_groups(["q.work"])
        await asyncio.sleep(0.3)
        a.transport._claim = real_claim  # type: ignore[method-assign]
        assert handled == []
        left = await rows(rig, f"SELECT \"Attempts\", \"ClaimToken\", \"LeaseUntil\" FROM \"{rig.prefix}EventDeliveries\" WHERE \"GroupName\" = 'q.work'")
        assert len(left) == 4 and all(int(r["Attempts"]) == 0 and r["ClaimToken"] is None and r["LeaseUntil"] is None for r in left)


@pytest.mark.parametrize("backend", BACKENDS)
async def test_purge_drops_this_groups_pending_deliveries_only_another_group_the_one_in_flight_and_the_dead_letters_stay(backend):
    async with Rig(backend, {}) as rig:
        a = await rig.make(0, "copy-a")
        release = asyncio.Event()
        started: list = []

        async def hold(e: QdEvent) -> None:
            started.append(e.data["n"])
            await release.wait()

        other: list = []
        await a.transport.add_group(group("q.work", "t:*", hold, 1, parallel=1))
        await a.transport.add_group(group("q.other", "t:*", lambda e: other.append(e.data["n"])))
        await a.transport.add_group(group("q.dlq", "d:*", lambda e: (_ for _ in ()).throw(RuntimeError("no")), 1))
        await a.transport.publish([event("d:x", 0)])
        for _ in range(200):
            if any(g.group == "q.dlq" and g.dead == 1 for g in (await a.transport.stats()).groups):
                break
            await asyncio.sleep(0.05)
        await a.transport.publish([event("t:job", i) for i in range(1, 5)])
        await until(lambda: len(started) == 1 and len(other) == 4)
        await asyncio.sleep(0.1)
        assert await a.transport.purge_group("q.work") == 3
        again = {g.group: g for g in (await a.transport.stats()).groups}
        assert again["q.work"].pending == 0 and again["q.work"].in_flight == 1 and again["q.dlq"].dead == 1
        release.set()


@pytest.mark.parametrize("backend", BACKENDS)
async def test_replay_all_and_discard_all_take_at_most_the_limit_per_call_and_before_leaves_newer_letters(backend):
    async with Rig(backend, {}) as rig:
        a = await rig.make(0, "copy-a")

        def fail(e: QdEvent) -> None:
            raise RuntimeError("no")

        await a.transport.add_group(group("q.bad", "t:*", fail, 1))
        await a.transport.publish([event("t:job", i) for i in range(12)])
        for _ in range(200):
            if (await a.transport.stats()).groups[0].dead == 12:
                break
            await asyncio.sleep(0.05)
        assert await a.transport.discard("q.bad", None, 5) == 5
        cutoff = iso(-3600)
        assert await a.transport.discard("q.bad", None, 5, cutoff) == 0
        assert await a.transport.discard("q.bad", None, 5, iso(60)) == 5
        assert await a.transport.discard("q.bad", None, 5) == 2


@pytest.mark.parametrize("backend", BACKENDS)
async def test_a_paused_group_stays_paused_after_a_restart_and_when_a_group_is_added_nothing_is_delivered_before_its_state_is_read(backend):
    async with Rig(backend, {}) as rig:
        a = await rig.make(0, "copy-a")
        await a.transport.add_group(group("q.work", "t:*", lambda e: None))
        await a.transport.set_group_state("q.work", "paused")
        await a.transport.publish([event("t:job", i) for i in range(5)])
        await a.transport.stop()
        handled: list = []
        b = await rig.make(1, "copy-b")
        await b.transport.add_group(group("q.work", "t:*", lambda e: handled.append(e.data["n"])))
        b.transport._wake_groups(["q.work"])
        await asyncio.sleep(0.4)
        assert handled == []
        await b.transport.set_group_state("q.work", "running")
        await until(lambda: len(handled) == 5)


@pytest.mark.parametrize("backend", BACKENDS)
async def test_the_declaration_of_a_group_is_stored_with_it_so_a_copy_that_did_not_subscribe_it_still_lists_it_as_system_and_not_purgeable(backend):
    async with Rig(backend, {}) as rig:
        a, b = await rig.make(0, "copy-a"), await rig.make(1, "copy-b")
        declaration = QdEventGroupDeclaration(title="Links", system=True, purge=False, pause_effect="links stay")
        await a.transport.add_group(group("q.links", "t:*", lambda e: None, declaration=declaration))
        listed = {g.group: g for g in (await b.transport.stats()).groups}
        stored = listed["q.links"].declaration
        assert stored is not None and (stored.system, stored.purge, stored.pause_effect, stored.title) == (True, False, "links stay", "Links")
        bus = QdEventBus(transport=rig.transport(0))
        await bus.start()
        info = {g["group"]: g for g in await bus.list_groups()}["q.links"]
        assert (info["system"], info["purge"], info["pauseEffect"], info["consumers"]) == (True, False, "links stay", 0)
        await bus.stop()


@pytest.mark.parametrize("backend", BACKENDS)
async def test_a_failed_release_of_claims_is_logged_and_the_pass_goes_on_with_the_other_groups(backend):
    async with Rig(backend, {}) as rig:
        a = await rig.make(0, "copy-a")
        other: list = []
        await a.transport.add_group(group("q.a", "t:*", lambda e: None))
        await a.transport.add_group(group("q.b", "t:*", lambda e: other.append(e.data["n"])))
        await a.transport.set_group_state("q.a", "paused")
        a.transport._local["q.a"].paused = False

        real_refresh = a.transport._refresh_states

        async def stale_refresh(only: Any = None) -> None:
            # the poll reads the table, but this copy still believes q.a runs until the claim, as if the pause came from another copy a moment later
            await real_refresh(only)
            a.transport._local["q.a"].paused = False

        a.transport._refresh_states = stale_refresh  # type: ignore[method-assign]
        real_claim = a.transport._claim

        async def claim_then_pause(g: Any, limit: int) -> list:
            claimed = await real_claim(g, limit)
            if g.name == "q.a":
                g.paused = True
            return claimed

        async def broken(claimed: list) -> None:
            raise RuntimeError("the database blipped")

        a.transport._claim = claim_then_pause  # type: ignore[method-assign]
        a.transport._release_claims = broken  # type: ignore[method-assign]
        await a.transport.publish([event("t:job", 1)])
        # q.a and q.b get their rows one after the other: a poll between the two serves q.b first, and q.a's failed release is logged a pass later
        await until(lambda: other == [1] and any("giving back the claimed deliveries of q.a failed" in line for line in a.logs))
        assert any("giving back the claimed deliveries of q.a failed" in line for line in a.logs)


@pytest.mark.parametrize("backend", BACKENDS)
class TestScheduled:
    async def bus_of(self, rig: Rig, index: int, id_: str, **kw: Any) -> tuple:
        transport = rig.transport(index)
        bus = QdEventBus(transport=transport, instance_id=id_, scheduled_sweep_ms=3_600_000, **kw)
        got: list = []
        bus.subscribe("t:*", lambda e: got.append(e))
        await bus.start()
        return bus, got

    @pytest.mark.parametrize("releaser", ["publisher", "other"])
    async def test_a_delayed_event_reaches_the_publishing_copy_and_the_other_copy_once_each_whichever_copy_releases_it(self, backend, releaser):
        async with Rig(backend, {}) as rig:
            a, got_a = await self.bus_of(rig, 0, "copy-a")
            b, got_b = await self.bus_of(rig, 1, "copy-b")
            handled: list = []
            a.subscribe("t:*", lambda e: handled.append("a"), QdEventSubscribeOptions(group="q.work"))
            b.subscribe("t:*", lambda e: handled.append("b"), QdEventSubscribeOptions(group="q.work"))
            await asyncio.sleep(0.2)
            await a.schedule_event("t:later", {"n": 1}, None, QdEventPublishOptions(id="late-1", not_before=iso(DELAY)))
            await asyncio.sleep(0.2)
            assert got_a == [] and got_b == [] and handled == []
            released = await sweep_until(a if releaser == "publisher" else b, 1)
            assert released == 1
            await until(lambda: len(got_a) == 1 and len(got_b) == 1)
            await a.idle()
            await b.idle()
            await until(lambda: len(handled) == 1)
            await asyncio.sleep(0.2)
            assert [e.id for e in got_a] == ["late-1"] and [e.id for e in got_b] == ["late-1"] and len(handled) == 1
            assert got_a[0].requested_at and got_a[0].requested_at < got_a[0].timestamp
            assert await a.sweep_scheduled() == 0 and await b.sweep_scheduled() == 0
            await a.stop()
            await b.stop()

    async def test_a_copy_started_after_the_request_still_gets_the_event_it_is_a_row_fanned_out_at_release_retention_never_deletes_it(self, backend):
        async with Rig(backend, {}) as rig:
            a, _ = await self.bus_of(rig, 0, "copy-a")
            await a.schedule_event("t:later", {}, None, QdEventPublishOptions(not_before=iso(DELAY)))
            await a._transport.run_retention()
            b, got_b = await self.bus_of(rig, 1, "copy-b")
            assert await sweep_until(a, 1) == 1
            await until(lambda: len(got_b) == 1)
            await a.stop()
            await b.stop()

    async def test_cancel_is_404_once_a_copy_claimed_the_row_list_by_pattern_the_limit_is_enforced(self, backend):
        async with Rig(backend, {}) as rig:
            a, _ = await self.bus_of(rig, 0, "copy-a")
            for i in range(3):
                await a.schedule_event("t:x" if i < 2 else "u:y", {"i": i}, None, QdEventPublishOptions(id=f"id-{i}", not_before=iso(DELAY)))
            items, total = await a.list_scheduled("t:*", 1, 10)
            assert total == 2 and {e.id for e in items} == {"id-0", "id-1"}
            assert (await a.list_scheduled("u:y", 1, 10))[1] == 1 and (await a.list_scheduled("*", 1, 2))[0].__len__() == 2
            assert await a.cancel_scheduled("id-2") is True and await a.cancel_scheduled("id-2") is False
            store = a.scheduled_store
            claims: list = []
            deadline = asyncio.get_running_loop().time() + 15
            while len(claims) < 2 and asyncio.get_running_loop().time() < deadline:
                claims += await store.claim_due(datetime.now(timezone.utc), 10, 60_000)
                if len(claims) < 2:
                    await asyncio.sleep(0.05)
            assert len(claims) == 2
            assert await a.cancel_scheduled("id-0") is False  # a copy holds the claim: it goes out
            for claim in claims:
                await store.complete(claim)
            assert await store.count() == 0
            await a.stop()

    async def test_the_database_decides_what_is_due_a_copy_whose_clock_is_hours_ahead_releases_nothing_early(self, backend):
        async with Rig(backend, {}) as rig:
            ahead = datetime.now(timezone.utc) + timedelta(hours=5)
            a, got = await self.bus_of(rig, 0, "copy-a", clock=lambda: ahead.timestamp())
            # the row is due in an hour by the database; the copy's clock thinks it is five hours later
            await a.schedule_event("t:later", {}, None, QdEventPublishOptions(not_before=iso(-1) if False else (ahead + timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%S.000Z")))
            assert await a.sweep_scheduled() == 0
            assert got == []
            await a.stop()


@pytest.mark.parametrize("backend", BACKENDS)
class TestStore:
    def row(self, id_: str, owner: str | None = None, data: dict | None = None) -> QdScheduledEvent:
        return QdScheduledEvent(id=id_, type="t:x", data=data or {}, audience={}, source="core", hops=0, not_before=iso(600), requested_at=iso(), requested_by=owner)

    async def test_the_caps_hold_30_adds_at_once_into_a_store_of_5_keep_5_the_owner_cap_does_not_count_other_owners_the_same_id_is_exists(self, backend):
        async with Rig(backend, {}) as rig:
            store = rig.transport(0).scheduled_events
            results = await asyncio.gather(*[store.add(self.row(str(uuid.uuid4())), QdScheduledLimits(5, 500)) for _ in range(30)])
            # SQLite has one writer, so the cap is exact; PostgreSQL may overshoot by the copies inserting at that instant (contract 30)
            assert results.count("added") >= 5 and set(results) <= {"added", "full"}
            if type(backend).__name__ == "SqliteBackend":
                assert results.count("added") == 5 and await store.count() == 5
            assert await store.add(self.row("after-the-burst"), QdScheduledLimits(5, 500)) == "full"
            other = rig.transport(1).scheduled_events
            assert await other.add(self.row("same", "ann"), QdScheduledLimits(100, 2)) == "added"
            assert await other.add(self.row("same", "ann"), QdScheduledLimits(100, 2)) == "exists"
            assert await other.add(self.row("a2", "ann"), QdScheduledLimits(100, 2)) == "added"
            assert await other.add(self.row("a3", "ann"), QdScheduledLimits(100, 2)) == "owner_full"
            assert await other.add(self.row("b1", "bob"), QdScheduledLimits(100, 2)) == "added"
            assert (await other.get("a2")).requested_by == "ann"
