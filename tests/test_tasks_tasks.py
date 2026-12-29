"""Tasks through the API on both stores: create, limits, update and the version, subtasks, delete, move, the board, bulk (Node: tasks-tasks.test.ts)."""

from __future__ import annotations

import json
import re
from datetime import datetime, timedelta, timezone

import pytest

from qodalis_server_tasks.ranks import is_rank

from .tasks_api_helpers import expect, make_project, make_task, match, status_of, world

USERS = {"ann": ["tasks:use"], "bob": ["tasks:use"], "cy": ["tasks:use"], "dee": ["tasks:use"], "boss": ["tasks:admin"], "nobody": []}

pytestmark = pytest.mark.parametrize("store", ["memory", "sql"])


class Clock:
    def __init__(self) -> None:
        self.now = datetime(2026, 12, 26, 12, 0, 0, tzinfo=timezone.utc)

    def __call__(self) -> datetime:
        return self.now

    def advance(self, **kw: float) -> None:
        self.now += timedelta(**kw)


def W(store, clock=None, configure=None, **extra):
    clock = clock or Clock()
    return world(store, USERS, configure=configure or (lambda b: b.set_clock(clock)), **extra)


def team(w, **over):
    """A project RB where ann is admin, bob a member, cy a viewer; dee is outside."""
    make_project(w, "ann", **over)
    expect(w.api("put", "/projects/RB/members", "ann", {"members": [
        {"kind": "user", "subjectId": "ann", "role": "admin"}, {"kind": "user", "subjectId": "bob", "role": "member"}, {"kind": "user", "subjectId": "cy", "role": "viewer"}]}), 200)
    return w.api("get", "/projects/RB", "ann").json()


# ------------------------------------------------------------------------------------------------------------------ create


def test_create_numbers_and_defaults(store):
    with W(store) as w:
        p = team(w)
        a = make_task(w, "bob", "RB", title="  First  ", assignees=["cy", "ann"], priority="high", dueAt="2026-12-30", startAt="2026-12-27T08:00:00Z")
        match(a, {"ref": "RB-1", "number": 1, "projectKey": "RB", "title": "First", "description": "", "priority": "high", "parentId": None, "parentRef": None, "subtaskCount": 0,
                  "completedAt": None, "version": 1, "source": None, "dueAt": "2026-12-30T00:00:00.000Z", "startAt": "2026-12-27T08:00:00.000Z"})
        match(a["status"], {"id": status_of(p, "Backlog"), "name": "Backlog", "category": "todo"})
        match(a["reporter"], {"id": w.ids["bob"], "name": "bob"})
        assert sorted(x["name"] for x in a["assignees"]) == ["ann", "cy"]
        b = make_task(w, "bob", "RB")
        assert b["ref"] == "RB-2"
        assert b["rank"] > a["rank"]
        assert is_rank(a["rank"]) and is_rank(b["rank"])
        watchers = w.call(w.tasks.store.list_watchers, a["id"])
        assert sorted(watchers) == sorted([w.ids["ann"], w.ids["bob"], w.ids["cy"]])
        log = w.api("get", "/tasks/RB-1/activity", "ann").json()
        assert len(log["items"]) == 1
        match(log["items"][0], {"kind": "created", "field": None, "actor": {"id": w.ids["bob"], "name": "bob"}})
        assert w.events[-1].type == "task:created"
        assert w.api("get", "/tasks/RB-1", "bob").json()["watching"] is True
        assert w.api("get", "/tasks/RB-1", "dee").status_code == 200  # public project


def test_a_task_made_in_a_done_status_is_completed(store):
    with W(store) as w:
        p = team(w)
        done = make_task(w, "bob", "RB", statusId=status_of(p, "Done"))
        assert done["completedAt"]
        assert make_task(w, "bob", "RB", statusId=status_of(p, "Review"))["completedAt"] is None
        assert w.api("get", f"/tasks/{done['id']}", "bob").json()["ref"] == "RB-1"


def test_only_a_member_creates(store):
    with W(store) as w:
        team(w, private=True)
        assert w.api("post", "/tasks", "cy", {"project": "RB", "title": "x"}).status_code == 403
        assert w.api("post", "/tasks", "dee", {"project": "RB", "title": "x"}).status_code == 404
        assert w.api("post", "/tasks", "dee", {"project": "NOPE", "title": "x"}).json() == {"error": "not_found", "message": "not found"}
        assert w.api("post", "/tasks", "bob", {"title": "x"}).status_code == 404


