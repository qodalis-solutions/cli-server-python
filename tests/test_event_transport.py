"""The bus over a transport (contract 4): groups, retries, dead letters, local events, held events, history."""

from __future__ import annotations

import asyncio
import json
from datetime import datetime, timezone
from typing import Any

import pytest

from qodalis_cli import CliServerOptions, create_cli_server
from qodalis_cli.events import CliEventCatalog
from qodalis_cli.events.memory_transport import MAX_HELD_EVENTS as MEMORY_HELD, MemoryEventTransport
from qodalis_cli.services.cli_event_bus import EVENT_HISTORY_SIZE, MAX_HELD_EVENTS, CliEventBus
from qodalis_cli_server_abstractions import CliEvent, CliEventAudience, CliEventDeclaration, CliEventPublishOptions, CliEventSubscribeOptions
from qodalis_cli_server_abstractions.events import CliEventGroup, CliEventTransportHost, CliEventTransportStats, event_retry_delay


async def wait_for(cond, seconds: float = 2.0) -> None:
    loop = asyncio.get_running_loop()
    end = loop.time() + seconds
    while not cond():
        if loop.time() > end:
            raise AssertionError("timeout")
        await asyncio.sleep(0.005)


def bus_with(transport: Any = None, **extra: Any) -> CliEventBus:
    catalog = CliEventCatalog()
    catalog.add("core", [
        CliEventDeclaration("a:one", "x", "T", audience="authenticated"),
        CliEventDeclaration("a:two", "x", "T", audience="authenticated"),
        CliEventDeclaration("a:local", "x", "T", audience="authenticated", local=True),
    ])
    return CliEventBus(catalog=lambda: catalog, transport=transport, **extra)


def options(group: str, **kw: Any) -> CliEventSubscribeOptions:
    return CliEventSubscribeOptions(group=group, **kw)


def test_retry_delays_are_fixed():
    assert [event_retry_delay(n) for n in [1, 2, 3, 4, 5, 6, 9]] == [5000, 30000, 180000, 1080000, 1080000, 1080000, 1080000]


class TestGroups:
    async def test_one_handler_of_the_group_gets_each_event_broadcast_subscribers_all_and_publish_resolves_after_the_first_delivery(self):
        bus = bus_with()
        seen: list[str] = []
        bus.subscribe("a:*", lambda e: seen.append("broadcast"))
        bus.subscribe("a:*", lambda e: seen.append("group"), options("test.group"))
        await bus.publish("a:one")
        assert seen == ["broadcast", "group"]
        stats = await bus.transport_stats()
        assert (stats.name, stats.durable) == ("memory", False)
        g = stats.groups[0]
        assert (g.group, g.pattern, g.pending, g.in_flight, g.dead) == ("test.group", "a:*", 0, 0, 0) and g.last_delivered_at

    def test_a_group_name_is_plugin_dot_purpose_and_a_second_subscription_of_one_name_raises(self):
        bus = bus_with()
        with pytest.raises(ValueError, match="invalid event group"):
            bus.subscribe("a:*", lambda e: None, options("nodot"))
        with pytest.raises(ValueError, match="invalid event group"):
            bus.subscribe("a:*", lambda e: None, options("Bad.Name"))
        with pytest.raises(ValueError, match="max_attempts"):
            bus.subscribe("a:*", lambda e: None, options("test.one", max_attempts=11))
        bus.subscribe("a:*", lambda e: None, options("test.two"))
        with pytest.raises(ValueError, match="already subscribed"):
            bus.subscribe("a:one", lambda e: None, options("test.two"))

    async def test_a_failing_handler_is_delivered_again_with_the_same_event_id_until_it_succeeds(self):
        bus = bus_with(MemoryEventTransport(retry_delay=lambda n: 10))
        await bus.start()
        ids: list[str] = []

        def handler(e: CliEvent) -> None:
            ids.append(e.id)
            if len(ids) < 3:
                raise RuntimeError("not yet")

        bus.subscribe("a:one", handler, options("test.retry"))
        await bus.publish("a:one")
        await wait_for(lambda: len(ids) == 3)
        assert len(set(ids)) == 1
        await asyncio.sleep(0.02)
        g = (await bus.transport_stats()).groups[0]
        assert (g.pending, g.dead) == (0, 0)

    async def test_after_max_attempts_the_event_is_a_dead_letter_replay_delivers_it_again_discard_removes(self):
        bus = bus_with(MemoryEventTransport(retry_delay=lambda n: 5))
        await bus.start()
        state = {"fail": True}
        calls: list[str] = []

        def handler(e: CliEvent) -> None:
            calls.append(e.id)
            if state["fail"]:
                raise RuntimeError("x" * 3000)

        bus.subscribe("a:one", handler, options("test.dead", max_attempts=3))
        await bus.publish("a:one")
        await wait_for(lambda: len(calls) == 3)
        await asyncio.sleep(0.02)
        letters, total = await bus.dead_letters("test.dead", 1, 10)
        assert total == 1
        assert (letters[0].id, letters[0].group, letters[0].attempts, len(letters[0].error), letters[0].event.type) == (calls[0], "test.dead", 3, 2000, "a:one")
        assert (await bus.transport_stats()).groups[0].dead == 1
        state["fail"] = False
        assert await bus.replay("test.dead") == 1
        await wait_for(lambda: len(calls) == 4)
        assert (await bus.dead_letters("test.dead", 1, 10))[1] == 0
        state["fail"] = True
        await bus.publish("a:one")
        await asyncio.sleep(0.06)
        assert await bus.discard("test.dead") == 1
        assert (await bus.dead_letters("test.dead", 1, 10))[1] == 0

    async def test_a_handler_over_the_time_limit_is_a_failed_delivery(self):
        bus = bus_with(MemoryEventTransport(retry_delay=lambda n: 5, handler_timeout_ms=20))
        await bus.start()
        calls = [0]

        async def handler(e: CliEvent) -> None:
            calls[0] += 1
            if calls[0] == 1:
                await asyncio.sleep(0.2)

        bus.subscribe("a:one", handler, options("test.slow"))
        await bus.publish("a:one")
        await wait_for(lambda: calls[0] == 2)

    async def test_unsubscribing_a_group_stops_this_copy_consuming_its_pending_events_stay_and_continue_after_a_new_subscription(self):
        bus = bus_with(MemoryEventTransport(retry_delay=lambda n: 20))
        await bus.start()
        calls = [0]

        def first(e: CliEvent) -> None:
            calls[0] += 1
            if calls[0] == 1:
                raise RuntimeError("first fails")

        off = bus.subscribe("a:one", first, options("test.pause"))
        await bus.publish("a:one")
        off()
        await asyncio.sleep(0.08)
        assert calls[0] == 1
        assert (await bus.transport_stats()).groups[0].pending == 1
        bus.subscribe("a:one", lambda e: calls.__setitem__(0, calls[0] + 1), options("test.pause"))
        await wait_for(lambda: calls[0] == 2, 3)


