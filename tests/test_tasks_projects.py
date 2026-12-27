"""Projects, members, the workflow and labels through the API, on both stores (Node: tasks-projects.test.ts)."""

from __future__ import annotations

import pytest

from .tasks_api_helpers import expect, make_project, make_task, match, status_of, world

USERS = {"ann": ["tasks:use"], "bob": ["tasks:use"], "cy": ["tasks:use"], "boss": ["tasks:admin"], "nobody": []}

pytestmark = pytest.mark.parametrize("store", ["memory", "sql"])


def W(store, **extra):
    return world(store, USERS, **extra)


def test_creates_a_project_with_the_default_workflow(store):
    with W(store) as w:
        res = w.api("post", "/projects", "ann", {"key": "RB", "name": "RateBell", "description": "The app", "private": True})
        assert res.status_code == 201
        match(res.json(), {"key": "RB", "name": "RateBell", "description": "The app", "private": True, "archived": False, "role": "admin", "version": 1, "taskCount": 0})
        assert [[s["name"], s["category"]] for s in res.json()["statuses"]] == [
            ["Backlog", "todo"], ["To do", "todo"], ["In progress", "active"], ["Review", "active"], ["Done", "done"], ["Cancelled", "done"]]
        members = w.api("get", "/projects/RB/members", "ann")
        assert members.json()["items"] == [{"kind": "user", "subjectId": w.ids["ann"], "name": "ann", "role": "admin"}]
        assert [e.type for e in w.events] == ["task:project-changed"]


def test_refuses_a_bad_key_or_name_and_a_key_in_use(store):
    with W(store) as w:
        for key in ["R", "rb", "1AB", "ABCDEFGHIJK", "A-B", "", None, 5]:
            body = {"name": "x"} if key is None else {"key": key, "name": "x"}
            r = w.api("post", "/projects", "ann", body)
            assert r.status_code == 400, str(key)
            match(r.json(), {"error": "invalid_field", "field": "key"})
        match(w.api("post", "/projects", "ann", {"key": "RB"}).json(), {"error": "invalid_field", "field": "name"})
        match(w.api("post", "/projects", "ann", {"key": "RB", "name": "x" * 101}).json(), {"error": "invalid_field", "field": "name"})
        for key in ["AB", "A1", "ABCDEFGHIJ", "Z9Z9"]:
            assert w.api("post", "/projects", "ann", {"key": key, "name": "ok"}).status_code == 201, key
        again = w.api("post", "/projects", "bob", {"key": "AB", "name": "other"})
        assert again.status_code == 409
        match(again.json(), {"error": "key_taken", "field": "key"})


def test_lists_the_projects_the_caller_sees(store):
    with W(store) as w:
        make_project(w, "ann", key="PUB", name="Public one")
        make_project(w, "ann", key="PRV", name="Private one", private=True)
        make_project(w, "bob", key="BOB", name="Bobs", private=True)
        make_task(w, "ann", "PUB", title="one")

        def names(who, q=""):
            return [p["key"] for p in w.api("get", f"/projects{q}", who).json()["items"]]

        assert sorted(names("ann")) == ["PRV", "PUB"]
        assert sorted(names("bob")) == ["BOB", "PUB"]
        assert names("cy") == ["PUB"]
        assert sorted(names("boss")) == ["BOB", "PRV", "PUB"]
        assert names("ann", "?q=public") == ["PUB"]
        counted = w.api("get", "/projects?q=pub", "ann").json()["items"][0]
        match(counted, {"taskCount": 1, "openCount": 1, "role": "admin"})
        assert w.api("get", "/projects", "cy").json()["items"][0]["role"] == "viewer"
        page = w.api("get", "/projects?size=1&page=2", "boss")
        match(page.json(), {"total": 3})
        assert len(page.json()["items"]) == 1
        expect(w.api("post", "/projects/PUB/archive", "ann"), 200)
        assert names("ann", "?archived=true") == ["PUB"]
        assert names("ann", "?archived=false") == ["PRV"]
        assert sorted(names("ann", "?archived=all")) == ["PRV", "PUB"]
        match(w.api("get", "/projects?archived=maybe", "ann").json(), {"error": "invalid_field", "field": "archived"})
        match(w.api("get", "/projects?size=500", "ann").json(), {"error": "invalid_field", "field": "size"})
        assert w.api("get", "/projects?page=0", "ann").status_code == 400


