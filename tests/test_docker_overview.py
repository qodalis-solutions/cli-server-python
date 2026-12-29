"""The Docker Overview (qodalis-console#99): the pure history buffer and event counter against the vectors of
``plugins/docker/fixtures/overview``, and the sampler, ``GET /stats/history`` and ``GET /events/summary`` against the fake engine
(the Python port of ``docker-overview.test.ts``)."""

from __future__ import annotations

import asyncio
import json
import os
from datetime import datetime, timezone
from typing import Any, Callable, Iterator, Optional

import pytest

from qodalis_server_docker import DockerError, DockerService, DockerSettings
from qodalis_server_docker.shapes import map_stats
from qodalis_server_docker.stats_history import (
    EventCounter, StatsHistory, StatsInputError, effective_interval, fold_points, parse_summary_hours,
)

from .docker_fake_engine import ENGINE_FIXTURES, FIXTURE_NOW
from .docker_helpers import DOCKER, FIXTURES_DIR, start_docker

OVERVIEW = os.path.join(FIXTURES_DIR, "overview")
T0 = int(FIXTURE_NOW.timestamp())  # 1796379300
HOUR = T0 // 3600 * 3600


def _read(name: str) -> Any:
    with open(os.path.join(OVERVIEW, name), encoding="utf-8") as handle:
        return json.load(handle)


HISTORY = _read("history-vectors.json")
EVENTS = _read("events-vectors.json")


def answer_history(v: dict[str, Any]) -> Any:
    history = StatsHistory(v["historyHours"])
    for tick in v["ticks"]:
        history.tick(tick["t"], tick["stats"])
    try:
        return history.answer(v["query"], v["now"], v["intervalSeconds"])
    except StatsInputError as err:
        return {"status": err.status, "error": str(err)}


def answer_events(v: dict[str, Any]) -> Any:
    try:
        hours = parse_summary_hours(v.get("hours"), v["historyHours"], 24)
        counter = EventCounter(v["historyHours"])
        counter.add(v["events"], v["hidden"])
        counter.drop(v["now"])
        return counter.summary(v["now"], hours)
    except StatsInputError as err:
        return {"status": err.status, "error": str(err)}


def _named(vectors: list[dict[str, Any]], name: str) -> dict[str, Any]:
    return next(v for v in vectors if v["name"] == name)["expected"]


# -- the vectors -------------------------------------------------------------------------------------------------------------


def test_the_vector_files_are_what_the_node_plugin_wrote() -> None:
    assert len(HISTORY) >= 19 and len(EVENTS) >= 13
    assert os.path.exists(os.path.join(OVERVIEW, "CONTRACT.md"))


@pytest.mark.parametrize("vector", HISTORY, ids=[v["name"] for v in HISTORY])
def test_the_history_vectors(vector: dict[str, Any]) -> None:
    assert json.loads(json.dumps(answer_history(vector))) == vector["expected"]


@pytest.mark.parametrize("vector", EVENTS, ids=[v["name"] for v in EVENTS])
def test_the_events_vectors(vector: dict[str, Any]) -> None:
    assert json.loads(json.dumps(answer_events(vector))) == vector["expected"]


def test_rounding_is_half_up_on_exact_halves() -> None:
    e = _named(HISTORY, "rounding-half-up")
    by_name = {s["name"]: s["points"] for s in e["series"]}
    assert by_name["web"] == [[1796382840, 0.38, 2, 1073741824, 200, 100, 8192, 1024]]
    assert by_name["db"] == [[1796382840, 0.19, 4, 1073741824, 200, 100, 8192, 1024]]
    assert e["totals"] == [[1796382840, 0.57, 6, 0, 400, 200, 16384, 2048]]
    assert fold_points(0, [[1, 0.25, 1, 9, 1, 1, 1, 1], [2, 0.5, 2, 7, 2, 2, 2, 2]]) == [0, 0.38, 2, 7, 2, 2, 2, 2]


def test_compaction_folds_whole_buckets_older_than_an_hour_once_and_keeps_the_straddling_bucket_raw() -> None:
    web = next(s for s in _named(HISTORY, "compaction-past-one-hour")["series"] if s["name"] == "web")["points"]
    assert [p[0] for p in web] == [1796378700, 1796379000, 1796379300, 1796379400, 1796379500, 1796379600, 1796379700, 1796379800, 1796379900]
    assert web[1] == [1796379000, 1.5, 1002000, 1073741824, 300, 150, 12288, 1536]
    assert web[2] == [1796379300, 2, 1004000, 1073741824, 400, 200, 16384, 2048]


