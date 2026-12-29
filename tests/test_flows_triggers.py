"""Event and schedule triggers, the hot path (contract sections 6 and 9a), keeping the index current (flows-triggers.test.ts)."""

from __future__ import annotations

import pytest

from qodalis_server.services.qd_event_bus import QdEventBus
from qodalis_server_flows.compile import CompiledCache
from qodalis_server_flows.engine import FlowEngine
from qodalis_server_flows.errors import FlowsError
from qodalis_server_flows.memory_store import MemoryFlowsStore
from qodalis_server_flows.service import SYSTEM_CALLER, FlowsService, limits_of, trigger_of
from qodalis_server_flows.steps.registry import FlowStepRegistry, register_built_in_steps
from qodalis_server_flows.store import PageRequest
from qodalis_server_flows.triggers import FlowTriggerIndex, FlowTriggers
from qodalis_server_flows.worker import FlowWorker
from qodalis_server_abstractions.events import QdEventPublishOptions, create_qd_event

from .flows_helpers import Counting, FakeTime, flush


class FakeScheduler:
    def __init__(self) -> None:
        self.jobs: dict[str, dict] = {}
        self.log: list[str] = []

    def register(self, job, options):
        self.log.append(f"register {options.id}")
        self.jobs[options.id] = {"job": job, "options": options}
        return options.id

    async def unregister(self, job_id):
        self.log.append(f"unregister {job_id}")
        return self.jobs.pop(job_id, None) is not None

    async def update_options(self, job_id, **changes):
        self.log.append(f"update {job_id}")
        for key, value in changes.items():
            setattr(self.jobs[job_id]["options"], key, value)

    async def fire(self, flow_id: str) -> dict:
        props: dict = {}

        class Ctx:
            properties = props

            class logger:  # noqa: N801
                @staticmethod
                def info(message):  # noqa: ARG004
                    return None

        import asyncio

        await self.jobs[f"flows:{flow_id}"]["job"].execute_async(Ctx, asyncio.Event())
        return props


class GroupBus:
    """A real bus whose batch group ``flows.triggers`` is called by hand, as a transport would (no transport between publish and the group): a publish reaches
    the group as a one-event delivery that the publisher waits for."""

    def __init__(self) -> None:
        self.real = QdEventBus()
        self.handler = None

    def subscribe(self, pattern, handler, options=None):
        return self.real.subscribe(pattern, handler, options)

    def subscribe_batch(self, pattern, handler, options=None):
        self.handler = handler
        return lambda: None

    async def publish(self, type, data=None, audience=None, *, options=None):  # noqa: A002
        await self.real.publish(type, data, audience, options=options)
        if self.handler is not None:
            await self.handler([create_qd_event(type, data, audience, options)])


class Perm:
    def has(self, name):
        return True


class T:
    pass