def test_updates_a_project_with_its_version(store):
    with W(store) as w:
        make_project(w, "ann")
        done = w.api("put", "/projects/RB", "ann", {"name": "New name", "description": "d", "private": True, "expectedVersion": 1})
        assert done.status_code == 200
        match(done.json(), {"name": "New name", "private": True, "version": 2})
        stale = w.api("put", "/projects/RB", "ann", {"name": "Late", "expectedVersion": 1})
        assert stale.status_code == 409
        match(stale.json(), {"error": "conflict", "project": {"name": "New name", "version": 2}})
        match(w.api("put", "/projects/RB", "ann", {"name": "x"}).json(), {"error": "invalid_field", "field": "expectedVersion"})
        match(w.api("put", "/projects/RB", "ann", {"name": "x", "expectedVersion": "two"}).json(), {"field": "expectedVersion"})
        match(w.api("put", "/projects/RB", "ann", {"key": "XX", "expectedVersion": 2}).json(), {"error": "invalid_field", "field": "key"})
        assert w.api("put", "/projects/RB", "ann", {"key": "RB", "name": "Same key ok", "expectedVersion": 2}).status_code == 200
        # a project made private is gone for a person who only saw it as public
        expect(w.api("post", "/projects", "ann", {"key": "OPEN", "name": "open"}), 201)
        expect(w.api("get", "/projects/OPEN", "cy"), 200)
        expect(w.api("put", "/projects/OPEN", "ann", {"private": True, "expectedVersion": 1}), 200)
        expect(w.api("get", "/projects/OPEN", "cy"), 404)


def test_archives_and_unarchives(store):
    with W(store) as w:
        p = make_project(w, "ann")
        t = make_task(w, "ann", "RB")
        archived = w.api("post", "/projects/RB/archive", "ann")
        match(archived.json(), {"archived": True})
        assert archived.json()["archivedAt"]
        expect(w.api("post", "/projects/RB/archive", "ann"), 200)  # already: no change
        expect(w.api("get", "/projects/RB/board", "ann"), 200)
        expect(w.api("get", "/tasks/RB-1", "ann"), 200)
        refused = [
            w.api("post", "/tasks", "ann", {"project": "RB", "title": "x"}),
            w.api("put", "/tasks/RB-1", "ann", {"title": "x", "expectedVersion": t["version"]}),
            w.api("post", "/tasks/RB-1/move", "ann", {"statusId": status_of(p, "Done")}),
            w.api("post", "/tasks/RB-1/comments", "ann", {"body": "x"}),
            w.api("post", "/projects/RB/statuses", "ann", {"name": "x", "category": "todo"}),
            w.api("post", "/projects/RB/labels", "ann", {"name": "x"}),
            w.api("put", "/projects/RB/members", "ann", {"members": [{"kind": "user", "subjectId": "ann", "role": "admin"}]}),
        ]
        for r in refused:
            match(r.json(), {"error": "project_archived"})
        assert [r.status_code for r in refused] == [409] * 7
        back = w.api("post", "/projects/RB/unarchive", "ann")
        match(back.json(), {"archived": False, "archivedAt": None})
        make_task(w, "ann", "RB")
        # a viewer is told 403 (the role), not that the project is archived
        expect(w.api("post", "/projects/RB/archive", "ann"), 200)
        assert w.api("post", "/tasks", "cy", {"project": "RB", "title": "x"}).status_code == 403


def test_deletes_a_project_only_for_tasks_admin_with_its_key(store):
    with W(store) as w:
        make_project(w, "ann")
        make_task(w, "ann", "RB")
        assert w.api("delete", "/projects/RB?confirm=RB", "ann").status_code == 403
        match(w.api("delete", "/projects/RB", "boss").json(), {"error": "invalid_field", "field": "confirm"})
        assert w.api("delete", "/projects/RB?confirm=rb", "boss").status_code == 400
        assert w.api("delete", "/projects/RB?confirm=RB", "boss").status_code == 204
        expect(w.api("get", "/projects/RB", "boss"), 404)
        expect(w.api("get", "/tasks/RB-1", "boss"), 404)
        # the key is free again, and numbering starts again
        make_project(w, "ann")
        assert make_task(w, "ann", "RB")["ref"] == "RB-1"
        assert ["deleted"] in [e.data.get("fields") for e in w.events if e.data.get("fields")]


