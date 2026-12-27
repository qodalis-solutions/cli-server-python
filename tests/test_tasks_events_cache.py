"""The events of the tasks plugin (audience per recipient, field names only) and its use of the server cache (boards and lists, ten seconds, tag per
project) (Node: tasks-events-cache.test.ts)."""

from __future__ import annotations

import json
import time

import pytest

from qodalis_cli_server_abstractions import CliEventPrincipal, audience_allows, has_cli_permission

from .tasks_api_helpers import expect, make_project, make_task, match, spy, status_of, world

USERS = {"ann": ["tasks:use"], "bob": ["tasks:use"], "cy": ["tasks:use"], "dee": [], "boss": ["tasks:admin"], "onlyadmin": ["tasks:admin"]}

pytestmark = pytest.mark.parametrize("store", ["memory", "sql"])


def principal(w, name):
    """A principal as the events socket builds one for a signed-in account."""
    permissions = ["*"] if name == "root" else USERS.get(name, [])
    return CliEventPrincipal(can=lambda p: has_cli_permission(permissions, p), user_id=w.ids[name])


def receivers(w, event):
    return sorted(name for name in w.ids if audience_allows(event.audience, principal(w, name)))


def W(store):
    return world(store, USERS)


def private_team(w):
    p = make_project(w, "ann", private=True)
    expect(w.api("put", "/projects/RB/members", "ann", {"members": [{"kind": "user", "subjectId": "ann", "role": "admin"}, {"kind": "user", "subjectId": "bob", "role": "member"}]}), 200)
    return p


def test_every_event_reaches_only_the_accounts_that_can_see_the_project(store):
    with W(store) as w:
        p = private_team(w)
        w.events.clear()
        make_task(w, "bob", "RB", title="secret")
        expect(w.api("put", "/tasks/RB-1", "bob", {"expectedVersion": 1, "title": "still secret"}), 200)
        expect(w.api("post", "/tasks/RB-1/move", "bob", {"statusId": status_of(p, "Done")}), 200)
        expect(w.api("post", "/tasks/RB-1/comments", "bob", {"body": "hi"}), 201)
        expect(w.api("post", "/projects/RB/labels", "ann", {"name": "x"}), 201)
        expect(w.api("delete", "/tasks/RB-1?expectedVersion=3", "ann"), 204)
        assert [e.type for e in w.events] == ["task:created", "task:updated", "task:moved", "task:commented", "task:project-changed", "task:deleted"]
        for event in w.events:
            # ann, bob (members), root and the two tasks:admin accounts: not cy (tasks:use, outside), not dee (no permission)
            assert receivers(w, event) == ["ann", "bob", "boss", "onlyadmin", "root"], event.type
            assert event.audience.authenticated is True
            assert event.audience.narrow.get("userIds") is not None


def test_a_public_project_goes_to_every_account_with_a_permission(store):
    with W(store) as w:
        make_project(w, "ann")
        w.events.clear()
        make_task(w, "ann", "RB")
        assert receivers(w, w.events[0]) == ["ann", "bob", "boss", "cy", "onlyadmin", "root"]


def test_people_who_lose_a_project_stop_receiving_its_events(store):
    with W(store) as w:
        private_team(w)
        make_task(w, "bob", "RB")
        w.events.clear()
        expect(w.api("put", "/projects/RB/members", "ann", {"members": [{"kind": "user", "subjectId": "ann", "role": "admin"}, {"kind": "user", "subjectId": "cy", "role": "viewer"}]}), 200)
        # the change itself already goes to the new list
        assert "cy" in receivers(w, w.events[-1])
        assert "bob" not in receivers(w, w.events[-1])
        make_task(w, "ann", "RB")
        assert receivers(w, w.events[-1]) == ["ann", "boss", "cy", "onlyadmin", "root"]