def test_source_is_for_tasks_admin(store):
    with W(store) as w:
        team(w)
        assert w.api("post", "/tasks", "bob", {"project": "RB", "title": "x", "source": "flows"}).status_code == 403
        made = w.api("post", "/tasks", "boss", {"project": "RB", "title": "from a flow", "source": "flows", "sourceRef": "run-1"})
        assert made.status_code == 201
        match(made.json(), {"source": "flows", "sourceRef": "run-1"})


def test_create_limits(store):
    with W(store) as w:
        team(w)

        def post(**body):
            return w.api("post", "/tasks", "bob", {"project": "RB", "title": "ok", **body})

        assert post(title="😀" * 300).status_code == 201
        long = post(title="😀" * 301)
        assert long.status_code == 400
        match(long.json(), {"error": "invalid_field", "field": "title"})
        match(post(title="   ").json(), {"field": "title"})
        match(post(title=5).json(), {"field": "title"})
        match(w.api("post", "/tasks", "bob", {"project": "RB"}).json(), {"field": "title"})
        assert post(description="d" * 50_000).status_code == 201
        match(post(description="d" * 50_001).json(), {"error": "invalid_field", "field": "description"})
        labels = [w.api("post", "/projects/RB/labels", "ann", {"name": f"l{i}"}).json()["id"] for i in range(11)]
        assert post(labels=labels[:10]).status_code == 201
        match(post(labels=labels).json(), {"error": "invalid_field", "field": "labels"})
        match(post(assignees=[f"person{i}" for i in range(21)]).json(), {"error": "invalid_field", "field": "assignees"})
        assert len(post(assignees=["bob", "bob", "ann"]).json()["assignees"]) == 2
        match(post(priority="asap").json(), {"field": "priority"})
        match(post(dueAt="someday").json(), {"field": "dueAt"})
        match(post(dueAt="2026-02-31T00:00:00Z").json(), {"field": "dueAt"})
        match(post(startAt="2026-12-30", dueAt="2026-12-29").json(), {"field": "startAt"})
        match(post(statusId="nope").json(), {"field": "statusId"})
        match(post(labels=["00000000-0000-4000-8000-000000000001"]).json(), {"field": "labels"})
        match(post(labels="bug").json(), {"field": "labels"})
        assert post(colour="red").status_code == 201  # unknown fields are ignored
        other = make_project(w, "ann", key="OT", name="Other")
        match(post(statusId=status_of(other, "Done")).json(), {"field": "statusId"})


def test_assignees_must_see_the_project(store):
    with W(store) as w:
        team(w, private=True)

        def post(assignees):
            return w.api("post", "/tasks", "bob", {"project": "RB", "title": "x", "assignees": assignees})

        stranger = post(["dee"])
        unknown = post(["ghost"])
        assert stranger.status_code == 400
        match(stranger.json(), {"error": "invalid_field", "field": "assignees"})
        match(unknown.json(), {"error": "invalid_field", "field": "assignees"})
        match(post(["nobody"]).json(), {"field": "assignees"})  # no permission at all
        assert post(["boss"]).status_code == 201  # tasks:admin sees every project


# ------------------------------------------------------------------------------------------------------------------ update


