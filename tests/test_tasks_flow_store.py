"""The parts of the tasks stores that flows use, on every store (memory, SQLite and, with ``QD_TEST_POSTGRES`` / ``_MYSQL`` / ``_MSSQL``, the real
databases): members of kind ``flow``, their memberships and removal, the count of tasks flows made, a task and a comment made once for one source reference
(a deleted one does not block a new one), and migration 3 (Node: the same tests with the SQL store of the plugin)."""

from __future__ import annotations

import pytest

from .tasks_helpers import KINDS, activity, at, new_task, open_store, seed, uuid


@pytest.fixture(params=KINDS)
async def ts(request):
    opened = await open_store(request.param)
    opened.kind = request.param
    yield opened
    await opened.close()


def flow_member(flow: str, role: str = "member") -> dict:
    return {"kind": "flow", "subjectId": flow, "role": role}


async def test_a_flow_is_a_member_with_a_role_is_listed_with_its_memberships_and_goes_with_remove_members_of(ts):
    store = ts.store
    a = await seed(store, {"key": "AA"}, [{"kind": "user", "subjectId": "u1", "role": "admin"}, flow_member("f-1")])
    b = await seed(store, {"key": "BB"}, [{"kind": "user", "subjectId": "u1", "role": "admin"}, flow_member("f-1", "viewer"), flow_member("f-2", "admin")])
    members = await store.get_members(a.project["id"])
    assert {"projectId": a.project["id"], "kind": "flow", "subjectId": "f-1", "role": "member"} in members
    mine = await store.memberships_of("flow", "f-1")
    assert sorted((m["projectId"], m["role"]) for m in mine) == sorted([(a.project["id"], "member"), (b.project["id"], "viewer")])
    assert await store.memberships_of("flow", "f-nope") == []
    # a user with the same id as a flow is another subject
    assert await store.memberships_of("user", "f-1") == []
    removed = await store.remove_members_of("flow", "f-1")
    assert sorted(removed) == sorted([a.project["id"], b.project["id"]])
    assert [m["subjectId"] for m in await store.get_members(a.project["id"]) if m["kind"] == "flow"] == []
    assert [m["subjectId"] for m in await store.get_members(b.project["id"]) if m["kind"] == "flow"] == ["f-2"]
    assert await store.remove_members_of("flow", "f-1") == []
    # the members list can be replaced with flows in it, and the others stay
    await store.replace_members(a.project["id"], [{"projectId": a.project["id"], **m} for m in [{"kind": "user", "subjectId": "u1", "role": "admin"}, flow_member("f-3")]], at(5))
    assert sorted(m["subjectId"] for m in await store.get_members(a.project["id"])) == ["f-3", "u1"]


async def test_a_task_made_by_a_flow_with_the_same_source_ref_is_made_once_and_comes_back_marked(ts):
    store = ts.store
    s = await seed(store, {"key": "AA"})
    pid, sid = s.project["id"], s.statuses[0]["id"]
    first = await store.create_task(new_task(pid, sid, source="flows", sourceRef="run-1:make:1", reporterId="flow:f-1"), at(1), once=True)
    assert not first.get("existed")
    again = await store.create_task(new_task(pid, sid, source="flows", sourceRef="run-1:make:1", reporterId="flow:f-1"), at(2), once=True)
    assert again["existed"] is True and again["id"] == first["id"] and again["number"] == first["number"]
    other_visit = await store.create_task(new_task(pid, sid, source="flows", sourceRef="run-1:make:2", reporterId="flow:f-1"), at(3), once=True)
    assert not other_visit.get("existed") and other_visit["number"] == first["number"] + 1
    # a person's task with a source reference is not deduplicated
    p1 = await store.create_task(new_task(pid, sid, source="import", sourceRef="x"), at(4))
    p2 = await store.create_task(new_task(pid, sid, source="import", sourceRef="x"), at(5))
    assert p1["id"] != p2["id"]
    # the number counter moved only for tasks that were made
    assert p2["number"] == other_visit["number"] + 2


