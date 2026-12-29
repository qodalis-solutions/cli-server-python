"""``GET /flows/stats`` (contract 25.1): the shared vectors on the memory and SQLite stores, the 5,000 sample cap, the range, the permission
(ported from the Node reference ``flows-stats.test.ts``)."""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import pytest

from qodalis_server_databases import sqlite_connection
from qodalis_server_flows.errors import FlowsError
from qodalis_server_flows.memory_store import MemoryFlowsStore
from qodalis_server_flows.service import FlowsService
from qodalis_server_flows.sql_store import SqlFlowsStore
from qodalis_server_flows.steps.registry import FlowStepRegistry, register_built_in_steps

from .flows_helpers import RecordingBus, user
from .test_flows_store import close_db, sqlite_adapter

VECTORS = json.loads((Path(__file__).parent / "fixtures" / "2026-12-26-flows-stats-vectors.json").read_text("utf8"))
T = "2026-12-01T00:00:00.000Z"
reader = user("flows:read")
nobody = user()


class Permissions:
    def has(self, name: str) -> bool:
        return True


def flow_record(id_: str, name: str, enabled: bool) -> dict[str, Any]:
    return {
        "id": id_, "name": name, "title": name, "description": "", "enabled": enabled, "publishedVersion": None, "hasDraftChanges": True,
        "trigger": {"type": "trigger.manual"}, "limits": {"maxConcurrentRuns": 10, "overlap": "queue", "maxQueued": 1000}, "runners": None, "origin": "ui",
        "originSource": None, "originDetail": None, "contentHash": None, "missing": False, "enabledBySource": False, "lastRun": None, "createdAt": T,
        "createdBy": "root", "updatedAt": T, "updatedBy": "root",
        "draft": {"schema": 1, "nodes": [{"id": "trigger", "type": "trigger.manual", "config": {}}], "edges": []}, "draftRevision": 1,
    }


def run_record(r: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": r["id"], "flowId": r["flowId"], "flowName": r["flowName"], "flowVersion": 1, "status": r["status"], "error": r["error"], "correlationId": f"c-{r['id']}",
        "hops": 0, "cancelRequested": False, "startedBy": None, "createdAt": r["createdAt"], "startedAt": r["startedAt"], "completedAt": r["completedAt"],
        "waitSince": r["waitSince"], "wakeAt": None, "trigger": {"kind": "manual"}, "input": {}, "state": {"tokens": [], "vars": {}, "steps": {}, "visits": {}, "stepCount": 0},
        "output": None, "draftDefinition": None, "dedupKey": None, "claimToken": None, "leaseUntil": None,
        **({"debug": True} if r.get("debug") else {}),
    }


def service_over(store: Any, now: str) -> FlowsService:
    registry = FlowStepRegistry()
    register_built_in_steps(registry)
    clock = datetime.fromisoformat(now.replace("Z", "+00:00"))
    return FlowsService(store, registry, RecordingBus(), Permissions(), clock=lambda: clock)


async def seed(store: Any, runs: list[dict[str, Any]], flows: Any = None) -> None:
    for f in flows if flows is not None else VECTORS["flows"]:
        await store.insert_flow(flow_record(f["id"], f["name"], f["enabled"]))
    await store.insert_runs([run_record(r) for r in runs])


@pytest.fixture(params=["memory", "sqlite"])
async def store(request):
    if request.param == "memory":
        yield MemoryFlowsStore()
        return
    db = sqlite3.connect(":memory:", check_same_thread=False)
    sql = SqlFlowsStore(sqlite_adapter(db))
    await sql.ready()
    yield sql
    await close_db(db)


RULES = [pytest.param(sc, c, id=f"{sc['name']}: {c['range']}") for sc in VECTORS["rules"] for c in sc["cases"]]


@pytest.mark.parametrize("scenario,case", RULES)
async def test_the_rules_of_the_review_on_the_store(store, scenario, case):
    await seed(store, scenario["runs"], scenario["flows"])
    answer = await service_over(store, scenario["now"]).stats(reader, {"range": case["range"]})
    assert json.loads(json.dumps(answer)) == case["expected"]


CASES = [pytest.param(c, id=f"{c['range']}{'-noRuns' if c.get('noRuns') else ''}") for c in VECTORS["cases"]]


@pytest.mark.parametrize("case", CASES)
async def test_the_shared_vectors_on_the_store(store, case):
    await seed(store, [] if case.get("noRuns") else VECTORS["runs"])
    answer = await service_over(store, VECTORS["now"]).stats(reader, {"range": case["range"]})
    # The whole answer as JSON text: whole numbers are integers (840, not 840.0)
    assert json.loads(json.dumps(answer)) == case["expected"]
    assert json.dumps(answer) == json.dumps(case["expected"])