def test_a_group_member_receives_the_events_of_a_project_their_group_is_in(store):
    with W(store) as w:
        make_project(w, "ann", private=True)
        # the group of cy is named cys (see the helper): its members are in the project
        expect(w.api("put", "/projects/RB/members", "ann", {"members": [{"kind": "user", "subjectId": "ann", "role": "admin"}, {"kind": "group", "subjectId": "cys", "role": "member"}]}), 200)
        w.events.clear()
        make_task(w, "ann", "RB")
        assert receivers(w, w.events[0]) == ["ann", "boss", "cy", "onlyadmin", "root"]


def test_events_carry_the_names_of_the_fields_never_values(store):
    with W(store) as w:
        p = private_team(w)
        make_task(w, "bob", "RB", title="Plan the launch", description="quiet launch notes")
        expect(w.api("put", "/tasks/RB-1", "bob", {"expectedVersion": 1, "title": "Plan the secret launch", "description": "noisy launch notes", "priority": "urgent", "statusId": status_of(p, "Review")}), 200)
        created = next(e for e in w.events if e.type == "task:created")
        updated = next(e for e in w.events if e.type == "task:updated")
        match(created.data, {"projectKey": "RB", "projectId": p["id"], "ref": "RB-1", "actor": {"id": w.ids["bob"], "name": "bob"}, "version": 1})
        assert isinstance(created.data["taskId"], str)
        match(updated.data, {"ref": "RB-1", "version": 2, "actor": {"name": "bob"}})
        assert sorted(updated.data["fields"]) == ["description", "priority", "title"]
        # the status change of the same write is a move
        moved = next(e for e in w.events if e.type == "task:moved")
        match(moved.data, {"ref": "RB-1", "fields": ["status"], "fromCategory": "todo", "toCategory": "active"})
        text = json.dumps([created.data, updated.data, moved.data])
        for secret in ["Plan the", "launch", "notes", "urgent", "Review"]:
            assert secret not in text
        # the data schema in the catalog agrees
        catalog = w.client.get("/api/v1/qcli/events/catalog?size=100&q=task", headers=w.headers("root")).json()
        declared = catalog.get("items") or catalog.get("types") or catalog
        match(next(d for d in declared if d["type"] == "task:updated"), {"audience": "authenticated", "group": "Tasks"})


def test_a_failing_event_bus_never_fails_the_write(store, monkeypatch):
    with W(store) as w:
        make_project(w, "ann")

        async def down(*args, **kwargs):
            raise RuntimeError("bus down")

        monkeypatch.setattr(w.cli.event_bus, "publish", down)
        made = w.api("post", "/tasks", "ann", {"project": "RB", "title": "still made"})
        assert made.status_code == 201


def test_without_the_users_plugin_the_events_are_not_narrowed(store):
    with world(store, anonymous=True) as w:
        made = w.api("post", "/projects", None, {"key": "RB", "name": "x"})
        assert made.status_code == 201
        audience = w.events[0].audience
        assert audience.authenticated is True
        assert audience.narrow is None and audience.user_ids is None


# ------------------------------------------------------------------------------------------------------------------ the cache


def test_the_board_is_cached_ten_seconds_under_the_tag_of_its_project(store):
    with W(store) as w:
        p = make_project(w, "ann")
        make_task(w, "ann", "RB", title="one")
        board = spy(w.tasks.store, "board")
        gets = spy(w.tasks.service.cache, "get_or_create")

        def read():
            return w.api("get", "/projects/RB/board", "bob").json()["statuses"][0]

        assert read()["total"] == 1
        assert read()["total"] == 1
        assert len(board) == 1
        key, options = gets.calls[0][0][0], gets.calls[0][0][2] if len(gets.calls[0][0]) > 2 else gets.calls[0][1]["options"]
        assert key == f"board:{p['id']}"
        assert options.ttl == 10 and options.tags == [f"project:{p['id']}"]
        # a write drops it: the next read is new
        make_task(w, "ann", "RB", title="two")
        assert read()["total"] == 2
        assert len(board) == 2
        expect(w.api("post", "/tasks/RB-2/move", "ann", {"statusId": status_of(p, "Done")}), 200)
        assert read()["total"] == 1
        expect(w.api("post", "/projects/RB/labels", "ann", {"name": "l"}), 201)
        read()
        assert len(board) == 4