async def env(scheduler: bool = True, store: MemoryFlowsStore | None = None, max_pending: int = 10_000) -> T:
    t = T()
    t.time = FakeTime("2026-12-24T10:00:30.000Z")
    t.raw = store or MemoryFlowsStore()
    t.counted = Counting(t.raw)
    t.calls = t.counted.calls
    registry = FlowStepRegistry()
    register_built_in_steps(registry, schedule_available=lambda: scheduler)
    t.registry = registry
    t.bus = GroupBus()
    t.scheduler = FakeScheduler() if scheduler else None
    t.audits = []
    t.wake_count = 0

    async def audit(entry):
        t.audits.append(entry)

    def wake():
        t.wake_count += 1

    t.triggers = FlowTriggers(t.counted, t.bus, t.time.now, scheduler=t.scheduler, audit=audit, wake=wake, timer=t.time.timer, max_pending=max_pending)
    t.service = FlowsService(t.raw, registry, t.bus, Perm(), clock=t.time.now)
    t.seq = 0

    async def event_flow(event, filter=None, limits=None, name=None, enabled=True, publish=True):  # noqa: A002
        t.seq += 1
        name = name or f"flow-{t.seq}"
        definition = {"schema": 1, "nodes": [{"id": "trigger", "type": "trigger.event", "config": {"event": event, **({"filter": filter} if filter else {})}},
                                             {"id": "done", "type": "control.end", "config": {}}],
                      "edges": [{"id": "e1", "from": "trigger", "to": "done", "port": "out"}], **({"limits": limits} if limits else {})}
        flow = await t.service.create(SYSTEM_CALLER, {"name": name, "definition": definition})
        if publish:
            await t.service.publish(SYSTEM_CALLER, flow["id"])
        if enabled and publish:
            await t.service.set_enabled(SYSTEM_CALLER, flow["id"], True)
        return flow

    async def schedule_flow(cron, time_zone=None, name=None):
        t.seq += 1
        name = name or f"sched-{t.seq}"
        definition = {"schema": 1, "nodes": [{"id": "trigger", "type": "trigger.schedule", "config": {"cron": cron, **({"timeZone": time_zone} if time_zone else {})}}], "edges": []}
        flow = await t.service.create(SYSTEM_CALLER, {"name": name, "definition": definition})
        await t.service.publish(SYSTEM_CALLER, flow["id"])
        await t.service.set_enabled(SYSTEM_CALLER, flow["id"], True)
        return flow

    async def runs(flow_id=None):
        return (await t.raw.list_runs(flow_id=flow_id, paging=PageRequest(1, 100, 0)))["items"]

    async def emit(type_, data=None, **opts):
        await t.bus.publish(type_, data or {}, None, options=QdEventPublishOptions(**opts) if opts else None)

    async def settle():
        await t.time.advance(0)
        await t.triggers.flush()

    async def deliver(events):
        await t.bus.handler(events)

    def event_of(type_, data=None, id_=None):
        return create_qd_event(type_, data or {}, None, QdEventPublishOptions(id=id_) if id_ else None)

    t.deliver, t.event_of = deliver, event_of
    t.event_flow, t.schedule_flow, t.runs, t.emit, t.settle = event_flow, schedule_flow, runs, emit, settle
    return t


async def test_an_enabled_flow_with_an_event_trigger_starts_a_run_for_a_matching_event_and_not_for_another_type():
    e = await env()
    flow = await e.event_flow("store:order.created")
    await e.triggers.start()
    await e.emit("store:order.created", {"id": 7})
    await e.emit("store:order.updated", {"id": 7})
    await e.settle()
    runs = await e.runs()
    assert len(runs) == 1
    run = await e.raw.get_run(runs[0]["id"])
    assert (run["flowId"], run["flowName"], run["flowVersion"], run["status"], run["hops"], run["input"]) == (flow["id"], flow["name"], 1, "queued", 0, {"id": 7})
    assert run["trigger"]["kind"] == "event" and run["trigger"]["event"] == "store:order.created" and run["trigger"]["data"] == {"id": 7} and run["trigger"]["source"] == "core"
    assert run["state"]["tokens"][0]["nodeId"] == "trigger"
    assert e.wake_count > 0
    await e.triggers.dispose()


async def test_matches_exact_types_namespaces_and_both_at_once():
    e = await env()
    exact = await e.event_flow("a:b")
    ns = await e.event_flow("a:*")
    other = await e.event_flow("c:*")
    await e.triggers.start()
    for type_ in ("a:b", "a:z", "c:x", "nocolon"):
        await e.emit(type_)
    await e.settle()
    assert [len(await e.runs(f["id"])) for f in (exact, ns, other)] == [1, 2, 1]
    await e.triggers.dispose()


async def test_the_filter_expression_is_applied_to_the_event_data_event_source_id():
    e = await env()
    big = await e.event_flow("store:order", filter='data.total > 100 && event == "store:order" && source == "store" && len(id) > 10')
    await e.triggers.start()
    await e.emit("store:order", {"total": 50}, source="store")
    await e.emit("store:order", {"total": 150}, source="other")
    await e.emit("store:order", {"total": 150}, source="store")
    await e.emit("store:order", {"missing": True}, source="store")
    await e.settle()
    assert len(await e.runs(big["id"])) == 1
    await e.triggers.dispose()


