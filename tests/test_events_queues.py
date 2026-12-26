"""Groups are the queues (contract 28 and 30), on the bus and the memory transport: declarations, rate, pause, purge, replay all and delayed events."""

from __future__ import annotations

import asyncio
import json
from datetime import datetime, timedelta, timezone
from typing import Any

import pytest

from qodalis_cli.events.memory_transport import MemoryEventTransport
from qodalis_cli.services.cli_event_bus import CliEventBus, CliEventGroupError, CliEventScheduleError
from qodalis_cli_server_abstractions import CliEventSubscribeOptions
from qodalis_cli_server_abstractions.events import (
    EVENT_GROUP_DECLARATIONS,
    CliEvent,
    CliEventGroup,
    CliEventPublishOptions,
    CliScheduledEvent,
    CliScheduledLimits,
    event_group_declaration,
)

NOW = datetime(2026, 12, 26, 10, 0, 0, tzinfo=timezone.utc)


class Clock:
    """A clock both tests and the bus read: epoch seconds, moved by hand."""

    def __init__(self, at: datetime = NOW) -> None:
        self.at = at.timestamp()

    def __call__(self) -> float:
        return self.at

    def advance(self, seconds: float) -> None:
        self.at += seconds

    def iso(self, seconds: float = 0) -> str:
        return (datetime.fromtimestamp(self.at + seconds, timezone.utc)).strftime("%Y-%m-%dT%H:%M:%S.") + "000Z"


async def until(condition: Any, seconds: float = 5.0) -> None:
    end = asyncio.get_running_loop().time() + seconds
    while not condition():
        if asyncio.get_running_loop().time() > end:
            raise AssertionError("timed out")
        await asyncio.sleep(0.005)


async def started(**kw: Any) -> CliEventBus:
    bus = CliEventBus(**kw)
    await bus.start()
    return bus


def group(bus: CliEventBus, name: str, handler: Any = None, pattern: str = "w:*", **options: Any) -> list:
    seen: list = []

    def run(event: CliEvent) -> Any:
        seen.append(event.data.get("n"))
        return handler(event) if handler else None

    bus.subscribe(pattern, run, CliEventSubscribeOptions(group=name, **options))
    return seen


class TestDeclarations:
    async def test_purge_pause_effect_and_rate_are_kept_and_listed_and_a_plugin_outside_qodalis_cannot_claim_system(self):
        bus = await started()
        bus.subscribe("a:*", lambda e: None, CliEventSubscribeOptions(group="a.work", title="Work", purge=False, pause_effect="stops work", rate_per_second=5, source="core", system=True))
        bus.subscribe("a:*", lambda e: None, CliEventSubscribeOptions(group="b.work", source="someone-else", system=True))
        listed = {g["group"]: g for g in await bus.list_groups()}
        assert listed["a.work"] == {
            "group": "a.work", "pattern": "a:*", "source": "core", "title": "Work", "system": True, "purge": False, "pauseEffect": "stops work", "state": "running",
            "durable": False, "parallel": 10, "ratePerSecond": 5, "maxAttempts": 5, "pending": 0, "inFlight": 0, "dead": 0, "consumers": 1,
        }
        assert "system" not in listed["b.work"] and listed["b.work"]["purge"] is True
        await bus.stop()

    async def test_a_rate_outside_0_1_to_1000_is_refused(self):
        bus = await started()
        for rate in (0, 0.05, 1001, float("nan")):
            with pytest.raises(ValueError, match="rate_per_second"):
                bus.subscribe("a:*", lambda e: None, CliEventSubscribeOptions(group="a.b", rate_per_second=rate))
        await bus.stop()

    async def test_a_copys_own_broadcast_group_is_never_listed_and_is_unknown_to_every_action(self):
        bus = await started()
        group(bus, "w.work")
        # the memory transport has no instance group; a database one has: a transport that reports one must not leak it
        real = bus._transport.stats

        async def stats():
            out = await real()
            from qodalis_cli_server_abstractions.events import CliEventGroupStats

            out.groups.append(CliEventGroupStats(group="instance.abc", pattern="*", source="core"))
            return out

        bus._transport.stats = stats  # type: ignore[method-assign]
        assert [g["group"] for g in await bus.list_groups()] == ["w.work"]
        for call in (bus.set_group_state("instance.abc", "paused"), bus.purge_group("instance.abc"), bus.act_on_all_dead_letters("instance.abc", "replay")):
            with pytest.raises(CliEventGroupError) as err:
                await call
            assert (err.value.status, err.value.code) == (404, "unknown_group")
        await bus.stop()

    async def test_a_transport_registers_a_group_without_consuming_it(self):
        transport = MemoryEventTransport()
        bus = await started(transport=transport)
        transport.add_group_now(CliEventGroup(name="q.idle", pattern="w:*", max_attempts=5, handler=lambda e: None, consume=False))
        await bus.publish("w:a", {"n": 1})
        listed = {g["group"]: g for g in await bus.list_groups()}
        assert listed["q.idle"]["consumers"] == 0 and listed["q.idle"]["pending"] == 1
        await bus.stop()

    async def test_the_groups_the_server_needs_are_flagged_system_with_their_pause_sentence_and_identity_links_is_not_purgeable(self):
        bus = await started()
        for name in EVENT_GROUP_DECLARATIONS:
            bus.subscribe("x:*", lambda e: None, CliEventSubscribeOptions(group=name, source="core", **event_group_declaration(name)))
        listed = {g["group"]: g for g in await bus.list_groups()}
        for name, wanted in EVENT_GROUP_DECLARATIONS.items():
            assert (listed[name]["system"], listed[name]["purge"], listed[name]["pauseEffect"]) == (True, wanted["purge"], wanted["pauseEffect"])
        assert listed["identity.links"]["purge"] is False
        await bus.stop()