def test_update_changes_what_is_sent(store):
    with W(store) as w:
        p = team(w)
        label = w.api("post", "/projects/RB/labels", "ann", {"name": "bug"}).json()
        t = make_task(w, "bob", "RB", title="Old", description="was")
        res = w.api("put", "/tasks/RB-1", "bob", {"expectedVersion": 1, "title": "New", "description": "is", "priority": "urgent", "assignees": ["cy"], "labels": [label["id"]],
                                                  "dueAt": "2026-12-31", "statusId": status_of(p, "In progress")})
        assert res.status_code == 200
        match(res.json(), {"title": "New", "description": "is", "priority": "urgent", "version": 2, "dueAt": "2026-12-31T00:00:00.000Z", "status": {"name": "In progress", "category": "active"}})
        assert [a["name"] for a in res.json()["assignees"]] == ["cy"]
        assert [x["name"] for x in res.json()["labels"]] == ["bug"]
        assert res.json()["reporter"]["name"] == "bob"
        log = w.api("get", "/tasks/RB-1/activity", "bob").json()["items"]
        assert sorted(entry["field"] for entry in log if entry["kind"] == "changed") == ["assignees", "description", "dueAt", "labels", "priority", "status", "title"]
        title = next(entry for entry in log if entry["field"] == "title")
        assert [title["from"], title["to"]] == ["Old", "New"]
        match(next(entry for entry in log if entry["field"] == "status"), {"from": {"name": "Backlog"}, "to": {"name": "In progress"}})
        # cy was assigned: they now watch the task
        assert w.ids["cy"] in w.call(w.tasks.store.list_watchers, t["id"])
        # the events carry the names of the changed fields only
        updated = [e for e in w.events if e.type == "task:updated"][-1]
        assert sorted(updated.data["fields"]) == ["assignees", "description", "dueAt", "labels", "priority", "title"]
        assert [e for e in w.events if e.type == "task:moved"][-1].data["fields"] == ["status"]
        assert not re.search(r"Old|New|urgent|2026-12-31", json.dumps(updated.data))


def test_a_write_that_changes_nothing(store):
    with W(store) as w:
        team(w)
        make_task(w, "bob", "RB", title="Same")
        res = w.api("put", "/tasks/RB-1", "bob", {"expectedVersion": 1, "title": "Same"})
        assert res.json()["version"] == 1
        assert w.api("get", "/tasks/RB-1/activity", "bob").json()["total"] == 1


def test_every_write_carries_expected_version(store):
    with W(store) as w:
        team(w)
        make_task(w, "bob", "RB", title="v1")
        match(w.api("put", "/tasks/RB-1", "bob", {"title": "x"}).json(), {"error": "invalid_field", "field": "expectedVersion"})
        match(w.api("put", "/tasks/RB-1", "bob", {"title": "x", "expectedVersion": 0}).json(), {"field": "expectedVersion"})
        assert w.api("put", "/tasks/RB-1", "bob", {"title": "v2", "expectedVersion": 1}).status_code == 200
        stale = w.api("put", "/tasks/RB-1", "ann", {"title": "mine", "expectedVersion": 1})
        assert stale.status_code == 409
        match(stale.json(), {"error": "conflict", "task": {"ref": "RB-1", "title": "v2", "version": 2}})
        assert w.api("get", "/tasks/RB-1", "ann").json()["title"] == "v2"
        assert w.api("delete", "/tasks/RB-1?expectedVersion=1", "ann").status_code == 409
        match(w.api("delete", "/tasks/RB-1", "ann").json(), {"field": "expectedVersion"})
        assert w.api("delete", "/tasks/RB-1", "ann", {"expectedVersion": 1}).status_code == 409
        assert w.api("delete", "/tasks/RB-1?expectedVersion=2", "ann").status_code == 204


def test_changing_the_status_by_put_puts_the_task_at_the_end(store):
    with W(store) as w:
        p = team(w)
        done = status_of(p, "Done")
        make_task(w, "bob", "RB")
        make_task(w, "bob", "RB", statusId=done)
        moved = w.api("put", "/tasks/RB-1", "bob", {"expectedVersion": 1, "statusId": done})
        assert moved.json()["completedAt"]
        board = next(s for s in w.api("get", "/projects/RB/board", "bob").json()["statuses"] if s["name"] == "Done")
        assert [i["ref"] for i in board["items"]] == ["RB-2", "RB-1"]
        back = w.api("put", "/tasks/RB-1", "bob", {"expectedVersion": 2, "statusId": status_of(p, "To do")})
        assert back.json()["completedAt"] is None


def test_a_done_task_moved_to_another_done_status_keeps_completed_at(store):
    clock = Clock()
    with W(store, clock) as w:
        p = team(w)
        t = make_task(w, "bob", "RB", statusId=status_of(p, "Done"))
        clock.advance(minutes=1)
        res = w.api("put", "/tasks/RB-1", "bob", {"expectedVersion": 1, "statusId": status_of(p, "Cancelled")})
        assert res.json()["completedAt"] == t["completedAt"]