async def test_a_filter_that_does_not_parse_switches_that_trigger_off_and_raises_an_attention_item_without_throwing_in_the_bus():
    e = await env()
    bad = await e.event_flow("a:b")
    await e.raw.set_flow_state(bad["id"], {"trigger": {"type": "trigger.event", "event": "a:b", "filter": "data.x >"}}, "2026-12-24T11:00:00.000Z")
    good = await e.event_flow("a:b")
    await e.triggers.start()
    assert await e.emit("a:b") is None
    await e.settle()
    assert len(await e.runs(bad["id"])) == 0
    assert len(await e.runs(good["id"])) == 1
    items = e.triggers.attention_items()
    assert len(items) == 1 and items[0].id == f"flows.filter:{bad['id']}" and items[0].level == "error"
    await e.triggers.dispose()


async def test_a_disabled_or_unpublished_flow_does_not_start():
    e = await env()
    disabled = await e.event_flow("a:b", enabled=False)
    unpublished = await e.event_flow("a:b", publish=False)
    live = await e.event_flow("a:b")
    await e.triggers.start()
    await e.emit("a:b")
    await e.settle()
    assert len(await e.runs(disabled["id"])) + len(await e.runs(unpublished["id"])) == 0
    assert len(await e.runs(live["id"])) == 1
    # Disabling is seen at once, through the local flow:disabled event
    await e.service.set_enabled(SYSTEM_CALLER, live["id"], False)
    await e.time.advance(0)
    await e.triggers.flush()
    await e.emit("a:b")
    await e.settle()
    assert len(await e.runs(live["id"])) == 1
    await e.triggers.dispose()


async def test_the_run_takes_the_correlation_id_and_the_hops_of_the_event_or_a_new_correlation_id():
    e = await env()
    flow = await e.event_flow("a:b")
    await e.triggers.start()
    await e.emit("a:b", {}, correlation_id="chain-1", hops=3)
    await e.emit("a:b")
    await e.settle()
    runs = [await e.raw.get_run(r["id"]) for r in await e.runs(flow["id"])]
    chained = next(r for r in runs if r["correlationId"] == "chain-1")
    assert chained["hops"] == 3
    fresh = next(r for r in runs if r["correlationId"] != "chain-1")
    assert len(fresh["correlationId"]) == 36 and fresh["hops"] == 0
    await e.triggers.dispose()


async def test_refuses_an_event_8_hops_deep_with_one_audit_entry_per_flow_and_minute_and_accepts_7():
    e = await env()
    flow = await e.event_flow("a:b")
    other = await e.event_flow("a:b")
    await e.triggers.start()
    await e.emit("a:b", {}, hops=7)
    for _ in range(5):
        await e.emit("a:b", {}, hops=8)
    await e.emit("a:b", {}, hops=12)
    await e.settle()
    assert len(await e.runs(flow["id"])) == 1
    assert (await e.raw.get_run((await e.runs(flow["id"]))[0]["id"]))["hops"] == 7
    await flush()
    refused = [a for a in e.audits if a["event"] == "flows.trigger.refused"]
    assert sorted(a["target"] for a in refused) == sorted([f"flow:{flow['name']}", f"flow:{other['name']}"])
    await e.time.advance(61_000)
    await e.emit("a:b", {}, hops=9)
    await e.settle()
    await flush()
    refused = [a for a in e.audits if a["event"] == "flows.trigger.refused"]
    assert len(refused) == 4
    assert refused[0]["properties"]["event"] == "a:b" and refused[0]["properties"]["hops"] == 8 and refused[0]["properties"]["flowId"]
    await e.triggers.dispose()


async def test_flows_never_trigger_on_flow_run_events_of_the_same_flow_but_do_on_those_of_another():
    e = await env()
    watcher = await e.event_flow("flow:*")
    await e.triggers.start()
    await e.emit("flow:run-failed", {"flowId": watcher["id"], "name": watcher["name"], "runId": "r1"})
    await e.emit("flow:run-failed", {"flowId": "some-other-flow", "name": "x", "runId": "r2"})
    await e.settle()
    runs = [await e.raw.get_run(r["id"]) for r in await e.runs(watcher["id"])]
    assert len(runs) == 1 and runs[0]["trigger"]["data"]["runId"] == "r2"
    await e.triggers.dispose()


