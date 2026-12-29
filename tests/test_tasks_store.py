"""The tasks stores: one suite against the memory store and the SQL store (SQLite, PostgreSQL with ``QD_TEST_POSTGRES``), then the counted tests
(a list costs a fixed number of statements, whatever its size) and the numbers of tasks under concurrent creates."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from qodalis_server_tasks.ranks import is_rank
from qodalis_server_tasks.store import KeyTakenError

from .tasks_helpers import KINDS, activity, at, change, ids, mention, new_task, open_store, paging, project, seed, statuses, uuid

ALL = {"all": True}


def query(**over: Any) -> dict[str, Any]:
    base = {
        "scope": ALL,
        "sort": {"field": "created", "desc": False},
        "paging": paging(1, 100),
        # Today is 26 December 2026 (the days are stored as `YYYY-MM-DDT00:00:00.000Z`)
        "startOfToday": "2026-12-26T00:00:00.000Z",
        "endOfToday": "2026-12-27T00:00:00.000Z",
        "endOfWeek": "2027-01-02T00:00:00.000Z",
    }
    base.update(over)
    return base


@pytest.fixture(params=KINDS)
async def ts(request):
    opened = await open_store(request.param)
    opened.kind = request.param
    yield opened
    await opened.close()


def mkdeleted(task_id: str, seconds: int) -> dict[str, Any]:
    return activity(task_id, "deleted", seconds, actorId="u")


async def test_keeps_a_project_with_its_statuses_and_members_a_taken_key_is_refused(ts):
    store = ts.store
    s = await seed(store, {"key": "AB"}, [{"kind": "user", "subjectId": "u1", "role": "admin"}])
    found = await store.get_project({"key": "AB"})
    assert found["id"] == s.project["id"] and found["name"] == "RateBell" and found["private"] is False and found["nextNumber"] == 1 and found["version"] == 1
    assert (await store.get_project({"id": s.project["id"]}))["key"] == "AB"
    assert await store.get_project({"key": "ZZ"}) is None
    # a key is compared exactly, whatever the collation of the database
    assert await store.get_project({"key": "ab"}) is None
    assert [x["name"] for x in await store.list_statuses(s.project["id"])] == ["Backlog", "To do", "In progress", "Done"]
    assert await store.get_members(s.project["id"]) == [{"projectId": s.project["id"], "kind": "user", "subjectId": "u1", "role": "admin"}]
    other = project(key="AB")
    with pytest.raises(KeyTakenError):
        await store.create_project(other, statuses(other["id"]), [])
    # nothing of the refused project stays
    assert await store.list_statuses(other["id"]) == []


async def test_numbers_tasks_from_1_and_never_reuses_or_skips_a_number_after_a_failed_insert(ts):
    store = ts.store
    s = await seed(store)
    pid, sid = s.project["id"], s.statuses[0]["id"]
    a = await store.create_task(new_task(pid, sid), at(1))
    b = await store.create_task(new_task(pid, sid), at(2))
    assert [a["number"], b["number"]] == [1, 2]
    # an insert that fails (a task id in use) takes no number
    for _ in range(2):
        with pytest.raises(Exception):
            await store.create_task(new_task(pid, sid, id=a["id"]), at(3))
    c = await store.create_task(new_task(pid, sid), at(4))
    assert c["number"] == 3
    assert (await store.get_project({"id": pid}))["nextNumber"] == 4
    # a deleted task's number is not given again
    deleted = await store.soft_delete_task(c["id"], None, mkdeleted(c["id"], 5), at(5))
    assert deleted["ok"] is True
    assert (await store.create_task(new_task(pid, sid), at(6)))["number"] == 4


async def test_concurrent_creates_in_one_project_get_distinct_consecutive_numbers_other_projects_count_on_their_own(ts):
    store = ts.store
    s = await seed(store)
    other = await seed(store, {"key": "XY"})
    made = await asyncio.gather(
        *[store.create_task(new_task(s.project["id"], s.statuses[0]["id"]), at(1)) for _ in range(30)],
        *[store.create_task(new_task(other.project["id"], other.statuses[0]["id"]), at(1)) for _ in range(5)],
    )
    mine = [t for t in made if t["projectId"] == s.project["id"]]
    assert sorted(t["number"] for t in mine) == list(range(1, 31))
    assert sorted(t["number"] for t in made if t["projectId"] == other.project["id"]) == [1, 2, 3, 4, 5]
    got = await store.get_task({"projectId": s.project["id"], "number": 17})
    assert got["id"] == next(t for t in mine if t["number"] == 17)["id"]


async def test_a_task_keeps_its_people_and_labels_and_is_read_by_id_or_number(ts):
    store = ts.store
    s = await seed(store)
    label = {"id": uuid(), "projectId": s.project["id"], "name": "bug", "color": "#ff0000"}
    await store.insert_label(label, at(0))
    t = await store.create_task(
        new_task(s.project["id"], s.statuses[1]["id"], title="Fix", description="long text", assignees=["u2", "u1"], labels=[label["id"]], reporterId="u1", watchers=["u1", "u2"], priority="high"),
        at(1),
    )
    assert t["number"] == 1 and t["version"] == 1 and t["assignees"] == ["u1", "u2"] and t["labels"] == [label["id"]] and t["priority"] == "high" and t["deletedAt"] is None
    assert await store.get_task({"id": t["id"]}) == t
    assert await store.get_task({"projectId": s.project["id"], "number": 1}) == t
    assert await store.get_task({"projectId": s.project["id"], "number": 2}) is None
    assert await store.list_watchers(t["id"]) == ["u1", "u2"]


async def test_updates_a_task_guarded_by_its_version_with_its_people_activity_and_mentions_and_answers_the_current_task_on_a_conflict(ts):
    store = ts.store
    s = await seed(store)
    t = await store.create_task(new_task(s.project["id"], s.statuses[0]["id"], assignees=["u1"]), at(1))
    act = [activity(t["id"], "changed", 2, field="title", **{"from": "a", "to": "b"})]
    done = await store.update_task(t["id"], change(expectedVersion=1, set={"title": "new", "dueAt": at(50)}, assignees=["u2"], labels=[], activity=act, watchers=["u2"], mentions=[mention(t["id"], "u3")]))
    assert done["ok"] is True
    v = done["value"]
    assert v["title"] == "new" and v["version"] == 2 and v["assignees"] == ["u2"] and v["dueAt"] == at(50) and v["updatedAt"] == at(2)
    stale = await store.update_task(t["id"], change(expectedVersion=1, set={"title": "late"}, now=at(3)))
    assert stale["ok"] is False and stale["reason"] == "conflict" and stale["current"]["title"] == "new" and stale["current"]["version"] == 2
    assert (await store.get_task({"id": t["id"]}))["title"] == "new"
    # without an expected version (a move) the write goes through
    moved = await store.update_task(t["id"], change(set={"title": "moved"}, now=at(4)))
    assert moved["ok"] is True and moved["value"]["version"] == 3
    assert (await store.list_activity(t["id"], paging()))["items"] == act
    assert await store.update_task(uuid(), change(now=at(5))) == {"ok": False, "reason": "not_found"}
    rows = await store.my_work("mentioned", {"userId": "u3", "scope": ALL, "limit": 10, "dueBefore": at(100)})
    assert [r["task"]["id"] for r in rows] == [t["id"]]


# ------------------------------------------------------------------------------------------------------------------ lists


async def lists_world(ts):
    store = ts.store
    a = await seed(store, {"key": "AA", "name": "Alpha"}, [{"kind": "user", "subjectId": "u1", "role": "admin"}])
    b = await seed(store, {"key": "BB", "name": "Beta", "private": True}, [{"kind": "group", "subjectId": "Team", "role": "member"}])
    bug = {"id": uuid(), "projectId": a.project["id"], "name": "Bug", "color": None}
    await store.insert_label(bug, at(0))

    async def mk(p, status, **over):
        return await store.create_task(new_task(p.project["id"], p.statuses[status]["id"], **over), at(1))

    t1 = await mk(a, 1, title="Write docs", description="about the API", assignees=["u1"], priority="low", createdAt=at(10), dueAt="2026-12-25T00:00:00.000Z")
    t2 = await mk(a, 2, title="Fix login", assignees=["u1", "u2"], labels=[bug["id"]], priority="urgent", createdAt=at(20), dueAt="2026-12-26T00:00:00.000Z", reporterId="u2")
    t3 = await mk(a, 3, title="Ship it", priority="medium", createdAt=at(30), completedAt=at(30), dueAt="2026-12-24T00:00:00.000Z")
    t4 = await mk(a, 1, title="Sub of docs", parentId=t1["id"], createdAt=at(40), rank="W")
    t5 = await mk(b, 1, title="Secret plan", createdAt=at(50), priority="high", assignees=["u1"])
    return store, a, b, bug, t1, t2, t3, t4, t5


async def test_lists_the_tasks_of_the_projects_a_scope_sees_newest_or_oldest_first_with_paging_and_total(ts):
    store, a, b, bug, t1, t2, t3, t4, t5 = await lists_world(ts)
    assert ids((await store.list_tasks(query()))["items"]) == [t1["id"], t2["id"], t3["id"], t4["id"], t5["id"]]
    desc = await store.list_tasks(query(sort={"field": "created", "desc": True}, paging=paging(2, 2)))
    assert ids(desc["items"]) == [t3["id"], t2["id"]]
    assert desc["total"] == 5
    # not a member, not private
    assert ids((await store.list_tasks(query(scope={"userId": "nobody", "groups": []})))["items"]) == [t1["id"], t2["id"], t3["id"], t4["id"]]
    # a member by user id, and by group (case-insensitive)
    assert t5["id"] in ids((await store.list_tasks(query(scope={"userId": "u9", "groups": ["team"]})))["items"])
    assert t5["id"] not in ids((await store.list_tasks(query(scope={"userId": "u9", "groups": ["other"]})))["items"])


async def test_filters_by_project_status_id_or_name_category_people_label_priority_parent(ts):
    store, a, b, bug, t1, t2, t3, t4, t5 = await lists_world(ts)

    async def f(**over):
        return ids((await store.list_tasks(query(**over)))["items"])

    assert await f(projectId=b.project["id"]) == [t5["id"]]
    assert await f(statusId=a.statuses[1]["id"]) == [t1["id"], t4["id"]]
    assert await f(statusName="to do") == [t1["id"], t4["id"], t5["id"]]
    # the name matches like the commands' matcher: case ignored, spaces, dashes and underscores one separator, runs collapsed
    for spelling in ("To Do", "to-do", "TO_DO", " to  do ", "to - do"):
        assert await f(statusName=spelling) == [t1["id"], t4["id"], t5["id"]], spelling
    assert await f(statusName="todo") == []
    assert await f(category="done") == [t3["id"]]
    assert await f(category="active") == [t2["id"]]
    assert await f(assigneeId="u1") == [t1["id"], t2["id"], t5["id"]]
    assert await f(assigneeId="u2") == [t2["id"]]
    assert await f(reporterId="u2") == [t2["id"]]
    assert await f(labelId=bug["id"]) == [t2["id"]]
    assert await f(labelName="BUG") == [t2["id"]]
    assert await f(priority="urgent") == [t2["id"]]
    assert await f(parentId=t1["id"]) == [t4["id"]]
    assert await f(parentId="none") == [t1["id"], t2["id"], t3["id"], t5["id"]]
    assert await f(projectId=a.project["id"], category="todo", assigneeId="u1") == [t1["id"]]
    assert await f(category="open") == [t1["id"], t2["id"], t4["id"], t5["id"]]


async def test_filters_by_due_day_overdue_today_this_week_none(ts):
    store, a, b, bug, t1, t2, t3, t4, t5 = await lists_world(ts)

    async def f(due):
        return ids((await store.list_tasks(query(due=due)))["items"])

    # today is 26 December: t1 is due yesterday (overdue), t2 today (not overdue), t3 the day before but done
    assert await f("overdue") == [t1["id"]]
    assert await f("today") == [t2["id"]]
    assert await f("week") == [t2["id"]]
    assert await f("none") == [t4["id"], t5["id"]]
    # the week ends 1 January (today plus 6): 2 January is not in it
    await store.update_task(t4["id"], change(set={"dueAt": "2027-01-01T00:00:00.000Z"}))
    await store.update_task(t5["id"], change(set={"dueAt": "2027-01-02T00:00:00.000Z"}))
    assert await f("week") == [t2["id"], t4["id"]]
    assert await f("overdue") == [t1["id"]]


async def test_filters_by_a_due_window_dueFrom_inclusive_dueTo_exclusive(ts):
    store, a, b, bug, t1, t2, t3, t4, t5 = await lists_world(ts)
    got = await store.list_tasks(query(dueFrom="2026-12-25T00:00:00.000Z", dueTo="2026-12-26T00:00:00.000Z"))
    assert ids(got["items"]) == [t1["id"]]
    assert ids((await store.list_tasks(query(dueFrom="2026-12-26T00:00:00.000Z")))["items"]) == [t2["id"]]


async def test_searches_the_title_the_description_and_the_ref_case_insensitively_and_escapes_wildcards(ts):
    store, a, b, bug, t1, t2, t3, t4, t5 = await lists_world(ts)

    async def f(**over):
        return ids((await store.list_tasks(query(**over)))["items"])

    assert await f(q="LOGIN") == [t2["id"]]
    assert await f(q="api") == [t1["id"]]
    assert await f(q="AA-2", qRef={"key": "AA", "number": 2}) == [t2["id"]]
    assert await f(q="100%") == []
    assert await f(q="_") == []


async def test_sorts_by_created_updated_due_priority_title_and_number_ties_by_id(ts):
    store, a, b, bug, t1, t2, t3, t4, t5 = await lists_world(ts)

    async def f(field, desc):
        return ids((await store.list_tasks(query(sort={"field": field, "desc": desc})))["items"])

    assert await f("priority", True) == [t2["id"], t5["id"], t3["id"], t1["id"], t4["id"]]
    assert await f("due", False) == [t3["id"], t1["id"], t2["id"], *sorted([t4["id"], t5["id"]])]
    assert await f("due", True) == [t2["id"], t1["id"], t3["id"], *sorted([t4["id"], t5["id"]])]
    assert await f("title", False) == [t2["id"], t5["id"], t3["id"], t4["id"], t1["id"]]
    assert await f("number", False) == [t1["id"], t2["id"], t3["id"], t4["id"], t5["id"]]
    assert await f("number", True) == [t5["id"], t4["id"], t3["id"], t2["id"], t1["id"]]


async def test_a_task_row_has_its_subtask_count_and_the_number_of_its_parent(ts):
    store, a, b, bug, t1, t2, t3, t4, t5 = await lists_world(ts)
    rows = (await store.list_tasks(query()))["items"]
    r1 = next(r for r in rows if r["id"] == t1["id"])
    r4 = next(r for r in rows if r["id"] == t4["id"])
    assert r1["subtaskCount"] == 1 and r1["parentNumber"] is None
    assert r4["subtaskCount"] == 0 and r4["parentNumber"] == t1["number"]
    assert "description" not in r1


async def test_does_not_list_deleted_tasks_and_a_deleted_parent_takes_its_subtasks_with_it(ts):
    store, a, b, bug, t1, t2, t3, t4, t5 = await lists_world(ts)
    gone = await store.soft_delete_task(t1["id"], 1, mkdeleted(t1["id"], 60), at(60))
    assert gone["ok"] is True and gone["value"]["deletedAt"] == at(60) and gone["value"]["version"] == 2
    assert ids((await store.list_tasks(query()))["items"]) == [t2["id"], t3["id"], t5["id"]]
    assert await store.get_task({"id": t4["id"]}) is None
    assert await store.soft_delete_task(t1["id"], None, mkdeleted(t1["id"], 61), at(61)) == {"ok": False, "reason": "not_found"}
    # the cleanup removes them for good, with their rows
    assert await store.purge_deleted(at(59)) == 0
    assert await store.purge_deleted(at(100)) == 2
    assert await store.list_activity(t1["id"], paging()) == {"items": [], "total": 0}


async def test_paginates_in_sql_a_list_is_a_fixed_number_of_statements_whatever_its_size(ts):
    if ts.kind == "memory":
        return
    store, a, b, bug, *_ = await lists_world(ts)
    for i in range(40):
        await store.create_task(new_task(a.project["id"], a.statuses[1]["id"], assignees=["u1", "u2"], labels=[]), at(100 + i))
    ts.statements.clear()
    one = await store.list_tasks(query(paging=paging(1, 5)))
    after_small = len(ts.statements)
    ts.statements.clear()
    many = await store.list_tasks(query(paging=paging(1, 100)))
    assert len(one["items"]) == 5
    assert len(many["items"]) > 40
    assert len(ts.statements) == after_small
    # count, page, assignees, labels
    assert after_small <= 5
    # the board is one query for the windows plus a fixed few
    ts.statements.clear()
    await store.board(a.project["id"], 50)
    assert len(ts.statements) <= 6


# ------------------------------------------------------------------------------------------------------------------ the board


async def test_the_board_gives_the_first_tasks_of_each_status_by_rank_ties_by_id_with_the_totals_and_pages_the_rest(ts):
    store = ts.store
    s = await seed(store)
    backlog, todo = s.statuses[0], s.statuses[1]
    made = []
    for i in range(7):
        made.append((await store.create_task(new_task(s.project["id"], todo["id"], rank=chr(97 + (6 - i))), at(i)))["id"])
    await store.create_task(new_task(s.project["id"], backlog["id"], rank="V"), at(8))
    board = await store.board(s.project["id"], 3)
    assert [[c["statusId"], c["total"], len(c["items"])] for c in board] == [[backlog["id"], 1, 1], [todo["id"], 7, 3], [s.statuses[2]["id"], 0, 0], [s.statuses[3]["id"], 0, 0]]
    # ranks g..a: by rank the last made comes first
    assert ids(board[1]["items"]) == [made[6], made[5], made[4]]
    nxt = await store.board_page(s.project["id"], todo["id"], paging(2, 3))
    assert ids(nxt["items"]) == [made[3], made[2], made[1]]
    assert nxt["total"] == 7
    assert (await store.board_page(s.project["id"], uuid(), paging()))["total"] == 0


async def test_equal_ranks_order_by_id(ts):
    store = ts.store
    s = await seed(store)
    made = []
    for i in range(4):
        made.append((await store.create_task(new_task(s.project["id"], s.statuses[0]["id"], rank="V"), at(i)))["id"])
    assert ids((await store.board_page(s.project["id"], s.statuses[0]["id"], paging()))["items"]) == sorted(made)


async def test_reads_the_neighbours_of_a_place_without_the_moving_task_and_renumbers_a_column(ts):
    store = ts.store
    s = await seed(store)
    col = s.statuses[0]["id"]

    async def make(rank):
        return (await store.create_task(new_task(s.project["id"], col, rank=rank), at(1)))["id"]

    a, b, c = await make("E"), await make("K"), await make("X")
    assert await store.column_window(col, None, None, None) == {"last": {"id": c, "rank": "X"}}
    assert await store.column_window(col, None, b, None) == {"last": {"id": c, "rank": "X"}, "before": {"anchor": {"id": b, "rank": "K"}, "prev": {"id": a, "rank": "E"}}}
    w = await store.column_window(col, None, a, None)
    assert w["before"]["anchor"]["id"] == a and w["before"]["prev"] is None
    w = await store.column_window(col, None, None, b)
    assert w["after"]["anchor"]["id"] == b and w["after"]["next"]["id"] == c
    w = await store.column_window(col, None, None, c)
    assert w["after"]["anchor"]["id"] == c and w["after"]["next"] is None
    # the moving task is not a neighbour; an anchor that is not in the column is absent
    assert await store.column_window(col, c, None, None) == {"last": {"id": b, "rank": "K"}}
    w = await store.column_window(col, b, a, None)
    assert w["before"]["anchor"]["id"] == a and w["last"]["id"] == c
    assert await store.column_window(col, a, a, uuid()) == {"last": {"id": c, "rank": "X"}}
    assert await store.column_window(s.statuses[1]["id"], None, a, None) == {"last": None}
    assert await store.last_rank(col) == {"id": c, "rank": "X"}
    assert await store.last_rank(s.statuses[1]["id"]) is None
    await store.renumber_column(col, at(9))
    ranks = (await store.board_page(s.project["id"], col, paging()))["items"]
    assert ids(ranks) == [a, b, c]
    assert all(is_rank(r["rank"]) for r in ranks)
    assert ranks[0]["rank"] < ranks[1]["rank"] < ranks[2]["rank"]
    # a renumbering is not a change a person made
    assert [r["version"] for r in ranks] == [1, 1, 1]


async def test_a_move_that_asks_for_the_renumbering_does_it_in_the_same_write(ts):
    store = ts.store
    s = await seed(store)
    col = s.statuses[0]["id"]
    await store.create_task(new_task(s.project["id"], col, rank="a"), at(1))
    b = await store.create_task(new_task(s.project["id"], col, rank="a"), at(2))
    r = await store.update_task(b["id"], change(set={"rank": "a" * 65}, renumberColumn=True, now=at(3)))
    assert r["ok"] and len(r["value"]["rank"]) < 10
    assert all(len(t["rank"]) < 10 for t in (await store.board_page(s.project["id"], col, paging()))["items"])


# ------------------------------------------------------------------------------------------------------------------ workflow and labels


async def test_adds_saves_reorders_and_deletes_statuses_deleting_moves_the_tasks_after_the_last_of_the_target_and_sets_completed_at_as_told(ts):
    store = ts.store
    s = await seed(store)
    pid = s.project["id"]
    backlog, todo, progress, done = s.statuses
    extra = {"id": uuid(), "projectId": pid, "name": "Review", "category": "active", "position": 4, "color": "#aaaaaa"}
    await store.insert_status(extra, at(1))
    assert [x["name"] for x in await store.list_statuses(pid)] == ["Backlog", "To do", "In progress", "Done", "Review"]
    await store.reorder_statuses(pid, [backlog["id"], todo["id"], progress["id"], extra["id"], done["id"]], at(2))
    assert [x["name"] for x in await store.list_statuses(pid)] == ["Backlog", "To do", "In progress", "Review", "Done"]
    t1 = await store.create_task(new_task(pid, extra["id"], rank="c"), at(3))
    t2 = await store.create_task(new_task(pid, extra["id"], rank="a"), at(3))
    t3 = await store.create_task(new_task(pid, done["id"], rank="m", completedAt=at(3)), at(3))
    assert len(await store.delete_status(pid, extra["id"], done["id"], "set", at(10))) == 2
    assert [[x["name"], x["position"]] for x in await store.list_statuses(pid)] == [["Backlog", 0], ["To do", 1], ["In progress", 2], ["Done", 3]]
    col = (await store.board_page(pid, done["id"], paging()))["items"]
    assert ids(col) == [t3["id"], t2["id"], t1["id"]]
    assert [t["completedAt"] for t in col] == [at(3), at(10), at(10)]
    # a category change clears or sets completedAt of the tasks it holds
    await store.update_status({**done, "name": "Closed", "category": "active"}, "clear", at(11))
    assert [t["completedAt"] for t in (await store.board_page(pid, done["id"], paging()))["items"]] == [None, None, None]
    saved = (await store.get_statuses([done["id"]]))[0]
    assert saved["name"] == "Closed" and saved["category"] == "active" and saved["position"] == 3
    await store.update_status({**done, "name": "Done", "category": "done"}, "set", at(12))
    assert [t["completedAt"] for t in (await store.board_page(pid, done["id"], paging()))["items"]] == [at(12), at(12), at(12)]


async def test_keeps_labels_per_project_and_unlinks_a_deleted_label_from_its_tasks(ts):
    store = ts.store
    s = await seed(store)
    pid = s.project["id"]
    l1 = {"id": uuid(), "projectId": pid, "name": "Bug", "color": None}
    l2 = {"id": uuid(), "projectId": pid, "name": "api", "color": "#112233"}
    await store.insert_label(l1, at(1))
    await store.insert_label(l2, at(1))
    assert [lb["name"] for lb in await store.list_labels(pid)] == ["api", "Bug"]
    await store.update_label({**l2, "name": "API", "color": None}, at(2))
    got = (await store.get_labels([l2["id"]]))[0]
    assert got["name"] == "API" and got["color"] is None
    t = await store.create_task(new_task(pid, s.statuses[0]["id"], labels=[l1["id"], l2["id"]]), at(3))
    await store.delete_label(pid, l1["id"])
    assert (await store.get_task({"id": t["id"]}))["labels"] == [l2["id"]]
    assert [lb["id"] for lb in await store.list_labels(pid)] == [l2["id"]]


async def test_updates_a_project_guarded_by_its_version_and_replaces_its_members(ts):
    store = ts.store
    s = await seed(store, {}, [{"kind": "user", "subjectId": "u1", "role": "admin"}])
    pid = s.project["id"]
    first = await store.update_project(pid, 1, {"name": "New", "private": True}, at(5))
    assert first["ok"] and first["value"]["name"] == "New" and first["value"]["private"] is True and first["value"]["version"] == 2
    late = await store.update_project(pid, 1, {"name": "Late"}, at(6))
    assert late["ok"] is False and late["reason"] == "conflict" and late["current"]["name"] == "New"
    third = await store.update_project(pid, None, {"archivedAt": at(7)}, at(7))
    assert third["ok"] and third["value"]["archivedAt"] == at(7) and third["value"]["version"] == 3
    assert await store.update_project(uuid(), 1, {}, at(8)) == {"ok": False, "reason": "not_found"}
    await store.replace_members(pid, [{"projectId": pid, "kind": "group", "subjectId": "Ops", "role": "viewer"}], at(9))
    assert await store.get_members(pid) == [{"projectId": pid, "kind": "group", "subjectId": "Ops", "role": "viewer"}]
    assert len(await store.get_members_of([pid, uuid()])) == 1


async def test_lists_projects_of_a_scope_with_their_counts_by_archived_state_and_text(ts):
    store = ts.store
    a = await seed(store, {"key": "AA", "name": "Alpha"})
    await seed(store, {"key": "BB", "name": "Beta", "private": True})
    await seed(store, {"key": "CC", "name": "Gamma", "archivedAt": at(1)})
    await store.create_task(new_task(a.project["id"], a.statuses[0]["id"]), at(1))
    await store.create_task(new_task(a.project["id"], a.statuses[3]["id"]), at(1))

    async def lst(**over):
        return await store.list_projects({"scope": ALL, "archived": "false", "paging": paging(), **over})

    assert [[p["key"], p["taskCount"], p["openCount"]] for p in (await lst())["items"]] == [["AA", 2, 1], ["BB", 0, 0]]
    assert [p["key"] for p in (await lst(archived="true"))["items"]] == ["CC"]
    assert (await lst(archived="all"))["total"] == 3
    assert [p["key"] for p in (await lst(scope={"userId": "x", "groups": []}))["items"]] == ["AA"]
    assert [p["key"] for p in (await lst(q="bet"))["items"]] == ["BB"]
    assert [p["key"] for p in (await lst(archived="all", paging=paging(2, 2)))["items"]] == ["CC"]


async def test_deletes_a_project_with_everything_in_it(ts):
    store = ts.store
    s = await seed(store, {}, [{"kind": "user", "subjectId": "u1", "role": "admin"}])
    keep = await seed(store, {"key": "KP"})
    t = await store.create_task(new_task(s.project["id"], s.statuses[0]["id"], assignees=["u1"], watchers=["u1"]), at(1))
    kept = await store.create_task(new_task(keep.project["id"], keep.statuses[0]["id"]), at(1))
    await store.delete_project(s.project["id"])
    assert await store.get_project({"id": s.project["id"]}) is None
    assert await store.get_task({"id": t["id"]}) is None
    assert await store.list_statuses(s.project["id"]) == []
    assert await store.get_members(s.project["id"]) == []
    assert await store.get_task({"id": kept["id"]}) is not None


# ------------------------------------------------------------------------------------------------------------------ comments, activity, watchers, mentions


async def test_keeps_comments_in_order_soft_deletes_them_and_lists_the_activity_newest_first(ts):
    store = ts.store
    s = await seed(store)
    t = await store.create_task(new_task(s.project["id"], s.statuses[0]["id"]), at(1))

    def mk(n: int):
        cid = uuid()
        return (
            {"id": cid, "taskId": t["id"], "authorId": "u1", "body": f"body {n}", "editedAt": None, "deletedAt": None, "createdAt": at(10 + n), "updatedAt": at(10 + n)},
            activity(t["id"], "commented", 10 + n),
        )

    c1, c2 = mk(1), mk(2)
    await store.insert_comment(c1[0], c1[1], [], ["u1"])
    await store.insert_comment(c2[0], c2[1], [mention(t["id"], "u2", 12, comment_id=c2[0]["id"])], ["u1"])
    assert ids((await store.list_comments(t["id"], paging()))["items"]) == [c1[0]["id"], c2[0]["id"]]
    edited = await store.update_comment(c1[0]["id"], {"body": "changed", "editedAt": at(20)}, activity(t["id"], "comment_edited", 20), [], at(20))
    assert edited["body"] == "changed" and edited["editedAt"] == at(20) and edited["deletedAt"] is None
    removed = await store.update_comment(c2[0]["id"], {"deletedAt": at(21)}, activity(t["id"], "comment_deleted", 21), [], at(21))
    assert removed["deletedAt"] == at(21)
    assert (await store.get_comment(c2[0]["id"]))["deletedAt"] == at(21)
    assert await store.get_comment(uuid()) is None
    assert await store.update_comment(uuid(), {"body": "x"}, c1[1], [], at(22)) is None
    log = await store.list_activity(t["id"], paging())
    assert [a["kind"] for a in log["items"]] == ["comment_deleted", "comment_edited", "commented", "commented"]
    assert log["total"] == 4
    assert len((await store.list_activity(t["id"], paging(2, 3)))["items"]) == 1


async def test_watchers_are_added_once_and_removed_mentions_are_read_when_asked(ts):
    store = ts.store
    s = await seed(store)
    t = await store.create_task(new_task(s.project["id"], s.statuses[0]["id"], watchers=["u1"]), at(1))
    await store.add_watchers(t["id"], ["u1", "u2", "u2"], at(2))
    assert await store.list_watchers(t["id"]) == ["u1", "u2"]
    await store.remove_watcher(t["id"], "u1")
    await store.remove_watcher(t["id"], "u7")
    assert await store.list_watchers(t["id"]) == ["u2"]
    await store.update_task(t["id"], change(mentions=[mention(t["id"], "u2", 3)], now=at(3)))
    q = {"userId": "u2", "scope": ALL, "limit": 10, "dueBefore": at(100)}
    assert [[r["task"]["id"], r["at"]] for r in await store.my_work("mentioned", q)] == [[t["id"], at(3)]]
    assert await store.mark_mentions_read("u2", ALL, at(4), [t["id"]]) == 1
    assert await store.my_work("mentioned", q) == []


# ------------------------------------------------------------------------------------------------------------------ my work


async def test_my_work_assigned_due_watching_and_mentioned_most_urgent_first_with_counts(ts):
    store = ts.store
    s = await seed(store, {"key": "AA"})
    archived = await seed(store, {"key": "ZZ", "archivedAt": at(1)})
    priv = await seed(store, {"key": "PP", "private": True})

    async def mk(p, status, **over):
        return await store.create_task(new_task(p.project["id"], p.statuses[status]["id"], **over), at(1))

    low = await mk(s, 1, assignees=["me"], priority="low", createdAt=at(5), dueAt=at(100), watchers=["me"])
    urgent = await mk(s, 2, assignees=["me", "you"], priority="urgent", createdAt=at(6))
    newer = await mk(s, 1, assignees=["me"], priority="low", createdAt=at(9))
    await mk(s, 3, assignees=["me"], dueAt=at(10), completedAt=at(2))  # done: not open work
    await mk(archived, 1, assignees=["me"])  # archived project
    await mk(priv, 1, assignees=["me"])  # a private project the scope does not see
    await mk(s, 1, assignees=["you"], watchers=["you"])
    watched = await mk(s, 1, watchers=["me"], priority="high", createdAt=at(7))
    q = {"userId": "me", "scope": {"userId": "me", "groups": []}, "limit": 10, "dueBefore": at(200)}

    async def ids_of(kind, **over):
        return [r["task"]["id"] for r in await store.my_work(kind, {**q, **over})]

    assert await ids_of("assigned") == [urgent["id"], newer["id"], low["id"]]
    assert await ids_of("due") == [low["id"]]
    assert await ids_of("watching") == [watched["id"], low["id"]]
    assert await ids_of("assigned", limit=2) == [urgent["id"], newer["id"]]
    assert await store.my_work_counts(q) == {"assigned": 3, "due": 1, "mentioned": 0, "watching": 2}


# ------------------------------------------------------------------------------------------------------------------ status checked in the write


async def test_a_task_written_into_a_status_that_is_gone_is_refused_and_takes_no_number(ts):
    from qodalis_server_tasks.store import StatusGoneError

    store = ts.store
    s = await seed(store)
    pid = s.project["id"]
    with pytest.raises(StatusGoneError):
        await store.create_task(new_task(pid, uuid()), at(1))
    assert (await store.get_project({"id": pid}))["nextNumber"] == 1
    t = await store.create_task(new_task(pid, s.statuses[0]["id"]), at(2))
    assert t["number"] == 1
    with pytest.raises(StatusGoneError):
        await store.update_task(t["id"], change(set={"statusId": uuid()}))
    assert (await store.get_task({"id": t["id"]}))["version"] == 1
