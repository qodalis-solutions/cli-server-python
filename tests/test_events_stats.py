"""The numbers of the events (contract 27.1 and 27.2): counters, history, rates, the routes, the command and the vectors shared with the Node and .NET servers."""

from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path
from typing import Any
from urllib.parse import quote

import pytest
from fastapi.testclient import TestClient

from qodalis_cli import CliServerOptions, create_cli_server
from qodalis_cli.events.memory_transport import MemoryEventTransport
from qodalis_cli.events.stats import (
    BUSIEST_PER_INTERVAL,
    MAX_COUNTED_SUBSCRIBERS,
    MAX_COUNTED_TYPES,
    MAX_ERROR_CHARS,
    CliEventStats,
    StatsInputError,
    StatsSeries,
    busiest,
    fold_points,
    history_window,
    rate_of,
    stats_answer,
)
from qodalis_cli.services.cli_event_bus import CliEventBus
from qodalis_cli_server_abstractions import CliEventSubscribeOptions
from qodalis_cli_server_abstractions.events import EVENTS_SUBSCRIBERS_SERVICE

from .command_helpers import V1, add_users, protect, run_command

E = f"{V1}/events"
VECTORS = json.loads((Path(__file__).parent / "fixtures" / "2026-12-26-event-stats-vectors.json").read_text())
T0 = 1_700_000_000.0