def test_a_viewer_cannot_write_a_stranger_sees_nothing(store):
    with W(store) as w:
        team(w, private=True)
        make_task(w, "bob", "RB")
        assert w.api("put", "/tasks/RB-1", "cy", {"title": "x", "expectedVersion": 1}).status_code == 403
        assert w.api("put", "/tasks/RB-1", "dee", {"title": "x", "expectedVersion": 1}).status_code == 404
        assert w.api("put", "/tasks/RB-9", "bob", {"title": "x", "expectedVersion": 1}).status_code == 404
        assert w.api("put", "/tasks/rb-1", "bob", {"title": "x", "expectedVersion": 1}).status_code == 404


# ------------------------------------------------------------------------------------------------------------------ subtasks


def test_subtasks_one_level_same_project(store):
    with W(store) as w:
        team(w)
        make_project(w, "ann", key="OT", name="Other")
        parent = make_task(w, "bob", "RB", title="parent")
        child = make_task(w, "bob", "RB", title="child", parentId="RB-1")
        match(child, {"parentId": parent["id"], "parentRef": "RB-1"})
        assert w.api("get", "/tasks/RB-1", "bob").json()["subtaskCount"] == 1

        def bad(**body):
            return w.api("post", "/tasks", "bob", {"project": "RB", "title": "x", **body}).json()

        match(bad(parentId="RB-2"), {"error": "invalid_field", "field": "parentId"})  # a subtask itself
        match(bad(parentId="RB-99"), {"field": "parentId"})
        match(bad(parentId="nope"), {"field": "parentId"})
        foreign = make_task(w, "ann", "OT")
        match(bad(parentId=foreign["id"]), {"field": "parentId"})
        match(bad(parentId="OT-1"), {"field": "parentId"})

        def put(ref, **body):
            return w.api("put", f"/tasks/{ref}", "bob", {"expectedVersion": 1, **body}).json()

        match(put("RB-1", parentId="RB-1"), {"field": "parentId"})  # itself
        match(put("RB-1", parentId="RB-2"), {"field": "parentId"})  # it has subtasks, and RB-2 is a subtask
        other = make_task(w, "bob", "RB", title="other")
        match(put("RB-3", parentId="RB-1"), {"parentRef": "RB-1"})
        # RB-1 has subtasks: it cannot become a subtask of the other one
        match(put("RB-1", parentId=other["ref"]), {"field": "parentId"})
        match(put("RB-2", parentId=None), {"parentId": None, "parentRef": None})
        assert [t["ref"] for t in w.api("get", "/tasks?parent=RB-1", "bob").json()["items"]] == ["RB-3"]
        assert sorted(t["ref"] for t in w.api("get", "/tasks?parent=none&project=RB", "bob").json()["items"]) == ["RB-1", "RB-2"]


# ------------------------------------------------------------------------------------------------------------------ delete


def test_delete_is_soft_and_cleaned_up_after_the_retention(store):
    clock = Clock()
    with W(store, clock) as w:
        team(w)
        make_task(w, "bob", "RB", title="parent")
        make_task(w, "bob", "RB", title="child", parentId="RB-1")
        assert w.api("delete", "/tasks/RB-1?expectedVersion=1", "bob").status_code == 403
        assert w.api("delete", "/tasks/RB-1?expectedVersion=1", "ann").status_code == 204
        expect(w.api("get", "/tasks/RB-1", "ann"), 404)
        expect(w.api("get", "/tasks/RB-2", "ann"), 404)
        assert w.api("get", "/tasks", "ann").json()["total"] == 0
        assert all(s["total"] == 0 for s in w.api("get", "/projects/RB/board", "ann").json()["statuses"])
        assert make_task(w, "bob", "RB")["ref"] == "RB-3"
        assert any(e.type == "task:deleted" and e.data.get("ref") == "RB-1" for e in w.events)
        # 29 days later: still kept; 31: removed for good
        clock.advance(days=29)
        assert w.call(w.tasks.cleanup) == 0
        clock.advance(days=2)
        assert w.call(w.tasks.cleanup) == 2
        assert w.call(w.tasks.cleanup) == 0
        assert make_task(w, "bob", "RB")["ref"] == "RB-4"


def test_deleted_task_days_is_a_setting(store):
    clock = Clock()
    settings = {"allowProjectCreation": "everyone", "deletedTaskDays": 2, "defaultStatuses": []}
    with W(store, clock, configure=lambda b: b.set_clock(clock).set_settings(lambda: settings)) as w:
        team(w)
        make_task(w, "bob", "RB")
        expect(w.api("delete", "/tasks/RB-1?expectedVersion=1", "ann"), 204)
        clock.advance(days=1)
        assert w.call(w.tasks.cleanup) == 0
        clock.advance(days=2)
        assert w.call(w.tasks.cleanup) == 1