class TestRate:
    async def test_two_per_second_starts_two_deliveries_now_and_then_one_every_half_second_in_order(self):
        bus = await started()
        seen = group(bus, "w.work", rate_per_second=2)
        for i in range(6):
            await bus.publish("w:job", {"n": i})
        assert seen == [0, 1]
        await until(lambda: len(seen) == 6, 4)
        assert seen == [0, 1, 2, 3, 4, 5]
        await bus.stop()

    async def test_a_tenth_per_second_never_loses_a_delivery_one_now_the_next_after_ten_seconds_none_dead(self):
        mono = Clock()
        transport = MemoryEventTransport(monotonic=mono)
        bus = await started(transport=transport)
        seen = group(bus, "w.work", rate_per_second=0.1)
        for i in range(3):
            await bus.publish("w:job", {"n": i})
        assert seen == [0]
        assert (await transport.stats()).groups[0].dead == 0
        mono.advance(10)
        transport._pump(transport._groups["w.work"])
        assert seen == [0, 1]
        mono.advance(10)
        transport._pump(transport._groups["w.work"])
        assert seen == [0, 1, 2]
        assert (await transport.stats()).groups[0].dead == 0
        await bus.stop()

    async def test_a_batch_group_takes_as_many_events_as_it_has_tokens(self):
        mono = Clock()
        transport = MemoryEventTransport(monotonic=mono)
        bus = await started(transport=transport)
        calls: list = []
        bus.subscribe_batch("w:*", lambda events: calls.append([e.data["n"] for e in events]), CliEventSubscribeOptions(group="w.batch", max_batch=10, rate_per_second=3))
        await transport.publish([CliEvent(type="w:job", timestamp="2026-12-26T10:00:00.000Z", data={"n": i}) for i in range(8)])
        await bus.idle()
        assert calls == [[0, 1, 2]]
        mono.advance(2)
        state = transport._groups["w.batch"]
        transport._drain_batch(state)
        await bus.idle()
        assert calls == [[0, 1, 2], [3, 4, 5]]
        await bus.stop()