def test_allow_project_creation_admins(store):
    settings = {"allowProjectCreation": "admins", "deletedTaskDays": 30, "defaultStatuses": [{"name": "Open", "category": "todo"}, {"name": "Closed", "category": "done"}]}
    with W(store, configure=lambda b: b.set_settings(lambda: settings)) as w:
        assert w.api("post", "/projects", "ann", {"key": "RB", "name": "x"}).status_code == 403
        made = w.api("post", "/projects", "boss", {"key": "RB", "name": "x"})
        assert made.status_code == 201
        # the default statuses come from the settings
        assert [s["name"] for s in made.json()["statuses"]] == ["Open", "Closed"]


def test_settings_without_a_done_status_fall_back_to_the_six(store):
    settings = {"allowProjectCreation": "everyone", "deletedTaskDays": 30, "defaultStatuses": [{"name": "Open", "category": "todo"}]}
    with W(store, configure=lambda b: b.set_settings(lambda: settings)) as w:
        assert len(make_project(w, "ann")["statuses"]) == 6


def test_members_saves_the_whole_list(store):
    with W(store) as w:
        make_project(w, "ann", private=True)
        expect(w.api("get", "/projects/RB", "bob"), 404)
        saved = w.api("put", "/projects/RB/members", "ann", {"members": [
            {"kind": "user", "subjectId": "ann", "role": "admin"}, {"kind": "user", "subjectId": "bob", "role": "member"}, {"kind": "group", "subjectId": "CYS", "role": "viewer"}]})
        assert saved.status_code == 200
        assert saved.json()["total"] == 3
        listed = w.api("get", "/projects/RB/members", "ann").json()["items"]
        assert sorted(f"{m['kind']}:{m['name']}:{m['role']}" for m in listed) == ["group:cys:viewer", "user:ann:admin", "user:bob:member"]
        # bob (member) works; cy sees it as a member of the group cys
        expect(w.api("get", "/projects/RB", "bob"), 200)
        assert w.api("get", "/projects/RB", "cy").json()["role"] == "viewer"
        expect(w.api("put", "/projects/RB/members", "ann", {"members": [{"kind": "user", "subjectId": "ann", "role": "admin"}]}), 200)
        expect(w.api("get", "/projects/RB", "bob"), 404)
        expect(w.api("get", "/projects/RB", "cy"), 404)


def test_members_refuses_bad_lists(store):
    with W(store) as w:
        make_project(w, "ann")

        def put(members):
            return w.api("put", "/projects/RB/members", "ann", {"members": members})

        match(put([{"kind": "user", "subjectId": "bob", "role": "member"}]).json(), {"error": "invalid_field", "field": "members"})
        assert put([]).status_code == 400
        match(put([{"kind": "user", "subjectId": "ann", "role": "admin"}, {"kind": "user", "subjectId": "ANN", "role": "viewer"}]).json(), {"field": "members[1].subjectId"})
        match(put([{"kind": "user", "subjectId": "ann", "role": "owner"}]).json(), {"field": "members[0].role"})
        match(put([{"kind": "team", "subjectId": "ann", "role": "admin"}]).json(), {"field": "members[0].kind"})
        match(put([{"kind": "user", "subjectId": "ghost", "role": "admin"}]).json(), {"field": "members[0].subjectId"})
        match(put([{"kind": "group", "subjectId": "ghosts", "role": "admin"}]).json(), {"field": "members[0].subjectId"})
        match(put([{"kind": "user", "role": "admin"}]).json(), {"field": "members[0].subjectId"})
        assert put("nope").status_code == 400