async def test_one_event_delivered_twice_creates_one_run_the_dedup_key_is_event_flow_event():
    e = await env()
    flow = await e.event_flow("a:b")
    await e.triggers.start()
    await e.emit("a:b", {}, id="same-event")
    await e.emit("a:b", {}, id="same-event")
    await e.settle()
    runs = await e.runs(flow["id"])
    assert len(runs) == 1
    assert (await e.raw.get_run(runs[0]["id"]))["dedupKey"] == f"event:{flow['id']}:same-event"
    await e.triggers.dispose()


async def test_overlap_skip_drops_a_start_while_a_run_is_unfinished_queue_keeps_it_max_queued_drops_past_its_limit():
    e = await env()
    skip = await e.event_flow("a:skip", limits={"maxConcurrentRuns": 1, "overlap": "skip"})
    queue = await e.event_flow("a:queue", limits={"maxConcurrentRuns": 1})
    capped = await e.event_flow("a:capped", limits={"maxQueued": 2})
    await e.triggers.start()
    for _ in range(4):
        await e.emit("a:skip")
        await e.emit("a:queue")
        await e.emit("a:capped")
    await e.settle()
    # Within one burst the pending starts count, so the limits hold before the first insert
    assert len(await e.runs(skip["id"])) == 1
    assert len(await e.runs(queue["id"])) == 4
    assert len(await e.runs(capped["id"])) == 2
    # And later bursts see the counters refreshed from the store by the writer
    await e.emit("a:skip")
    await e.emit("a:capped")
    await e.settle()
    assert len(await e.runs(skip["id"])) == 1
    assert len(await e.runs(capped["id"])) == 2
    assert e.triggers.dropped == 3 + 2 + 2
    await e.triggers.dispose()


async def test_once_a_run_finishes_the_counters_let_the_next_start_through():
    e = await env()
    flow = await e.event_flow("a:b", limits={"maxConcurrentRuns": 1, "overlap": "skip"})
    await e.triggers.start()
    await e.emit("a:b")
    await e.settle()
    first = (await e.runs(flow["id"]))[0]
    claimed = (await e.raw.claim_runs("2026-12-24T10:01:00.000Z", 5, "t", "2026-12-24T10:02:00.000Z", lambda _f: 5))[0]
    await e.raw.save_run({**claimed, "status": "completed", "completedAt": "2026-12-24T10:01:00.000Z", "claimToken": None, "leaseUntil": None}, "t")
    assert first["id"] == claimed["id"]
    # The counters are stale: this start is dropped, and the drop makes the triggers look at the store again soon
    await e.emit("a:b")
    await e.settle()
    assert len(await e.runs(flow["id"])) == 1
    await e.time.advance(1000)
    await e.emit("a:b")
    await e.settle()
    assert len(await e.runs(flow["id"])) == 2
    await e.triggers.dispose()


# -- the hot path --------------------------------------------------------------------------------------------------------

async def test_an_event_that_matches_no_flow_makes_no_store_call():
    e = await env()
    await e.event_flow("a:b")
    await e.event_flow("c:*")
    await e.triggers.start()
    e.calls.clear()
    for i in range(200):
        await e.emit("x:y" if i % 2 else "nocolon", {"i": i})
    await e.settle()
    assert e.calls == []
    await e.triggers.dispose()


async def test_1000_matching_events_in_one_delivery_make_at_most_10_insert_batches_and_the_handler_returns_when_they_are_stored():
    e = await env()
    flow = await e.event_flow("a:b", limits={"maxQueued": 100_000})
    await e.triggers.start()
    real = e.raw.insert_runs
    sizes: list[int] = []

    async def counting(runs):
        sizes.append(len(runs))
        return await real(runs)

    e.raw.insert_runs = counting
    e.calls.clear()
    await e.deliver([e.event_of("a:b", {"i": i}) for i in range(1000)])
    # stored when the handler returned: nothing is left to a background writer
    assert (await e.raw.list_runs(flow_id=flow["id"], paging=PageRequest(1, 1, 0)))["total"] == 1000
    assert len(sizes) <= 10 and all(n <= 100 for n in sizes) and sum(sizes) == 1000
    await e.triggers.dispose()


