"""The flows stores: one suite run against the memory store and SQLite (and PostgreSQL when FLOWS_TEST_PG is set), then the counted
statements of the SQL store (contract section 9a) on a connection that records them, and two stores on one SQLite file."""

from __future__ import annotations

import copy
import os
import re
import sqlite3
from datetime import datetime, timedelta, timezone
from typing import Any, Awaitable, Callable, Optional

import pytest

from qodalis_server_databases import sqlite_connection
from qodalis_server_flows.memory_store import MemoryFlowsStore
from qodalis_server_flows.sql_store import SqlFlowsStore
from qodalis_server_flows.store import FlowNameTakenError, PageRequest

T0 = datetime(2026, 12, 24, 10, 0, 0, tzinfo=timezone.utc)


def at(seconds: int) -> str:
    moment = T0 + timedelta(seconds=seconds)
    return moment.strftime("%Y-%m-%dT%H:%M:%S.") + f"{moment.microsecond // 1000:03d}Z"


def paging(page: int = 1, size: int = 20) -> PageRequest:
    return PageRequest.of(page, size)


def definition(event: str = "a:b") -> dict[str, Any]:
    return {"schema": 1, "nodes": [{"id": "trigger", "type": "trigger.event", "config": {"event": event}}], "edges": []}


def empty_state() -> dict[str, Any]:
    return {"tokens": [], "vars": {}, "steps": {}, "visits": {}, "stepCount": 0}


_counter = [0]


def uid(prefix: str) -> str:
    _counter[0] += 1
    return f"{prefix}{_counter[0]:06d}"


def flow(**over: Any) -> dict[str, Any]:
    fid = over.get("id") or uid("f")
    base = {
        "id": fid, "name": f"flow-{fid}", "title": f"Flow {fid}", "description": "", "enabled": False, "publishedVersion": None, "hasDraftChanges": True,
        "trigger": {"type": "trigger.manual"}, "limits": {"maxConcurrentRuns": 10, "overlap": "queue", "maxQueued": 1000}, "runners": None, "scope": None, "origin": "ui", "originSource": None,
        "originDetail": None, "contentHash": None, "missing": False, "enabledBySource": False, "lastRun": None, "createdAt": at(0), "createdBy": "root",
        "updatedAt": at(0), "updatedBy": "root", "draft": definition(), "draftRevision": 1,
    }
    base.update(over)
    base["id"] = fid
    return base


def run(flow_id: str, **over: Any) -> dict[str, Any]:
    rid = over.get("id") or uid("r")
    base = {
        "id": rid, "flowId": flow_id, "flowName": f"flow-{flow_id}", "flowVersion": 1, "status": "queued", "error": None, "correlationId": f"c-{rid}", "hops": 0,
        "cancelRequested": False, "startedBy": None, "createdAt": at(1), "startedAt": None, "completedAt": None, "trigger": {"kind": "manual", "input": {"a": 1}},
        "input": {"a": 1}, "state": empty_state(), "output": None, "draftDefinition": None, "dedupKey": None, "wakeAt": None, "claimToken": None, "leaseUntil": None,
    }
    base.update(over)
    base["id"] = rid
    return base


def step(run_id: str, seq: int, **over: Any) -> dict[str, Any]:
    base = {"runId": run_id, "seq": seq, "nodeId": f"n{seq}", "type": "control.set", "status": "running", "visit": 1, "attempt": 1, "port": None, "input": {"seq": seq},
            "output": None, "error": None, "startedAt": at(2), "completedAt": None}
    base.update(over)
    return base


def unlimited(_flow_id: str) -> int:
    return 100


async def claim(store: Any, now: str, limit: int = 10, token: str = "tok1", lease: Optional[str] = None, max_concurrent: Callable[[str], int] = unlimited):
    return await store.claim_runs(now, limit, token, lease or at(1000), max_concurrent)


def ids(items: list[dict[str, Any]]) -> list[str]:
    return [i["id"] for i in items]


# ---------------------------------------------------------------------------------------------------------------------
# The shared suite

KINDS = ["memory", "sqlite"] + (["postgres"] if os.environ.get("FLOWS_TEST_PG") else [])


@pytest.fixture(params=KINDS)
async def store(request):
    if request.param == "memory":
        yield MemoryFlowsStore()
        return
    if request.param == "sqlite":
        db = sqlite3.connect(":memory:", check_same_thread=False)
        sql = SqlFlowsStore(sqlite_adapter(db))
        await sql.ready()
        yield sql
        await close_db(db)
        return
    from qodalis_server_databases.plugin import open_connection  # pragma: no cover - needs a PostgreSQL

    prefix = f"T{os.urandom(3).hex()}"  # pragma: no cover
    connection, close = await open_connection("postgres", os.environ["FLOWS_TEST_PG"], "")  # pragma: no cover
    sql = SqlFlowsStore(connection, table_prefix=prefix)  # pragma: no cover
    await sql.ready()  # pragma: no cover
    yield sql  # pragma: no cover
    async with connection.session() as session:  # pragma: no cover
        for table in ("FlowHooks", "FlowTaskActors", "FlowTasks", "FlowActions", "FlowRunSteps", "FlowRuns", "FlowVersions", "Flows"):  # pragma: no cover
            await session.exec(f'DROP TABLE IF EXISTS "{prefix}{table}"')  # pragma: no cover
    result = close()  # pragma: no cover
    if hasattr(result, "__await__"):  # pragma: no cover
        await result  # pragma: no cover


async def test_event_wait_counts_group_the_waits_per_flow_and_awaited_type_by_flow_name_then_type_and_honour_the_limit(store):
    """``GET /events/subscribers``: runs waiting for an event, counted per flow and type (a wait whose run or flow is gone is not counted)."""
    zed, alpha = flow(name="zed"), flow(name="alpha")
    await store.insert_flow(zed)
    await store.insert_flow(alpha)
    runs = [run(zed["id"]), run(zed["id"]), run(alpha["id"])]
    for r in runs:
        await store.insert_run(r)

    def wait(n: int, run_row: dict, type_: str) -> dict:
        return {"id": f"w{n}", "runId": run_row["id"], "stepId": "w", "tokenId": str(n), "type": type_, "matchJson": "{}", "createdAt": at(n)}

    for n, (r, type_) in enumerate([(runs[0], "acme:ping"), (runs[1], "acme:ping"), (runs[1], "acme:pong"), (runs[2], "acme:ping")], start=1):
        await store.insert_event_wait(wait(n, r, type_))
    expected = [
        {"flowId": alpha["id"], "flowName": "alpha", "type": "acme:ping", "count": 1},
        {"flowId": zed["id"], "flowName": "zed", "type": "acme:ping", "count": 2},
        {"flowId": zed["id"], "flowName": "zed", "type": "acme:pong", "count": 1},
    ]
    assert await store.event_wait_counts(10) == expected
    assert await store.event_wait_counts(2) == expected[:2]
    assert await store.event_wait_counts(0) == []


async def test_get_flow_finds_a_flow_by_id_and_by_name_and_answers_none_for_neither(store):
    f = flow(name="big-orders")
    await store.insert_flow(f)
    assert (await store.get_flow(f["id"]))["name"] == "big-orders"
    assert (await store.get_flow("big-orders"))["id"] == f["id"]
    assert await store.get_flow("nope") is None
    assert await store.get_flow(f["id"]) == f


async def test_insert_flow_with_a_taken_name_throws_name_taken_also_when_update_flow_renames_into_it(store):
    await store.insert_flow(flow(name="taken"))
    with pytest.raises(FlowNameTakenError):
        await store.insert_flow(flow(name="taken"))
    other = flow(name="other")
    await store.insert_flow(other)
    with pytest.raises(FlowNameTakenError):
        await store.update_flow({**other, "name": "taken"}, 1)
    assert (await store.get_flow(other["id"]))["name"] == "other"


async def test_update_flow_with_a_stale_revision_returns_false_and_changes_nothing(store):
    f = flow()
    await store.insert_flow(f)
    assert await store.update_flow({**f, "title": "Changed"}, 5) is False
    assert (await store.get_flow(f["id"]))["title"] == f["title"]
    assert (await store.get_flow(f["id"]))["draftRevision"] == 1


async def test_update_flow_bumps_the_revision_and_keeps_the_versions(store):
    f = flow()
    await store.insert_flow(f)
    await store.insert_version({"flowId": f["id"], "version": 1, "definition": definition(), "note": "first", "publishedAt": at(5), "publishedBy": "root"})
    assert await store.update_flow({**f, "title": "Second", "draft": definition("x:y"), "updatedAt": at(10)}, 1) is True
    assert await store.update_flow({**f, "title": "Third", "updatedAt": at(11)}, 1) is False
    read = await store.get_flow(f["id"])
    assert {k: read[k] for k in ("title", "draftRevision", "updatedAt", "createdAt", "createdBy")} == {"title": "Second", "draftRevision": 2, "updatedAt": at(10), "createdAt": at(0), "createdBy": "root"}
    assert read["draft"] == definition("x:y")
    assert (await store.get_version(f["id"], 1))["note"] == "first"


async def test_versions_get_version_and_list_versions_newest_first_without_the_definition_paged(store):
    f = flow()
    await store.insert_flow(f)
    for v in range(1, 6):
        await store.insert_version({"flowId": f["id"], "version": v, "definition": definition(f"e:{v}"), "note": None if v == 2 else f"v{v}", "publishedAt": at(v), "publishedBy": "root"})
    assert (await store.get_version(f["id"], 3))["definition"] == definition("e:3")
    assert await store.get_version(f["id"], 9) is None
    page = await store.list_versions(f["id"], paging(2, 2))
    assert page["total"] == 5
    assert [v["version"] for v in page["items"]] == [3, 2]
    assert page["items"][1] == {"flowId": f["id"], "version": 2, "note": None, "publishedAt": at(2), "publishedBy": "root"}
    assert "definition" not in page["items"][0]
    with pytest.raises(Exception):
        await store.insert_version({"flowId": f["id"], "version": 5, "definition": definition(), "note": None, "publishedAt": at(9), "publishedBy": None})