async def test_the_range_is_24h_when_none_is_given(store):
    await seed(store, VECTORS["runs"])
    service = service_over(store, VECTORS["now"])
    assert await service.stats(reader, {}) == await service.stats(reader, {"range": "24h"})
    assert await service.stats(reader, {"range": ""}) == await service.stats(reader, {"range": "24h"})
    assert await service.stats(reader) == await service.stats(reader, {"range": "24h"})


async def test_no_flows_read_is_forbidden_before_a_bad_range_is_400_invalid_field():
    service = service_over(MemoryFlowsStore(), VECTORS["now"])
    for query in ({}, {"range": "2h"}):
        with pytest.raises(FlowsError) as forbidden:
            await service.stats(nobody, query)
        assert forbidden.value.status == 403
    for bad in ("2h", "30d", "abc", ["1h", "24h"], "1H", 5):
        with pytest.raises(FlowsError) as err:
            await service.stats(reader, {"range": bad})
        assert (err.value.status, err.value.code, err.value.field) == (400, "invalid_field", "range")


async def test_the_duration_sample_holds_the_5000_most_recently_completed_finished_runs():
    db = sqlite3.connect(":memory:", check_same_thread=False)
    store = SqlFlowsStore(sqlite_adapter(db))
    await store.ready()
    try:
        base = datetime(2026, 12, 26, 9, 0, 0, tzinfo=timezone.utc).timestamp()

        def stamp(seconds: float) -> str:
            ms = round(seconds * 1000)
            return datetime.fromtimestamp(ms // 1000, timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.") + f"{ms % 1000:03d}Z"

        runs = []
        # 5,100 finished runs a second apart; run i lasts i ms, so the 100 oldest (lasting 0..99 ms) fall out of the sample
        for i in range(5100):
            created = base + i
            runs.append({"id": f"c{i:05d}", "flowId": "f01", "flowName": "alpha", "status": "completed", "createdAt": stamp(created), "startedAt": stamp(created),
                         "completedAt": stamp(created + i / 1000), "waitSince": None, "error": None})
        await seed(store, runs)
        answer = await service_over(store, "2026-12-26T10:50:00.000Z").stats(reader, {"range": "24h"})
        assert answer["runs"]["total"] == 5100
        assert answer["durationMs"]["sample"] == 5000
        assert answer["durationMs"]["max"] == 5099
        # The mean of 100..5099 is 2599.5, which rounds half up to 2600
        assert answer["durationMs"]["avg"] == 2600
        assert answer["topFlows"][0]["runs"] == 5100 and answer["topFlows"][0]["avgMs"] == 2600
    finally:
        await close_db(db)


async def test_avg_rounds_half_up_not_half_to_even():
    # Durations 100, 101 ms: the mean 100.5 rounds to 101 (half up); Python's round() would give 100
    store = MemoryFlowsStore()
    runs = [{"id": f"h{i}", "flowId": "f01", "flowName": "alpha", "status": "completed", "createdAt": f"2026-12-26T10:0{i}:00.000Z", "startedAt": f"2026-12-26T10:0{i}:00.000Z",
             "completedAt": f"2026-12-26T10:0{i}:00.{100 + i}Z", "waitSince": None, "error": None} for i in range(2)]
    await seed(store, runs)
    answer = await service_over(store, "2026-12-26T10:30:00.000Z").stats(reader, {"range": "1h"})
    assert answer["durationMs"]["avg"] == 101 and answer["topFlows"][0]["avgMs"] == 101


async def test_a_value_that_names_no_flow_is_a_flow_id_the_runs_of_a_deleted_flow_or_an_empty_page():
    store = MemoryFlowsStore()
    await seed(store, VECTORS["runs"])
    gone = next(r for r in VECTORS["runs"] if not any(f["id"] == r["flowId"] for f in VECTORS["flows"]))
    service = service_over(store, VECTORS["now"])
    page = await service.runs(reader, {"flow": gone["flowId"]})
    assert page["total"] == len([r for r in VECTORS["runs"] if r["flowId"] == gone["flowId"]])
    assert (await service.runs(reader, {"flow": "no-such-flow"}))["total"] == 0


async def test_the_cached_stats_run_under_a_longer_factory_timeout_than_the_default_of_the_cache():
    """Review 8, finding 3: a large runs table must not be cut at the cache's default of 30 seconds."""
    from qodalis_server_abstractions.cache import QdCacheOptions

    seen: list[QdCacheOptions] = []

    class Spy:
        async def get_or_create(self, key, factory, options=None):
            seen.append(options)
            return await factory()

    service = service_over(MemoryFlowsStore(), "2026-12-02T00:00:00.000Z")
    service.cache = Spy()
    await service.stats(reader, {})
    assert seen[0].factory_timeout is not None and seen[0].factory_timeout > 30
    assert seen[0].lock_seconds is not None and seen[0].lock_seconds > seen[0].factory_timeout
