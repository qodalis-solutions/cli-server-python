"""Every status change is a move: task:moved with where from and to, and a version bump, whichever way the status changed (Node: tasks-status-moved.test.ts)."""

from __future__ import annotations

import pytest

from .tasks_api_helpers import expect, make_project, make_task, match, status_of, world

pytestmark = pytest.mark.parametrize("store", ["memory", "sql"])


def moved(w):
    return [e for e in w.events if e.type == "task:moved"]


def setup(w):
    p = make_project(w, "ann")
    t = make_task(w, "ann", "RB", title="one")
    w.events.clear()
    return p, t, status_of(p, "Backlog"), status_of(p, "Review"), status_of(p, "Done")


def W(store):
    return world(store, {"ann": ["tasks:use"], "bob": ["tasks:use"]})


def test_the_move_route_names_the_statuses_and_bumps_the_version(store):
    with W(store) as w:
        _, t, todo, review, _ = setup(w)
        res = expect(w.api("post", f"/tasks/{t['ref']}/move", "ann", {"statusId": review}), 200)
        assert res.json()["version"] == t["version"] + 1
        assert len(moved(w)) == 1
        match(moved(w)[0].data, {"ref": t["ref"], "taskId": t["id"], "version": t["version"] + 1, "fields": ["status"], "fromStatusId": todo, "toStatusId": review, "fromCategory": "todo", "toCategory": "active"})


def test_a_put_with_status_id_is_a_move(store):
    with W(store) as w:
        _, t, todo, _, done = setup(w)
        res = expect(w.api("put", f"/tasks/{t['ref']}", "ann", {"expectedVersion": t["version"], "statusId": done}), 200)
        assert res.json()["version"] == t["version"] + 1
        assert len(moved(w)) == 1
        match(moved(w)[0].data, {"fields": ["status"], "fromStatusId": todo, "toStatusId": done, "fromCategory": "todo", "toCategory": "done", "version": t["version"] + 1})
        assert [e for e in w.events if e.type == "task:updated"] == []


def test_a_put_of_the_status_and_other_fields(store):
    with W(store) as w:
        _, t, _, review, _ = setup(w)
        expect(w.api("put", f"/tasks/{t['ref']}", "ann", {"expectedVersion": t["version"], "statusId": review, "title": "renamed"}), 200)
        assert len(moved(w)) == 1
        updated = [e for e in w.events if e.type == "task:updated"]
        assert len(updated) == 1
        assert updated[0].data["fields"] == ["title"]


def test_a_bulk_status_change_publishes_a_move_for_each(store):
    with W(store) as w:
        _, t, todo, _, done = setup(w)
        b = make_task(w, "ann", "RB", title="two")
        w.events.clear()
        res = expect(w.api("post", "/tasks/bulk", "ann", {"refs": [t["ref"], b["ref"]], "set": {"statusId": done}}), 200)
        assert res.json()["succeeded"] == 2
        assert sorted(e.data["ref"] for e in moved(w)) == [t["ref"], b["ref"]]
        for e in moved(w):
            match(e.data, {"fromStatusId": todo, "toStatusId": done, "fromCategory": "todo", "toCategory": "done", "version": 2})


def test_deleting_a_status_with_move_to_moves_its_tasks(store):
    with W(store) as w:
        _, t, _, review, done = setup(w)
        expect(w.api("post", f"/tasks/{t['ref']}/move", "ann", {"statusId": review}), 200)
        in_review = w.api("get", f"/tasks/{t['ref']}", "ann").json()
        w.events.clear()
        expect(w.api("delete", f"/projects/RB/statuses/{review}?moveTo={done}", "ann"), 204)
        assert len(moved(w)) == 1
        match(moved(w)[0].data, {"ref": t["ref"], "taskId": t["id"], "version": in_review["version"] + 1, "fields": ["status"], "fromStatusId": review, "toStatusId": done,
                                 "fromCategory": "active", "toCategory": "done"})
        after = w.api("get", f"/tasks/{t['ref']}", "ann").json()
        assert after["version"] == in_review["version"] + 1
        assert after["completedAt"]
        assert len([e for e in w.events if e.type == "task:project-changed"]) == 1


def test_changing_the_category_of_a_status(store):
    with W(store) as w:
        _, t, _, review, _ = setup(w)
        expect(w.api("post", f"/tasks/{t['ref']}/move", "ann", {"statusId": review}), 200)
        before = w.api("get", f"/tasks/{t['ref']}", "ann").json()
        assert before["completedAt"] is None
        w.events.clear()
        expect(w.api("put", f"/projects/RB/statuses/{review}", "ann", {"category": "done"}), 200)
        done = w.api("get", f"/tasks/{t['ref']}", "ann").json()
        assert done["completedAt"]
        assert done["version"] == before["version"] + 1
        expect(w.api("put", f"/projects/RB/statuses/{review}", "ann", {"category": "active"}), 200)
        again = w.api("get", f"/tasks/{t['ref']}", "ann").json()
        assert again["completedAt"] is None
        assert again["version"] == before["version"] + 2
        assert len(moved(w)) == 0
        assert len([e for e in w.events if e.type == "task:project-changed"]) == 2