def test_totals_sum_every_series_even_when_ids_leaves_some_out() -> None:
    e = _named(HISTORY, "totals-over-series-left-out")
    assert [s["name"] for s in e["series"]] == ["web"]
    assert e["totals"][0] == [1796382840, 3.5, 3300000, 0, 0, 0, 0, 0]


def test_events_the_sort_order_the_cap_of_20_the_hour_boundaries_and_the_hidden_container() -> None:
    assert [c["name"] for c in _named(EVENTS, "sort-order-with-ties")["containers"]] == ["alpha", "zeta", "aaa", "beta", "mid", "only-start"]
    assert len(_named(EVENTS, "more-than-20-containers")["containers"]) == 20
    assert [b["die"] for b in _named(EVENTS, "hour-boundaries-and-older-than-hours")["buckets"]] == [2, 2, 1]
    assert [c["name"] for c in _named(EVENTS, "hidden-container")["containers"]] == ["web"]


def _sample(i: int) -> dict[str, Any]:
    return {"id": f"id{i}", "name": f"n{i}", "cpuPercent": 1, "memoryBytes": 1, "memoryLimitBytes": 1, "netRxBytes": 0, "netTxBytes": 0, "blockReadBytes": 0, "blockWriteBytes": 0}


def test_a_series_beyond_500_is_not_tracked_and_a_series_without_points_is_removed() -> None:
    history = StatsHistory(24)
    history.tick(1000, [_sample(i) for i in range(501)])
    assert history.series_count == 500
    history.tick(1000 + 25 * 3600, [_sample(0)])
    assert history.series_count == 1


def test_the_counter_drops_hours_older_than_the_history() -> None:
    counter = EventCounter(2)
    counter.add([
        {"time": 1796378400 - 7200, "type": "container", "action": "die", "id": "a", "attributes": {"name": "a"}},
        {"time": 1796378400, "type": "container", "action": "die", "id": "b", "attributes": {"name": "b"}},
    ])
    counter.drop(1796378400 + 10)
    assert [c["name"] for c in counter.summary(1796378400 + 10, 2)["containers"]] == ["b"]


def test_the_interval_the_sampler_uses_0_is_off_1_to_4_are_5() -> None:
    assert [effective_interval(v) for v in (0, -3, 1, 4, 5, 30, "x", None)] == [0, 0, 5, 5, 5, 30, 0, 0]


# -- the sampler -------------------------------------------------------------------------------------------------------------


class Ctx:
    def __init__(self, h: Any, clock: dict[str, float]) -> None:
        self.h = h
        self.clock = clock
        self.service = h.plugin.service

    def get(self, path: str) -> Any:
        return self.h.client.get(f"{DOCKER}{path}")

    def at(self, t: float) -> None:
        self.clock["t"] = t

    def run(self, fn: Callable[..., Any], *args: Any) -> Any:
        return self.h.client.portal.call(fn, *args)

    def tick(self, host: Optional[str] = None) -> str:
        return self.run(self.service.sample_tick, host)

    def engine_calls(self, suffix: str) -> list[dict[str, Any]]:
        return [r for r in list(self.h.engine.requests) if r["path"].endswith(suffix)]


@pytest.fixture()
def start() -> Iterator[Callable[..., Ctx]]:
    started: list[Any] = []

    def make(**options: Any) -> Ctx:
        clock = {"t": FIXTURE_NOW.timestamp()}
        testing = {"now": lambda: datetime.fromtimestamp(clock["t"], timezone.utc), **options.pop("testing", {})}
        h = start_docker(**options, testing=testing)
        started.append(h)
        return Ctx(h, clock)

    yield make
    for h in reversed(started):
        h.close()


def _engine_sample(name: str, n: int) -> dict[str, Any]:
    with open(os.path.join(ENGINE_FIXTURES, f"stats-{name}.json"), encoding="utf-8") as handle:
        return json.load(handle)[n]