# ------------------------------------------------------------------------------------------------------------------ move


def column(w, status="Backlog"):
    board = w.api("get", "/projects/RB/board", "bob").json()["statuses"]
    return [i["ref"] for i in next(s for s in board if s["name"] == status)["items"]]


def test_move_puts_a_card_before_or_after_another(store):
    with W(store) as w:
        p = team(w)
        for _ in range(4):
            make_task(w, "bob", "RB")
        backlog = status_of(p, "Backlog")
        assert column(w) == ["RB-1", "RB-2", "RB-3", "RB-4"]

        def mv(ref, **body):
            return w.api("post", f"/tasks/{ref}/move", "bob", body)

        assert mv("RB-4", statusId=backlog, before="RB-1").json()["version"] == 2
        assert column(w) == ["RB-4", "RB-1", "RB-2", "RB-3"]
        mv("RB-4", statusId=backlog, after="RB-2")
        assert column(w) == ["RB-1", "RB-2", "RB-4", "RB-3"]
        mv("RB-1", statusId=backlog)
        assert column(w) == ["RB-2", "RB-4", "RB-3", "RB-1"]
        mv("RB-3", statusId=backlog, after="RB-2", before="RB-4")
        assert column(w) == ["RB-2", "RB-3", "RB-4", "RB-1"]
        # both in the wrong order: before wins
        mv("RB-1", statusId=backlog, after="RB-4", before="RB-2")
        assert column(w) == ["RB-1", "RB-2", "RB-3", "RB-4"]
        # by id too
        id3 = w.api("get", "/tasks/RB-3", "bob").json()["id"]
        mv("RB-4", statusId=backlog, before=id3)
        assert column(w) == ["RB-1", "RB-2", "RB-4", "RB-3"]
        # to another status: between its cards
        in_progress = status_of(p, "In progress")
        mv("RB-1", statusId=in_progress)
        mv("RB-2", statusId=in_progress)
        mv("RB-3", statusId=in_progress, before="RB-2")
        assert column(w, "In progress") == ["RB-1", "RB-3", "RB-2"]
        assert column(w) == ["RB-4"]
        # a move that is the same place changes the version but not the order
        mv("RB-3", statusId=in_progress, after="RB-1")
        assert column(w, "In progress") == ["RB-1", "RB-3", "RB-2"]


def test_a_bad_neighbour_sends_the_card_to_the_end(store):
    with W(store) as w:
        p = team(w)
        for _ in range(3):
            make_task(w, "bob", "RB")
        make_task(w, "bob", "RB", statusId=status_of(p, "To do"))
        backlog = status_of(p, "Backlog")
        cases = [{"before": "RB-99"}, {"before": "RB-4"}, {"after": "RB-4"}, {"before": "RB-1"}, {"after": "zzz"}, {"before": "OT-1"}]
        for i, body in enumerate(cases):
            # each time RB-1 goes first, then the move under test
            w.api("post", "/tasks/RB-1/move", "bob", {"statusId": backlog, "before": "RB-2"})
            w.api("post", "/tasks/RB-1/move", "bob", {"statusId": backlog, **body})
            assert column(w)[-1] == "RB-1", f"case {i}"


def test_move_checks_the_status_and_needs_member_rights(store):
    with W(store) as w:
        p = team(w, private=True)
        make_task(w, "bob", "RB")

        def mv(who, body):
            return w.api("post", "/tasks/RB-1/move", who, body)

        match(mv("bob", {}).json(), {"error": "invalid_field", "field": "statusId"})
        match(mv("bob", {"statusId": "x"}).json(), {"field": "statusId"})
        assert mv("cy", {"statusId": status_of(p, "Done")}).status_code == 403
        assert mv("dee", {"statusId": status_of(p, "Done")}).status_code == 404
        # into done: completed; out: cleared; the activity records the status change only
        done = mv("bob", {"statusId": status_of(p, "Done")})
        assert done.json()["completedAt"]
        assert mv("bob", {"statusId": status_of(p, "To do")}).json()["completedAt"] is None
        log = w.api("get", "/tasks/RB-1/activity", "bob").json()["items"]
        assert len([entry for entry in log if entry["field"] == "status"]) == 2
        # within a status the order is not a field of the history
        mv("bob", {"statusId": status_of(p, "To do")})
        assert len(w.api("get", "/tasks/RB-1/activity", "bob").json()["items"]) == len(log)
        assert [e.data["fields"] for e in w.events if e.type == "task:moved"] == [["status"], ["status"], ["rank"]]