async def test_a_delivery_that_overflows_the_start_limit_drops_and_counts_the_rest_and_raises_one_attention_item():
    e = await env(max_pending=50)
    flow = await e.event_flow("a:b", name="big-orders", limits={"maxQueued": 100_000})
    await e.triggers.start()
    await e.deliver([e.event_of("a:b", {"i": i}) for i in range(1240)])
    assert e.triggers.dropped == 1190
    items = e.triggers.attention_items()
    assert len(items) == 1
    assert (items[0].id, items[0].level, items[0].count, items[0].title) == (f"flows.dropped:{flow['id']}", "warning", 1190, "big-orders dropped 1,190 starts in the last hour")
    assert (await e.raw.list_runs(flow_id=flow["id"], paging=PageRequest(1, 1, 0)))["total"] == 50
    # The item fades after an hour
    await e.time.advance(61 * 60_000)
    assert e.triggers.attention_items() == []
    await e.triggers.dispose()


async def test_a_failing_insert_makes_the_handler_raise_counts_no_drop_and_the_repeat_starts_the_run_once():
    e = await env()
    flow = await e.event_flow("a:b")
    await e.triggers.start()
    real = e.raw.insert_runs

    async def broken(runs):
        raise RuntimeError("database away")

    e.raw.insert_runs = broken
    event = e.event_of("a:b", {}, "delivered-twice")
    with pytest.raises(RuntimeError, match="database away"):
        await e.deliver([event])
    assert len(await e.runs(flow["id"])) == 0
    assert e.triggers.dropped == 0
    # The store is back: the transport delivers it again, and once more after a crash between the write and the acknowledgement
    e.raw.insert_runs = real
    await e.deliver([event])
    await e.deliver([event])
    assert len(await e.runs(flow["id"])) == 1
    await e.triggers.dispose()


async def test_a_failed_read_of_a_flows_permissions_is_not_remembered_the_handler_raises_and_the_next_delivery_asks_again():
    from types import SimpleNamespace

    state = {"reads": 0, "failing": True}

    async def permissions_of(flow_id, version):
        state["reads"] += 1
        if state["failing"]:
            raise RuntimeError("read failed")
        return ["jobs:read"]

    e = await env()
    e.triggers.permissions_of = permissions_of
    e.triggers.events = lambda t: SimpleNamespace(type=t, source="jobs", audience={"permission": "jobs:read"}) if t == "job:failed" else None
    flow = await e.event_flow("job:failed")
    await e.triggers.start()
    event = e.event_of("job:failed", {"jobId": "j"}, "job-1")
    with pytest.raises(RuntimeError, match="read failed"):
        await e.deliver([event])
    state["failing"] = False
    await e.deliver([event])
    assert state["reads"] == 2
    assert len(await e.runs(flow["id"])) == 1
    await e.triggers.dispose()


def test_the_index_answers_by_two_lookups_and_keeps_filters_parsed():
    index = FlowTriggerIndex()

    def row(id_, event, filter_=None):
        return {"id": id_, "name": id_, "publishedVersion": 1, "trigger": {"type": "trigger.event", "event": event, **({"filter": filter_} if filter_ else {})},
                "limits": {"maxConcurrentRuns": 4, "overlap": "queue", "maxQueued": 1000}}

    index.rebuild([row("x", "a:b"), row("y", "a:*", "data.n > 1"), row("z", "c:d"), {**row("m", "ignored"), "trigger": {"type": "trigger.manual"}}])
    assert [m["id"] for m in index.match("a:b")] == ["x", "y"]
    assert [m["id"] for m in index.match("a:q")] == ["y"]
    assert [m["id"] for m in index.match("c:d")] == ["z"]
    assert index.match("none") == []
    assert index.match("a:b")[1]["filter"] is not None
    assert index.limits("m") == 4 and index.limits("nope") is None
    assert index.size == 4