def test_points_appear_from_the_second_tick_computed_from_the_previous_tick_as_first(start: Callable[..., Ctx]) -> None:
    a = start()
    a.at(T0)
    assert a.tick() == "ok"
    answer = a.get(f"/stats/history?from={T0 - 600}&to={T0}").json()
    assert answer == {"host": "local", "enabled": True, "intervalSeconds": 30, "from": T0 - 600, "to": T0, "step": 30, "series": [], "totals": []}
    a.at(T0 + 30)
    assert a.tick() == "ok"
    answer = a.get(f"/stats/history?from={T0 - 600}&to={T0 + 30}").json()
    names = [s["name"] for s in answer["series"]]
    assert names == ["db", "internal-agent", "postgres-prod", "scheduler", "toolbox", "web"]
    assert "cache" not in names and "worker" not in names  # paused, exited
    expected = map_stats("x", "web", _engine_sample("web", 0), _engine_sample("web", 1))
    web = next(s for s in answer["series"] if s["name"] == "web")
    assert web["points"] == [[T0 + 30, expected["cpuPercent"], expected["memoryBytes"], expected["memoryLimitBytes"], expected["netRxBytes"], expected["netTxBytes"], expected["blockReadBytes"], expected["blockWriteBytes"]]]
    assert len(answer["totals"]) == 1 and answer["totals"][0][0] == T0 + 30 and answer["totals"][0][3] == 0
    # one engine sample per container per tick (no second sample inside a tick)
    assert len([r for r in a.h.engine.requests if r["path"].endswith("/stats") and r["path"].startswith("/containers/") and r["query"].get("one-shot") == "1"]) == 12


def test_ids_select_series_by_name_id_and_12_character_prefix_totals_keep_every_series(start: Callable[..., Ctx]) -> None:
    a = start()
    for dt in (0, 30, 60):
        a.at(T0 + dt)
        a.tick()
    window = f"from={T0 - 60}&to={T0 + 60}"
    everything = a.get(f"/stats/history?{window}").json()
    web = next(s for s in everything["series"] if s["name"] == "web")
    assert len(web["points"]) == 2
    by_name = a.get(f"/stats/history?ids=web&{window}").json()
    assert [s["name"] for s in by_name["series"]] == ["web"]
    assert by_name["totals"] == everything["totals"]
    by_prefix = a.get(f"/stats/history?ids={web['id'][:12]},nope&{window}").json()
    assert [s["id"] for s in by_prefix["series"]] == [web["id"]]
    assert a.get(f"/stats/history?ids={web['id'][:11]}&{window}").json()["series"] == []


def test_a_hidden_container_is_never_sampled_counted_or_listed(start: Callable[..., Ctx]) -> None:
    a = start(settings={"hide": ["internal-*"]})
    a.at(T0)
    a.tick()
    a.at(T0 + 30)
    a.tick()
    answer = a.get(f"/stats/history?from={T0 - 60}&to={T0 + 30}").json()
    assert "internal-agent" not in [s["name"] for s in answer["series"]]
    with open(os.path.join(ENGINE_FIXTURES, "containers.json"), encoding="utf-8") as handle:
        hidden = next(c for c in json.load(handle) if c["Names"][0] == "/internal-agent")["Id"]
    assert not any(hidden in r["path"] and r["path"].endswith("/stats") for r in a.h.engine.requests)
    summary = a.get("/events/summary?hours=3").json()
    assert [c["name"] for c in summary["containers"]] == ["worker", "scheduler"]


def test_an_unreachable_host_failed_ticks_record_nothing_and_back_off_to_once_every_300_s_after_three(start: Callable[..., Ctx]) -> None:
    a = start(settings={"hosts": {"dead": {"endpoint": "tcp://127.0.0.1:1"}}})
    results = []
    for dt in (0, 30, 60, 90, 120, 359, 360, 389, 390, 420, 659, 660):
        a.at(T0 + dt)
        results.append(a.tick("dead"))
    # three failures (0, 30, 60); then one attempt every 300 s after the last attempt: 360 (fails, window to 660)
    assert results == ["failed", "failed", "failed", "skipped", "skipped", "skipped", "failed", "skipped", "skipped", "skipped", "skipped", "failed"]
    assert a.get(f"/stats/history?host=dead&from={T0 - 60}&to={T0 + 700}").json()["series"] == []


def test_a_host_that_comes_back_resets_the_failures_and_samples_again(start: Callable[..., Ctx]) -> None:
    import re

    fail = [{"method": "GET", "path": re.compile(r"^/containers/json$"), "message": "engine is down"}]
    a = start(engine={"fail_requests": fail})
    results = []
    for dt in (0, 30, 60):
        a.at(T0 + dt)
        results.append(a.tick())
    fail.clear()
    a.at(T0 + 100)
    results.append(a.tick())  # inside the back-off window
    a.at(T0 + 360)
    results.append(a.tick())
    a.at(T0 + 390)
    results.append(a.tick())
    assert results == ["failed", "failed", "failed", "skipped", "ok", "ok"]