async def test_list_flows_filters_by_q_on_name_and_title_enabled_and_origin_pages_with_totals_and_carries_no_draft(store):
    await store.insert_flow(flow(name="alpha-sync", title="Sync the stock", enabled=True))
    await store.insert_flow(flow(name="beta", title="Nightly ALPHA report", enabled=False))
    await store.insert_flow(flow(name="gamma", title="Other", enabled=True, origin="code", originSource="files", originDetail="flows/gamma.flow.yaml"))
    await store.insert_flow(flow(name="delta_x%", title="100% sure", origin="code", originSource="embedded"))

    async def names(**q: Any) -> list[str]:
        return [f["name"] for f in (await store.list_flows(paging=paging(), **q))["items"]]

    assert await names() == ["alpha-sync", "beta", "delta_x%", "gamma"]
    assert await names(q="alpha") == ["alpha-sync", "beta"]
    assert await names(q="ALPHA") == ["alpha-sync", "beta"]
    assert await names(q="stock") == ["alpha-sync"]
    assert await names(q="%") == ["delta_x%"]
    assert await names(q="_x") == ["delta_x%"]
    assert await names(enabled=True) == ["alpha-sync", "gamma"]
    assert await names(enabled=False) == ["beta", "delta_x%"]
    assert await names(origin="ui") == ["alpha-sync", "beta"]
    assert await names(origin="code") == ["delta_x%", "gamma"]
    assert await names(origin="files") == ["gamma"]
    assert await names(q="alpha", enabled=True) == ["alpha-sync"]
    second = await store.list_flows(paging=paging(2, 3))
    assert second["total"] == 4
    assert [f["name"] for f in second["items"]] == ["gamma"]
    row = (await store.list_flows(paging=paging()))["items"][0]
    assert "draft" not in row and "draftRevision" not in row


async def test_set_flow_state_changes_state_columns_not_the_draft_or_its_revision_and_moves_updated_at(store):
    f = flow()
    await store.insert_flow(f)
    patch = {"enabled": True, "publishedVersion": 3, "draftChanged": False, "trigger": {"type": "trigger.event", "event": "a:*"}, "missing": True, "contentHash": "abc", "originSource": "files"}
    assert await store.set_flow_state(f["id"], patch, at(20), "bob") is True
    read = await store.get_flow(f["id"])
    assert (read["enabled"], read["publishedVersion"], read["hasDraftChanges"], read["trigger"], read["missing"], read["contentHash"], read["originSource"], read["updatedAt"], read["updatedBy"], read["draftRevision"]) == (
        True, 3, False, {"type": "trigger.event", "event": "a:*"}, True, "abc", "files", at(20), "bob", 1)
    assert read["draft"] == f["draft"]
    assert await store.set_flow_state("nope", {"enabled": True}, at(21)) is False
    await store.set_flow_state(f["id"], {}, at(22))
    assert (await store.get_flow(f["id"]))["updatedBy"] == "bob"


async def test_list_trigger_flows_answers_enabled_flows_with_a_published_version_trigger_columns_only(store):
    lim = {"maxConcurrentRuns": 3, "overlap": "skip", "maxQueued": 50}
    a = flow(name="a", enabled=True, publishedVersion=2, trigger={"type": "trigger.event", "event": "x:y", "filter": "data.n > 1"}, limits=lim)
    await store.insert_flow(a)
    await store.insert_flow(flow(name="b", enabled=False, publishedVersion=1))
    await store.insert_flow(flow(name="c", enabled=True, publishedVersion=None))
    d = flow(name="d", enabled=True, publishedVersion=1, trigger={"type": "trigger.schedule", "cron": "*/5 * * * *", "timeZone": "UTC"})
    await store.insert_flow(d)
    rows = sorted(await store.list_trigger_flows(), key=lambda r: r["name"])
    assert rows == [
        {"id": a["id"], "name": "a", "publishedVersion": 2, "trigger": {"type": "trigger.event", "event": "x:y", "filter": "data.n > 1"}, "limits": lim, "hasTriggerError": False},
        {"id": d["id"], "name": "d", "publishedVersion": 1, "trigger": {"type": "trigger.schedule", "cron": "*/5 * * * *", "timeZone": "UTC"}, "limits": {"maxConcurrentRuns": 10, "overlap": "queue", "maxQueued": 1000}, "hasTriggerError": False},
    ]


async def test_the_change_stamp_moves_on_every_write_that_matters_to_triggers_and_not_on_run_activity(store):
    assert await store.change_stamp() == {"count": 0, "latest": None}
    f = flow(updatedAt=at(1))
    await store.insert_flow(f)
    assert await store.change_stamp() == {"count": 1, "latest": at(1)}
    await store.update_flow({**f, "updatedAt": at(2)}, 1)
    assert (await store.change_stamp())["latest"] == at(2)
    await store.set_flow_state(f["id"], {"enabled": True}, at(3))
    s3 = await store.change_stamp()
    assert s3["latest"] == at(3)
    await store.insert_run(run(f["id"]))
    await claim(store, at(5), 5)
    assert await store.change_stamp() == s3
    await store.insert_flow(flow(updatedAt=at(1)))
    assert (await store.change_stamp())["count"] == 2
    await store.delete_flow(f["id"])
    assert await store.change_stamp() == {"count": 1, "latest": at(1)}


async def test_insert_run_with_an_existing_dedup_key_returns_false(store):
    f = flow()
    await store.insert_flow(f)
    assert await store.insert_run(run(f["id"], dedupKey="event:f:1")) is True
    assert await store.insert_run(run(f["id"], dedupKey="event:f:1")) is False
    assert await store.insert_run(run(f["id"], dedupKey=None)) is True
    assert await store.insert_run(run(f["id"], dedupKey=None)) is True
    assert (await store.list_runs(paging=paging()))["total"] == 3


async def test_insert_runs_skips_existing_dedup_keys_and_repeats_in_the_batch_and_counts_the_new_ones(store):
    f = flow()
    await store.insert_flow(f)
    await store.insert_run(run(f["id"], dedupKey="k1"))
    added = await store.insert_runs([run(f["id"], dedupKey="k1"), run(f["id"], dedupKey="k2"), run(f["id"], dedupKey="k2"), run(f["id"]), run(f["id"], dedupKey="k3")])
    assert added == 3
    assert (await store.list_runs(paging=paging()))["total"] == 4
    assert await store.insert_runs([]) == 0


async def test_claim_runs_takes_queued_due_waiting_and_lease_expired_running_runs_not_future_waits(store):
    f = flow()
    await store.insert_flow(f)
    queued = run(f["id"], createdAt=at(1))
    due_wait = run(f["id"], createdAt=at(2), status="waiting", wakeAt=at(40))
    future_wait = run(f["id"], createdAt=at(3), status="waiting", wakeAt=at(500))
    stale = run(f["id"], createdAt=at(4), status="running", claimToken="old", leaseUntil=at(30))
    live = run(f["id"], createdAt=at(5), status="running", claimToken="live", leaseUntil=at(900))
    released = run(f["id"], createdAt=at(6), status="running", claimToken=None, leaseUntil=None)
    finished = run(f["id"], createdAt=at(7), status="completed", completedAt=at(8))
    await store.insert_runs([queued, due_wait, future_wait, stale, live, released, finished])
    claimed = await claim(store, at(100), 10, "tok", at(160))
    assert ids(claimed) == [queued["id"], due_wait["id"], stale["id"], released["id"]]
    for r in claimed:
        assert (r["status"], r["claimToken"], r["leaseUntil"]) == ("running", "tok", at(160))
    assert claimed[0]["state"] == empty_state()
    assert claimed[0]["trigger"] == {"kind": "manual", "input": {"a": 1}}
    assert await claim(store, at(100), 10, "tok2") == []
    assert (await store.get_run(future_wait["id"]))["status"] == "waiting"


async def test_a_run_with_a_cancel_requested_is_claimed_at_once_a_waiting_one_whatever_its_wake_at_and_needs_no_slot(store):
    f = flow()
    await store.insert_flow(f)
    busy = run(f["id"], createdAt=at(1), status="running", claimToken="x", leaseUntil=at(900))
    waiting = run(f["id"], createdAt=at(2), status="waiting", wakeAt=at(9_000_000))
    queued = run(f["id"], createdAt=at(3))
    queued2 = run(f["id"], createdAt=at(4))
    far_wait = run(f["id"], createdAt=at(5), status="waiting", wakeAt=at(9_000_000))
    await store.insert_runs([busy, waiting, queued, queued2, far_wait])
    await store.request_cancel(waiting["id"])
    await store.request_cancel(queued2["id"])
    # The flow allows one run and holds one: queued waits for a slot, the cancelled ones do not
    claimed = await claim(store, at(100), 10, max_concurrent=lambda _: 1)
    assert ids(claimed) == [waiting["id"], queued2["id"]]
    assert all(r["cancelRequested"] for r in claimed)
    assert await claim(store, at(100), 10, "t2", max_concurrent=lambda _: 1) == []


async def test_run_counts_answers_queued_and_held_runs_of_the_given_flows_only_finished_ones_not(store):
    a, b = flow(name="a"), flow(name="b")
    await store.insert_flow(a)
    await store.insert_flow(b)
    await store.insert_runs([
        run(a["id"]), run(a["id"]), run(a["id"], status="running", claimToken="x", leaseUntil=at(900)), run(a["id"], status="waiting", wakeAt=at(900)),
        run(a["id"], status="completed", completedAt=at(3)), run(b["id"]),
    ])
    assert await store.run_counts([a["id"]]) == {a["id"]: {"queued": 2, "active": 2}}
    assert (await store.run_counts([a["id"], b["id"]]))[b["id"]] == {"queued": 1, "active": 0}
    assert await store.run_counts([]) == {}


async def test_claim_runs_takes_the_oldest_first_and_no_more_than_the_limit(store):
    f = flow()
    await store.insert_flow(f)
    await store.insert_runs([run(f["id"], createdAt=at(s)) for s in (3, 1, 4, 2, 5)])
    first = await claim(store, at(100), 2, "a")
    assert [r["createdAt"] for r in first] == [at(1), at(2)]
    second = await claim(store, at(100), 10, "b")
    assert [r["createdAt"] for r in second] == [at(3), at(4), at(5)]


async def test_claim_runs_respects_the_free_slots_of_each_flow_running_and_waiting_count_a_queued_run_needs_a_slot(store):
    a, b = flow(name="a"), flow(name="b")
    await store.insert_flow(a)
    await store.insert_flow(b)
    await store.insert_runs([
        run(a["id"], createdAt=at(1), status="running", claimToken="x", leaseUntil=at(900)), run(a["id"], createdAt=at(2), status="waiting", wakeAt=at(900)),
        run(a["id"], createdAt=at(3)), run(a["id"], createdAt=at(4)), run(b["id"], createdAt=at(5)), run(b["id"], createdAt=at(6)), run(b["id"], createdAt=at(7)),
    ])
    limit = lambda fid: 3 if fid == a["id"] else 2  # noqa: E731 - a allows 3 (2 held, 1 free); b allows 2
    claimed = await claim(store, at(100), 10, max_concurrent=limit)
    assert [r["createdAt"] for r in claimed] == [at(3), at(5), at(6)]
    assert await store.active_run_counts() == {a["id"]: 3, b["id"]: 2}
    assert (await store.active_run_counts([b["id"]]))[b["id"]] == 2
    assert await store.active_run_counts([]) == {}
    # Nothing frees up until a slot does: the capped flows' queued runs stay queued
    assert await claim(store, at(100), 10, "t2", max_concurrent=limit) == []
    assert await store.queued_run_count(a["id"]) == 1
    assert await store.queued_run_count(b["id"]) == 1
    assert await store.unfinished_run_count(a["id"]) == 4