async def test_publish_awaits_the_broadcast_subscribers_in_order_then_starts_each_group_without_waiting_for_it_and_idle_waits_for_the_groups():
    bus = bus_with()
    order: list[str] = []

    async def first(e: CliEvent) -> None:
        await asyncio.sleep(0.01)
        order.append("broadcast-1")

    async def slow_group(e: CliEvent) -> None:
        await asyncio.sleep(0.03)
        order.append("group-async")

    bus.subscribe("a:*", first)
    bus.subscribe("a:*", lambda e: order.append("broadcast-2"))
    bus.subscribe("a:*", lambda e: order.append("group-sync"), options("test.sync"))
    bus.subscribe("a:*", slow_group, options("test.async"))
    await bus.publish("a:one")
    # the sync group has finished, the async one has started
    assert order == ["broadcast-1", "broadcast-2", "group-sync"]
    await bus.idle()
    assert order == ["broadcast-1", "broadcast-2", "group-sync", "group-async"]


class FakeTransport:
    """A transport that records what it is given and can be told to refuse."""

    name = "fake"
    durable = True

    def __init__(self) -> None:
        self.published: list[list[CliEvent]] = []
        self.groups: list[CliEventGroup] = []
        self.host: CliEventTransportHost | None = None
        self.refuse = False
        self.started = False

    async def start(self, host: CliEventTransportHost) -> None:
        self.host, self.started = host, True

    async def stop(self) -> None:
        self.started = False

    async def publish(self, events: list) -> None:
        if self.refuse:
            raise RuntimeError("broker down")
        self.published.append(events)

    async def add_group(self, group: CliEventGroup) -> None:
        self.groups.append(group)

    async def remove_group(self, name: str) -> None:
        self.groups = [g for g in self.groups if g.name != name]

    async def stats(self) -> CliEventTransportStats:
        return CliEventTransportStats(name=self.name, durable=True, groups=[])

    async def dead_letters(self, group: str, page: int, size: int) -> tuple:
        return [], 0

    async def replay(self, group: str, ids: Any = None) -> int:
        return 0

    async def discard(self, group: str, ids: Any = None) -> int:
        return 0