def test_a_tick_that_is_still_running_makes_the_next_one_skip(start: Callable[..., Ctx]) -> None:
    a = start(engine={"stats_delay": 0.15})
    a.at(T0)

    async def both() -> tuple[str, str]:
        first = asyncio.ensure_future(a.service.sample_tick())
        await asyncio.sleep(0)
        second = await a.service.sample_tick()
        return second, await first

    assert a.run(both) == ("skipped", "ok")


def test_interval_0_means_enabled_false_empty_answers_no_ticks_and_no_tasks(start: Callable[..., Ctx]) -> None:
    a = start(settings={"stats_interval_seconds": 0}, testing={"sampler": True})
    assert a.tick() == "off"
    assert a.service.sampler_timers() == []
    answer = a.get("/stats/history").json()
    assert answer["host"] == "local" and answer["enabled"] is False and answer["intervalSeconds"] == 0 and answer["step"] == 30
    assert answer["series"] == [] and answer["totals"] == []
    assert not any(r["path"].endswith("/stats") for r in a.h.engine.requests)


def test_1_to_4_seconds_are_used_as_5_and_the_answer_says_so(start: Callable[..., Ctx]) -> None:
    a = start(settings={"stats_interval_seconds": 2})
    answer = a.get("/stats/history").json()
    assert answer["enabled"] is True and answer["intervalSeconds"] == 5 and answer["step"] == 60


def test_a_change_of_the_two_settings_empties_the_buffer_a_task_runs_per_host_with_the_plugin_and_stops_on_shutdown(start: Callable[..., Ctx]) -> None:
    a = start(settings={"hosts": {"second": {"endpoint": "tcp://127.0.0.1:1"}}}, testing={"sampler": True})
    assert a.service.sampler_timers() == ["local", "second"]  # started by the app's lifespan, before any request
    for dt in (0, 30):
        a.at(T0 + dt)
        a.tick()
    window = f"from={T0 - 60}&to={T0 + 90}"
    assert len(a.get(f"/stats/history?{window}").json()["series"]) > 0
    a.h.settings.stats_history_hours = 12
    assert a.get(f"/stats/history?{window}").json()["series"] == []
    for dt in (60, 90):
        a.at(T0 + dt)
        a.tick()
    assert len(a.get(f"/stats/history?{window}").json()["series"]) > 0
    a.h.settings.stats_interval_seconds = 60
    assert a.get(f"/stats/history?{window}").json()["series"] == []
    a.h.settings.stats_interval_seconds = 0
    a.get("/stats/history")
    assert a.service.sampler_timers() == []
    a.h.settings.stats_interval_seconds = 30
    a.get("/stats/history")
    assert a.service.sampler_timers() == ["local", "second"]
    a.run(a.h.plugin.drain)  # what the server's shutdown does
    assert a.service.sampler_timers() == []


def test_the_sampler_starts_with_the_app_lifespan_and_is_cancelled_on_shutdown_without_leaked_tasks(caplog: pytest.LogCaptureFixture) -> None:
    clock = {"t": FIXTURE_NOW.timestamp()}
    h = start_docker(testing={"sampler": True, "now": lambda: datetime.fromtimestamp(clock["t"], timezone.utc)})
    service = h.plugin.service
    try:
        # no docker request was made: the lifespan started the host's task and the watcher
        assert service.sampler_timers() == ["local"]
        task, watch = service._samplers["local"].task, service._sampler_watch
        assert task is not None and watch is not None and not task.done() and not watch.done()
    finally:
        with caplog.at_level("ERROR", logger="asyncio"):
            h.close()  # the lifespan shutdown stops the sampler
            import gc
            gc.collect()
    assert task.done() and watch.done()
    assert service.sampler_timers() == []
    assert not [r for r in caplog.records if "destroyed but it is pending" in r.getMessage()]


def test_without_the_lifespan_the_first_docker_request_starts_the_sampler(start: Callable[..., Ctx]) -> None:
    a = start(testing={"sampler": True})
    a.run(a.service.stop_sampler)  # as if the host served without the lifespan
    a.service._sampler_started = True
    assert a.service.sampler_timers() == []
    assert a.get("/hosts").status_code == 200
    assert a.service.sampler_timers() == ["local"]