async def test_the_worker_limits_come_from_the_trigger_index_the_compiled_cache_only_as_a_fallback():
    e = await env()
    flow = await e.event_flow("a:b", limits={"maxConcurrentRuns": 2})
    await e.triggers.start()
    assert e.triggers.index.limits(flow["id"]) == 2
    registry = FlowStepRegistry()
    register_built_in_steps(registry)
    compiled = CompiledCache(registry)
    engine = FlowEngine(e.counted, registry, compiled, e.time.now, e.bus, {"maxRunSeconds": 1000}, timer=e.time.timer)
    worker = FlowWorker(e.counted, engine, e.time.now, {"workerIntervalMs": 2000, "maxParallelRuns": 10},
                        lambda i: e.triggers.index.limits(i) or compiled.max_concurrent_runs(i), timer=e.time.timer)
    for i in range(5):
        await e.emit("a:b", {"i": i})
    await e.settle()
    assert await worker.tick() > 0
    await e.time.drive(worker.settle())
    await e.triggers.dispose()


# -- keeping the index current -------------------------------------------------------------------------------------------

async def test_a_local_publish_enable_disable_and_delete_re_sync_at_once():
    e = await env()
    await e.triggers.start()
    assert e.triggers.index.size == 0
    flow = await e.event_flow("a:b")
    await e.time.advance(0)
    assert e.triggers.index.size == 1
    await e.service.set_enabled(SYSTEM_CALLER, flow["id"], False)
    await e.time.advance(0)
    assert e.triggers.index.size == 0
    await e.service.set_enabled(SYSTEM_CALLER, flow["id"], True)
    await e.time.advance(0)
    assert e.triggers.index.size == 1
    await e.service.remove(SYSTEM_CALLER, flow["id"])
    await e.time.advance(0)
    assert e.triggers.index.size == 0
    await e.triggers.dispose()


async def test_a_change_made_through_another_store_instance_is_picked_up_within_15_seconds_by_the_change_stamp():
    raw = MemoryFlowsStore()
    a = await env(store=raw)
    b = await env(store=raw)
    await a.triggers.start()
    # B publishes: A's local events never see it
    await b.event_flow("a:b")
    await a.time.advance(5_000)
    assert a.triggers.index.size == 0
    a.calls.clear()
    await a.time.advance(11_000)
    assert a.triggers.index.size == 1
    assert a.calls[0] == "change_stamp"
    # Nothing changed since: the next check is the single stamp query
    a.calls.clear()
    await a.time.advance(15_000)
    assert a.calls == ["change_stamp"]
    await a.triggers.dispose()
    await b.triggers.dispose()


async def test_a_full_reconcile_runs_every_5_minutes_whatever_the_stamp_says():
    e = await env()
    await e.event_flow("a:b")
    await e.triggers.start()
    e.calls.clear()
    await e.time.advance(300_000)
    assert e.calls.count("list_trigger_flows") == 1
    await e.triggers.dispose()


async def test_dispose_unsubscribes_drops_what_is_queued_and_leaves_no_timer():
    e = await env()
    flow = await e.event_flow("a:b")
    await e.triggers.start()
    await e.emit("a:b")
    await e.triggers.dispose()
    assert e.time.pending == 0
    # a delivery that still arrives is refused (the transport delivers it again after a restart), never acknowledged as done
    with pytest.raises(RuntimeError, match="stopping"):
        await e.emit("a:b")
    await e.time.advance(60_000)
    # the first was stored with its delivery; nothing starts after dispose
    assert len(await e.runs(flow["id"])) == 1
    assert e.time.pending == 0
    assert len(e.scheduler.jobs) == 0


# -- schedules -----------------------------------------------------------------------------------------------------------