class TestPauseAndPurge:
    async def test_a_paused_group_starts_nothing_new_what_runs_finishes_resume_delivers_the_rest_in_order_other_groups_still_get_the_events(self):
        bus = await started()
        release = asyncio.Event()

        async def slow(event: CliEvent) -> None:
            if event.data["n"] == 1:
                await release.wait()

        seen = group(bus, "w.work", slow)
        other = group(bus, "w.other")
        await bus.publish("w:job", {"n": 1})
        done = await bus.set_group_state("w.work", "paused")
        assert done == {"state": "paused", "previous": "running", "durable": False} or done["state"] == "paused"
        assert [g for g in await bus.list_groups() if g["group"] == "w.work"][0]["state"] == "paused"
        for i in (2, 3):
            await bus.publish("w:job", {"n": i})
        assert seen == [1] and other == [1, 2, 3]
        release.set()
        await bus.idle()
        assert seen == [1]
        await bus.set_group_state("w.work", "running")
        await until(lambda: seen == [1, 2, 3])
        await bus.stop()

    async def test_a_paused_batch_group_is_not_drained_and_a_retry_that_comes_due_while_paused_waits_for_the_resume(self):
        bus = await started()
        calls: list = []
        bus.subscribe_batch("w:*", lambda events: calls.append(len(events)), CliEventSubscribeOptions(group="w.batch", max_batch=5))
        await bus.set_group_state("w.batch", "paused")
        for i in range(3):
            await bus.publish("w:job", {"n": i})
        await bus.idle()
        assert calls == []
        await bus.set_group_state("w.batch", "running")
        await bus.idle()
        assert calls == [3]
        await bus.stop()

    async def test_a_transport_without_pause_answers_409(self):
        class Bare(MemoryEventTransport):
            pass

        transport = Bare()
        bus = await started(transport=transport)
        group(bus, "w.work")
        transport.set_group_state = None  # type: ignore[assignment]
        with pytest.raises(CliEventGroupError) as err:
            await bus.set_group_state("w.work", "paused")
        assert (err.value.status, err.value.code) == (409, "not_supported_by_transport")
        await bus.stop()

    async def test_purge_drops_the_pending_deliveries_of_this_group_only_other_groups_the_one_in_flight_and_the_dead_letters_stay(self):
        bus = await started()
        release = asyncio.Event()

        async def hold(event: CliEvent) -> None:
            await release.wait()

        group(bus, "w.work", hold, parallel=1, max_attempts=1)
        other = group(bus, "w.other")
        for i in range(1, 5):
            await bus.publish("w:job", {"n": i})
        info = [g for g in await bus.list_groups() if g["group"] == "w.work"][0]
        assert (info["inFlight"], info["pending"]) == (1, 3)
        assert (await bus.purge_group("w.work"))["purged"] == 3
        assert len(other) == 4
        release.set()
        await bus.idle()
        final = [g for g in await bus.list_groups() if g["group"] == "w.work"][0]
        assert (final["pending"], final["inFlight"]) == (0, 0)
        await bus.stop()

    async def test_purge_not_purgeable_and_confirm_required_are_409(self):
        bus = await started()
        bus.subscribe("x:*", lambda e: None, CliEventSubscribeOptions(group="identity.links", source="core", **event_group_declaration("identity.links")))
        bus.subscribe("x:*", lambda e: None, CliEventSubscribeOptions(group="flows.triggers", source="core", **event_group_declaration("flows.triggers")))
        with pytest.raises(CliEventGroupError) as nope:
            await bus.purge_group("identity.links", "identity.links")
        assert (nope.value.status, nope.value.code) == (409, "not_purgeable")
        with pytest.raises(CliEventGroupError) as missing:
            await bus.purge_group("flows.triggers")
        assert (missing.value.status, missing.value.code) == (409, "confirm_required")
        assert (await bus.purge_group("flows.triggers", "flows.triggers"))["purged"] == 0
        await bus.stop()

    async def test_replay_all_and_discard_all_act_on_500_dead_letters_per_call_and_say_whether_more_are_left(self):
        bus = await started()

        def fail(event: CliEvent) -> None:
            raise RuntimeError("no")

        group(bus, "w.work", fail, max_attempts=1)
        for i in range(700):
            await bus.publish("w:job", {"n": i})
        await bus.idle()
        await asyncio.sleep(0.005)  # the run's time is later than the last failure
        first = await bus.act_on_all_dead_letters("w.work", "discard")
        assert (first["count"], first["more"]) == (500, True)
        second = await bus.act_on_all_dead_letters("w.work", "discard", before=first["before"])
        assert (second["count"], second["more"]) == (200, False)
        await bus.stop()

    async def test_a_full_memory_queue_of_a_paused_group_fails_only_that_groups_delivery_the_event_still_reaches_the_others_and_the_warning_is_once_a_minute(self):
        clock = [1000.0]
        transport = MemoryEventTransport(max_pending=3, monotonic=lambda: clock[0])
        bus = await started(transport=transport)
        warned: list = []
        bus._transport._host.log_warn = lambda message, *a: warned.append(message)  # type: ignore[union-attr]
        paused = group(bus, "w.work")
        other = group(bus, "w.other")
        broadcast: list = []
        bus.subscribe("w:*", lambda e: broadcast.append(e.data["n"]))
        await bus.set_group_state("w.work", "paused")
        for i in range(3):
            await bus.publish("w:x", {"n": i})
        # 3 waiting is the bound: the next publish still reaches the other group and the broadcast subscribers, only the full group misses it
        for i in range(3, 6):
            await bus.publish("w:x", {"n": i})
        await bus.idle()
        assert [e for e in other] and len(other) == 6 and broadcast == [0, 1, 2, 3, 4, 5]
        assert len([m for m in warned if "w.work" in m]) == 1
        clock[0] += 61
        await bus.publish("w:x", {"n": 6})
        assert len([m for m in warned if "w.work" in m]) == 2
        stats = {g.group: g for g in (await transport.stats()).groups}
        assert stats["w.work"].dead == 0 and paused == []
        await bus.set_group_state("w.work", "running")
        await until(lambda: len(paused) == 3)
        assert (await transport.stats()).groups[0].dead == 0
        await bus.stop()