def test_equal_ranks_are_renumbered_before_the_move(store):
    clock = Clock()
    with W(store, clock) as w:
        p = team(w)
        backlog = status_of(p, "Backlog")
        for _ in range(4):
            make_task(w, "bob", "RB")

        def set_rank(id_, rank):
            # the store is written directly, behind the plugin's back: the cached board is dropped by hand
            w.call(w.tasks.store.update_task, id_, {"set": {"rank": rank}, "activity": [], "watchers": [], "mentions": [], "now": clock().strftime("%Y-%m-%dT%H:%M:%S.000Z")})
            w.call(w.cli.cache.delete_by_prefix, "tasks:")

        def board():
            return w.api("get", "/projects/RB/board", "bob").json()["statuses"][0]["items"]

        ids = [i["id"] for i in board()]
        # the same rank on three cards (two people moved to the same place): the one that sorts last by id is the anchor
        for id_ in ids[:3]:
            set_rank(id_, "M")
        tied = [i for i in board() if i["rank"] == "M"]
        assert len(tied) == 3
        anchor = tied[2]
        moving = next(i for i in board() if i["rank"] != "M")
        expect(w.api("post", f"/tasks/{moving['ref']}/move", "bob", {"statusId": backlog, "before": anchor["ref"]}), 200)
        after = board()
        assert len({i["rank"] for i in after}) == 4
        assert [i["rank"] for i in after] == sorted(i["rank"] for i in after)
        assert [i["ref"] for i in after].index(moving["ref"]) == [i["ref"] for i in after].index(anchor["ref"]) - 1
        # a rank that would grow past 64 characters: between a 64-character rank and the one above it
        a, b, c, d = (i["id"] for i in after)
        set_rank(a, "V" + "z" * 63)
        set_rank(b, "W")
        set_rank(c, "X")
        set_rank(d, "Y")
        refs = {i["id"]: i["ref"] for i in board()}
        expect(w.api("post", f"/tasks/{refs[d]}/move", "bob", {"statusId": backlog, "after": refs[a]}), 200)
        long = board()
        assert [i["ref"] for i in long] == [refs[a], refs[d], refs[b], refs[c]]
        assert max(len(i["rank"]) for i in long) <= 3
        assert [i["rank"] for i in long] == sorted(i["rank"] for i in long)


# ------------------------------------------------------------------------------------------------------------------ the board


def test_the_board_gives_the_first_50_and_pages_the_rest(store):
    with W(store) as w:
        team(w)
        for i in range(57):
            make_task(w, "bob", "RB", title=f"t{i}")
        board = w.api("get", "/projects/RB/board", "cy").json()
        match(board["project"], {"key": "RB", "archived": False})
        assert [s["name"] for s in board["statuses"]] == ["Backlog", "To do", "In progress", "Review", "Done", "Cancelled"]
        backlog = board["statuses"][0]
        assert backlog["total"] == 57
        assert len(backlog["items"]) == 50
        assert backlog["items"][0]["ref"] == "RB-1"
        assert all(s["total"] == 0 and len(s["items"]) == 0 for s in board["statuses"][1:])
        nxt = w.api("get", f"/projects/RB/board/{backlog['id']}?page=2&size=50", "cy").json()
        assert nxt["total"] == 57
        assert [i["ref"] for i in nxt["items"]] == ["RB-51", "RB-52", "RB-53", "RB-54", "RB-55", "RB-56", "RB-57"]
        assert len(w.api("get", f"/projects/RB/board/{backlog['id']}", "cy").json()["items"]) == 50
        assert len(w.api("get", f"/projects/RB/board/{backlog['id']}?size=20", "cy").json()["items"]) == 20
        match(w.api("get", f"/projects/RB/board/{backlog['id']}?page=x", "cy").json(), {"field": "page"})
        expect(w.api("get", "/projects/RB/board/00000000-0000-4000-8000-000000000001", "cy"), 404)
        # cards carry what a card shows, not the description
        match(backlog["items"][0], {"title": "t0", "priority": "none", "assignees": [], "labels": [], "subtaskCount": 0})
        assert "description" not in backlog["items"][0]