def test_dropping_the_tag_of_a_project_drops_its_answers(store):
    with W(store) as w:
        make_project(w, "ann", key="AA", name="A")
        b = make_project(w, "ann", key="BB", name="B")
        board = spy(w.tasks.store, "board")
        w.api("get", "/projects/AA/board", "ann")
        w.api("get", "/projects/BB/board", "ann")
        assert len(board) == 2
        w.call(w.cli.cache.delete_by_tag, f"tasks:project:{b['id']}")
        w.api("get", "/projects/AA/board", "ann")
        w.api("get", "/projects/BB/board", "ann")
        assert len(board) == 3
        # a write in AA leaves BB cached
        make_task(w, "ann", "AA")
        w.api("get", "/projects/BB/board", "ann")
        assert len(board) == 3
        w.api("get", "/projects/AA/board", "ann")
        assert len(board) == 4


def test_lists_are_cached_per_caller_and_query(store):
    with W(store) as w:
        make_project(w, "ann", key="AA", name="A")
        make_project(w, "ann", key="PV", name="Private", private=True)
        make_task(w, "ann", "AA", title="open one")
        make_task(w, "ann", "PV", title="private one")
        listed = spy(w.tasks.store, "list_tasks")

        def get(who, query=""):
            return w.api("get", f"/tasks{query}", who)

        assert get("ann").json()["total"] == 2
        assert get("ann").json()["total"] == 2
        assert len(listed) == 1
        # another caller does not get ann's answer
        assert get("cy").json()["total"] == 1
        assert len(listed) == 2
        assert get("ann", "?project=AA").json()["total"] == 1
        assert get("ann", "?assignee=me").json()["total"] == 0
        assert get("cy", "?assignee=me").json()["total"] == 0
        assert len(listed) == 5
        # the answer of one caller is never served to another, even for the same query
        make_task(w, "ann", "PV", title="another private one", assignees=["ann"])
        assert get("ann", "?assignee=me").json()["total"] == 1
        assert get("cy", "?assignee=me").json()["total"] == 0
        assert get("cy").json()["total"] == 1
        # a write in AA: the AA list and the cross-project lists are new, a PV list is not touched
        get("ann", "?project=PV")
        before = len(listed)
        make_task(w, "ann", "AA", title="second open one")
        get("ann", "?project=PV")
        assert len(listed) == before
        assert get("ann", "?project=AA").json()["total"] == 2
        assert get("cy").json()["total"] == 2
        assert len(listed) == before + 2
        gets = spy(w.tasks.service.cache, "get_or_create")
        get("ann", "?project=AA")
        get("ann")
        opts = [c[0][2] if len(c[0]) > 2 else c[1]["options"] for c in gets.calls]
        assert opts[0].ttl == 10 and len(opts[0].tags) == 1 and opts[0].tags[0].startswith("project:")
        assert opts[1].ttl == 10 and opts[1].tags == ["lists"]


def test_a_person_who_may_not_see_a_project_never_gets_its_cached_board(store):
    with W(store) as w:
        make_project(w, "ann", private=True)
        make_task(w, "ann", "RB", title="secret")
        assert w.api("get", "/projects/RB/board", "ann").status_code == 200
        assert w.api("get", "/projects/RB/board", "cy").status_code == 404
        assert w.api("get", "/tasks?project=RB", "cy").status_code == 404
        assert w.api("get", "/tasks", "cy").json()["total"] == 0


def test_an_event_of_another_copy_drops_the_tag(store):
    with W(store) as w:
        p = make_project(w, "ann")
        board = spy(w.tasks.store, "board")
        w.api("get", "/projects/RB/board", "ann")

        async def publish():
            import asyncio

            await w.tasks.service._bus.publish("task:updated", {"projectId": p["id"], "projectKey": "RB", "version": 1, "actor": {"id": "x", "name": "x"}, "fields": []})
            await asyncio.sleep(0.05)

        w.call(publish)
        w.api("get", "/projects/RB/board", "ann")
        assert len(board) == 2
