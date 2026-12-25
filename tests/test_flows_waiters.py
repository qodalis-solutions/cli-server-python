"""Rebuilding the event waits and cancelling subflows read the waiting rows of a run, however many rows it has."""

from __future__ import annotations

import pytest

from qodalis_cli_flows.memory_store import MemoryFlowsStore
from qodalis_cli_flows.subflow import SubflowService
from qodalis_cli_flows.wait_for_event import EventWaiters
from qodalis_cli.services.cli_event_bus import CliEventBus

from .test_flows_store import at, flow, run, step


async def seeded(rows: int, waiting_at: int) -> MemoryFlowsStore:
    store = MemoryFlowsStore()
    f = flow(id="f1", enabled=True, publishedVersion=1)
    await store.insert_flow(f)
    r = run("f1", id="r1", status="waiting", startedAt=at(1), wakeAt=at(86_400))
    await store.insert_run(r)
    steps = [step("r1", i + 1, nodeId="w" if i + 1 == waiting_at else f"n{i}", type="control.waitForEvent" if i + 1 == waiting_at else "control.set",
                  status="waiting" if i + 1 == waiting_at else "completed", output={"event": "acme:go"} if i + 1 == waiting_at else None) for i in range(rows)]
    [claimed] = await store.claim_runs(at(100_000), 1, "t", at(200_000), lambda _f: 1)
    await store.save_run({**claimed, "status": "waiting", "wakeAt": at(86_400), "claimToken": None, "leaseUntil": None}, "t", steps)
    return store


@pytest.mark.asyncio
async def test_a_wait_for_event_row_past_the_first_hundred_rows_is_registered_again():
    store = await seeded(300, 250)
    waiters = EventWaiters(service=lambda: object(), store=store, event_bus=CliEventBus(), clock=lambda: __import__("datetime").datetime(2026, 12, 25, 10, tzinfo=__import__("datetime").timezone.utc))
    await waiters.start()
    assert waiters.size == 1
    waiters.dispose()


@pytest.mark.asyncio
async def test_a_run_flow_step_row_past_the_first_hundred_rows_still_cancels_its_child_when_the_parent_ends():
    store = await seeded(300, 250)
    [row] = await store.steps_with_status("r1", ["waiting"])
    [claimed] = await store.claim_runs("2999-01-01T00:00:00.000Z", 1, "t2", "2999-01-01T00:00:00.000Z", lambda _f: 1)
    await store.save_run({**claimed, "status": "waiting", "wakeAt": "2999-01-01T00:00:00.000Z", "claimToken": None, "leaseUntil": None}, "t2", None, [{**row, "type": "control.subflow", "output": {"runId": "child-1"}}])
    cancelled: list[str] = []

    class Service:
        async def cancel(self, _caller, run_id):
            cancelled.append(run_id)

    subflows = SubflowService(lambda: Service(), store)
    parent = await store.get_run("r1")
    await subflows.on_run_end({**parent, "status": "cancelled"}, {"subflow": True})
    assert cancelled == ["child-1"]


@pytest.mark.asyncio
async def test_a_parent_that_waits_on_a_child_that_ended_unseen_is_signalled_by_the_sweep_with_the_result_of_the_child():
    store = await seeded(3, 3)
    await store.insert_version({"flowId": "f1", "version": 1, "definition": {"schema": 1, "nodes": [{"id": "trigger", "type": "trigger.manual", "config": {}}, {"id": "w", "type": "control.subflow", "config": {"flow": "child"}}], "edges": []},
                                "note": None, "publishedAt": at(1), "publishedBy": None})
    [row] = await store.steps_with_status("r1", ["waiting"])
    [claimed] = await store.claim_runs("2999-01-01T00:00:00.000Z", 1, "t2", "2999-01-01T00:00:00.000Z", lambda _f: 1)
    await store.save_run({**claimed, "status": "waiting", "wakeAt": "2999-01-01T00:00:00.000Z", "claimToken": None, "leaseUntil": None}, "t2", None, [{**row, "type": "control.subflow", "output": {"runId": "child-1"}}])
    child = run("f1", id="child-1", flowName="child", status="running", hops=1, trigger={"kind": "flow", "parent": {"runId": "r1", "nodeId": row["nodeId"], "visit": 1}, "wait": True})
    await store.insert_run(child)
    told: list[dict] = []

    class Service:
        async def signal(self, run_id, _node, _visit, result):
            told.append({"runId": run_id, "result": result})
            return True

    subflows = SubflowService(lambda: Service(), store)
    assert await subflows.sweep() == 0  # a running child is left alone
    [c2] = await store.claim_runs("2999-01-01T00:00:00.000Z", 1, "c", "2999-01-01T00:00:00.000Z", lambda _f: 5)
    await store.save_run({**c2, "status": "completed", "output": {"ok": 1}, "completedAt": at(5), "claimToken": None, "leaseUntil": None}, "c")
    assert await subflows.sweep() == 1
    assert told == [{"runId": "r1", "result": {"port": "out", "output": {"ok": 1}}}]