async def test_a_schedule_trigger_registers_the_job_with_its_cron_and_time_zone_and_unregisters_it_on_disable():
    e = await env()
    flow = await e.schedule_flow("0 3 * * *", "Europe/Berlin", "nightly")
    await e.triggers.start()
    job = e.scheduler.jobs[f"flows:{flow['id']}"]
    o = job["options"]
    assert (o.id, o.name, o.group, o.schedule, o.time_zone, o.overlap_policy, o.max_retries, o.enabled) == (
        f"flows:{flow['id']}", "Flows: nightly", "flows", "0 3 * * *", "Europe/Berlin", "skip", 0, True)
    assert o.tags == ["flows", "flow:nightly"]
    await e.service.set_enabled(SYSTEM_CALLER, flow["id"], False)
    await e.time.advance(0)
    assert len(e.scheduler.jobs) == 0
    await e.service.set_enabled(SYSTEM_CALLER, flow["id"], True)
    await e.time.advance(0)
    assert len(e.scheduler.jobs) == 1
    await e.service.remove(SYSTEM_CALLER, flow["id"])
    await e.time.advance(0)
    assert len(e.scheduler.jobs) == 0
    await e.triggers.dispose()


async def test_only_the_jobs_that_changed_are_touched_a_new_published_cron_updates_the_job_an_unrelated_change_does_not():
    e = await env()
    flow = await e.schedule_flow("0 3 * * *")
    await e.event_flow("a:b")
    await e.triggers.start()
    assert e.scheduler.log == [f"register flows:{flow['id']}"]
    await e.event_flow("c:d")
    await e.time.advance(0)
    assert e.scheduler.log == [f"register flows:{flow['id']}"]
    await e.service.save_draft(SYSTEM_CALLER, flow["id"], {"definition": {"schema": 1, "nodes": [{"id": "trigger", "type": "trigger.schedule", "config": {"cron": "*/5 * * * *"}}], "edges": []}, "expectedRevision": 1})
    await e.time.advance(0)
    # Not published yet: the published cron still counts
    assert e.scheduler.jobs[f"flows:{flow['id']}"]["options"].schedule == "0 3 * * *"
    await e.service.publish(SYSTEM_CALLER, flow["id"])
    await e.time.advance(0)
    assert e.scheduler.log == [f"register flows:{flow['id']}", f"update flows:{flow['id']}"]
    assert e.scheduler.jobs[f"flows:{flow['id']}"]["options"].schedule == "*/5 * * * *"
    await e.triggers.dispose()


async def test_a_firing_queues_a_run_of_the_published_version_with_the_schedule_trigger_payload():
    e = await env()
    flow = await e.schedule_flow("* * * * *")
    await e.triggers.start()
    props = await e.scheduler.fire(flow["id"])
    run = await e.raw.get_run(str(props["runId"]))
    assert (run["flowId"], run["flowVersion"], run["status"], run["trigger"], run["dedupKey"]) == (
        flow["id"], 1, "queued", {"kind": "schedule", "scheduledAt": "2026-12-24T10:00:00.000Z", "input": {"scheduledAt": "2026-12-24T10:00:00.000Z"}}, f"schedule:{flow['id']}:2026-12-24T10:00:00.000Z")
    assert e.wake_count > 0
    await e.triggers.dispose()


async def test_two_schedule_firings_for_the_same_occurrence_create_one_run():
    e = await env()
    flow = await e.schedule_flow("* * * * *")
    await e.triggers.start()
    await e.scheduler.fire(flow["id"])
    e.time.ms += 20_000  # a second instance fires a few seconds later in the same minute
    second = await e.scheduler.fire(flow["id"])
    assert "runId" not in second
    assert len(await e.runs(flow["id"])) == 1
    e.time.ms += 60_000
    await e.scheduler.fire(flow["id"])
    assert len(await e.runs(flow["id"])) == 2
    await e.triggers.dispose()


async def test_a_scheduled_start_respects_overlap_skip():
    e = await env()
    definition = {"schema": 1, "nodes": [{"id": "trigger", "type": "trigger.schedule", "config": {"cron": "* * * * *"}}], "edges": [], "limits": {"maxConcurrentRuns": 1, "overlap": "skip"}}
    flow = await e.service.create(SYSTEM_CALLER, {"name": "tick", "definition": definition})
    await e.service.publish(SYSTEM_CALLER, flow["id"])
    await e.service.set_enabled(SYSTEM_CALLER, flow["id"], True)
    await e.triggers.start()
    await e.scheduler.fire(flow["id"])
    e.time.ms += 60_000
    assert "runId" not in await e.scheduler.fire(flow["id"])
    assert len(await e.runs(flow["id"])) == 1
    assert e.triggers.dropped == 1
    await e.triggers.dispose()