def test_workflow_adds_statuses_and_reorders(store):
    with W(store) as w:
        p = make_project(w, "ann")
        added = w.api("post", "/projects/RB/statuses", "ann", {"name": "Blocked", "category": "active", "color": "#AABBCC"})
        assert added.status_code == 201
        match(added.json(), {"name": "Blocked", "category": "active", "position": 6, "color": "#aabbcc"})
        match(w.api("post", "/projects/RB/statuses", "ann", {"name": "blocked", "category": "todo"}).json(), {"error": "name_taken", "field": "name"})
        match(w.api("post", "/projects/RB/statuses", "ann", {"name": "x", "category": "later"}).json(), {"field": "category"})
        match(w.api("post", "/projects/RB/statuses", "ann", {"name": "", "category": "todo"}).json(), {"field": "name"})
        match(w.api("post", "/projects/RB/statuses", "ann", {"name": "x", "category": "todo", "color": "red"}).json(), {"field": "color"})
        for i in range(8, 21):
            expect(w.api("post", "/projects/RB/statuses", "ann", {"name": f"S{i}", "category": "active"}), 201)
        over = w.api("post", "/projects/RB/statuses", "ann", {"name": "One more", "category": "active"})
        assert over.status_code == 400
        match(over.json(), {"error": "invalid_field", "field": "statuses"})
        renamed = w.api("put", f"/projects/RB/statuses/{status_of(p, 'Review')}", "ann", {"name": "In review", "color": None})
        match(renamed.json(), {"name": "In review", "category": "active", "color": None})
        match(w.api("put", f"/projects/RB/statuses/{status_of(p, 'Review')}", "ann", {"name": "done"}).json(), {"error": "name_taken"})
        ids = [s["id"] for s in w.api("get", "/projects/RB/statuses", "ann").json()["items"]]
        reversed_ids = list(reversed(ids))
        ordered = w.api("put", "/projects/RB/statuses/order", "ann", {"ids": reversed_ids})
        assert [s["id"] for s in ordered.json()["items"]] == reversed_ids
        assert [s["position"] for s in ordered.json()["items"]] == list(range(len(reversed_ids)))
        match(w.api("put", "/projects/RB/statuses/order", "ann", {"ids": ids[1:]}).json(), {"field": "ids"})
        match(w.api("put", "/projects/RB/statuses/order", "ann", {"ids": [*ids[1:], "x"]}).json(), {"field": "ids"})
        expect(w.api("put", "/projects/RB/statuses/00000000-0000-4000-8000-000000000001", "ann", {"name": "x"}), 404)


def test_workflow_keeps_one_todo_and_one_done(store):
    with W(store) as w:
        p = make_project(w, "ann")
        todos = [status_of(p, n) for n in ("Backlog", "To do")]
        dones = [status_of(p, n) for n in ("Done", "Cancelled")]
        expect(w.api("put", f"/projects/RB/statuses/{todos[0]}", "ann", {"category": "active"}), 200)
        last = w.api("put", f"/projects/RB/statuses/{todos[1]}", "ann", {"category": "active"})
        assert last.status_code == 409
        match(last.json(), {"error": "last_of_category"})
        expect(w.api("put", f"/projects/RB/statuses/{dones[0]}", "ann", {"category": "active"}), 200)
        assert w.api("put", f"/projects/RB/statuses/{dones[1]}", "ann", {"category": "todo"}).status_code == 409
        r = w.api("delete", f"/projects/RB/statuses/{todos[1]}?moveTo={status_of(p, 'In progress')}", "ann")
        assert r.status_code == 409
        match(r.json(), {"error": "last_of_category"})
        assert w.api("delete", f"/projects/RB/statuses/{dones[1]}?moveTo={todos[1]}", "ann").status_code == 409
        expect(w.api("delete", f"/projects/RB/statuses/{todos[0]}?moveTo={todos[1]}", "ann"), 204)


def test_deleting_a_status_needs_move_to(store):
    with W(store) as w:
        p = make_project(w, "ann")
        review, done = status_of(p, "Review"), status_of(p, "Done")
        t1 = make_task(w, "ann", "RB", title="one", statusId=review)
        t2 = make_task(w, "ann", "RB", title="two", statusId=review)
        t3 = make_task(w, "ann", "RB", title="three", statusId=done)
        assert t3["completedAt"]

        def delete(query):
            return w.api("delete", f"/projects/RB/statuses/{review}{query}", "ann")

        match(delete("").json(), {"error": "invalid_field", "field": "moveTo"})
        match(delete(f"?moveTo={review}").json(), {"field": "moveTo"})
        match(delete("?moveTo=nowhere").json(), {"field": "moveTo"})
        assert delete(f"?moveTo={done}").status_code == 204
        board = w.api("get", "/projects/RB/board", "ann").json()
        assert [s["name"] for s in board["statuses"]] == ["Backlog", "To do", "In progress", "Done", "Cancelled"]
        column = next(s for s in board["statuses"] if s["name"] == "Done")
        assert [i["ref"] for i in column["items"]] == [t3["ref"], t1["ref"], t2["ref"]]
        assert all(i["completedAt"] for i in column["items"])
        # moving the tasks of a done status to an active one clears completedAt
        in_progress = status_of(p, "In progress")
        assert w.api("delete", f"/projects/RB/statuses/{done}?moveTo={in_progress}", "ann").status_code == 204
        after = next(s for s in w.api("get", "/projects/RB/board", "ann").json()["statuses"] if s["name"] == "In progress")
        assert [i["completedAt"] for i in after["items"]] == [None, None, None]
        assert [s["position"] for s in w.api("get", "/projects/RB/statuses", "ann").json()["items"]] == [0, 1, 2, 3]