async def test_count_flow_tasks_by_run_prefix_and_by_reporter_since_a_time_and_deleted_tasks_count(ts):
    store = ts.store
    s = await seed(store, {"key": "AA"})
    pid, sid = s.project["id"], s.statuses[0]["id"]
    for n, (ref, seconds) in enumerate([("run-1:a:1", 10), ("run-1:b:1", 20), ("run-2:a:1", 30), ("run-10:a:1", 40)]):
        await store.create_task(new_task(pid, sid, source="flows", sourceRef=ref, reporterId="flow:f-1", createdAt=at(seconds)), at(seconds))
    await store.create_task(new_task(pid, sid, source="flows", sourceRef="run-9:a:1", reporterId="flow:f-2", createdAt=at(50)), at(50))
    # a run's tasks: the id alone or ``<runId>:...``; a run id that begins another's does not count its tasks, and wildcards are escaped
    assert await store.count_flow_tasks({"runId": "run-1"}) == 2
    assert await store.count_flow_tasks({"runId": "run-2"}) == 1
    assert await store.count_flow_tasks({"runId": "run-"}) == 0
    assert await store.count_flow_tasks({"runId": "run-%"}) == 0
    assert await store.count_flow_tasks({"runId": "run_1"}) == 0
    # one exact key: visit 1 does not match visit 10
    await store.create_task(new_task(pid, sid, source="flows", sourceRef="run-3:a:10", reporterId="flow:f-3", createdAt=at(60)), at(60))
    assert await store.count_flow_tasks({"sourceRef": "run-3:a:10"}) == 1
    assert await store.count_flow_tasks({"sourceRef": "run-3:a:1"}) == 0
    assert await store.count_flow_tasks({"sourceRef": "run-1:a:1"}) == 1
    assert await store.count_flow_tasks({"reporterId": "flow:f-1", "since": at(15)}) == 3
    assert await store.count_flow_tasks({"reporterId": "flow:f-2", "since": at(0)}) == 1
    assert await store.count_flow_tasks({"reporterId": "flow:f-nope", "since": at(0)}) == 0


async def test_a_comment_with_the_same_source_ref_is_written_once_and_the_first_comes_back(ts):
    store = ts.store
    s = await seed(store, {"key": "AA"})
    t = await store.create_task(new_task(s.project["id"], s.statuses[0]["id"]), at(1))

    def make(body: str, ref: str | None, seconds: int):
        cid = uuid()
        return ({"id": cid, "taskId": t["id"], "authorId": "flow:f-1", "body": body, "editedAt": None, "deletedAt": None, "createdAt": at(seconds), "updatedAt": at(seconds), "sourceRef": ref},
                activity(t["id"], "commented", seconds))

    c1 = make("hello", "run-1:c:1", 10)
    assert await store.insert_comment(c1[0], c1[1], [], []) is None
    c2 = make("hello again", "run-1:c:1", 11)
    existing = await store.insert_comment(c2[0], c2[1], [], [])
    assert existing is not None and existing["id"] == c1[0]["id"] and existing["body"] == "hello"
    c3 = make("another", "run-1:c:2", 12)
    assert await store.insert_comment(c3[0], c3[1], [], []) is None
    c4 = make("a person", None, 13)
    c5 = make("a person again", None, 14)
    assert await store.insert_comment(c4[0], c4[1], [], []) is None and await store.insert_comment(c5[0], c5[1], [], []) is None


async def test_migration_3_adds_the_source_ref_column_and_the_indexes_on_the_sql_stores(ts):
    if ts.kind == "memory":
        pytest.skip("the memory store has no schema")
    from qodalis_server_tasks.sql_store import _column_exists, _index_exists

    store = ts.store
    async with store.connection.session() as session:
        assert await _column_exists(session, store.names["Comments"], "SourceRef", store.schema)
        for base, name in (("Tasks", "Source_SourceRef"), ("Comments", "TaskId_SourceRef"), ("Members", "Kind_SubjectId")):
            assert await _index_exists(session, store.names[base], f"IX_{store.names[base]}_{name}", store.schema), (base, name)


async def test_without_once_a_task_with_a_run_id_as_source_ref_is_never_looked_up(ts):
    store = ts.store
    s = await seed(store, {"key": "AA"})
    pid, sid = s.project["id"], s.statuses[0]["id"]
    a = await store.create_task(new_task(pid, sid, source="flows", sourceRef="run-1", reporterId="flow:f-1"), at(1))
    b = await store.create_task(new_task(pid, sid, source="flows", sourceRef="run-1", reporterId="flow:f-1"), at(2))
    assert a["id"] != b["id"] and not b.get("existed") and b["number"] == a["number"] + 1


async def test_two_concurrent_creates_of_one_step_key_make_one_task(ts):
    """The lookup runs in the create transaction after the project row is locked: two copies retrying one step make one task."""
    import asyncio

    store = ts.store
    s = await seed(store, {"key": "AA"})
    pid, sid = s.project["id"], s.statuses[0]["id"]
    made = await asyncio.gather(*[store.create_task(new_task(pid, sid, source="flows", sourceRef="run-9:make:1", reporterId="flow:f-1"), at(5), once=True) for _ in range(4)])
    assert len({m["id"] for m in made}) == 1
    assert sum(1 for m in made if not m.get("existed")) == 1
    assert await store.count_flow_tasks({"sourceRef": "run-9:make:1"}) == 1