async def test_without_the_jobs_plugin_the_schedule_trigger_is_unavailable_publish_answers_invalid_definition_a_published_one_is_ignored_with_an_attention_item():
    e = await env(scheduler=False)
    definition = {"schema": 1, "nodes": [{"id": "trigger", "type": "trigger.schedule", "config": {"cron": "0 3 * * *"}}], "edges": []}
    flow = await e.service.create(SYSTEM_CALLER, {"name": "nightly", "definition": definition})
    with pytest.raises(FlowsError) as info:
        await e.service.publish(SYSTEM_CALLER, flow["id"])
    assert (info.value.status, info.value.code) == (400, "invalid_definition")
    assert "unknown_type" in [i["code"] for i in info.value.details["issues"]]
    # One that was published while the jobs plugin was there
    published = await e.service.create(SYSTEM_CALLER, {"name": "older", "definition": definition})
    await e.raw.set_flow_state(published["id"], {"publishedVersion": 1, "enabled": True, "trigger": trigger_of(definition), "limits": limits_of(definition)}, "2026-12-24T11:00:00.000Z")
    await e.triggers.start()
    items = e.triggers.attention_items()
    assert len(items) == 1 and items[0].id == f"flows.schedule:{published['id']}" and items[0].level == "warning"
    assert await e.runs() == []
    await e.triggers.dispose()


# -- manual runs and the service -----------------------------------------------------------------------------------------

async def test_a_manual_run_keeps_working_for_a_flow_of_any_trigger_type_enabled_or_not():
    e = await env()
    flow = await e.event_flow("a:b", enabled=False)
    run_id = (await e.service.start_run(flow["id"], {"input": {"x": 1}}, SYSTEM_CALLER))["runId"]
    got = await e.raw.get_run(run_id)
    assert got["status"] == "queued" and got["trigger"]["kind"] == "manual"


async def test_the_service_reads_the_limits_from_the_flow_columns_overlap_skip_answers_flow_busy():
    e = await env()
    flow = await e.event_flow("a:b", limits={"maxConcurrentRuns": 1, "overlap": "skip"})
    await e.service.start_run(flow["id"], {}, SYSTEM_CALLER)
    with pytest.raises(FlowsError) as info:
        await e.service.start_run(flow["id"], {}, SYSTEM_CALLER)
    assert (info.value.status, info.value.code) == (409, "flow_busy")


async def test_a_batch_that_arrives_while_the_triggers_are_disposed_raises_so_the_transport_delivers_it_again_never_returns_as_if_done():
    e = await env()
    await e.event_flow("a:b")
    await e.triggers.start()
    await e.triggers.dispose()
    with pytest.raises(RuntimeError, match="stopping"):
        await e.triggers._start_from_events([])


async def test_the_order_of_a_trigger_is_prefilter_then_event_permission_then_admission_then_accept():
    """An event whose data needs a permission the flow's published version lacks is refused before admission: it is not counted as dropped, even when the flow is busy."""
    from types import SimpleNamespace

    async def permissions_of(flow_id, version):
        return []

    e = await env()
    e.triggers.permissions_of = permissions_of
    e.triggers.events = lambda t: SimpleNamespace(type=t, source="jobs", audience={"permission": "jobs:read"}) if t == "job:failed" else None
    flow = await e.event_flow("job:failed", limits={"maxConcurrentRuns": 1, "overlap": "skip"})
    await e.triggers.start()
    # the first delivery reads the flow's permissions (and refuses at the drain); afterwards they are known
    await e.deliver([e.event_of("job:failed", {"jobId": "j"}, "job-1")])
    assert await e.runs(flow["id"]) == []
    e.triggers._counts[flow["id"]] = {"queued": 0, "active": 5}
    before = e.triggers.dropped
    await e.deliver([e.event_of("job:failed", {"jobId": "j"}, "job-2")])
    assert e.triggers.dropped == before, "refused for the permission before admission, so the busy flow did not count a drop"
    await e.triggers.dispose()