def bearer(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def server(**options: Any):
    return create_cli_server(CliServerOptions(**({"allow_anonymous_admin": True} | options)))


def sample_now(c: TestClient, cli: Any, at: float | None = None) -> None:
    """One sampler tick at ``at`` (epoch seconds) with the gauges of the transport."""
    stats = cli.event_bus.stats
    input_ = c.portal.call(cli.event_bus.sample_input)
    stats.sample({**input_, "now": time.time() if at is None else at})


async def wait_for(cond, seconds: float = 2.0) -> None:
    loop = asyncio.get_running_loop()
    end = loop.time() + seconds
    while not cond():
        if loop.time() > end:
            raise AssertionError("timeout")
        await asyncio.sleep(0.005)


# ---------------------------------------------------------------------------------------------------------------------
# The vectors shared with the Node and .NET servers
# ---------------------------------------------------------------------------------------------------------------------


class TestVectors:
    @pytest.mark.parametrize("case", VECTORS["fold"], ids=lambda c: c["name"][:60])
    def test_fold(self, case):
        assert fold_points(case["start"], case["points"]) == case["expected"]

    @pytest.mark.parametrize("case", VECTORS["rates"], ids=lambda c: c["name"][:60])
    def test_rate(self, case):
        got = rate_of(case["deltas"], case["intervalSeconds"])
        assert got == case["expected"]
        # The wire form is a JSON number as the Node server writes it: a whole rate has no ``.0``
        assert json.dumps(got) == json.dumps(case["expected"])

    @pytest.mark.parametrize("case", VECTORS["history"], ids=lambda c: c["name"][:60])
    def test_history(self, case):
        # The points of every case: two hours, one every 10 seconds (the file says how they are made)
        series = StatsSeries()
        for i in range(720):
            series.add([1_000_000_200 + i * 10, 1, 2, 1 if i % 100 == 0 else 0, i, 0, 0])
        series.compact(case["compactAt"])
        q = case["query"]
        assert series.range(q["from"], q["to"], q["step"]) == case["expected"]

    @pytest.mark.parametrize("case", VECTORS["ordering"], ids=lambda c: c["name"][:60])
    def test_ordering(self, case):
        assert stats_answer(case["types"], case["subscribers"], case["limits"]) == case["expected"]

    @pytest.mark.parametrize("case", VECTORS["busiest"], ids=lambda c: c["name"][:60])
    def test_busiest(self, case):
        assert busiest(case["candidates"], case["n"]) == case["expected"]

    @pytest.mark.parametrize("case", VECTORS["windows"], ids=lambda c: c["name"][:60])
    def test_window(self, case):
        if "error" in case:
            with pytest.raises(StatsInputError) as raised:
                history_window(case["query"], case["now"])
            assert raised.value.field == case["error"]["field"]
        else:
            assert history_window(case["query"], case["now"]) == case["expected"]


# ---------------------------------------------------------------------------------------------------------------------
# The counters
# ---------------------------------------------------------------------------------------------------------------------


class Clock:
    def __init__(self, now: float = T0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now


class TestCounters:
    def test_counts_per_type_and_per_subscriber_key_with_the_last_error_cut(self):
        clock = Clock()
        stats = CliEventStats(clock)
        stats.publish("a:one")
        clock.now += 0.005
        stats.publish("a:one")
        stats.type_delivered("a:one")
        c = stats.subscriber("grp", {"kind": "handler", "source": "core", "pattern": "a:*", "group": "grp"})
        clock.now += 0.001
        stats.delivered_to(c)
        clock.now += 0.001
        stats.failed_for(c, "x" * 1000)
        stats.retried_for(c)
        stats.dead_for(c)
        t = stats.type_counter("a:one")
        assert (t.published, t.delivered, t.last_published_at) == (2, 1, T0 + 0.005)
        s = stats.subscriber_counter("grp")
        assert (s.delivered, s.failed, s.retried, s.dead_lettered) == (1, 1, 1, 1)
        assert s.last_delivered_at == T0 + 0.006 and s.last_failed_at == T0 + 0.007
        assert len(s.last_error) == MAX_ERROR_CHARS == 300
        totals = stats.totals()
        assert (totals["published"], totals["delivered"], totals["failed"]) == (2, 1, 1)

    def test_keeps_at_most_2000_types_and_2000_subscriber_keys_the_least_recently_used_leave(self):
        stats = CliEventStats(Clock())
        assert (MAX_COUNTED_TYPES, MAX_COUNTED_SUBSCRIBERS) == (2000, 2000)
        stats.publish("keep:me")
        for i in range(2100):
            stats.publish(f"t:{i}")
            stats.publish("keep:me")  # used all the time
        assert stats.type_count <= 2000
        assert stats.type_counter("keep:me") is not None
        assert stats.type_counter("t:0") is None
        assert stats.type_counter("t:2099") is not None
        for i in range(2100):
            stats.subscriber(f"s{i}", {"kind": "handler", "source": "core"})
        assert stats.subscriber_count <= 2000
        assert stats.subscriber_counter("s2099") is not None
        assert stats.subscriber_counter("s0") is None

    def test_rates_are_per_second_over_the_last_minute_and_history_points_hold_the_counts_of_their_interval(self):
        stats = CliEventStats(Clock())
        for i in range(8):
            for _ in range(6):
                stats.publish("a:one")
            stats.sample({"now": T0 + (i + 1) * 10, "gauges": {}})
        # 8 intervals of 6: the rate looks at the last 6 only
        assert stats.totals()["rates"]["published"] == 0.6
        assert stats.type_row(stats.type_counter("a:one"))["rate"] == 0.6
        t = int(T0)
        points = stats.history("total", None, {"from": t, "to": t + 100, "step": 10})
        assert len(points) == 8 and points[0] == [t + 10, 6, 0, 0, 0, 0, 0]
        # the type has its own series; a type nobody published has none
        assert len(stats.history("type", "a:one", {"from": t, "to": t + 100, "step": 10})) == 8
        assert stats.history("type", "never:seen", {"from": t, "to": t + 100, "step": 10}) is None

    def test_records_the_gauges_of_the_sampler_and_only_the_50_busiest_types_and_subscribers_of_an_interval(self):
        stats = CliEventStats(Clock())
        for i in range(60):
            for _ in range(i + 1):
                stats.publish(f"t:{i:02d}")
            c = stats.subscriber(f"k{i:02d}", {"kind": "handler", "source": "core"})
            for _ in range(i + 1):
                stats.delivered_to(c)
        stats.sample({"now": T0 + 10, "gauges": {"k59": {"pending": 4, "inFlight": 1, "dead": 2}}})
        w = {"from": int(T0), "to": int(T0) + 20, "step": 10}
        assert BUSIEST_PER_INTERVAL == 50
        assert len(stats.history("type", "t:59", w)) == 1
        assert len(stats.history("type", "t:10", w)) == 1
        assert stats.history("type", "t:09", w) is None  # the 10 least busy have no series
        assert stats.history("subscriber", "k59", w)[0] == [w["from"] + 10, 0, 60, 0, 4, 1, 2]
        assert stats.history("subscriber", "k00", w) is None
        assert stats.history("total", None, w)[0] == [w["from"] + 10, 1830, 0, 0, 4, 1, 2]
        # but every type still has its counters
        assert stats.type_counter("t:00").published == 1

    def test_rates_and_rows_are_numbers_as_json_writes_them(self):
        stats = CliEventStats(Clock())
        for _ in range(20):
            stats.publish("a:one")
        stats.sample({"now": T0 + 10, "gauges": {}})
        # 20 in 10 s: 2, not 2.0
        assert json.dumps(stats.type_row(stats.type_counter("a:one"))["rate"]) == "2"
        assert json.dumps(stats.totals()["rates"]) == '{"published": 2, "delivered": 0, "failed": 0}'

    async def test_the_sampler_is_a_task_that_ticks_survives_a_failing_tick_and_stops(self, caplog):
        stats = CliEventStats()
        ticks: list[int] = []

        async def sample_input() -> dict:
            ticks.append(1)
            if len(ticks) == 2:
                raise RuntimeError("the transport blinked")
            return {"now": time.time(), "gauges": {}}

        with caplog.at_level("WARNING"):
            stats.start(sample_input, 0.01)
            stats.start(sample_input, 0.01)  # once
            await wait_for(lambda: len(ticks) >= 4)
        # A failed tick was logged and the loop went on (contract 23: a background loop never ends silently)
        assert any("transport blinked" in r.getMessage() for r in caplog.records)
        assert stats._task is not None and not stats._task.done()
        await stats.stop()
        assert stats._task is None
        seen = len(ticks)
        await asyncio.sleep(0.05)
        assert len(ticks) == seen

    async def test_the_bus_starts_and_stops_the_sampler_with_its_own_lifecycle(self):
        bus = CliEventBus()
        await bus.start()
        task = bus.stats._task
        assert task is not None and not task.done()
        await bus.stop()
        assert bus.stats._task is None and task.cancelled()


# ---------------------------------------------------------------------------------------------------------------------
# The bus counts deliveries
# ---------------------------------------------------------------------------------------------------------------------


class TestTheBusCounts:
    async def test_handlers_groups_retries_and_dead_letters_of_a_failing_group(self):
        bus = CliEventBus(transport=MemoryEventTransport(retry_delay=lambda n: 5))
        broadcast: list[int] = []

        def boom_long(e: Any) -> None:
            raise RuntimeError("y" * 500)

        def always(e: Any) -> None:
            raise RuntimeError("always fails")

        bus.subscribe("a:*", lambda e: broadcast.append(1), CliEventSubscribeOptions(source="plug"))
        bus.subscribe("a:*", boom_long, CliEventSubscribeOptions(source="plug2"))
        bus.subscribe("a:*", always, CliEventSubscribeOptions(group="test.fails", max_attempts=2, source="plug"))
        bus.subscribe("a:*", lambda e: None, CliEventSubscribeOptions(group="test.fine", source="plug"))
        await bus.start()
        await bus.publish("a:one")
        await bus.publish("b:other")
        await wait_for(lambda: (c := bus.stats.subscriber_counter("test.fails")) is not None and c.dead_lettered == 1)
        await bus.idle()
        await bus.stop()
        s = bus.stats
        t = s.type_counter("a:one")
        assert (t.published, t.delivered) == (1, 2)  # plug broadcast + test.fine (the failing ones are not deliveries)
        plug = s.subscriber_counter("plug~a%3A%2A")
        assert (plug.delivered, plug.failed) == (1, 0)
        thrower = s.subscriber_counter("plug2~a%3A%2A")
        assert (thrower.delivered, thrower.failed) == (0, 1) and len(thrower.last_error) == 300
        fails = s.subscriber_counter("test.fails")
        assert (fails.delivered, fails.failed, fails.retried, fails.dead_lettered, fails.last_error) == (0, 2, 1, 1, "always fails")
        fine = s.subscriber_counter("test.fine")
        assert (fine.delivered, fine.failed) == (1, 0)
        other = s.type_counter("b:other")
        assert (other.published, other.delivered) == (1, 0)
        assert broadcast == [1]

    async def test_a_batch_group_counts_every_event_of_a_call(self):
        bus = CliEventBus(transport=MemoryEventTransport(retry_delay=lambda n: 5))
        bus.subscribe_batch("a:*", lambda events: None, CliEventSubscribeOptions(group="test.batch", source="plug", max_batch=10))
        await bus.start()
        for _ in range(3):
            await bus.publish("a:one")
        await bus.idle()
        await bus.stop()
        assert bus.stats.subscriber_counter("test.batch").delivered == 3
        assert bus.stats.type_counter("a:one").delivered == 3

    async def test_a_transport_reports_through_observe_and_a_broken_observer_never_fails_a_delivery(self):
        transport = MemoryEventTransport(retry_delay=lambda n: 5)
        bus = CliEventBus(transport=transport)
        calls: list[tuple] = []
        seen: list[str] = []
        await bus.start()

        def broken(group: str, outcome: str, event: Any, error: Any = None) -> None:
            calls.append((group, outcome))
            raise RuntimeError("observer")

        transport._host.observe = broken
        bus.subscribe("a:*", lambda e: seen.append(e.id), CliEventSubscribeOptions(group="test.fine", source="plug"))
        await bus.publish("a:one")
        await bus.idle()
        await bus.stop()
        assert calls == [("test.fine", "delivered")] and len(seen) == 1

    async def test_turned_off_nothing_is_counted(self):
        bus = CliEventBus(stats=False)
        bus.subscribe("a:*", lambda e: None)
        await bus.publish("a:one")
        assert bus.stats is None
        bus.count_subscriber("core", "flow", "f1", "started")  # a no-op

    async def test_counting_adds_little_to_a_publish_100000_publishes_with_a_handler(self):
        async def run(stats: bool) -> float:
            bus = CliEventBus(stats=stats)
            bus.subscribe("perf:*", lambda e: None)
            start = time.perf_counter()
            for _ in range(100_000):
                await bus.publish("perf:tick")
            return (time.perf_counter() - start) * 1000

        await run(True)  # warm up
        on, off = await run(True), await run(False)
        # Integer increments and dict lookups: a generous bound so a busy machine does not flake
        assert on < off * 2 + 500


# ---------------------------------------------------------------------------------------------------------------------
# The routes
# ---------------------------------------------------------------------------------------------------------------------


class TestTheRoutes:
    def test_answers_the_numbers_per_type_and_per_subscriber_after_a_few_publishes(self):
        cli = server()
        cli.event_bus.subscribe("order:*", lambda e: None, CliEventSubscribeOptions(source="shop", title="Counts orders"))
        with TestClient(cli.app) as c:
            # The server publishes a few events of its own while it starts: the totals are counted from here
            before = c.get(f"{E}/stats").json()["totals"]
            for i in range(3):
                c.portal.call(cli.event_bus.publish, "order:created", {"n": i})
            c.portal.call(cli.event_bus.publish, "order:paid", {})
            sample_now(c, cli)
            res = c.get(f"{E}/stats")
            assert res.status_code == 200
            body = res.json()
            assert body["enabled"] is True and body["instanceId"] == cli.event_bus.instance_id and body["instances"] == 1
            assert body["since"].endswith("Z") and "T" in body["since"]
            totals = body["totals"]
            assert totals["published"] == before["published"] + 4 and totals["delivered"] == before["delivered"] + 4
            assert (totals["failed"], totals["pending"], totals["inFlight"], totals["dead"]) == (0, 0, 0, 0)
            assert (totals["socketsSent"], totals["socketsDropped"], totals["connections"]) == (0, 0, 0)
            assert totals["rates"]["published"] >= 0.4
            types = {t["type"]: t for t in body["types"]}
            assert (types["order:created"]["published"], types["order:created"]["delivered"]) == (3, 3)
            assert "lastPublishedAt" in types["order:created"]
            assert [t["type"] for t in body["types"] if t["type"].startswith("order:")] == ["order:created", "order:paid"]
            shop = next(s for s in body["subscribers"] if s["key"] == "shop~order%3A%2A")
            assert shop["kind"] == "handler" and shop["source"] == "shop" and shop["title"] == "Counts orders"
            assert (shop["delivered"], shop["failed"], shop["pending"], shop["dead"]) == (4, 0, 0, 0)
            limited = c.get(f"{E}/stats?types=1&subscribers=1").json()
            assert len(limited["types"]) == 1 and len(limited["subscribers"]) == 1
            for bad in ("types=0", "subscribers=101", "types=x"):
                res = c.get(f"{E}/stats?{bad}")
                assert res.status_code == 400 and res.json()["code"] == "invalid_request", bad

    def test_answers_the_history_of_the_totals_of_one_type_and_of_one_subscriber_no_history_when_never_among_the_busiest(self):
        cli = server()
        cli.event_bus.subscribe("order:*", lambda e: None, CliEventSubscribeOptions(source="shop"))
        with TestClient(cli.app) as c:
            now = time.time()
            c.portal.call(cli.event_bus.publish, "order:created", {})
            sample_now(c, cli, now - 10)
            c.portal.call(cli.event_bus.publish, "order:created", {})
            c.portal.call(cli.event_bus.publish, "order:created", {})
            sample_now(c, cli, now)
            total = c.get(f"{E}/stats/history").json()
            assert total["enabled"] is True and total["step"] == 10
            # (the server may publish events of its own in the same interval)
            assert [n >= i + 1 for i, n in enumerate(p["published"] for p in total["points"][-2:])] == [True, True]
            assert list(total["points"][0]) == ["t", "published", "delivered", "failed", "pending", "inFlight", "dead"]
            assert len(c.get(f"{E}/stats/history?type=order:created").json()["points"]) == 2
            sub = c.get(f"{E}/stats/history?subscriber=shop~order%253A%252A").json()
            assert [p["delivered"] for p in sub["points"]] == [1, 2]
            missing = c.get(f"{E}/stats/history?type=never:published")
            assert missing.status_code == 404 and missing.json()["code"] == "no_history"
            bad = c.get(f"{E}/stats/history?from=abc")
            assert bad.status_code == 400 and bad.json()["field"] == "from" and bad.json()["code"] == "invalid_request"
            assert c.get(f"{E}/stats/history?from={int(now)}&to={int(now) - 5}").status_code == 400
            assert c.get(f"{E}/stats/history?type=a:b&subscriber=c").status_code == 400
            assert c.get(f"{E}/stats/history?from={int(now) - 7200}").json()["step"] == 300

    def test_the_numbers_of_one_type_and_one_subscriber_also_when_not_among_the_busiest(self):
        cli = server()
        cli.event_bus.subscribe("order:*", lambda e: None, CliEventSubscribeOptions(source="shop"))
        with TestClient(cli.app) as c:
            c.portal.call(cli.event_bus.publish, "order:created", {})
            typed = c.get(f"{E}/types/order:created/stats").json()
            assert typed["enabled"] is True and (typed["type"], typed["published"], typed["delivered"], typed["step"]) == ("order:created", 1, 1, 10)
            assert typed["points"] == [] and "lastPublishedAt" in typed
            sample_now(c, cli)
            assert len(c.get(f"{E}/types/order:created/stats").json()["points"]) == 1
            # a declared type that was never published answers zeros; an unknown one is 404
            declared = c.get(f"{E}/types/events:types-changed/stats").json()
            assert (declared["published"], declared["delivered"], declared["rate"], declared["points"]) == (0, 0, 0, [])
            assert c.get(f"{E}/types/nobody:knows/stats").status_code == 404
            key = "shop~order%3A%2A"
            sub = c.get(f"{E}/subscribers/{key}/stats").json()
            assert sub["enabled"] is True and (sub["key"], sub["kind"], sub["source"], sub["delivered"], sub["step"]) == (key, "handler", "shop", 1, 10)
            # a client that encoded the key once more finds it too
            assert c.get(f"{E}/subscribers/{quote(key, safe='')}/stats").status_code == 200
            # a subscriber nothing was delivered to answers zeros; an unknown key is 404
            cli.event_bus.subscribe("quiet:*", lambda e: None, CliEventSubscribeOptions(source="shop"))
            quiet = c.get(f"{E}/subscribers/shop~quiet%3A%2A/stats").json()
            assert (quiet["delivered"], quiet["failed"], quiet["rate"]) == (0, 0, 0)
            unknown = c.get(f"{E}/subscribers/nothing~here/stats")
            assert unknown.status_code == 404 and unknown.json()["code"] == "unknown_subscriber"

    def test_shows_the_retries_and_dead_letters_of_a_group_from_the_transport(self):
        cli = server()

        def nope(e: Any) -> None:
            raise RuntimeError("nope")

        cli.event_bus.subscribe("a:*", nope, CliEventSubscribeOptions(group="test.fails", max_attempts=1, source="shop"))
        cli.event_bus.subscribe("a:*", lambda e: None, CliEventSubscribeOptions(group="test.fine", source="shop"))
        with TestClient(cli.app) as c:
            c.portal.call(cli.event_bus.publish, "a:one", {})
            c.portal.call(cli.event_bus.idle)
            sample_now(c, cli)
            body = c.get(f"{E}/stats").json()
            assert body["totals"]["failed"] == 1 and body["totals"]["dead"] == 1
            # the ones with failures or dead letters come first
            first = body["subscribers"][0]
            assert (first["key"], first["failed"], first["deadLettered"], first["dead"], first["lastError"]) == ("test.fails", 1, 1, 1, "nope")
            fine = next(s for s in body["subscribers"] if s["key"] == "test.fine")
            assert (fine["delivered"], fine["dead"]) == (1, 0)
            point = c.get(f"{E}/stats/history?subscriber=test.fails").json()["points"][0]
            assert (point["failed"], point["dead"]) == (1, 1)

    def test_flows_and_jobs_report_started_resumed_and_failed_through_the_service_each_is_listed_under_its_own_key(self):
        cli = server()
        registry = cli.builder.plugin_services.get(EVENTS_SUBSCRIBERS_SERVICE)
        flows = registry.for_source("qodalis-cli-server-plugin-flows")
        flows.register("flows.triggers", lambda: [{"kind": "flow", "pattern": "user:created", "id": "f1", "title": "welcome", "link": "/flows/f1"}])
        for outcome in ("started", "started", "resumed", "failed"):
            flows.count("f1", outcome)
        flows.count("gone", "started")  # a flow that is not listed (deleted): not shown
        jobs = registry.for_source("qodalis-cli-server-plugin-jobs")
        jobs.register("jobs.events", lambda: [{"kind": "job", "pattern": "job:failed", "id": "def:on-fail", "title": "Tell on failure"}])
        jobs.count("def:on-fail", "started")
        with TestClient(cli.app) as c:
            rows = {r["key"]: r for r in c.get(f"{E}/stats?subscribers=100").json()["subscribers"]}
            f1 = rows["flow~f1"]
            assert (f1["kind"], f1["id"], f1["title"], f1["delivered"], f1["failed"], f1["source"]) == ("flow", "f1", "welcome", 3, 1, "qodalis-cli-server-plugin-flows")
            job = rows["job~def%3Aon-fail"]
            assert (job["kind"], job["title"], job["delivered"]) == ("job", "Tell on failure", 1)
            assert "flow~gone" not in rows
        # a plugin that is neither flows nor jobs and names no kind is not counted
        registry.for_source("other").count("x", "started")
        assert cli.event_bus.stats.subscriber_counter("flow~x") is None
        # the kind is the plugin's to say
        registry.for_source("other").count("x", "started", "flow")
        assert cli.event_bus.stats.subscriber_counter("flow~x").delivered == 1

    def test_does_not_show_a_flow_to_a_caller_who_may_not_read_flows(self):
        cli = create_cli_server()
        protect(cli)
        registry = cli.builder.plugin_services.get(EVENTS_SUBSCRIBERS_SERVICE)
        flows = registry.for_source("qodalis-cli-server-plugin-flows")
        flows.register("flows.triggers", lambda: [{"kind": "flow", "pattern": "user:created", "id": "secret-id", "title": "secret flow", "readPermission": "flows:read"}])
        flows.count("secret-id", "started")
        with TestClient(cli.app) as c:
            tokens = add_users(c, {"admin": ["events:read", "events:admin"], "full": ["events:read", "events:admin", "flows:read"]})

            def keys(who: str) -> list:
                return [s["key"] for s in c.get(f"{E}/stats?subscribers=100", headers=bearer(tokens[who])).json()["subscribers"]]

            assert "flow~secret-id" not in keys("admin")
            assert "secret" not in c.get(f"{E}/stats?subscribers=100", headers=bearer(tokens["admin"])).text
            assert "flow~secret-id" in keys("full")
            assert c.get(f"{E}/subscribers/flow~secret-id/stats", headers=bearer(tokens["admin"])).status_code == 404
            assert c.get(f"{E}/subscribers/flow~secret-id/stats", headers=bearer(tokens["full"])).status_code == 200

    def test_needs_events_admin_on_every_route(self):
        cli = create_cli_server()
        protect(cli)
        with TestClient(cli.app) as c:
            tokens = add_users(c, {"reader": ["events:read"], "admin": ["events:read", "events:admin"]})
            for path in ("/stats", "/stats/history", "/types/a:b/stats", "/subscribers/x~y/stats", "/history?subscriber=x"):
                denied = c.get(f"{E}{path}", headers=bearer(tokens["reader"]))
                assert denied.status_code == 403 and "events:admin" in denied.json()["error"], path
            assert c.get(f"{E}/stats", headers=bearer(tokens["admin"])).status_code == 200

    def test_answers_enabled_false_when_the_numbers_are_off_the_option_event_stats(self):
        cli = server(event_stats=False)
        with TestClient(cli.app) as c:
            c.portal.call(cli.event_bus.publish, "a:one", {})
            for path in ("/stats", "/stats/history", "/types/a:one/stats", "/subscribers/core~x/stats"):
                assert c.get(f"{E}{path}").json() == {"enabled": False}, path

    def test_answers_enabled_false_with_QCLI_EVENT_STATS_0(self, monkeypatch):
        monkeypatch.setenv("QCLI_EVENT_STATS", "0")
        cli = server()
        with TestClient(cli.app) as c:
            assert c.get(f"{E}/stats").json() == {"enabled": False}
        assert cli.event_bus.stats is None
        # the option wins over the environment
        assert server(event_stats=True).event_bus.stats is not None

    def test_history_subscriber_says_that_the_memory_transport_does_not_record_deliveries(self):
        cli = server()
        cli.event_bus.subscribe("a:*", lambda e: None, CliEventSubscribeOptions(group="test.fine", source="shop"))
        with TestClient(cli.app) as c:
            res = c.get(f"{E}/history?subscriber=test.fine")
            assert res.status_code == 200 and res.json() == {"items": [], "total": 0, "recorded": False}
            assert c.get(f"{E}/history?subscriber=nothing").status_code == 404
            assert c.get(f"{E}/history?subscriber=nothing").json()["code"] == "unknown_subscriber"
            # without ``subscriber`` the history is the usual one
            assert "recorded" not in c.get(f"{E}/history").json()


# ---------------------------------------------------------------------------------------------------------------------
# The command, the subscribers list, the sockets
# ---------------------------------------------------------------------------------------------------------------------


class TestTheCommand:
    def test_events_stats_prints_the_same_numbers(self):
        cli = server()
        cli.event_bus.subscribe("order:*", lambda e: None, CliEventSubscribeOptions(source="shop", title="Counts orders"))
        with TestClient(cli.app) as c:
            c.portal.call(cli.event_bus.publish, "order:created", {})
            table = run_command(c, cli, "events stats")
            assert table.status == 200
            assert "order:created" in table.plain and "Counts orders" in table.plain
            as_json = json.loads(run_command(c, cli, "events stats --json").plain)
            assert as_json["enabled"] is True and as_json["totals"]["published"] >= 1
            typed = json.loads(run_command(c, cli, "events stats --type order:created --json").plain)
            assert typed["type"] == "order:created" and typed["published"] == 1
            sub = json.loads(run_command(c, cli, "events stats --subscriber shop~order%3A%2A --json").plain)
            assert sub["key"] == "shop~order%3A%2A" and sub["delivered"] == 1
            assert "no event type" in run_command(c, cli, "events stats --type nobody:knows").plain

    def test_the_command_needs_events_admin(self):
        cli = create_cli_server()
        protect(cli)
        with TestClient(cli.app) as c:
            tokens = add_users(c, {"reader": ["commands:execute", "events:read"]})
            denied = run_command(c, cli, "events stats", tokens["reader"])
            assert "events:admin" in denied.plain + json.dumps(denied.body) or denied.exit_code not in (0, None)
            assert "totals" not in denied.plain

    def test_the_off_server_says_so(self):
        cli = server(event_stats=False)
        with TestClient(cli.app) as c:
            assert "off" in run_command(c, cli, "events stats").plain


class TestTheSubscribersList:
    def test_two_subscriptions_of_one_source_and_pattern_are_one_entry_with_their_count(self):
        cli = server()
        cli.event_bus.subscribe("user:*", lambda e: None, CliEventSubscribeOptions(source="cache", title="Forgets cached sign-ins", system=True))
        cli.event_bus.subscribe("user:*", lambda e: None, CliEventSubscribeOptions(source="cache", title="Drops the cached list", system=True))
        cli.event_bus.subscribe("user:*", lambda e: None, CliEventSubscribeOptions(source="other"))
        with TestClient(cli.app) as c:
            items = c.get(f"{E}/subscribers?q=user:*&size=100").json()["items"]
        cache = [i for i in items if i["key"] == "cache~user%3A%2A"]
        assert len(cache) == 1 and cache[0]["count"] == 2 and cache[0]["title"] == "Forgets cached sign-ins"
        assert "count" not in next(i for i in items if i["key"] == "other~user%3A%2A")


class TestTheSockets:
    def test_the_socket_manager_counts_frames_queued_and_dropped_in_the_numbers(self):
        cli = server()
        manager = cli.event_socket_manager
        assert manager._stats is cli.event_bus.stats

        class FakeClient:
            closing = False
            inflight = 0
            inflight_bytes = 0
            dropped = 0
            dropped_total = 0
            lag_since = None

            class outbox:  # noqa: N801
                items: list = []

                @classmethod
                def put_nowait(cls, item: Any) -> None:
                    cls.items.append(item)

        client = FakeClient()
        manager._limits = {**manager._limits, "queueEvents": 2}
        assert manager._write(client, "one") and manager._write(client, "two")
        assert manager._write(client, "control", control=True)  # control frames are not events
        assert not manager._write(client, "three")
        stats = cli.event_bus.stats
        assert (stats.sockets_sent, stats.sockets_dropped) == (2, 1)


class TestFlowsAndJobsReport:
    def test_an_event_that_starts_a_flow_resumes_a_waiting_run_and_starts_a_job_is_counted_under_their_keys(self):
        from qodalis_cli_flows import SYSTEM_CALLER

        from .jobs_helpers import SYSTEM_JOBS_CALLER, jobs_rig
        from .test_events_subscribers import TestFlowsAndJobs as Rig

        with jobs_rig(flows=True) as rig:
            starter = Rig.create(rig, "starter", Rig.DEFINITION)
            waiter = Rig.create(rig, "waiter", Rig.WAITER)
            rig.client.portal.call(lambda: rig.h.flows.service.start_run("waiter", {}, SYSTEM_CALLER))
            store = rig.h.flows._impl.store
            for _ in range(200):
                if rig.client.portal.call(lambda: store.event_wait_counts(10)):
                    break
                time.sleep(0.02)
            rig.client.portal.call(lambda: rig.h.definitions.create(SYSTEM_JOBS_CALLER, {"definition": {
                "name": "nightly", "title": "Nightly", "permissions": ["commands:execute"], "onEvent": "order:*", "run": {"type": "command", "commands": ["echo hi"]}}}))
            bus = rig.cli.event_bus
            rig.client.portal.call(bus.publish, "user:created", {})
            rig.client.portal.call(bus.publish, "acme:ping", {})
            rig.client.portal.call(bus.publish, "order:created", {})
            stats = bus.stats

            def counted(key: str) -> Any:
                return stats.subscriber_counter(key)

            for _ in range(300):
                if all(counted(k) is not None and counted(k).delivered >= 1 for k in (f"flow~{starter['id']}", f"flow~{waiter['id']}", "job~def%3Anightly")):
                    break
                time.sleep(0.02)
            assert counted(f"flow~{starter['id']}").delivered == 1 and counted(f"flow~{starter['id']}").failed == 0
            assert counted(f"flow~{waiter['id']}").delivered == 1  # resumed
            assert counted("job~def%3Anightly").delivered == 1
            rows = {r["key"]: r for r in rig.client.get(f"{E}/stats?subscribers=100").json()["subscribers"]}
            assert rows[f"flow~{starter['id']}"]["title"] == "starter" and rows[f"flow~{starter['id']}"]["delivered"] == 1
            assert rows["job~def%3Anightly"]["title"] == "Nightly"