async def test_a_flow_at_its_limit_does_not_starve_the_others_older_queued_runs_behind_it_are_looked_past(store):
    a, b = flow(name="a"), flow(name="b")
    await store.insert_flow(a)
    await store.insert_flow(b)
    await store.insert_runs([run(a["id"], createdAt=at(1), status="running", claimToken="x", leaseUntil=at(900)), *[run(a["id"], createdAt=at(s)) for s in (2, 3, 4)], run(b["id"], createdAt=at(5))])
    claimed = await claim(store, at(100), 1, max_concurrent=lambda fid: 1 if fid == a["id"] else 5)
    assert [r["flowId"] for r in claimed] == [b["id"]]


async def test_a_claimed_run_is_reclaimed_once_its_lease_expires_and_at_once_after_release_claim(store):
    f = flow()
    await store.insert_flow(f)
    r = run(f["id"])
    await store.insert_run(r)
    assert len(await claim(store, at(10), 5, "t1", at(70))) == 1
    assert await claim(store, at(69), 5, "t2", at(130)) == []
    again = await claim(store, at(71), 5, "t2", at(130))
    assert [(x["id"], x["claimToken"]) for x in again] == [(r["id"], "t2")]
    assert await store.release_claim(r["id"], "t1") is False
    assert await store.release_claim(r["id"], "t2") is True
    got = await store.get_run(r["id"])
    assert (got["claimToken"], got["leaseUntil"], got["status"]) == (None, None, "running")
    assert [x["claimToken"] for x in await claim(store, at(72), 5, "t3", at(140))] == ["t3"]


async def test_renew_lease_needs_the_claim_and_a_running_run(store):
    f = flow()
    await store.insert_flow(f)
    r = run(f["id"])
    await store.insert_run(r)
    await claim(store, at(10), 5, "t1", at(70))
    assert await store.renew_lease(r["id"], "other", at(200)) is False
    assert await store.renew_lease(r["id"], "t1", at(200)) is True
    assert (await store.get_run(r["id"]))["leaseUntil"] == at(200)
    assert await claim(store, at(100), 5, "t2") == []
    assert await store.renew_lease("nope", "t1", at(200)) is False


async def test_save_run_with_a_lost_claim_returns_false_and_writes_neither_the_run_nor_any_step(store):
    f = flow()
    await store.insert_flow(f)
    r = run(f["id"])
    await store.insert_run(r)
    [mine] = await claim(store, at(10), 5, "mine")
    changed = {**mine, "status": "completed", "output": {"done": True}, "completedAt": at(20), "claimToken": None, "leaseUntil": None}
    assert await store.save_run(changed, "someone-else", [step(r["id"], 1)]) is False
    got = await store.get_run(r["id"])
    assert (got["status"], got["output"]) == ("running", None)
    assert (await store.list_steps(r["id"], paging()))["total"] == 0
    assert (await store.get_flow(f["id"]))["lastRun"]["status"] == "queued"


async def test_save_run_is_one_checkpoint_the_run_step_inserts_and_updates_an_inserted_seq_that_exists_is_replaced_and_the_last_run(store):
    f = flow()
    await store.insert_flow(f)
    r = run(f["id"])
    await store.insert_run(r)
    [mine] = await claim(store, at(10), 5, "mine")
    state = {"tokens": [{"id": "t", "nodeId": "a", "visit": 1, "attempt": 1}], "vars": {"n": 1}, "steps": {"a": {"output": {"ok": True}}}, "visits": {"a": 1}, "stepCount": 1}
    assert await store.save_run({**mine, "state": state, "startedAt": at(10)}, "mine", [step(r["id"], 1), step(r["id"], 2)]) is True
    assert await store.save_run(
        {**mine, "state": state, "startedAt": at(10)}, "mine",
        [step(r["id"], 2, status="running", input={"replaced": True}), step(r["id"], 3)],
        [step(r["id"], 1, status="completed", port="out", output={"ok": True}, completedAt=at(11))],
    ) is True
    steps = await store.list_steps(r["id"], paging())
    assert [(s["seq"], s["status"]) for s in steps["items"]] == [(1, "completed"), (2, "running"), (3, "running")]
    first = steps["items"][0]
    assert (first["port"], first["output"], first["completedAt"]) == ("out", {"ok": True}, at(11))
    assert steps["items"][1]["input"] == {"replaced": True}
    assert (await store.get_run(r["id"]))["state"] == state
    assert (await store.get_flow(f["id"]))["lastRun"] == {"id": r["id"], "status": "running", "startedAt": at(10)}


async def test_list_steps_pages_by_seq(store):
    f = flow()
    await store.insert_flow(f)
    r = run(f["id"])
    await store.insert_run(r)
    [mine] = await claim(store, at(10), 5, "mine")
    await store.save_run(mine, "mine", [step(r["id"], s) for s in (5, 1, 3, 2, 4)])
    page = await store.list_steps(r["id"], paging(2, 2))
    assert page["total"] == 5
    assert [s["seq"] for s in page["items"]] == [3, 4]


async def test_the_last_run_columns_follow_the_newest_run_of_a_flow(store):
    f = flow()
    await store.insert_flow(f)
    assert (await store.get_flow(f["id"]))["lastRun"] is None
    old, newer = run(f["id"], createdAt=at(1)), run(f["id"], createdAt=at(5))
    await store.insert_run(newer)
    await store.insert_run(old)
    assert (await store.list_flows(paging=paging()))["items"][0]["lastRun"] == {"id": newer["id"], "status": "queued", "startedAt": at(5)}


async def test_the_last_run_columns_move_on_create_checkpoint_and_retry_not_on_claim(store):
    f = flow()
    await store.insert_flow(f)
    r = run(f["id"], createdAt=at(1))
    await store.insert_run(r)
    assert (await store.get_flow(f["id"]))["lastRun"] == {"id": r["id"], "status": "queued", "startedAt": at(1)}
    [mine] = await claim(store, at(10), 5, "mine")
    assert (await store.get_flow(f["id"]))["lastRun"]["status"] == "queued"  # a claim does not move it
    await store.save_run({**mine, "status": "failed", "startedAt": at(10), "completedAt": at(12), "error": {"code": "x", "message": "y"}, "claimToken": None, "leaseUntil": None}, "mine")
    assert (await store.get_flow(f["id"]))["lastRun"] == {"id": r["id"], "status": "failed", "startedAt": at(10)}
    await store.retry_run(r["id"], empty_state())
    assert (await store.get_flow(f["id"]))["lastRun"] == {"id": r["id"], "status": "queued", "startedAt": at(1)}


async def test_list_runs_filters_by_flow_status_and_dates_pages_newest_first_and_carries_no_state_trigger_input_or_output(store):
    a, b = flow(name="a"), flow(name="b")
    await store.insert_flow(a)
    await store.insert_flow(b)
    runs = [
        run(a["id"], createdAt=at(1), status="completed", completedAt=at(2), output={"big": True}),
        run(a["id"], createdAt=at(10), status="failed", completedAt=at(11), error={"code": "step_error", "message": "boom", "nodeId": "x"}),
        run(a["id"], createdAt=at(20)),
        run(b["id"], createdAt=at(30), status="completed", completedAt=at(31)),
    ]
    await store.insert_runs(runs)

    async def listed(**q: Any) -> list[str]:
        return ids((await store.list_runs(paging=paging(), **q))["items"])

    assert await listed() == [runs[3]["id"], runs[2]["id"], runs[1]["id"], runs[0]["id"]]
    assert await listed(flow_id=a["id"]) == [runs[2]["id"], runs[1]["id"], runs[0]["id"]]
    assert await listed(status="completed") == [runs[3]["id"], runs[0]["id"]]
    assert await listed(status=["failed", "queued"]) == [runs[2]["id"], runs[1]["id"]]
    assert await listed(from_=at(10), to=at(30)) == [runs[2]["id"], runs[1]["id"]]
    page = await store.list_runs(paging=paging(2, 3))
    assert page["total"] == 4
    assert ids(page["items"]) == [runs[0]["id"]]
    row = (await store.list_runs(flow_id=a["id"], status="failed", paging=paging()))["items"][0]
    assert row["error"] == {"code": "step_error", "message": "boom", "nodeId": "x"}
    for key in ("state", "trigger", "input", "output", "draftDefinition"):
        assert key not in row, key


async def test_request_cancel_sets_the_flag_on_an_unfinished_run_and_is_false_for_a_finished_or_unknown_one(store):
    f = flow()
    await store.insert_flow(f)
    queued, finished = run(f["id"]), run(f["id"], status="completed", completedAt=at(3))
    await store.insert_runs([queued, finished])
    assert await store.request_cancel(queued["id"]) is True
    assert (await store.get_run(queued["id"]))["cancelRequested"] is True
    assert await store.request_cancel(finished["id"]) is False
    assert (await store.get_run(finished["id"]))["cancelRequested"] is False
    assert await store.request_cancel("nope") is False


async def test_save_run_never_overwrites_a_cancel_requested_meanwhile_and_is_cancel_requested_reads_it(store):
    f = flow()
    await store.insert_flow(f)
    r = run(f["id"])
    await store.insert_run(r)
    [mine] = await claim(store, at(10), 5, "mine")
    assert await store.is_cancel_requested(r["id"]) is False
    await store.request_cancel(r["id"])
    assert await store.is_cancel_requested(r["id"]) is True
    assert await store.save_run({**mine, "cancelRequested": False, "state": {**mine["state"], "stepCount": 3}}, "mine") is True
    assert await store.is_cancel_requested(r["id"]) is True
    assert (await store.get_run(r["id"]))["state"]["stepCount"] == 3
    assert await store.is_cancel_requested("nope") is False