def test_changing_a_category_sets_or_clears_completed_at(store):
    with W(store) as w:
        p = make_project(w, "ann")
        review = status_of(p, "Review")
        t = make_task(w, "ann", "RB", statusId=review)
        assert t["completedAt"] is None
        expect(w.api("put", f"/projects/RB/statuses/{review}", "ann", {"category": "done"}), 200)
        assert w.api("get", "/tasks/RB-1", "ann").json()["completedAt"]
        expect(w.api("put", f"/projects/RB/statuses/{review}", "ann", {"category": "active"}), 200)
        assert w.api("get", "/tasks/RB-1", "ann").json()["completedAt"] is None


def test_labels(store):
    with W(store) as w:
        make_project(w, "ann")
        bug = w.api("post", "/projects/RB/labels", "ann", {"name": "Bug", "color": "#FF0000"}).json()
        match(bug, {"name": "Bug", "color": "#ff0000"})
        match(w.api("post", "/projects/RB/labels", "ann", {"name": "bug"}).json(), {"error": "name_taken"})
        match(w.api("post", "/projects/RB/labels", "ann", {"name": "x" * 51}).json(), {"field": "name"})
        for i in range(2, 51):
            expect(w.api("post", "/projects/RB/labels", "ann", {"name": f"L{i}"}), 201)
        over = w.api("post", "/projects/RB/labels", "ann", {"name": "too many"})
        match(over.json(), {"error": "invalid_field", "field": "labels"})
        t = make_task(w, "ann", "RB", labels=[bug["id"]])
        assert t["labels"] == [{"id": bug["id"], "name": "Bug", "color": "#ff0000"}]
        match(w.api("put", f"/projects/RB/labels/{bug['id']}", "ann", {"name": "Defect"}).json(), {"name": "Defect", "color": "#ff0000"})
        assert w.api("get", "/tasks/RB-1", "ann").json()["labels"][0]["name"] == "Defect"
        expect(w.api("delete", f"/projects/RB/labels/{bug['id']}", "ann"), 204)
        assert w.api("get", "/tasks/RB-1", "ann").json()["labels"] == []
        expect(w.api("delete", f"/projects/RB/labels/{bug['id']}", "ann"), 404)
        assert w.api("get", "/projects/RB/labels", "ann").json()["total"] == 49


def test_a_hidden_missing_or_malformed_project_is_one_answer(store):
    with W(store) as w:
        p = make_project(w, "ann", private=True)
        answers = [
            w.api("get", "/projects/RB", "bob"),  # hidden
            w.api("get", "/projects/ZZ", "bob"),  # missing
            w.api("get", "/projects/zz", "bob"),  # malformed
            w.api("get", "/projects/00000000-0000-4000-8000-000000000000", "bob"),
            w.api("get", f"/projects/{p['id']}", "bob"),  # hidden, by id
            w.api("get", "/projects/RB/board", "bob"),
            w.api("get", "/projects/RB/statuses", "bob"),
            w.api("put", "/projects/RB", "bob", {"name": "x", "expectedVersion": 1}),
            w.api("post", "/tasks", "bob", {"project": "RB", "title": "x"}),
        ]
        for a in answers:
            assert a.status_code == 404
            assert a.json() == {"error": "not_found", "message": "not found"}
        # the owner reads it by id too
        assert w.api("get", f"/projects/{p['id']}", "ann").json()["key"] == "RB"