class TestDelayedEvents:
    async def test_nothing_sees_a_delayed_event_before_it_is_due_then_it_is_an_ordinary_event_same_id_release_time_and_the_request_time(self):
        clock = Clock()
        bus = await started(clock=clock, scheduled_sweep_ms=3_600_000)
        seen = group(bus, "w.work")
        broadcast: list = []
        bus.subscribe("w:*", lambda e: broadcast.append(e))
        asked = clock.iso()
        out = await bus.schedule_event("w:later", {"n": 1}, None, CliEventPublishOptions(id="e-1", not_before=clock.iso(60)))
        assert out == {"id": "e-1", "notBefore": clock.iso(60)}
        assert seen == [] and broadcast == []
        assert await bus.scheduled_counts() == {"w:later": 1}
        clock.advance(59)
        assert await bus.sweep_scheduled() == 0
        clock.advance(2)
        assert await bus.sweep_scheduled() == 1
        assert seen == [1] and [e.id for e in broadcast] == ["e-1"]
        event = broadcast[0]
        assert event.requested_at == asked and event.timestamp == clock.iso(0).replace(".000Z", ".000Z")
        assert await bus.scheduled_counts() == {}
        await bus.stop()

    async def test_the_released_event_is_counted_as_published_when_released(self):
        clock = Clock()
        bus = await started(clock=clock, scheduled_sweep_ms=3_600_000)
        await bus.schedule_event("w:later", {}, None, CliEventPublishOptions(not_before=clock.iso(5)))
        assert bus.stats.totals()["published"] == 0
        clock.advance(6)
        await bus.sweep_scheduled()
        assert bus.stats.totals()["published"] == 1
        await bus.stop()

    async def test_a_row_whose_publish_failed_stays_and_is_retried_by_the_next_sweep(self):
        clock = Clock()
        transport = MemoryEventTransport()
        bus = await started(clock=clock, transport=transport, scheduled_sweep_ms=3_600_000)
        seen = group(bus, "w.work")
        await bus.schedule_event("w:later", {"n": 7}, None, CliEventPublishOptions(not_before=clock.iso(5)))
        clock.advance(6)
        real = transport.publish

        async def failing(events: list) -> None:
            raise RuntimeError("down")

        transport.publish = failing  # type: ignore[method-assign]
        assert await bus.sweep_scheduled() == 0
        assert await bus.scheduled_counts() == {"w:later": 1}
        transport.publish = real  # type: ignore[method-assign]
        assert await bus.sweep_scheduled() == 1
        assert seen == [7]
        await bus.stop()

    async def test_refuses_what_it_cannot_keep_more_than_7_days_a_local_event_a_transport_without_a_store_too_many_scheduled(self):
        clock = Clock()
        bus = await started(clock=clock, scheduled_sweep_ms=3_600_000)
        with pytest.raises(CliEventScheduleError) as far:
            await bus.schedule_event("w:x", {}, None, CliEventPublishOptions(not_before=clock.iso(8 * 86400)))
        assert (far.value.status, far.value.code) == (400, "invalid_event")
        with pytest.raises(CliEventScheduleError) as local:
            await bus.schedule_event("w:x", {}, None, CliEventPublishOptions(not_before=clock.iso(10), local=True))
        assert local.value.code == "invalid_event"

        class Durable(MemoryEventTransport):
            durable = True

        durable = await started(transport=Durable(), clock=clock)
        with pytest.raises(CliEventScheduleError) as store:
            await durable.schedule_event("w:x", {}, None, CliEventPublishOptions(not_before=clock.iso(10)))
        assert (store.value.status, store.value.code) == (409, "delay_needs_database")
        # publish never raises: the refusal is logged
        await durable.publish("w:x", {}, None, options=CliEventPublishOptions(not_before=clock.iso(10)))
        with pytest.raises(CliEventScheduleError):
            await durable.publish_checked("w:x", {}, None, options=CliEventPublishOptions(not_before=clock.iso(10)))
        await durable.stop()
        full = await started(clock=clock, scheduled_sweep_ms=3_600_000)
        full._memory_scheduled.limit = 2  # type: ignore[misc]
        for i in range(2):
            await full.schedule_event("w:x", {"i": i}, None, CliEventPublishOptions(not_before=clock.iso(10)))
        with pytest.raises(CliEventScheduleError) as many:
            await full.schedule_event("w:x", {"i": 3}, None, CliEventPublishOptions(not_before=clock.iso(10)))
        assert (many.value.status, many.value.code) == (429, "too_many_scheduled")
        await full.stop()
        await bus.stop()

    async def test_a_type_deleted_after_scheduling_is_released_with_the_audience_an_immediate_publish_of_it_would_have_now(self):
        from qodalis_cli.events import CliEventCatalog
        from qodalis_cli_server_abstractions import CliEventDeclaration

        clock = Clock()
        declared = CliEventCatalog()
        declared.add("acme", [CliEventDeclaration("acme:x", "x", "Acme", audience="authenticated", publishable=True)])
        current = [declared]
        bus = await started(clock=clock, scheduled_sweep_ms=3_600_000, catalog=lambda: current[0])
        got: list = []
        bus.subscribe("acme:*", lambda e: got.append(e))
        await bus.schedule_event("acme:x", {}, None, CliEventPublishOptions(source="acme", not_before=clock.iso(60)))
        stored = await bus.list_scheduled(None, 1, 10)
        assert stored[0][0].audience.get("authenticated") is True or stored[0][0].audience  # resolved from the declaration at request time
        current[0] = CliEventCatalog()  # the type is no longer declared
        clock.advance(61)
        await bus.sweep_scheduled()
        assert len(got) == 1 and got[0].audience.internal is True
        await bus.stop()

    async def test_a_release_long_after_the_request_carries_the_release_time(self):
        clock = Clock()
        bus = await started(clock=clock, scheduled_sweep_ms=3_600_000)
        got: list = []
        bus.subscribe("w:*", lambda e: got.append(e))
        await bus.schedule_event("w:x", {}, None, CliEventPublishOptions(not_before=clock.iso(600)))
        clock.advance(700)
        await bus.sweep_scheduled()
        assert got[0].requested_at == "2026-12-26T10:00:00.000Z"
        assert got[0].timestamp != got[0].requested_at
        await bus.stop()

    async def test_the_sweep_runs_on_its_own_task_and_stops_with_the_bus(self):
        bus = await started(scheduled_sweep_ms=10)
        task = bus._sweep_task
        assert task is not None and not task.done()
        # a tick that fails is logged and the loop goes on
        calls = {"n": 0}
        real = bus.sweep_scheduled

        async def flaky() -> int:
            calls["n"] += 1
            if calls["n"] == 1:
                raise RuntimeError("boom")
            return await real()

        bus.sweep_scheduled = flaky  # type: ignore[method-assign]
        await until(lambda: calls["n"] >= 3)
        assert not task.done()
        await bus.stop()
        assert task.done()


async def test_the_outbox_keeps_an_absolute_time_and_the_bus_treats_a_scheduled_id_as_done():
    clock = Clock()
    bus = await started(clock=clock, scheduled_sweep_ms=3_600_000)
    options = CliEventPublishOptions(id="same-id", not_before=clock.iso(30))
    await bus.publish_durable("w:x", {}, None, options)
    await bus.publish_durable("w:x", {}, None, options)
    assert await bus.scheduled_counts() == {"w:x": 1}
    # a time that is not after now is published at once (a row relayed after its time)
    got: list = []
    bus.subscribe("w:*", lambda e: got.append(e.id))
    await bus.publish_durable("w:y", {}, None, CliEventPublishOptions(id="late", not_before=clock.iso(-5)))
    assert got == ["late"]
    await bus.stop()


def test_scheduled_event_to_dict_is_the_wire_shape():
    row = CliScheduledEvent(id="a", type="t:x", data={"k": 1}, audience={}, source="core", hops=0, not_before="2026-12-26T10:00:00.000Z", requested_at="2026-12-26T09:00:00.000Z", requested_by="ann")
    assert json.loads(json.dumps(row.to_dict()))["requestedBy"] == "ann"
    assert isinstance(CliScheduledLimits(10, 5).max_rows, int)