async def test_retry_run_puts_a_failed_or_timed_out_run_back_to_queued_with_a_new_state_and_nothing_else(store):
    f = flow()
    await store.insert_flow(f)
    failed = run(f["id"], status="failed", createdAt=at(3), startedAt=at(4), completedAt=at(5), error={"code": "x", "message": "y"}, output={"a": 1}, cancelRequested=True, wakeAt=at(9), claimToken="old", leaseUntil=at(1))
    timed_out = run(f["id"], status="timed_out", completedAt=at(5), error={"code": "run_timeout", "message": "t"})
    others = [run(f["id"], status=s, completedAt=at(5) if s in ("completed", "cancelled") else None) for s in ("completed", "cancelled", "queued", "running", "waiting")]
    await store.insert_runs([failed, timed_out, *others])
    state = {"tokens": [{"id": "t1", "nodeId": "bad", "visit": 2, "attempt": 1}], "vars": {"v": 1}, "steps": {}, "visits": {"bad": 2}, "stepCount": 4}
    back = await store.retry_run(failed["id"], state)
    expected = {"id": failed["id"], "status": "queued", "state": state, "error": None, "output": None, "startedAt": None, "completedAt": None, "wakeAt": None, "claimToken": None,
                "leaseUntil": None, "cancelRequested": False, "createdAt": at(3)}
    assert {k: back[k] for k in expected} == expected
    assert (await store.retry_run(timed_out["id"], state))["status"] == "queued"
    for other in others:
        assert await store.retry_run(other["id"], state) is None, other["status"]
    assert await store.retry_run("nope", state) is None
    assert (await store.get_run(others[0]["id"]))["status"] == "completed"


async def test_prune_runs_removes_finished_runs_and_their_steps_older_than_the_cutoff_in_batches_and_leaves_active_runs(store):
    f = flow()
    await store.insert_flow(f)
    old_runs = [run(f["id"], createdAt=at(s), status="failed" if s == 5 else "cancelled" if s == 4 else "completed", completedAt=at(s + 1)) for s in (1, 2, 3, 4, 5)]
    recent = run(f["id"], createdAt=at(100), status="completed", completedAt=at(101))
    active = [run(f["id"], createdAt=at(1)), run(f["id"], createdAt=at(1), status="waiting", wakeAt=at(999))]
    await store.insert_runs([*old_runs, recent, *active])
    # Steps of the old runs go with them: write some through a claim of a throwaway run first
    holder = run(f["id"], createdAt=at(1))
    await store.insert_run(holder)
    mine = next(r for r in await claim(store, at(1000), 50, "mine") if r["id"] == holder["id"])
    await store.save_run({**mine, "status": "completed", "completedAt": at(2), "claimToken": None, "leaseUntil": None}, "mine", [step(holder["id"], 1), step(holder["id"], 2)])
    assert await store.prune_runs(at(50), 2) == 6
    assert (await store.list_steps(holder["id"], paging()))["total"] == 0
    assert await store.get_run(old_runs[0]["id"]) is None
    assert await store.get_run(recent["id"]) is not None
    assert await store.get_run(active[0]["id"]) is not None
    assert await store.get_run(active[1]["id"]) is not None
    assert await store.prune_runs(at(50)) == 0


async def test_delete_flow_removes_its_versions_runs_and_steps_and_no_other_flows(store):
    a, b = flow(name="a"), flow(name="b")
    await store.insert_flow(a)
    await store.insert_flow(b)
    await store.insert_version({"flowId": a["id"], "version": 1, "definition": definition(), "note": None, "publishedAt": at(1), "publishedBy": None})
    await store.insert_version({"flowId": b["id"], "version": 1, "definition": definition(), "note": None, "publishedAt": at(1), "publishedBy": None})
    ra, rb = run(a["id"], dedupKey="ka"), run(b["id"], dedupKey="kb")
    await store.insert_runs([ra, rb])
    for r in await claim(store, at(10), 5, "t"):
        await store.save_run(r, "t", [step(r["id"], 1)])
    await store.delete_flow(a["id"])
    assert await store.get_flow(a["id"]) is None
    assert await store.get_version(a["id"], 1) is None
    assert await store.get_run(ra["id"]) is None
    assert (await store.list_steps(ra["id"], paging()))["total"] == 0
    assert await store.get_flow(b["id"]) is not None
    assert await store.get_version(b["id"], 1) is not None
    assert (await store.list_steps(rb["id"], paging()))["total"] == 1
    # The dedup key is free again
    assert await store.insert_run(run(b["id"], dedupKey="ka")) is True


async def test_keeps_the_filter_and_the_limits_with_the_flow_set_flow_state_and_update_flow_write_them_lists_read_them(store):
    f = flow(enabled=True, publishedVersion=1)
    await store.insert_flow(f)
    await store.set_flow_state(f["id"], {"trigger": {"type": "trigger.event", "event": "a:b", "filter": "data.x == 1"}, "limits": {"maxConcurrentRuns": 2, "overlap": "skip", "maxQueued": 7}}, at(5))
    got = await store.get_flow(f["id"])
    assert got["trigger"] == {"type": "trigger.event", "event": "a:b", "filter": "data.x == 1"}
    assert got["limits"] == {"maxConcurrentRuns": 2, "overlap": "skip", "maxQueued": 7}
    [row] = await store.list_trigger_flows()
    assert row["limits"] == {"maxConcurrentRuns": 2, "overlap": "skip", "maxQueued": 7}
    assert await store.update_flow({**got, "limits": {"maxConcurrentRuns": 9, "overlap": "queue", "maxQueued": 8}}, 1) is True
    assert (await store.list_flows(paging=paging()))["items"][0]["limits"] == {"maxConcurrentRuns": 9, "overlap": "queue", "maxQueued": 8}


async def test_survives_documents_of_every_shape_unicode_nested_large(store):
    draft = {"schema": 1, "nodes": [{"id": "trigger", "type": "trigger.manual", "config": {"text": 'a "quoted" \\ back\nslash', "list": [1, {"z": None}], "emoji": "😀"}}], "edges": []}
    f = flow(title="Ünïcode ✓ 日本語", draft=draft)
    await store.insert_flow(f)
    assert await store.get_flow(f["id"]) == f
    big = {"text": "x" * 300_000}
    r = run(f["id"], input=big, trigger={"kind": "event", "data": big})
    await store.insert_run(r)
    assert (await store.get_run(r["id"]))["input"] == big


async def test_records_do_not_alias_the_callers_objects(store):
    f = flow()
    await store.insert_flow(f)
    f["title"] = "mutated"
    read = await store.get_flow(f["id"])
    read["draft"]["nodes"].clear()
    again = await store.get_flow(f["id"])
    assert again["title"] != "mutated"
    assert len(again["draft"]["nodes"]) == 1


async def test_has_draft_changes_is_only_what_the_callers_write(store):
    f = flow(hasDraftChanges=False, publishedVersion=1)
    await store.insert_flow(f)
    assert (await store.get_flow(f["id"]))["hasDraftChanges"] is False
    await store.set_flow_state(f["id"], {"draftChanged": True}, at(2))
    assert (await store.get_flow(f["id"]))["hasDraftChanges"] is True
    # A trigger-only or limits-only patch leaves the flag alone
    await store.set_flow_state(f["id"], {"trigger": {"type": "trigger.manual"}}, at(3))
    assert (await store.get_flow(f["id"]))["hasDraftChanges"] is True


# ---------------------------------------------------------------------------------------------------------------------
# Memory only

async def test_memory_keeps_the_1000_newest_finished_runs_and_their_steps():
    store = MemoryFlowsStore()
    f = flow()
    await store.insert_flow(f)
    runs = [run(f["id"], createdAt=at(i), status="completed", completedAt=at(i + 1)) for i in range(1010)]
    for i in range(0, len(runs), 100):
        await store.insert_runs(runs[i:i + 100])
    assert (await store.list_runs(paging=paging(1, 1)))["total"] == 1000
    assert await store.get_run(runs[0]["id"]) is None
    assert await store.get_run(runs[9]["id"]) is None
    assert await store.get_run(runs[10]["id"]) is not None
    # Unfinished runs are never trimmed
    queued = run(f["id"], createdAt=at(0))
    await store.insert_run(queued)
    assert await store.get_run(queued["id"]) is not None


# ---------------------------------------------------------------------------------------------------------------------
# The SQL store: counted statements (section 9a) and two instances on one database

_ADAPTERS: dict = {}


def sqlite_adapter(db):
    """``sqlite_connection(db)``, remembered so that :func:`close_db` can wait for the statements that still run on its thread."""
    adapter = _ADAPTERS[id(db)] = sqlite_connection(db)
    return adapter


async def close_db(db) -> None:
    """Closes a connection made with :func:`sqlite_adapter` after its statements finished: ``sqlite3`` crashes the whole process (a segmentation fault) when
    a connection is closed while a statement runs on another thread."""
    adapter = _ADAPTERS.pop(id(db), None)
    if adapter is not None:
        await adapter.drain()
    db.close()


class Recording:
    """A ``QdSqlConnection`` that records every statement a store sends; ``after(sql, rows)`` runs once a statement answered and may
    replace its rows (to let another store act, or to hide a row)."""

    def __init__(self, inner: Any, after: Optional[Callable[[str, list], Awaitable[Optional[list]]]] = None) -> None:
        self.inner = inner
        self.dialect = inner.dialect
        self.database = getattr(inner, "database", None)
        self.statements: list[str] = []
        self.after = after

    def reset(self) -> None:
        self.statements.clear()

    def session(self) -> Any:
        from contextlib import asynccontextmanager

        outer = self

        @asynccontextmanager
        async def wrap():
            async with outer.inner.session() as session:
                yield _RecordingSession(outer, session)

        return wrap()


class _RecordingSession:
    def __init__(self, owner: Recording, session: Any) -> None:
        self.owner = owner
        self.session = session
        self.dialect = session.dialect

    async def query(self, sql: str, params: Any = ()) -> list:
        self.owner.statements.append(sql)
        rows = await self.session.query(sql, params)
        if self.owner.after is not None:
            replaced = await self.owner.after(sql, rows)
            if replaced is not None:
                return replaced
        return rows

    async def exec(self, script: str) -> None:
        self.owner.statements.append(script)
        await self.session.exec(script)


@pytest.fixture
async def counted():
    db = sqlite3.connect(":memory:", check_same_thread=False)
    rec = Recording(sqlite_adapter(db))
    sql = SqlFlowsStore(rec)
    await sql.ready()
    f = flow()
    await sql.insert_flow(f)
    rec.reset()
    yield rec, sql, f
    await close_db(db)


async def test_listing_flows_and_runs_reads_no_document_column(counted):
    rec, sql, f = counted
    await sql.insert_run(run(f["id"]))
    rec.reset()
    await sql.list_flows(paging=paging())
    await sql.list_flows(q="x", enabled=True, origin="files", paging=paging())
    await sql.list_runs(paging=paging())
    await sql.list_runs(flow_id=f["id"], status="queued", paging=paging())
    await sql.list_versions(f["id"], paging())
    await sql.list_trigger_flows()
    await sql.change_stamp()
    reads = [s for s in rec.statements if s.lstrip().upper().startswith("SELECT")]
    assert len(reads) >= 10
    for statement in reads:
        assert "SELECT *" not in statement.upper().replace("SELECT  ", "SELECT "), statement
        for document in ("DraftJson", "DefinitionJson", "TriggerJson", "InputJson", "StateJson", "OutputJson", "DraftDefinitionJson"):
            assert document not in statement, f"{document} in {statement}"