async def test_parallel_is_1_to_100_default_10_and_reaches_the_transport_with_the_group():
    transport = FakeTransport()
    bus = bus_with(transport)
    await bus.start()
    with pytest.raises(ValueError, match="parallel is 1 to 100"):
        bus.subscribe("a:*", lambda e: None, options("x.zero", parallel=0))
    with pytest.raises(ValueError, match="parallel is 1 to 100"):
        bus.subscribe("a:*", lambda e: None, options("x.big", parallel=101))
    bus.subscribe("a:*", lambda e: None, options("x.default"))
    bus.subscribe("a:*", lambda e: None, options("x.wide", parallel=100))
    await asyncio.sleep(0.01)
    assert [(g.name, g.parallel) for g in transport.groups] == [("x.default", 10), ("x.wide", 100)]


class TestLocalEventsAndHistory:
    async def test_a_local_event_declared_or_by_option_reaches_this_copys_broadcast_subscribers_and_no_group(self):
        bus = bus_with()
        broadcast: list[str] = []
        group: list[str] = []
        bus.subscribe("a:*", lambda e: broadcast.append(e.type))
        bus.subscribe("a:*", lambda e: group.append(e.type), options("test.local"))
        await bus.publish("a:local")
        await bus.publish("a:two", {}, None, options=CliEventPublishOptions(local=True))
        await bus.publish("a:one")
        assert broadcast == ["a:local", "a:two", "a:one"]
        assert group == ["a:one"]

    async def test_the_history_ring_keeps_the_last_1000_events_and_no_local_event(self):
        bus = bus_with()
        for i in range(EVENT_HISTORY_SIZE + 50):
            await bus.publish("a:one", {"i": i})
        await bus.publish("a:local", {"i": -1})
        history = bus.history()
        assert len(history) == EVENT_HISTORY_SIZE
        assert history[0].data["i"] == 50 + 0 or history[0].data["i"] >= 50
        assert all(e.type != "a:local" for e in history)
        assert history[-1].data["i"] == EVENT_HISTORY_SIZE + 49


class TestStartStopAndAnotherTransport:
    async def test_events_published_before_start_are_held_and_sent_in_order_groups_subscribed_earlier_are_added(self):
        t = FakeTransport()
        bus = bus_with()
        bus.use_transport(t)
        bus.subscribe("a:*", lambda e: None, options("test.early"))
        await bus.publish("a:one", {"n": 1})
        await bus.publish("a:two", {"n": 2})
        assert t.published == []
        await bus.start()
        assert t.started is True
        assert [g.name for g in t.groups] == ["test.early"]
        assert [e.data["n"] for batch in t.published for e in batch] == [1, 2]
        # a group subscribed after start joins the running transport
        bus.subscribe("a:one", lambda e: None, options("test.late"))
        await asyncio.sleep(0.01)
        assert [g.name for g in t.groups] == ["test.early", "test.late"]
        await bus.stop()
        assert t.started is False

    async def test_holds_at_most_10000_events_the_oldest_are_dropped(self):
        t = FakeTransport()
        bus = bus_with()
        bus.use_transport(t)
        for i in range(MAX_HELD_EVENTS + 5):
            await bus.publish("a:one", {"i": i})
        await bus.start()
        sent = [e for batch in t.published for e in batch]
        assert len(sent) == MAX_HELD_EVENTS and sent[0].data["i"] == 5

    async def test_a_refusing_transport_never_makes_publish_fail_and_the_service_is_reported_failing(self):
        t = FakeTransport()
        calls: dict[str, list] = {"ok": [], "failing": []}

        class Health:
            def ok(self) -> None:
                calls["ok"].append(1)

            def failing(self, message: str) -> None:
                calls["failing"].append(message)

        bus = bus_with(t, health=Health())
        await bus.start()
        t.refuse = True
        seen: list[str] = []
        bus.subscribe("a:*", lambda e: seen.append(e.type))
        await bus.publish("a:one")
        assert seen == ["a:one"]
        assert any("broker down" in m for m in calls["failing"])
        t.refuse = False
        await bus.publish("a:two")
        assert calls["ok"]

    async def test_a_transport_delivers_an_event_of_another_copy_to_this_copys_broadcast_subscribers(self):
        t = FakeTransport()
        bus = bus_with(t)
        await bus.start()
        seen: list[str] = []
        bus.subscribe("a:*", lambda e: seen.append(e.id))
        remote = CliEvent(id="remote-1", type="a:one", timestamp=datetime.now(timezone.utc).isoformat(), data={}, audience=CliEventAudience(authenticated=True), source="x", hops=0)
        await t.host.deliver_broadcast(remote)  # type: ignore[union-attr]
        assert seen == ["remote-1"]
        assert any(e.id == "remote-1" for e in bus.history())