def test_a_failing_tick_never_ends_the_sampler_task() -> None:
    async def scenario() -> None:
        service = DockerService(lambda: DockerSettings(endpoint="nope"))  # an endpoint that is no host: every tick raises
        state = service._sampler_of("local")
        task = asyncio.ensure_future(service._sample_forever("local", state, 0))
        for _ in range(5):
            await asyncio.sleep(0.01)
        assert not task.done()  # every tick raised, none ended the task
        with pytest.raises(DockerError):
            await service.sample_tick()
        task.cancel()
        await asyncio.sleep(0)

    asyncio.run(scenario())


# -- events ------------------------------------------------------------------------------------------------------------------


# the fixture events: start internal-agent (1796376600), start worker (1796379000), die worker (1796379120), health_status: unhealthy scheduler (1796379240)


def test_events_are_counted_between_ticks_once(start: Callable[..., Ctx]) -> None:
    a = start()
    a.at(1796379121)  # reads up to 1796379120, the second of the die
    a.tick()
    summary = a.get("/events/summary?hours=3").json()
    assert {k: summary[k] for k in ("host", "hours", "from", "to", "step", "actions")} == {
        "host": "local", "hours": 3, "from": HOUR - 7200, "to": HOUR + 3600, "step": 3600,
        "actions": ["start", "stop", "die", "oom", "restart", "health_status"],
    }
    assert [[b["t"] - HOUR, b["start"], b["die"], b["health_status"]] for b in summary["buckets"]] == [[-7200, 0, 0, 0], [-3600, 1, 0, 0], [0, 1, 1, 0]]
    a.at(T0)  # reads 1796379121 .. T0 - 1: the die is not read again; the health_status is new
    a.tick()
    summary = a.get("/events/summary?hours=3").json()
    assert [[b["start"], b["die"], b["health_status"]] for b in summary["buckets"]] == [[0, 0, 0], [1, 0, 0], [1, 1, 1]]
    assert [[c["name"], c["start"], c["die"], c["health_status"]] for c in summary["containers"]] == [["worker", 1, 1, 0], ["internal-agent", 1, 0, 0], ["scheduler", 0, 0, 1]]
    a.at(T0 + 30)
    a.tick()
    assert a.get("/events/summary?hours=3").json()["buckets"] == summary["buckets"]


def test_each_tick_reads_from_the_second_after_the_previous_read_and_skips_an_empty_window(start: Callable[..., Ctx]) -> None:
    a = start()
    for t in (T0, T0 + 1, T0 + 1, T0 + 31):
        a.at(t)
        a.tick()
    windows = [(r["query"]["since"], r["query"]["until"]) for r in a.engine_calls("/events")]
    # the first tick reads the whole history; T0 + 1 reads the second T0 alone; the repeated second has nothing to read
    assert windows == [(str(T0 - 24 * 3600), str(T0 - 1)), (str(T0), str(T0)), (str(T0 + 1), str(T0 + 30))]


def test_a_failed_events_read_does_not_fail_the_tick_and_the_next_one_reads_the_same_window(start: Callable[..., Ctx]) -> None:
    import re

    fail = [{"method": "GET", "path": re.compile(r"^/events$"), "message": "events are down"}]
    a = start(engine={"fail_requests": fail})
    a.at(T0)
    assert a.tick() == "ok"
    fail.clear()
    a.at(T0 + 30)
    assert a.tick() == "ok"
    assert [(r["query"]["since"], r["query"]["until"]) for r in a.engine_calls("/events")][-1] == (str(T0 + 30 - 24 * 3600), str(T0 + 29))
    assert [b["die"] for b in a.get("/events/summary?hours=3").json()["buckets"]] == [0, 0, 1]


def test_with_the_sampler_off_the_route_counts_on_demand_24_hours_at_most(start: Callable[..., Ctx]) -> None:
    a = start(settings={"stats_interval_seconds": 0})
    summary = a.get("/events/summary?hours=3").json()
    assert [[b["start"], b["die"], b["health_status"]] for b in summary["buckets"]] == [[0, 0, 0], [1, 0, 0], [1, 1, 1]]
    assert [c["name"] for c in summary["containers"]] == ["worker", "internal-agent", "scheduler"]
    asked = a.engine_calls("/events")[-1]["query"]
    assert (asked["since"], asked["until"]) == (str(HOUR - 7200), str(T0))
    assert a.get("/events/summary").json()["hours"] == 24
    too_many = a.get("/events/summary?hours=25")
    assert too_many.status_code == 400
    assert too_many.json() == {"error": "hours must be a whole number from 1 to 24"}


