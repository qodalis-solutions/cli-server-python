"""Rebuilding the event waits and cancelling subflows read the waiting rows of a run, however many rows it has."""

from __future__ import annotations

import json
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from qodalis_cli_server_abstractions.events import CliEventPublishOptions, create_cli_event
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


T = "2026-12-25T10:00:00.000Z"
NOW = datetime(2026, 12, 25, 10, tzinfo=timezone.utc)
UNTIL = NOW.timestamp() * 1000 + 3_600_000


def wait_row(id_: str, type_: str, stored: dict | None = None, *, run_id: str = "r1", step_id: str = "w", token: str = "1", created_at: str = T) -> dict:
    return {"id": id_, "runId": run_id, "stepId": step_id, "tokenId": token, "type": type_, "matchJson": json.dumps({"until": UNTIL, **(stored or {})}), "createdAt": created_at}


def event_of(type_: str, data: dict | None = None, id_: str = "e1"):
    return create_cli_event(type_, data or {}, None, CliEventPublishOptions(id=id_, source="x"))


def waiters_for(store, signals: list, events=None) -> EventWaiters:
    class Service:
        async def signal(self, run_id, node_id, visit, result):
            signals.append((run_id, node_id, visit))

    return EventWaiters(service=lambda: Service(), store=store, event_bus=CliEventBus(), clock=lambda: NOW, events=events)


@pytest.mark.asyncio
async def test_a_wait_is_written_once_per_run_step_and_token_read_by_exact_type_or_namespace_and_deleted_by_id_run_or_age():
    store = await seeded(3, 3)
    await store.insert_event_wait(wait_row("a", "acme:go"))
    await store.insert_event_wait(wait_row("b", "acme:go"))
    assert [w["id"] for w in await store.event_waits_of_types(["acme:go"])] == ["b"]
    await store.insert_event_wait(wait_row("c", "acme:*", token="2"))
    assert sorted(w["id"] for w in await store.event_waits_of_types(["acme:go", "acme:*"])) == ["b", "c"]
    assert await store.event_waits_of_types([]) == []
    assert await store.delete_event_waits(ids=["b"]) == 1
    await store.insert_event_wait(wait_row("d", "x:y", created_at="2020-01-01T00:00:00.000Z"))
    await store.delete_event_waits(created_before="2021-01-01T00:00:00.000Z")
    assert [w["id"] for w in await store.event_waits_of_types(["x:y", "acme:*"])] == ["c"]
    await store.delete_event_waits(run_id="r1")
    assert await store.event_waits_of_types(["acme:*"]) == []


@pytest.mark.asyncio
async def test_the_events_of_a_batch_are_matched_against_the_waits_read_once_match_and_filter_decide_expired_waits_are_dropped():
    store = await seeded(3, 3)
    signals: list = []
    waiters = waiters_for(store, signals)
    await store.insert_event_wait(wait_row("plain", "acme:go", step_id="a"))
    await store.insert_event_wait(wait_row("match-no", "acme:go", {"match": {"data.shop": "south"}}, step_id="b"))
    await store.insert_event_wait(wait_row("match-yes", "acme:go", {"match": {"data.shop": "north"}}, step_id="c"))
    await store.insert_event_wait(wait_row("filter-yes", "acme:go", {"filter": "data.n > 1"}, step_id="d"))
    await store.insert_event_wait(wait_row("expired", "acme:go", {"until": NOW.timestamp() * 1000 - 1}, step_id="e"))
    await waiters._process([event_of("acme:go", {"shop": "north", "n": 2})])
    assert sorted(s[1] for s in signals) == ["a", "c", "d"]
    # the delivered and the expired are gone; the one that did not match stays
    assert [w["id"] for w in await store.event_waits_of_types(["acme:go", "acme:*"])] == ["match-no"]


@pytest.mark.asyncio
async def test_a_row_is_deleted_by_whichever_process_ends_the_run_by_run_id_also_one_that_never_wrote_it():
    store = await seeded(3, 3)
    other = waiters_for(store, [])
    await store.insert_event_wait(wait_row("w1", "acme:go", step_id="a"))
    await store.insert_event_wait(wait_row("w2", "acme:go", step_id="a", run_id="r2"))
    await other.run_ended("r1")
    assert [w["id"] for w in await store.event_waits_of_types(["acme:go"])] == ["w2"]


@pytest.mark.asyncio
async def test_a_wait_of_a_run_that_lacks_the_type_permission_is_skipped_and_stays_one_that_holds_it_is_delivered_internal_types_need_events_admin():
    store = await seeded(3, 3)
    signals: list = []
    declared = {"acme:secret": SimpleNamespace(type="acme:secret", audience={"permission": "acme:read"}, source="x", triggers=None, local=None),
                "acme:inner": SimpleNamespace(type="acme:inner", audience="internal", source="x", triggers=None, local=None)}
    waiters = waiters_for(store, signals, events=declared.get)
    for id_, type_, permissions, step in (("no", "acme:secret", [], "a"), ("yes", "acme:secret", ["acme:read"], "b"), ("inner-no", "acme:inner", ["acme:read"], "c"),
                                          ("inner-yes", "acme:inner", ["events:admin"], "d")):
        await store.insert_event_wait(wait_row(id_, type_, {"permissions": permissions}, step_id=step))
    for type_ in ("acme:secret", "acme:inner"):
        await waiters._process([event_of(type_, id_=type_)])
    assert sorted(s[1] for s in signals) == ["b", "d"]
    assert waiters.skipped == 2
    assert sorted(w["id"] for w in await store.event_waits_of_types(["acme:secret", "acme:inner"])) == ["inner-no", "no"]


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


@pytest.mark.asyncio
async def test_a_signal_that_fails_on_a_store_blip_keeps_the_wait_and_fails_the_delivery_so_the_event_is_delivered_again():
    store = await seeded(3, 3)
    await store.insert_event_wait(wait_row("w1", "acme:go", step_id="a"))
    await store.insert_event_wait(wait_row("w2", "acme:go", step_id="b"))
    calls: list = []

    class Service:
        async def signal(self, run_id, node_id, visit, result):
            calls.append(node_id)
            if node_id == "a":
                raise RuntimeError("store blip")
            return True

    waiters = EventWaiters(service=lambda: Service(), store=store, event_bus=CliEventBus(), clock=lambda: NOW)
    with pytest.raises(RuntimeError, match="store blip"):
        await waiters._process([event_of("acme:go")])
    assert [w["id"] for w in await store.event_waits_of_types(["acme:go"])] == ["w1"]  # b was delivered and went; a stays for the redelivery
    calls.clear()

    class Healthy:
        async def signal(self, *a):
            return True

    waiters2 = EventWaiters(service=lambda: Healthy(), store=store, event_bus=CliEventBus(), clock=lambda: NOW)
    await waiters2._process([event_of("acme:go")])
    assert await store.event_waits_of_types(["acme:go"]) == []