def test_instance_id_is_the_option_else_a_uuid_and_is_given_to_the_transport():
    async def run() -> None:
        t = FakeTransport()
        bus = bus_with(t, instance_id="copy-7")
        await bus.start()
        assert bus.instance_id == "copy-7" and t.host.instance_id == "copy-7"  # type: ignore[union-attr]
        assert len(bus_with().instance_id) == 36

    asyncio.run(run())


class TestTheServer:
    def test_instance_id_the_option_wins_then_the_environment_else_a_uuid_and_it_is_the_socket_hello_and_the_bus_id(self, monkeypatch):
        a = create_cli_server(CliServerOptions(instance_id="opt-1"))
        assert a.event_bus.instance_id == "opt-1" and a.event_socket_manager.instance_id == "opt-1"
        monkeypatch.setenv("QCLI_INSTANCE_ID", "env-2")
        assert create_cli_server().event_bus.instance_id == "env-2"
        monkeypatch.delenv("QCLI_INSTANCE_ID")
        assert len(create_cli_server().event_bus.instance_id) == 36

    def test_a_transport_the_environment_names_without_its_plugin_fails_the_start(self):
        from fastapi.testclient import TestClient

        cli = create_cli_server(CliServerOptions(events={"transport": "rabbitmq"}))
        with pytest.raises(RuntimeError, match="rabbitmq"):
            with TestClient(cli.app):
                pass


class TestPublishDurable:
    async def test_the_transport_takes_the_event_first_a_refusal_raises_and_delivers_nothing_the_id_and_source_of_the_row_are_kept(self):
        transport = FakeTransport()
        bus = bus_with(transport)
        await bus.start()
        bus.trust("orders", ["o:one", "o:two", "o:three"])
        seen: list[CliEvent] = []
        bus.subscribe("o:*", lambda e: seen.append(e))
        await bus.publish_durable("o:one", {"n": 1}, None, CliEventPublishOptions(id="fixed-id", source="orders"))
        assert (transport.published[0][0].id, transport.published[0][0].source) == ("fixed-id", "orders")
        assert [e.id for e in seen] == ["fixed-id"]
        transport.refuse = True
        with pytest.raises(RuntimeError, match="broker down"):
            await bus.publish_durable("o:two", {}, None, CliEventPublishOptions(id="second"))
        assert len(seen) == 1
        stopped = bus_with(FakeTransport())
        with pytest.raises(Exception, match="not started"):
            await stopped.publish_durable("o:three")


class TestBatchGroups:
    async def test_the_handler_gets_what_is_queued_in_one_call_one_call_at_a_time_a_failure_retries_every_event_of_the_call(self):
        bus = bus_with(MemoryEventTransport(retry_delay=lambda n: 10))
        await bus.start()
        calls: list[list[str]] = []
        state = {"fail": True, "first": True}
        gate = asyncio.Event()

        async def handler(events: list) -> None:
            calls.append([str(e.data["n"]) for e in events])
            if state["first"]:
                state["first"] = False
                await gate.wait()
                return
            if state["fail"]:
                state["fail"] = False
                raise RuntimeError("boom")

        bus.subscribe_batch("a:*", handler, options("test.batch", max_batch=3))
        with pytest.raises(ValueError, match="max_batch is 1 to 200"):
            bus.subscribe_batch("a:*", lambda events: None, options("x.big", max_batch=201))
        await bus.publish("a:one", {"n": 1})
        await asyncio.sleep(0)  # an asynchronous handler starts on the next turn of the loop
        # while the first call is running the next events queue; they go in the next call, 3 at a time
        for n in range(2, 7):
            await bus.publish("a:one", {"n": n})
        assert calls == [["1"]]
        gate.set()
        await bus.idle()
        await asyncio.sleep(0.1)
        await bus.idle()
        # [2,3,4] failed (retried later), [5,6] ran, then the retried 2,3,4 came back together
        assert calls[1] == ["2", "3", "4"]
        assert sum(1 for c in calls for n in c if n == "2") == 2
        g = (await bus.transport_stats()).groups[0]
        assert (g.group, g.pending, g.dead) == ("test.batch", 0, 0)

    async def test_after_max_attempts_every_event_of_a_failing_batch_is_a_dead_letter(self):
        bus = bus_with(MemoryEventTransport(retry_delay=lambda n: 5))
        await bus.start()

        def boom(events: list) -> None:
            raise RuntimeError("no")

        bus.subscribe_batch("a:*", boom, options("test.dead", max_attempts=2))
        await bus.publish("a:one", {"n": 1})
        await bus.publish("a:one", {"n": 2})
        await asyncio.sleep(0.1)
        await bus.idle()
        assert (await bus.transport_stats()).groups[0].dead == 2