# ------------------------------------------------------------------------------------------------------------------ bulk


def test_bulk_applies_one_change_and_answers_per_task(store):
    with W(store) as w:
        p = team(w)
        make_project(w, "ann", key="PV", name="Private", private=True)
        label = w.api("post", "/projects/RB/labels", "ann", {"name": "bug"}).json()
        for _ in range(3):
            make_task(w, "bob", "RB", assignees=["cy"])
        make_task(w, "ann", "PV", title="private one")
        res = w.api("post", "/tasks/bulk", "bob", {
            "refs": ["RB-1", "RB-2", "RB-3", "PV-1", "RB-99", "bogus", "RB-1"],
            "set": {"statusId": status_of(p, "Done"), "priority": "low", "addAssignees": ["ann"], "removeAssignees": ["cy"], "addLabels": [label["id"]], "dueAt": "2027-01-02"}})
        assert res.status_code == 200
        assert [[r["ref"], r["ok"], r.get("error")] for r in res.json()["results"]] == [
            ["RB-1", True, None], ["RB-2", True, None], ["RB-3", True, None], ["PV-1", False, "not_found"], ["RB-99", False, "not_found"], ["bogus", False, "not_found"]]
        match(res.json(), {"succeeded": 3, "failed": 3})
        one = res.json()["results"][0]["task"]
        match(one, {"priority": "low", "dueAt": "2027-01-02T00:00:00.000Z", "version": 2, "status": {"name": "Done"}})
        assert one["completedAt"]
        assert [a["name"] for a in one["assignees"]] == ["ann"]
        assert [x["name"] for x in one["labels"]] == ["bug"]
        # the private task was not touched, and the answer for it is the one for a task that does not exist
        hidden = res.json()["results"][3]
        assert hidden == {"ref": "PV-1", "ok": False, "error": "not_found", "message": "not found"}
        assert res.json()["results"][4] == {**hidden, "ref": "RB-99"}
        assert w.api("get", "/tasks/PV-1", "ann").json()["version"] == 1


def test_bulk_a_task_the_caller_may_not_write(store):
    with W(store) as w:
        team(w)
        make_task(w, "bob", "RB")
        res = w.api("post", "/tasks/bulk", "cy", {"refs": ["RB-1"], "set": {"priority": "high"}})
        assert res.status_code == 200
        match(res.json()["results"][0], {"ref": "RB-1", "ok": False, "error": "forbidden"})
        other = make_project(w, "ann", key="OT", name="Other")
        bad = w.api("post", "/tasks/bulk", "ann", {"refs": ["RB-1"], "set": {"statusId": status_of(other, "Done")}})
        match(bad.json()["results"][0], {"ok": False, "error": "invalid_field", "field": "statusId"})


def test_bulk_limits(store):
    with W(store) as w:
        team(w)

        def refs(n):
            return [f"RB-{i + 1}" for i in range(n)]

        assert w.api("post", "/tasks/bulk", "bob", {"refs": refs(200), "set": {"priority": "low"}}).status_code == 200
        over = w.api("post", "/tasks/bulk", "bob", {"refs": refs(201), "set": {"priority": "low"}})
        assert over.status_code == 400
        match(over.json(), {"error": "invalid_field", "field": "refs"})
        match(w.api("post", "/tasks/bulk", "bob", {"refs": [], "set": {"priority": "low"}}).json(), {"field": "refs"})
        match(w.api("post", "/tasks/bulk", "bob", {"refs": ["RB-1"], "set": {}}).json(), {"field": "set"})
        match(w.api("post", "/tasks/bulk", "bob", {"refs": ["RB-1"], "set": {"title": "x"}}).json(), {"field": "set"})
        match(w.api("post", "/tasks/bulk", "bob", {"refs": ["RB-1"], "set": {"priority": "now"}}).json(), {"field": "set.priority"})
        match(w.api("post", "/tasks/bulk", "bob", {"refs": [5], "set": {"priority": "low"}}).json(), {"field": "refs"})
        match(w.api("post", "/tasks/bulk", "bob", {"refs": ["RB-1"], "set": {"addAssignees": "ann"}}).json(), {"field": "set.addAssignees"})