async def test_a_claim_tick_with_nothing_due_makes_one_query(counted):
    rec, sql, f = counted
    await sql.insert_run(run(f["id"], status="waiting", wakeAt=at(999)))
    await sql.insert_run(run(f["id"], status="running", claimToken="x", leaseUntil=at(999)))
    rec.reset()
    assert await claim(sql, at(10), 10) == []
    assert len(rec.statements) == 1


async def test_a_claim_tick_with_work_takes_one_candidate_query_one_grouped_count_and_one_transaction(counted):
    rec, sql, f = counted
    await sql.insert_runs([run(f["id"], createdAt=at(s)) for s in (1, 2, 3)])
    rec.reset()
    claimed = await claim(sql, at(10), 10)
    assert len(claimed) == 3
    kinds = [s.strip().split()[0].upper() for s in rec.statements]
    assert kinds == ["SELECT", "SELECT", "BEGIN", "UPDATE", "SELECT", "COMMIT"]
    assert "GROUP BY" in rec.statements[1].upper()


async def test_the_claim_is_one_conditional_update_that_repeats_the_due_condition(counted):
    rec, sql, f = counted
    await sql.insert_runs([run(f["id"], createdAt=at(s)) for s in (1, 2, 3)])
    rec.reset()
    await claim(sql, at(10), 10)
    updates = [s for s in rec.statements if s.strip().upper().startswith("UPDATE")]
    assert len(updates) == 1
    for part in ("'queued'", "'waiting'", "WakeAt", "LeaseUntil", "'running'"):
        assert part in updates[0], part


async def test_a_checkpoint_is_one_transaction(counted):
    rec, sql, f = counted
    r = run(f["id"])
    await sql.insert_run(r)
    [mine] = await claim(sql, at(10), 5, "mine")
    rec.reset()
    assert await sql.save_run({**mine, "startedAt": at(10)}, "mine", [step(r["id"], 1), step(r["id"], 2)], [step(r["id"], 1, status="completed", completedAt=at(11))]) is True
    assert len([s for s in rec.statements if s.strip().upper().startswith("BEGIN")]) == 1
    assert len([s for s in rec.statements if s.strip().upper().startswith("COMMIT")]) == 1
    assert rec.statements[0].upper().startswith("BEGIN")
    assert rec.statements[-1].upper().startswith("COMMIT")
    assert not any("ROLLBACK" in s.upper() for s in rec.statements)
    # A lost claim is also one transaction, committed empty, and writes nothing
    rec.reset()
    assert await sql.save_run({**mine, "status": "completed"}, "lost", [step(r["id"], 3)]) is False
    assert [s for s in rec.statements if s.strip().upper().startswith(("INSERT", "UPDATE", "DELETE"))] == []


async def test_the_active_run_count_is_one_grouped_query(counted):
    rec, sql, f = counted
    g = flow(name="g")
    await sql.insert_flow(g)
    await sql.insert_runs([run(f["id"], status="running", claimToken="x", leaseUntil=at(900)), run(g["id"], status="waiting", wakeAt=at(900)), run(g["id"], status="waiting", wakeAt=at(900))])
    rec.reset()
    counts = await sql.active_run_counts([f["id"], g["id"]])
    assert len(rec.statements) == 1
    assert "GROUP BY" in rec.statements[0].upper()
    assert counts == {f["id"]: 1, g["id"]: 2}