class TestTheMemoryTransportKeepsTheContractOfAGroup:
    HOST = CliEventTransportHost(instance_id="x", deliver_broadcast=lambda e: asyncio.sleep(0), log_warn=lambda *a: None, log_error=lambda *a: None, health_ok=lambda: None, health_failing=lambda m: None)

    @staticmethod
    def group(name: str, handler: Any, **kw: Any) -> CliEventGroup:
        return CliEventGroup(name=name, pattern="a:*", max_attempts=kw.pop("max_attempts", 1), handler=handler, source="test", **kw)

    @staticmethod
    def event(n: int) -> CliEvent:
        return CliEvent(id=f"e{n}", type="a:one", timestamp=datetime.now(timezone.utc).isoformat(), source="test", data={"n": n}, audience=CliEventAudience(), hops=0)

    async def test_honours_parallel_never_more_deliveries_of_a_group_at_once_and_all_of_them_finish(self):
        transport = MemoryEventTransport()
        await transport.start(self.HOST)
        state = {"running": 0, "peak": 0, "done": 0}

        async def handler(e: CliEvent) -> None:
            state["running"] += 1
            state["peak"] = max(state["peak"], state["running"])
            await asyncio.sleep(0.015)
            state["running"] -= 1
            state["done"] += 1

        await transport.add_group(self.group("p.work", handler, parallel=2))
        await transport.publish([self.event(i) for i in range(12)])
        await wait_for(lambda: state["done"] == 12)
        assert state["peak"] == 2
        await transport.stop()

    async def test_keeps_at_most_1000_dead_letters_per_group_the_oldest_dropped(self):
        transport = MemoryEventTransport()
        await transport.start(self.HOST)

        def boom(e: CliEvent) -> None:
            raise RuntimeError("no")

        await transport.add_group(self.group("p.fail", boom))
        await transport.publish([self.event(i) for i in range(1100)])
        letters, total = await transport.dead_letters("p.fail", 1, 2000)
        assert total == 1000
        ids = {d.id for d in letters}
        assert "e0" not in ids and "e99" not in ids and "e100" in ids and "e1099" in ids
        await transport.stop()

    async def test_a_group_nobody_consumes_here_keeps_its_events_without_timers_and_delivers_them_when_a_subscriber_comes(self):
        transport = MemoryEventTransport()
        await transport.start(self.HOST)
        await transport.add_group(self.group("p.gone", lambda e: None))
        await transport.remove_group("p.gone")
        loop = asyncio.get_running_loop()
        timers: list = []
        original = loop.call_later
        loop.call_later = lambda *a, **k: (timers.append(a), original(*a, **k))[1]  # type: ignore[method-assign]
        try:
            await transport.publish([self.event(i) for i in range(MEMORY_HELD + 5)])
        finally:
            loop.call_later = original  # type: ignore[method-assign]
        assert timers == []
        assert (await transport.stats()).groups[0].pending == MEMORY_HELD
        ids: list[str] = []
        await transport.add_group(self.group("p.gone", lambda e: ids.append(e.id), parallel=100))
        await wait_for(lambda: len(ids) == MEMORY_HELD, 10)
        assert ids[0] == "e5" and "e4" not in ids
        assert (await transport.stats()).groups[0].pending == 0
        await transport.stop()


class TestTransportPlugins:
    @staticmethod
    def fake(name: str):
        from fastapi import APIRouter

        class Plugin:
            cli_routes = False
            prefix = f"/{name}"
            router = APIRouter()
            installed_plugin = {"id": name, "name": name}
            event_transport = FakeTransport()

        return Plugin()

    def test_two_plugins_setting_the_transport_fail_the_mount_naming_both_memory_ignores_transport_plugins(self):
        cli = create_cli_server(CliServerOptions(cli_routes=False))
        cli.mount_plugin(self.fake("first"))
        with pytest.raises(ValueError, match="second.*first"):
            cli.mount_plugin(self.fake("second"))
        memory = create_cli_server(CliServerOptions(cli_routes=False, events={"transport": "memory"}))
        memory.mount_plugin(self.fake("first"))
        assert memory.event_bus.transport_name == "memory"

    def test_the_mounted_transport_plugin_is_used(self):
        cli = create_cli_server(CliServerOptions(cli_routes=False))
        cli.mount_plugin(self.fake("first"))
        assert cli.event_bus.transport_name == "fake"