def test_hours_is_validated_against_the_history_default_24_or_the_history_when_lower(start: Callable[..., Ctx]) -> None:
    a = start(settings={"stats_history_hours": 6})
    assert a.get("/events/summary").json()["hours"] == 6
    assert a.get("/events/summary?hours=7").json() == {"error": "hours must be a whole number from 1 to 6"}
    for bad in ("0", "-1", "1.5", "x"):
        assert a.get(f"/events/summary?hours={bad}").status_code == 400, bad
    wide = start(settings={"stats_history_hours": 48})
    assert len(wide.get("/events/summary?hours=48").json()["buckets"]) == 48
    assert wide.get("/events/summary").json()["hours"] == 24


# -- robustness --------------------------------------------------------------------------------------------------------------


async def test_a_settings_read_that_throws_never_throws_out_of_the_sampler_or_its_start_and_it_starts_once_readable() -> None:
    state = {"broken": True}
    good = DockerSettings(endpoint="tcp://127.0.0.1:1")

    def settings() -> DockerSettings:
        if state["broken"]:
            raise RuntimeError("bad configuration")
        return good

    service = DockerService(settings)
    service.start_sampler()  # no raise
    assert service.sampler_timers() == []
    service._sync_sampler()  # no raise
    state["broken"] = False
    service._sync_sampler()
    assert service.sampler_timers() == ["local"]
    service.stop_sampler()
    await asyncio.sleep(0)
    assert service.sampler_timers() == []


def test_an_invalid_hosts_setting_is_ignored_by_the_sampler_and_fixed_later(start: Callable[..., Ctx]) -> None:
    a = start(testing={"sampler": True})
    a.h.settings.hosts = "not an object"  # type: ignore[assignment]
    assert a.get("/stats/history").status_code == 200
    assert a.service.sampler_timers() == ["local"]
    a.h.settings.hosts = {"second": {"endpoint": "tcp://127.0.0.1:1"}, "Bad Name": {"endpoint": "x"}}
    assert a.get("/stats/history").status_code == 200
    assert a.service.sampler_timers() == ["local", "second"]


def test_a_bad_endpoint_means_no_points_and_no_crash(start: Callable[..., Ctx]) -> None:
    a = start(testing={"sampler": True})
    a.h.settings.endpoint = "ftp://nope"
    assert a.get("/stats/history").json() == {"error": "unknown Docker host: local"}
    assert a.get("/hosts").status_code == 200
    a.h.settings.endpoint = a.h.engine.endpoint
    assert a.get("/stats/history").status_code == 200


# -- the routes --------------------------------------------------------------------------------------------------------------


def test_the_routes_answer_400_for_bad_values_404_for_an_unknown_host_and_403_for_an_unsigned_caller_like_stats(start: Callable[..., Ctx]) -> None:
    a = start()
    too_many = ",".join(f"c{i}" for i in range(101))
    bad = [
        ("/stats/history?from=abc", "from must be a whole number of seconds"),
        ("/stats/history?to=1.5", "to must be a whole number of seconds"),
        (f"/stats/history?from={T0}&to={T0}", "from must be before to"),
        ("/stats/history?step=0", "step must be a whole number of seconds from 1 to 86400"),
        ("/stats/history?step=86401", "step must be a whole number of seconds from 1 to 86400"),
        ("/stats/history?step=x", "step must be a whole number of seconds"),
        (f"/stats/history?ids={too_many}", "too many ids (100 at most)"),
    ]
    for path, error in bad:
        res = a.get(path)
        assert res.status_code == 400, path
        assert res.json() == {"error": error}, path
    assert a.get("/stats/history?host=nope").status_code == 404
    assert a.get("/events/summary?host=nope").status_code == 404
    locked = start(settings={"allow_unprotected": False})
    assert locked.get("/stats/history").status_code == 403
    assert locked.get("/events/summary").status_code == 403


def test_a_from_older_than_the_kept_history_is_raised_to_it_the_default_range_is_the_last_hour(start: Callable[..., Ctx]) -> None:
    a = start(settings={"stats_history_hours": 2})
    assert a.get(f"/stats/history?from={T0 - 100000}&to={T0}").json()["from"] == T0 - 7200
    default = a.get("/stats/history").json()
    assert (default["from"], default["to"], default["step"]) == (T0 - 3600, T0, 30)