async def test_the_runs_table_has_the_indexes_of_the_contract_including_created_at_for_the_newest_first_listing():
    db = sqlite3.connect(":memory:", check_same_thread=False)
    sql = SqlFlowsStore(sqlite_adapter(db))
    await sql.ready()
    names = sorted(r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type = 'index' AND tbl_name = 'QdFlowRuns' AND name LIKE 'IX_%'"))
    assert names == ["IX_QdFlowRuns_CompletedAt", "IX_QdFlowRuns_CreatedAt", "IX_QdFlowRuns_FlowId_CreatedAt", "IX_QdFlowRuns_Status_CreatedAt", "IX_QdFlowRuns_Status_FlowId", "IX_QdFlowRuns_Status_WakeAt"]
    uniques = sorted(r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type = 'index' AND name LIKE 'UX_%'"))
    assert uniques == ["UX_QdFlowActions_Name", "UX_QdFlowHooks_FlowId", "UX_QdFlowRuns_DedupKey", "UX_QdFlowTasks_Visit", "UX_QdFlows_Name"]
    plan = " ".join(r[3] for r in db.execute('EXPLAIN QUERY PLAN SELECT "Id" FROM "QdFlowRuns" ORDER BY "CreatedAt" DESC, "Id" DESC LIMIT 20'))
    assert "IX_QdFlowRuns_CreatedAt" in plan
    await close_db(db)


async def test_a_batch_of_runs_is_one_transaction_multi_row_inserts_of_50_and_one_last_run_update_per_flow(counted):
    rec, sql, f = counted
    g = flow(name="g")
    await sql.insert_flow(g)
    rec.reset()
    batch = [run(f["id"] if s % 2 else g["id"], createdAt=at(s), dedupKey=f"k{s}") for s in range(1, 121)]
    assert await sql.insert_runs(batch) == 120
    assert len([s for s in rec.statements if s.strip().upper().startswith("BEGIN")]) == 1
    inserts = [s for s in rec.statements if s.strip().upper().startswith("INSERT")]
    assert len(inserts) == 3  # 50 + 50 + 20
    assert [s.count("(?,") for s in inserts] == [50, 50, 20]
    last = [s for s in rec.statements if s.strip().upper().startswith("UPDATE") and "LastRunId" in s]
    assert len(last) == 2  # one per flow
    assert (await sql.get_flow(f["id"]))["lastRun"]["startedAt"] == at(119)
    assert (await sql.get_flow(g["id"]))["lastRun"]["startedAt"] == at(120)
    rec.reset()
    await sql.insert_flow(flow())
    assert len(rec.statements) == 1


async def test_a_runs_list_filtered_by_statuses_is_a_union_of_one_indexed_query_per_status_same_answers_as_memory():
    db = sqlite3.connect(":memory:", check_same_thread=False)
    rec = Recording(sqlite_adapter(db))
    sql = SqlFlowsStore(rec)
    await sql.ready()
    memory = MemoryFlowsStore()
    f, g = flow(), flow(name="other")
    statuses = ["queued", "completed", "failed", "cancelled"]
    for store_ in (sql, memory):
        await store_.insert_flow(copy.deepcopy(f))
        await store_.insert_flow(copy.deepcopy(g))
        for i in range(120):
            await store_.insert_run(run(f["id"] if i % 2 else g["id"], id=f"r{i:03d}", status=statuses[i % 4], createdAt=at(i)))
    rec.reset()
    queries = [
        {"status": ["queued", "failed"], "paging": paging(1, 10)},
        {"status": ["completed", "failed", "cancelled"], "paging": paging(3, 7)},
        {"status": ["queued", "failed"], "flow_id": f["id"], "paging": paging(1, 50)},
        {"status": ["queued", "cancelled"], "from_": at(20), "to": at(100), "paging": paging(2, 5)},
    ]
    for query in queries:
        a, b = await sql.list_runs(**query), await memory.list_runs(**query)
        assert a["total"] == b["total"]
        assert ids(a["items"]) == ids(b["items"])
    lists = [s for s in rec.statements if "UNION ALL" in s and "SUM(" not in s]
    counts = [s for s in rec.statements if "SUM(" in s]
    assert len(lists) == 4 and len(counts) == 4
    for statement in [*lists, *counts]:
        # One branch per status; the plan never walks the whole runs table: every branch searches it by an index
        plan = [r[3] for r in db.execute("EXPLAIN QUERY PLAN " + statement, ["queued"] * statement.count("?"))]
        assert not any(d.startswith("SCAN QdFlowRuns") and "USING" not in d for d in plan), plan
        assert len([d for d in plan if d.startswith("SEARCH QdFlowRuns USING")]) >= statement.count("UNION ALL"), plan
    await close_db(db)


async def test_cancelling_a_waiting_run_sets_its_wake_at_to_the_epoch(store):
    f = flow()
    await store.insert_flow(f)
    waiting = run(f["id"], status="waiting", wakeAt=at(9_000_000))
    await store.insert_run(waiting)
    await store.request_cancel(waiting["id"])
    got = await store.get_run(waiting["id"])
    if store.kind == "sql":
        assert got["wakeAt"] == "1970-01-01T00:00:00.000Z"
    assert ids(await claim(store, at(1))) == [waiting["id"]]


async def test_the_migration_source_is_qd_flows_and_the_tables_follow_the_prefix_options():
    db = sqlite3.connect(":memory:", check_same_thread=False)
    sql = SqlFlowsStore(sqlite_adapter(db), table_prefix="Acme")
    await sql.ready()
    assert sql.migration_source.name == "qd-flows"
    assert sql.names == {"Flows": "AcmeFlows", "FlowVersions": "AcmeFlowVersions", "FlowRuns": "AcmeFlowRuns", "FlowRunSteps": "AcmeFlowRunSteps", "FlowActions": "AcmeFlowActions", "FlowTasks": "AcmeFlowTasks", "FlowTaskActors": "AcmeFlowTaskActors", "FlowHooks": "AcmeFlowHooks", "FlowEventWaits": "AcmeFlowEventWaits"}
    tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type = 'table' AND name LIKE 'Acme%'")}
    assert set(sql.names.values()) <= tables  # and the databases plugin's history tables (the same prefix)
    await sql.ready()  # idempotent
    await close_db(db)


# -- two stores on one SQLite file ---------------------------------------------------------------------------------------

async def open_store(path: str, after: Optional[Callable] = None):
    db = sqlite3.connect(path, check_same_thread=False)
    db.execute("PRAGMA busy_timeout = 5000")
    rec = Recording(sqlite_adapter(db), after)
    sql = SqlFlowsStore(rec)
    await sql.ready()
    return db, sql


async def test_a_run_is_claimed_by_exactly_one(tmp_path):
    db_a, a = await open_store(str(tmp_path / "one.db"))
    db_b, b = await open_store(str(tmp_path / "one.db"))
    f = flow()
    await a.insert_flow(f)
    await a.insert_runs([run(f["id"], createdAt=at(i)) for i in range(30)])
    from_a = await claim(a, at(100), 20, "A", at(200))
    from_b = await claim(b, at(100), 20, "B", at(200))
    assert (len(from_a), len(from_b)) == (20, 10)
    assert len(set(ids(from_a) + ids(from_b))) == 30
    # What A holds, B cannot save, and the reverse
    assert await b.save_run({**from_a[0], "status": "completed"}, "B") is False
    assert await a.save_run({**from_a[0], "status": "completed"}, "A") is True
    db_a.close()
    db_b.close()


async def test_a_run_another_instance_claims_between_the_candidate_query_and_the_update_is_not_claimed_twice(tmp_path):
    other: dict[str, Any] = {}
    acted = {"done": False}

    async def after(sql: str, rows: list) -> None:
        # After A has read its candidates, B claims them all
        if not acted["done"] and "UNION ALL" in sql:
            acted["done"] = True
            await claim(other["store"], at(100), 50, "B", at(200))

    db_a, a = await open_store(str(tmp_path / "race.db"), after)
    db_b, b = await open_store(str(tmp_path / "race.db"))
    other["store"] = b
    f = flow()
    await a.insert_flow(f)
    await a.insert_runs([run(f["id"], createdAt=at(i)) for i in range(5)])
    from_a = await claim(a, at(100), 50, "A", at(200))
    assert acted["done"] is True
    assert from_a == []
    first = (await a.list_runs(paging=paging()))["items"][0]
    assert (await b.get_run(first["id"]))["claimToken"] == "B"
    assert len([r for r in (await a.list_runs(paging=paging(1, 50)))["items"] if r["status"] == "running"]) == 5
    db_a.close()
    db_b.close()


async def test_a_schedule_that_fires_on_both_instances_creates_one_run_the_dedup_key(tmp_path):
    db_a, a = await open_store(str(tmp_path / "two.db"))
    db_b, b = await open_store(str(tmp_path / "two.db"))
    f = flow()
    await a.insert_flow(f)
    key = f"schedule:{f['id']}:2026-12-24T10:00"
    assert await a.insert_run(run(f["id"], dedupKey=key)) is True
    assert await b.insert_run(run(f["id"], dedupKey=key)) is False
    assert await b.insert_runs([run(f["id"], dedupKey=key)]) == 0
    assert (await a.list_runs(paging=paging()))["total"] == 1
    db_a.close()
    db_b.close()


async def test_a_unique_violation_on_a_dedup_key_a_race_the_check_missed_is_the_same_as_an_existing_key(tmp_path):
    # The check of A is blind: it sees no key, so the insert meets the unique index
    async def blind(sql: str, rows: list) -> Optional[list]:
        return [] if sql.startswith('SELECT "DedupKey"') else None

    db, a = await open_store(str(tmp_path / "blind.db"), blind)
    f = flow()
    await a.insert_flow(f)
    key = "event:f:1"
    assert await a.insert_run(run(f["id"], dedupKey=key)) is True
    assert await a.insert_run(run(f["id"], dedupKey=key)) is False
    assert await a.insert_runs([run(f["id"], dedupKey=key), run(f["id"], dedupKey="event:f:2"), run(f["id"])]) == 2
    assert (await a.list_runs(paging=paging()))["total"] == 3
    await close_db(db)


async def test_the_same_claim_made_by_two_stores_at_the_same_moment_is_won_by_exactly_one(tmp_path):
    """The interleaving of the claim's two steps: the other store claims after this store's candidate read, repeatedly."""
    db_a, a = await open_store(str(tmp_path / "once.db"))
    db_b, b = await open_store(str(tmp_path / "once.db"))
    f = flow()
    await a.insert_flow(f)
    only = run(f["id"])
    await a.insert_run(only)
    winners = [len(await claim(a, at(10), 5, "A", at(60))), len(await claim(b, at(10), 5, "B", at(60)))]
    assert sorted(winners) == [0, 1]
    db_a.close()
    db_b.close()


# -- custom actions -------------------------------------------------------------------------------------------------------

def _action(name: str, title: Optional[str] = None, at: str = "2026-12-24T10:00:00.000Z") -> dict[str, Any]:
    return {"id": f"id-{name}", "name": name, "title": title or name, "group": "Custom", "definition": {"name": name, "run": {"type": "command", "commands": ["echo"]}}, "revision": 1,
            "createdAt": at, "createdBy": "ann", "updatedAt": at, "updatedBy": "ann"}


async def test_actions_insert_get_list_update_with_the_revision_guard_delete_and_the_stamp(store: Any) -> None:
    assert await store.action_stamp() == {"count": 0, "latest": None}
    await store.insert_action(_action("b", "Bee"))
    await store.insert_action(_action("a", "100% sure_", "2026-12-24T11:00:00.000Z"))
    with pytest.raises(FlowNameTakenError):
        await store.insert_action({**_action("a"), "id": "other"})
    assert [x["name"] for x in await store.all_actions()] == ["a", "b"]
    assert (await store.get_action("id-b"))["name"] == "b" and (await store.get_action("b"))["id"] == "id-b" and await store.get_action("zzz") is None
    listed = await store.list_actions(None, PageRequest.of(1, 1))
    assert [x["name"] for x in listed["items"]] == ["a"] and listed["total"] == 2
    assert [x["name"] for x in (await store.list_actions("BEE"))["items"]] == ["b"]
    assert [x["name"] for x in (await store.list_actions("100%"))["items"]] == ["a"]  # the percent sign is not a wildcard
    assert (await store.list_actions("%"))["total"] == 1 and (await store.list_actions("_"))["total"] == 1
    stamp = await store.action_stamp()
    assert stamp["count"] == 2 and re.fullmatch(r"2026-12-24T11:00:00\.000Z(#\d+)?", stamp["latest"])
    changed = {**_action("b", "Bee 2", "2026-12-24T12:00:00.000Z"), "createdBy": "mallory"}
    assert await store.update_action(changed, 2) is False
    assert await store.update_action(changed, 1) is True
    got = await store.get_action("b")
    assert got["revision"] == 2 and got["title"] == "Bee 2" and got["createdBy"] == "ann" and got["updatedAt"] == "2026-12-24T12:00:00.000Z"
    assert await store.update_action(changed, 1) is False
    await store.delete_action("id-b")
    assert await store.get_action("b") is None and (await store.action_stamp())["count"] == 1


# -- signals, tasks, webhook tokens and runners ---------------------------------------------------------------------------

async def test_signal_run_delivers_a_result_to_a_run_parked_for_a_signal_once_and_makes_it_due(store: Any) -> None:
    f = flow()
    await store.insert_flow(f)

    def parked(run_id: str, signal: bool) -> dict[str, Any]:
        token = {"id": "t", "nodeId": "ask", "visit": 2, "attempt": 1, "wait": True, **({"signal": True} if signal else {})}
        return run(f["id"], id=run_id, status="waiting", wakeAt="9999-12-31T23:59:59.999Z", state={"tokens": [token], "vars": {}, "steps": {}, "visits": {"ask": 2}, "stepCount": 1})

    await store.insert_run(parked("r1", True))
    await store.insert_run(parked("r2", False))
    await store.insert_run(run(f["id"], id="r3"))
    for args in (("r1", "ask", 1), ("r1", "x", 2), ("r2", "ask", 2), ("r3", "ask", 2), ("nope", "ask", 2)):
        assert await store.signal_run(*args, {"port": "yes"}, at(50)) == "not_waiting", args
    assert await store.signal_run("r1", "ask", 2, {"port": "yes", "output": {"a": 1}}, at(50)) == "delivered"
    assert await store.signal_run("r1", "ask", 2, {"port": "no"}, at(60)) == "not_waiting"
    read = await store.get_run("r1")
    assert read["status"] == "waiting" and read["wakeAt"] == at(50) and read["state"]["tokens"][0]["result"] == {"port": "yes", "output": {"a": 1}}


def _task(task_id: str, **over: Any) -> dict[str, Any]:
    digits = "".join(c for c in task_id if c.isdigit())
    return {"id": task_id, "runId": f"run-{task_id}", "flowId": "f", "flowName": "refunds", "nodeId": "approve", "visit": 1, "title": f"Task {task_id}", "description": None,
            "form": [{"name": "note", "type": "text"}], "outcomes": [{"name": "approve"}, {"name": "reject"}], "actors": {"groups": ["finance"]}, "status": "open", "claimedBy": None,
            "claimedAt": None, "completedBy": None, "completedAt": None, "outcome": None, "values": None, "comment": None, "dueAt": None, "remindAt": None,
            "createdAt": at(int(digits) if digits else 1), **over}


async def test_tasks_insert_once_per_visit_list_mine_count_claim_release_complete_close_reassign_due_and_reminders(store: Any) -> None:
    ann, bob = {"id": "u-ann", "name": "ann"}, {"id": "u-bob", "name": "bob"}
    assert await store.insert_task(_task("t1")) is True
    assert await store.insert_task({**_task("t1x"), "runId": "run-t1"}) is False
    await store.insert_task(_task("t2", actors={"users": ["Ann"]}))
    await store.insert_task(_task("t3", actors={"permission": "flows:admin"}, dueAt=at(10), remindAt=at(5)))
    await store.insert_task(_task("t4", actors={"groups": ["ops"]}))
    assert await store.get_task("t1") == _task("t1")
    assert (await store.get_task_by_visit("run-t2", "approve", 1))["id"] == "t2"
    mine = {"userId": ann["id"], "keys": [{"kind": "group", "value": "finance"}, {"kind": "user", "value": "ann"}, {"kind": "permission", "value": "flows:admin"}]}
    assert ids((await store.list_tasks(mine=mine, paging=paging()))["items"]) == ["t3", "t2", "t1"]
    assert (await store.list_tasks(paging=paging()))["total"] == 4
    assert ids((await store.list_tasks(mine=mine, flow="refunds", status=["open"], paging=paging(1, 2)))["items"]) == ["t3", "t2"]
    assert (await store.list_tasks(flow="other", paging=paging()))["total"] == 0
    by_run = await store.list_tasks(run="run-t2", paging=paging())
    assert ids(by_run["items"]) == ["t2"] and by_run["total"] == 1
    assert (await store.list_tasks(run="run-t2", mine=mine, status=["open"], paging=paging()))["total"] == 1
    assert (await store.list_tasks(run="run-t4", mine=mine, paging=paging()))["total"] == 0
    assert (await store.list_tasks(run="nope", paging=paging()))["total"] == 0
    assert await store.count_tasks(mine) == {"open": 3, "claimedByMe": 0, "claimedByOthers": 0}
    assert sorted(await store.open_task_permissions()) == ["flows:admin"]
    assert await store.claim_task("t1", ann, at(20)) is True
    assert await store.claim_task("t1", bob, at(21)) is False
    assert await store.claim_task("t1", ann, at(22)) is True
    assert (await store.get_task("t1"))["claimedBy"] == ann
    assert await store.count_tasks(mine) == {"open": 3, "claimedByMe": 1, "claimedByOthers": 0}
    assert (await store.list_tasks(mine={"userId": bob["id"], "keys": []}, paging=paging()))["total"] == 0
    assert await store.release_task("t1", bob["id"]) is False
    assert await store.release_task("t1", ann["id"]) is True
    assert await store.release_task("t1", None) is False
    await store.claim_task("t1", ann, at(23))
    assert await store.complete_task("t1", bob, {"outcome": "approve", "values": None, "comment": None}, at(24)) is False
    assert await store.complete_task("t1", ann, {"outcome": "approve", "values": {"note": "ok"}, "comment": "fine"}, at(25)) is True
    assert await store.complete_task("t1", ann, {"outcome": "reject", "values": None, "comment": None}, at(26)) is False
    done = await store.get_task("t1")
    assert (done["status"], done["outcome"], done["values"], done["comment"], done["completedBy"], done["completedAt"]) == ("completed", "approve", {"note": "ok"}, "fine", ann, at(25))
    assert await store.count_tasks(mine) == {"open": 2, "claimedByMe": 0, "claimedByOthers": 0}
    assert await store.reassign_task("t4", {"users": ["bob"]}) is True
    assert ids((await store.list_tasks(mine={"userId": bob["id"], "keys": [{"kind": "user", "value": "bob"}]}, paging=paging()))["items"]) == ["t4"]
    assert (await store.list_tasks(mine={"userId": ann["id"], "keys": [{"kind": "group", "value": "ops"}]}, status=["open"], paging=paging()))["total"] == 0
    assert len(await store.due_tasks(at(9), 10)) == 0
    assert ids(await store.due_tasks(at(10), 10)) == ["t3"]
    assert ids(await store.remindable_tasks(at(6), 10)) == ["t3"]
    await store.clear_remind("t3")
    assert len(await store.remindable_tasks(at(6), 10)) == 0
    assert await store.close_task("t3", "expired", at(11)) is True
    assert await store.close_task("t3", "cancelled", at(12)) is False
    assert (await store.get_task("t3"))["status"] == "expired"
    assert [(t["id"], t["status"]) for t in await store.close_tasks_of_run("run-t2", at(30))] == [("t2", "cancelled")]
    assert await store.close_tasks_of_run("run-t2", at(31)) == []
    assert await store.reassign_task("t2", {"users": ["x"]}) is False


async def test_webhook_tokens_belong_to_one_flow_are_replaced_by_set_hook_and_go_with_the_flow(store: Any) -> None:
    a, b = flow(name="a"), flow(name="b")
    await store.insert_flow(a)
    await store.insert_flow(b)
    assert await store.hook_of_flow(a["id"]) is None and await store.flow_of_hook("x" * 64) is None
    assert await store.set_hook(a["id"], "1" * 64, at(1)) is True
    assert await store.hook_of_flow(a["id"]) == "1" * 64 and await store.flow_of_hook("1" * 64) == a["id"]
    # a token is unique across flows
    assert await store.set_hook(b["id"], "1" * 64, at(2)) is False
    # rotating replaces the old token
    assert await store.set_hook(a["id"], "2" * 64, at(3)) is True
    assert await store.flow_of_hook("1" * 64) is None and await store.flow_of_hook("2" * 64) == a["id"]
    await store.delete_flow(a["id"])
    assert await store.flow_of_hook("2" * 64) is None


async def test_runners_are_kept_with_the_flow_row_and_listed_without_the_document(store: Any) -> None:
    f = flow(name="gated", runners={"users": ["ann"], "groups": ["ops"]})
    await store.insert_flow(f)
    assert (await store.get_flow(f["id"]))["runners"] == {"users": ["ann"], "groups": ["ops"]}
    assert (await store.list_flows(paging=paging()))["items"][0]["runners"] == {"users": ["ann"], "groups": ["ops"]}
    await store.set_flow_state(f["id"], {"runners": {"permission": "flows:run"}}, at(5))
    assert (await store.get_flow(f["id"]))["runners"] == {"permission": "flows:run"}
    await store.set_flow_state(f["id"], {"runners": None}, at(6))
    assert (await store.get_flow(f["id"]))["runners"] is None


async def test_signal_run_keeps_a_signal_for_a_step_that_is_still_executing_and_save_run_hands_it_over_as_the_run_parks(store: Any) -> None:
    f = flow()
    await store.insert_flow(f)

    def running(run_id: str) -> dict[str, Any]:
        return run(f["id"], id=run_id, status="running", claimToken=f"c-{run_id}", leaseUntil=at(100),
                   state={"tokens": [{"id": "t", "nodeId": "ask", "visit": 1, "attempt": 1}], "vars": {}, "steps": {}, "visits": {"ask": 1}, "stepCount": 1})

    await store.insert_run(running("k1"))
    await store.insert_run(running("k2"))
    # the token is on the step but not parked: kept, once per visit; another node or visit is not kept
    assert await store.signal_run("k1", "ask", 1, {"port": "approve", "output": {"by": "ann"}}, at(50)) == "recorded"
    assert await store.signal_run("k1", "ask", 1, {"port": "reject"}, at(51)) == "recorded"
    assert await store.signal_run("k1", "other", 1, {"port": "approve"}, at(50)) == "not_waiting"
    assert await store.signal_run("k1", "ask", 2, {"port": "approve"}, at(50)) == "not_waiting"
    read = await store.get_run("k1")
    assert read["status"] == "running"
    # the park: the kept signal (the first one) is in the token and the run is due at once
    parked = {**read, "status": "waiting", "wakeAt": "9999-12-31T23:59:59.999Z", "claimToken": None, "leaseUntil": None,
              "state": {**read["state"], "tokens": [{"id": "t", "nodeId": "ask", "visit": 1, "attempt": 1, "wait": True, "signal": True}]}}
    assert await store.save_run(parked, "c-k1") is True
    after = await store.get_run("k1")
    assert after["status"] == "waiting" and after["state"]["tokens"][0]["result"] == {"port": "approve", "output": {"by": "ann"}}
    assert after["wakeAt"] < at(1)
    # taken once: a second signal finds the token with its result
    assert await store.signal_run("k1", "ask", 1, {"port": "reject"}, at(60)) == "not_waiting"
    # a run that ends with a kept signal drops it with the run
    assert await store.signal_run("k2", "ask", 1, {"port": "approve"}, at(50)) == "recorded"
    k2 = await store.get_run("k2")
    assert await store.save_run({**k2, "status": "failed", "claimToken": None, "leaseUntil": None, "completedAt": at(70)}, "c-k2") is True
    assert await store.signal_run("k2", "ask", 1, {"port": "approve"}, at(80)) == "not_waiting"


async def test_reads_at_a_time_an_open_task_past_its_due_time_is_not_open_is_expired_in_the_mapping_and_nothing_is_written(store: Any) -> None:
    def task(task_id: str, **over: Any) -> dict[str, Any]:
        return {"id": task_id, "runId": f"run-{task_id}", "flowId": "f", "flowName": "refunds", "nodeId": "approve", "visit": 1, "title": f"Task {task_id}", "description": None, "form": [],
                "outcomes": [{"name": "approve"}], "actors": {"users": ["ann"]}, "status": "open", "claimedBy": None, "claimedAt": None, "completedBy": None, "completedAt": None,
                "outcome": None, "values": None, "comment": None, "dueAt": None, "remindAt": None, "createdAt": at(1), **over}

    await store.insert_task(task("t1", dueAt=at(10)))
    await store.insert_task(task("t2", dueAt=at(50)))
    await store.insert_task(task("t3"))
    await store.insert_task(task("t4", status="expired", dueAt=at(5)))
    mine = {"userId": "u-ann", "keys": [{"kind": "user", "value": "ann"}]}

    async def ids(status: list[str], now: Optional[str] = None) -> list[str]:
        page = await store.list_tasks(status, None, None, mine, paging(1, 50), now=now)
        return sorted(f"{t['id']}:{t['status']}" for t in page["items"])

    assert await ids(["open"], at(20)) == ["t2:open", "t3:open"]
    assert await ids(["expired"], at(20)) == ["t1:expired", "t4:expired"]
    assert await ids(["open", "expired"], at(20)) == ["t1:expired", "t2:open", "t3:open", "t4:expired"]
    assert (await store.list_tasks(["open"], None, None, mine, paging(1, 50), now=at(20)))["total"] == 2
    assert await store.count_tasks(mine, at(20)) == {"open": 2, "claimedByMe": 0, "claimedByOthers": 0}
    assert await store.count_tasks(mine, at(60)) == {"open": 1, "claimedByMe": 0, "claimedByOthers": 0}
    assert await store.count_tasks(mine) == {"open": 3, "claimedByMe": 0, "claimedByOthers": 0}
    assert (await store.get_task("t1"))["status"] == "open"


async def test_a_run_parked_as_waiting_while_its_cancel_is_requested_is_due_at_once(store):
    f = flow()
    await store.insert_flow(f)
    r = run(f["id"])
    await store.insert_run(r)
    [mine] = await claim(store, at(10), 5, "mine")
    await store.request_cancel(r["id"])
    # The step parks (a signal wait with no deadline) after the cancel was asked for
    assert await store.save_run({**mine, "status": "waiting", "wakeAt": "9999-12-31T00:00:00.000Z", "claimToken": None, "leaseUntil": None}, "mine") is True
    assert (await store.get_run(r["id"]))["wakeAt"] == "1970-01-01T00:00:00.000Z"
    claimed = await claim(store, at(20), 5, "next")
    assert [c["id"] for c in claimed] == [r["id"]]


async def test_steps_with_status_answers_every_row_of_the_run_in_those_statuses_in_seq_order_past_the_first_hundred(store):
    f = flow()
    await store.insert_flow(f)
    r = run(f["id"])
    await store.insert_run(r)
    [mine] = await claim(store, at(10), 5, "mine")
    rows = [step(r["id"], i + 1, status="waiting" if i in (149, 249) else "failed" if i == 3 else "completed") for i in range(250)]
    await store.save_run(mine, "mine", rows)
    assert [x["seq"] for x in await store.steps_with_status(r["id"], ["waiting"])] == [150, 250]
    assert [x["seq"] for x in await store.steps_with_status(r["id"], ["waiting", "failed"])] == [4, 150, 250]
    assert await store.steps_with_status(r["id"], []) == []
    assert await store.steps_with_status(r["id"], ["cancelled"]) == []
    assert await store.steps_with_status("nope", ["waiting"]) == []


async def test_run_id_of_dedup_key_answers_the_run_that_holds_the_key(store):
    f = flow()
    await store.insert_flow(f)
    r = run(f["id"], dedupKey="parent:step:1")
    assert await store.insert_run(r) is True
    assert await store.insert_run(run(f["id"], dedupKey="parent:step:1")) is False
    assert await store.run_id_of_dedup_key("parent:step:1") == r["id"]
    assert await store.run_id_of_dedup_key("nope") is None


async def test_tasks_go_with_their_runs_pruning_and_deleting_a_flow_delete_them_and_a_task_made_for_a_run_that_ended_is_closed_at_once(store):
    f = flow()
    await store.insert_flow(f)

    def task(task_id: str, run_id: str) -> dict[str, Any]:
        return {"id": task_id, "runId": run_id, "flowId": f["id"], "flowName": f["name"], "nodeId": "approve", "visit": 1, "title": task_id, "description": None, "form": [],
                "outcomes": [{"name": "approve"}], "actors": {"users": ["ann"]}, "status": "open", "claimedBy": None, "claimedAt": None, "completedBy": None, "completedAt": None,
                "outcome": None, "values": None, "comment": None, "dueAt": None, "remindAt": None, "createdAt": at(1)}

    old = run(f["id"], status="completed", completedAt=at(2), createdAt=at(1))
    live = run(f["id"], createdAt=at(3))
    await store.insert_runs([old, live])
    # the run ``old`` ended: a task made for it afterwards is closed on arrival
    assert await store.insert_task(task("late", old["id"])) is True
    closed = await store.get_task("late")
    assert closed["status"] == "cancelled" and closed["completedAt"] == at(1)
    await store.insert_task(task("mine", live["id"]))
    assert (await store.get_task("mine"))["status"] == "open"
    # pruning the finished run takes its tasks
    assert await store.prune_runs(at(100)) == 1
    assert await store.get_task("late") is None
    assert await store.get_task("mine") is not None
    mine = {"userId": "u", "keys": [{"kind": "user", "value": "ann"}]}
    assert (await store.list_tasks(["open"], None, None, mine, paging(1, 50)))["total"] == 1
    # deleting the flow takes the rest
    await store.delete_flow(f["id"])
    assert await store.get_task("mine") is None
    assert (await store.list_tasks(["open", "cancelled"], None, None, None, paging(1, 50)))["total"] == 0


async def test_the_flow_row_is_written_when_a_run_starts_and_when_it_ends_not_at_every_checkpoint(store):
    f = flow()
    await store.insert_flow(f)
    r = run(f["id"], createdAt=at(1))
    await store.insert_run(r)
    [mine] = await claim(store, at(10), 5, "mine")
    assert (await store.get_flow(f["id"]))["lastRun"]["status"] == "queued"
    # the first checkpoint sets startedAt: that is the start
    await store.save_run({**mine, "startedAt": at(11)}, "mine")
    last = (await store.get_flow(f["id"]))["lastRun"]
    assert (last["id"], last["status"], last["startedAt"]) == (r["id"], "running", at(11))
    # a wait and a later checkpoint leave the row alone
    await store.save_run({**mine, "startedAt": at(11), "status": "waiting", "wakeAt": at(500), "claimToken": None, "leaseUntil": None}, "mine")
    assert (await store.get_flow(f["id"]))["lastRun"]["status"] == "running"
    [again] = await claim(store, at(600), 5, "again")
    await store.save_run({**again, "startedAt": at(11), "status": "completed", "completedAt": at(601), "claimToken": None, "leaseUntil": None}, "again")
    assert (await store.get_flow(f["id"]))["lastRun"]["status"] == "completed"


@pytest.mark.skipif(not os.environ.get("FLOWS_TEST_PG"), reason="needs FLOWS_TEST_PG")
async def test_max_concurrent_runs_holds_across_instances_claims_at_once_on_three_instances_take_exactly_the_free_slots_150_rounds():  # pragma: no cover
    """Three instances (one pool each, as three replicas have), 24 claims of one to three runs at once on a flow with three slots and twelve queued runs: every round
    claims exactly three runs (never more: the limit; never fewer: a claim that waited for the lock must see what the first one took)."""
    import asyncio

    from qodalis_server_databases.plugin import open_connection

    prefix = f"T{os.urandom(3).hex()}"
    opened = [await open_connection("postgres", os.environ["FLOWS_TEST_PG"], "") for _ in range(3)]
    stores = [SqlFlowsStore(connection, table_prefix=prefix) for connection, _close in opened]
    for each in stores:
        await each.ready()
    try:
        for rnd in range(150):
            f = flow()
            await stores[0].insert_flow(f)
            await stores[0].insert_runs([run(f["id"], createdAt=at(i)) for i in range(1, 13)])
            got = await asyncio.gather(*[stores[i % 3].claim_runs(at(1000), 1 + i % 3, f"S{i}-{rnd}", at(5000), lambda _f: 3) for i in range(24)])
            assert len([r for batch in got for r in batch]) == 3, f"round {rnd}"
            assert await stores[0].active_run_counts([f["id"]]) == {f["id"]: 3}
    finally:
        async with opened[0][0].session() as session:
            for table in ("FlowHooks", "FlowTaskActors", "FlowTasks", "FlowActions", "FlowRunSteps", "FlowRuns", "FlowVersions", "Flows"):
                await session.exec(f'DROP TABLE IF EXISTS "{prefix}{table}"')
        for _connection, close in opened:
            result = close()
            if hasattr(result, "__await__"):
                await result


async def test_insert_event_waits_replaces_the_visit_and_delete_event_waits_drops_a_visit_by_run_step_and_token(store):
    """The rows a step that parks on events registers (``ctx.events.wait``): inserting again for a visit replaces that visit's rows; a delete names
    run, step and token."""
    def row(id_: str, type_: str, token: str = "1", step: str = "w") -> dict[str, Any]:
        return {"id": id_, "runId": "r1", "stepId": step, "tokenId": token, "type": type_, "matchJson": "{}", "createdAt": "2026-12-27T10:00:00.000Z"}

    types = ["x:one", "x:two", "x:three"]
    await store.insert_event_waits([row("a", "x:one"), row("b", "x:two")])
    await store.insert_event_waits([row("c", "x:two"), row("d", "x:three"), row("o", "x:two", "1", "other")])
    assert sorted(w["id"] for w in await store.event_waits_of_types(types)) == ["c", "d", "o"]
    await store.delete_event_waits(run_id="r1", step_id="w", token_id="1")
    assert [w["id"] for w in await store.event_waits_of_types(types)] == ["o"]
    await store.insert_event_waits([])
    assert [w["id"] for w in await store.event_waits_of_types(types)] == ["o"]
    await store.delete_event_waits(run_id="r1")
    assert await store.event_waits_of_types(types) == []


async def test_the_last_trigger_error_is_stored_once_a_minute_cleared_and_is_no_edit(store):
    a = flow(name="a", enabled=True, publishedVersion=1)
    await store.insert_flow(a)
    before = await store.get_flow(a["id"])
    assert not before.get("lastTriggerError")
    assert (await store.list_trigger_flows())[0]["hasTriggerError"] is False
    assert await store.record_trigger_error(a["id"], {"message": "one", "code": "forbidden", "at": "2026-12-28T10:00:00.000Z"}, 60_000) is True
    assert await store.record_trigger_error(a["id"], {"message": "two", "at": "2026-12-28T10:00:30.000Z"}, 60_000) is False
    assert await store.record_trigger_error("nope", {"message": "x", "at": "2026-12-28T10:00:30.000Z"}, 60_000) is False
    assert await store.record_trigger_error(a["id"], {"message": "three", "at": "2026-12-28T10:01:00.000Z"}, 60_000) is True
    after = await store.get_flow(a["id"])
    assert after["lastTriggerError"] == {"message": "three", "at": "2026-12-28T10:01:00.000Z"}
    for key in ("updatedAt", "updatedBy", "draftRevision", "publishedVersion", "hasDraftChanges", "draft"):
        assert after[key] == before[key], key
    assert (await store.list_trigger_flows())[0]["hasTriggerError"] is True
    assert await store.update_flow({**after, "title": "Renamed"}, after["draftRevision"]) is True
    assert (await store.get_flow(a["id"]))["lastTriggerError"]["message"] == "three"
    assert await store.clear_trigger_error([a["id"], "nope"]) == 1
    assert await store.clear_trigger_error([a["id"]]) == 0
    assert not (await store.get_flow(a["id"])).get("lastTriggerError")


async def test_list_flows_filters_by_scope_set_flow_state_sets_and_clears_it_and_the_row_carries_it(store: Any) -> None:
    for name, scope, extra in [("a", {"plugin": "site", "id": "s1"}, {}), ("b", {"plugin": "site", "id": "s1"}, {"enabled": True}), ("c", {"plugin": "site", "id": "s2"}, {}),
                               ("d", {"plugin": "other", "id": "s1"}, {}), ("e", None, {})]:
        await store.insert_flow(flow(name=name, scope=scope, **extra))

    async def names(**query: Any) -> list[str]:
        return [f["name"] for f in (await store.list_flows(paging=paging(), **query))["items"]]

    assert await names(scope={"plugin": "site", "id": "s1"}) == ["a", "b"]
    assert await names(scope={"plugin": "site", "id": "s1"}, enabled=True) == ["b"]
    assert await names(scope={"plugin": "other", "id": "s1"}) == ["d"]
    assert await names(scope={"plugin": "site", "id": "nope"}) == []
    page = await store.list_flows(scope={"plugin": "site", "id": "s1"}, paging=paging(2, 1))
    assert (page["total"], [f["name"] for f in page["items"]]) == (2, ["b"])
    rows = {f["name"]: f for f in (await store.list_flows(paging=paging()))["items"]}
    assert rows["e"]["scope"] is None and rows["c"]["scope"] == {"plugin": "site", "id": "s2"}
    await store.set_flow_state(rows["c"]["id"], {"scope": None}, at(5))
    assert (await store.get_flow(rows["c"]["id"]))["scope"] is None
    await store.set_flow_state(rows["c"]["id"], {"scope": {"plugin": "site", "id": "s1"}}, at(6))
    assert await names(scope={"plugin": "site", "id": "s1"}) == ["a", "b", "c"]


async def test_migration_12_adds_the_scope_columns_and_the_index_and_goes_down_again():
    from qodalis_server_flows.sql_store import flows_migrations, table_names

    raw = sqlite3.connect(":memory:", check_same_thread=False)
    conn = sqlite_adapter(raw)
    names = table_names()
    steps = {m.id: m for m in await flows_migrations(names).load()}
    assert list(steps) == [str(i) for i in range(1, 14)]
    async with conn.session() as db:
        for i in range(1, 12):
            await steps[str(i)].up(db)
    cols = lambda: [r[1] for r in raw.execute(f'PRAGMA table_info("{names["Flows"]}")')]  # noqa: E731
    assert "ScopePlugin" not in cols()
    async with conn.session() as db:
        await steps["12"].up(db)
    assert {"ScopePlugin", "ScopeId"} <= set(cols())
    assert any(r[1].endswith("_Scope") for r in raw.execute(f'PRAGMA index_list("{names["Flows"]}")'))
    async with conn.session() as db:
        await steps["12"].down(db)
    assert "ScopePlugin" not in cols() and "ScopeId" not in cols()
    await close_db(raw)
