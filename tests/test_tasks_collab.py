"""Comments, mentions, activity, watchers, the task lists and their filters, people and My work through the API, on both stores (Node: tasks-collab.test.ts)."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from .tasks_api_helpers import expect, make_project, make_task, match, status_of, world

USERS = {"ann": ["tasks:use"], "bob": ["tasks:use"], "cy": ["tasks:use"], "dee": ["tasks:use"], "boss": ["tasks:admin"]}

pytestmark = pytest.mark.parametrize("store", ["memory", "sql"])


class Clock:
    def __init__(self) -> None:
        self.now = datetime(2026, 12, 26, 12, 0, 0, tzinfo=timezone.utc)

    def __call__(self) -> datetime:
        return self.now

    def advance(self, **kw: float) -> None:
        self.now += timedelta(**kw)

    def iso(self, **offset: float) -> str:
        d = self.now + timedelta(**offset)
        return d.strftime("%Y-%m-%dT%H:%M:%S.") + f"{d.microsecond // 1000:03d}Z"


def W(store, clock, **extra):
    return world(store, USERS, configure=lambda b: b.set_clock(clock), **extra)


def team(w, **over):
    make_project(w, "ann", **over)
    expect(w.api("put", "/projects/RB/members", "ann", {"members": [
        {"kind": "user", "subjectId": "ann", "role": "admin"}, {"kind": "user", "subjectId": "bob", "role": "member"}, {"kind": "user", "subjectId": "cy", "role": "viewer"}]}), 200)
    return w.api("get", "/projects/RB", "ann").json()


# ------------------------------------------------------------------------------------------------------------------ comments


def test_comments_paged_edited_and_tombstoned(store):
    clock = Clock()
    with W(store, clock) as w:
        team(w)
        make_task(w, "bob", "RB")
        first = w.api("post", "/tasks/RB-1/comments", "bob", {"body": "Looks **good**"})
        assert first.status_code == 201
        match(first.json(), {"body": "Looks **good**", "author": {"name": "bob"}, "editedAt": None, "deletedAt": None})
        clock.advance(seconds=1)
        second = w.api("post", "/tasks/RB-1/comments", "ann", {"body": "Thanks"})
        clock.advance(seconds=1)
        edited = w.api("put", f"/tasks/RB-1/comments/{first.json()['id']}", "bob", {"body": "Looks great"})
        match(edited.json(), {"body": "Looks great", "editedAt": clock.iso(), "deletedAt": None})
        listed = w.api("get", "/tasks/RB-1/comments", "cy").json()
        assert listed["total"] == 2
        assert [c["author"]["name"] for c in listed["items"]] == ["bob", "ann"]
        assert w.api("get", "/tasks/RB-1/comments?size=1&page=2", "cy").json()["items"][0]["id"] == second.json()["id"]
        clock.advance(seconds=1)
        expect(w.api("delete", f"/tasks/RB-1/comments/{first.json()['id']}", "bob"), 204)
        after = w.api("get", "/tasks/RB-1/comments", "cy").json()["items"][0]
        match(after, {"id": first.json()["id"], "body": None, "deletedAt": clock.iso()})
        expect(w.api("put", f"/tasks/RB-1/comments/{first.json()['id']}", "bob", {"body": "again"}), 404)
        log = [a["kind"] for a in w.api("get", "/tasks/RB-1/activity", "cy").json()["items"]]
        assert [k for k in log if k.startswith("comment")] == ["comment_deleted", "comment_edited", "commented", "commented"]
        assert len([e for e in w.events if e.type == "task:commented"]) == 4


def test_comments_who_may_do_what(store):
    with W(store, Clock()) as w:
        team(w, private=True)
        make_task(w, "bob", "RB")
        mine = w.api("post", "/tasks/RB-1/comments", "bob", {"body": "bob says"}).json()
        theirs = w.api("post", "/tasks/RB-1/comments", "ann", {"body": "ann says"}).json()
        assert w.api("post", "/tasks/RB-1/comments", "cy", {"body": "x"}).status_code == 403
        assert w.api("post", "/tasks/RB-1/comments", "dee", {"body": "x"}).status_code == 404
        assert w.api("get", "/tasks/RB-1/comments", "dee").status_code == 404
        assert w.api("put", f"/tasks/RB-1/comments/{theirs['id']}", "bob", {"body": "x"}).status_code == 403
        assert w.api("delete", f"/tasks/RB-1/comments/{theirs['id']}", "bob").status_code == 403
        assert w.api("put", f"/tasks/RB-1/comments/{mine['id']}", "ann", {"body": "x"}).status_code == 403
        assert w.api("delete", f"/tasks/RB-1/comments/{mine['id']}", "ann").status_code == 204
        assert w.api("put", f"/tasks/RB-1/comments/{theirs['id']}", "ann", {"body": "ann again"}).status_code == 200
        assert w.api("delete", f"/tasks/RB-1/comments/{theirs['id']}", "boss").status_code == 204
        expect(w.api("delete", "/tasks/RB-1/comments/00000000-0000-4000-8000-000000000001", "ann"), 404)


def test_a_comment_is_1_to_50000_characters(store):
    with W(store, Clock()) as w:
        team(w)
        make_task(w, "bob", "RB")

        def post(body):
            return w.api("post", "/tasks/RB-1/comments", "bob", {"body": body})

        assert post("c" * 50_000).status_code == 201
        match(post("c" * 50_001).json(), {"error": "invalid_field", "field": "body"})
        match(post("").json(), {"field": "body"})
        match(post("   ").json(), {"field": "body"})
        match(post(7).json(), {"field": "body"})
        assert w.api("post", "/tasks/RB-1/comments", "bob", {"body": "x", "extra": 1}).status_code == 201


# ------------------------------------------------------------------------------------------------------------------ mentions


def test_mentions_are_parsed_and_checked(store):
    with W(store, Clock()) as w:
        team(w, private=True)
        make_task(w, "bob", "RB")
        ok = w.api("post", "/tasks/RB-1/comments", "bob", {"body": "Hi @cy and @ANN, ping @nobody-here, mail me at bob@example.com"})
        assert ok.status_code == 201
        bad = w.api("post", "/tasks/RB-1/comments", "bob", {"body": "Hello @dee"})
        assert bad.status_code == 400
        match(bad.json(), {"error": "invalid_field", "field": "body"})
        match(w.api("put", "/tasks/RB-1", "bob", {"expectedVersion": 1, "description": "cc @dee"}).json(), {"error": "invalid_field", "field": "description"})
        match(w.api("post", "/tasks", "bob", {"project": "RB", "title": "x", "description": "for @dee"}).json(), {"field": "description"})
        # code is not text of people
        assert w.api("post", "/tasks/RB-1/comments", "bob", {"body": "run `ask @dee` or\n```\n@dee\n```"}).status_code == 201
        # tasks:admin sees every project, so they may be named
        assert w.api("post", "/tasks/RB-1/comments", "bob", {"body": "fyi @boss"}).status_code == 201


def test_unread_mentions_stay_until_marked_read(store):
    with W(store, Clock()) as w:
        team(w)
        make_task(w, "bob", "RB", title="Plan", description="with @cy")
        c = w.api("post", "/tasks/RB-1/comments", "bob", {"body": "hello @ann"}).json()

        def mentioned(who):
            return w.api("get", "/my-work?kind=mentioned", who).json()

        assert [i["id"] for i in mentioned("ann")["items"]] == ["RB-1"]
        assert mentioned("cy")["total"] == 1
        assert mentioned("bob")["total"] == 0
        # A read never writes: opening the task leaves the mention unread; only the call that says so reads it
        expect(w.api("get", "/tasks/RB-1", "ann"), 200)
        assert mentioned("ann")["total"] == 1
        assert expect(w.api("post", "/my-work/mentions/read", "ann", {"refs": ["RB-1"]}), 200).json() == {"marked": 1, "mentioned": 0}
        assert mentioned("ann")["total"] == 0
        assert mentioned("cy")["total"] == 1
        # an edit that keeps @ann and adds @cy mentions cy (once more), not ann
        expect(w.api("put", f"/tasks/RB-1/comments/{c['id']}", "bob", {"body": "hello @ann and @cy"}), 200)
        assert mentioned("ann")["total"] == 0
        assert len(mentioned("cy")["items"]) == 1
        assert mentioned("cy")["totals"]["mentioned"] == 1


# ------------------------------------------------------------------------------------------------------------------ activity and watching


def test_activity_newest_first_paged(store):
    clock = Clock()
    with W(store, clock) as w:
        p = team(w)
        make_task(w, "bob", "RB", title="one")
        clock.advance(seconds=5)
        expect(w.api("put", "/tasks/RB-1", "ann", {"expectedVersion": 1, "title": "two", "priority": "low"}), 200)
        clock.advance(seconds=5)
        expect(w.api("post", "/tasks/RB-1/move", "bob", {"statusId": status_of(p, "Done")}), 200)
        log = w.api("get", "/tasks/RB-1/activity", "cy").json()
        assert log["total"] == 4
        pairs = [[a["kind"], a["field"]] for a in log["items"]]
        assert pairs[0] == ["changed", "status"] and pairs[3] == ["created", None]
        assert pairs[1][0] == "changed" and isinstance(pairs[1][1], str) and pairs[2][0] == "changed" and isinstance(pairs[2][1], str)
        match(log["items"][0], {"actor": {"name": "bob"}, "at": clock.iso(), "from": {"name": "Backlog"}, "to": {"name": "Done"}})
        assert {a["field"] for a in log["items"][1:3]} == {"title", "priority"}
        assert log["items"][1]["actor"]["name"] == "ann"
        assert len(w.api("get", "/tasks/RB-1/activity?size=2&page=2", "cy").json()["items"]) == 2
        assert w.api("get", "/tasks/RB-9/activity", "cy").status_code == 404


def test_watch_and_unwatch(store):
    with W(store, Clock()) as w:
        team(w)
        make_task(w, "bob", "RB")
        assert w.api("get", "/tasks/RB-1", "cy").json()["watching"] is False
        assert w.api("put", "/tasks/RB-1/watch", "cy").json() == {"watching": True}
        assert w.api("get", "/tasks/RB-1", "cy").json()["watching"] is True
        expect(w.api("put", "/tasks/RB-1/watch", "cy"), 200)
        assert len(w.call(w.tasks.store.list_watchers, w.api("get", "/tasks/RB-1", "cy").json()["id"])) == 2
        assert w.api("delete", "/tasks/RB-1/watch", "cy").json() == {"watching": False}
        assert w.api("get", "/tasks/RB-1", "cy").json()["watching"] is False
        assert w.api("get", "/tasks/RB-1", "bob").json()["watching"] is True


# ------------------------------------------------------------------------------------------------------------------ the list of tasks


def filled(w, clock):
    p = team(w)
    make_project(w, "ann", key="PV", name="Private", private=True)
    bug = w.api("post", "/projects/RB/labels", "ann", {"name": "Bug"}).json()
    clock.advance(seconds=1)
    make_task(w, "bob", "RB", title="Write the docs", description="about the API", priority="low", assignees=["ann"], dueAt=clock.iso(days=-1))
    clock.advance(seconds=1)
    make_task(w, "bob", "RB", title="Fix login", priority="urgent", assignees=["bob", "cy"], labels=[bug["id"]], dueAt=clock.iso(days=2), statusId=status_of(p, "In progress"))
    clock.advance(seconds=1)
    make_task(w, "ann", "RB", title="Ship it", priority="medium", statusId=status_of(p, "Done"), dueAt=clock.iso(days=-3))
    clock.advance(seconds=1)
    make_task(w, "ann", "RB", title="Sub of docs", parentId="RB-1", assignees=["ann"])
    clock.advance(seconds=1)
    make_task(w, "ann", "PV", title="Secret plan", priority="high")
    return p, bug


def refs(res):
    return [t["ref"] for t in res.json()["items"]]


def test_lists_across_the_projects_the_caller_sees(store):
    clock = Clock()
    with W(store, clock) as w:
        filled(w, clock)
        all_ = w.api("get", "/tasks", "ann")
        assert all_.json()["total"] == 5
        assert refs(all_) == ["PV-1", "RB-4", "RB-3", "RB-2", "RB-1"]
        assert w.api("get", "/tasks", "bob").json()["total"] == 4
        assert len(refs(w.api("get", "/tasks", "boss"))) == 5
        assert refs(w.api("get", "/tasks?size=2&page=2", "ann")) == ["RB-3", "RB-2"]
        assert "description" not in all_.json()["items"][0]


def test_filters(store):
    clock = Clock()
    with W(store, clock) as w:
        _, bug = filled(w, clock)

        def f(query, who="ann"):
            return sorted(refs(w.api("get", f"/tasks{query}", who)))

        assert f("?project=PV") == ["PV-1"]
        assert f("?project=RB&status=Done") == ["RB-3"]
        assert f("?status=in progress") == ["RB-2"]
        assert f("?category=todo") == ["PV-1", "RB-1", "RB-4"]
        assert f("?category=active") == ["RB-2"]
        assert f("?assignee=me") == ["RB-1", "RB-4"]
        assert f("?assignee=me", "bob") == ["RB-2"]
        assert f("?assignee=cy") == ["RB-2"]
        assert f(f"?assignee={w.ids['cy']}") == ["RB-2"]
        assert f("?assignee=ghost") == []
        assert f("?reporter=bob") == ["RB-1", "RB-2"]
        assert f("?reporter=me") == ["PV-1", "RB-3", "RB-4"]
        assert f(f"?label={bug['id']}") == ["RB-2"]
        assert f("?label=bug") == ["RB-2"]
        assert f("?priority=urgent") == ["RB-2"]
        assert f("?due=overdue") == ["RB-1"]  # RB-3 is overdue but done
        assert f("?due=week") == ["RB-2"]
        assert f("?due=none") == ["PV-1", "RB-4"]
        assert f("?parent=RB-1") == ["RB-4"]
        assert f("?parent=none&project=RB") == ["RB-1", "RB-2", "RB-3"]
        assert f("?q=LOGIN") == ["RB-2"]
        assert f("?q=api") == ["RB-1"]
        assert f("?q=RB-3") == ["RB-3"]
        assert f("?q=100%25") == []
        assert f("?assignee=me&category=todo&project=RB") == ["RB-1", "RB-4"]


def test_a_filter_on_a_hidden_project_is_404(store):
    clock = Clock()
    with W(store, clock) as w:
        filled(w, clock)
        for q in ["?project=PV", "?project=NOPE", "?parent=PV-1", "?parent=RB-99"]:
            assert w.api("get", f"/tasks{q}", "bob").json() == {"error": "not_found", "message": "not found"}, q


def test_sorts(store):
    clock = Clock()
    with W(store, clock) as w:
        filled(w, clock)

        def s(sort):
            return refs(w.api("get", f"/tasks?sort={sort}&project=RB", "ann"))

        assert s("created") == ["RB-1", "RB-2", "RB-3", "RB-4"]
        assert s("-created") == ["RB-4", "RB-3", "RB-2", "RB-1"]
        assert s("due") == ["RB-3", "RB-1", "RB-2", "RB-4"]
        assert s("-due") == ["RB-2", "RB-1", "RB-3", "RB-4"]
        assert s("-priority") == ["RB-2", "RB-3", "RB-1", "RB-4"]
        assert s("title") == ["RB-2", "RB-3", "RB-4", "RB-1"]
        assert s("number") == ["RB-1", "RB-2", "RB-3", "RB-4"]
        assert s("-number") == ["RB-4", "RB-3", "RB-2", "RB-1"]
        assert s("-updated") == ["RB-4", "RB-3", "RB-2", "RB-1"]
        for bad in ["name", "--created", "created:desc", ""]:
            r = w.api("get", f"/tasks?sort={bad}", "ann")
            if bad == "":
                assert r.status_code == 200
            else:
                match(r.json(), {"error": "invalid_field", "field": "sort"})


def test_filters_and_paging_are_validated(store):
    clock = Clock()
    with W(store, clock) as w:
        filled(w, clock)
        for q, field in [("?category=later", "category"), ("?priority=asap", "priority"), ("?due=never", "due"), ("?page=0", "page"), ("?page=abc", "page"), ("?size=0", "size"),
                         ("?size=101", "size"), ("?size=2.5", "size"), ("?status[]=a", "status")]:
            r = w.api("get", f"/tasks{q}", "ann")
            assert r.status_code == 400, q
            match(r.json(), {"error": "invalid_field", "field": field})
        assert w.api("get", "/tasks?size=100", "ann").status_code == 200


def test_a_list_is_a_fixed_number_of_statements(store):
    if store != "sql":
        pytest.skip("SQL only")
    with W(store, Clock()) as w:
        team(w)
        for _ in range(30):
            make_task(w, "bob", "RB", assignees=["ann", "cy"])

        def count(path):
            w.statements.clear()
            w.call(w.cli.cache.delete_by_prefix, "tasks:")
            r = w.api("get", path, "ann")
            assert r.status_code == 200
            return len(w.statements)

        small = count("/tasks?size=3&project=RB")
        big = count("/tasks?size=30&project=RB")
        assert big == small
        assert big <= 20
        board = count("/projects/RB/board")
        for _ in range(20):
            make_task(w, "bob", "RB", assignees=["ann"])
        assert count("/projects/RB/board") == board


# ------------------------------------------------------------------------------------------------------------------ people


def test_people_who_can_be_named_in_a_project(store):
    with W(store, Clock()) as w:
        team(w, private=True)

        def names(query, who="bob"):
            return [p["name"] for p in w.api("get", f"/people?project=RB{query}", who).json()["items"]]

        # root (all permissions) and tasks:admin see every project; members and group members too
        assert names("") == ["ann", "bob", "boss", "cy", "root"]
        assert names("&q=B") == ["bob", "boss"]
        assert names("&size=2&page=2") == ["boss", "cy"]
        assert w.api("get", "/people?project=RB", "bob").json()["total"] == 5
        match(w.api("get", "/people", "bob").json(), {"field": "project"})
        assert w.api("get", "/people?project=RB", "dee").status_code == 404
        # a public project: every account with tasks:use
        make_project(w, "ann", key="OP", name="Open")
        assert len(w.api("get", "/people?project=OP", "dee").json()["items"]) == 6


# ------------------------------------------------------------------------------------------------------------------ My work


def test_my_work(store):
    clock = Clock()
    with W(store, clock) as w:
        p = team(w)
        clock.advance(seconds=1)
        make_task(w, "bob", "RB", title="low and soon", priority="low", assignees=["ann"], dueAt=clock.iso(days=1))
        clock.advance(seconds=1)
        make_task(w, "bob", "RB", title="urgent", priority="urgent", assignees=["ann"])
        clock.advance(seconds=1)
        make_task(w, "bob", "RB", title="later", priority="low", assignees=["ann"], dueAt=clock.iso(days=10))
        clock.advance(seconds=1)
        make_task(w, "bob", "RB", title="done", assignees=["ann"], statusId=status_of(p, "Done"), dueAt=clock.iso(days=-1))
        clock.advance(seconds=1)
        make_task(w, "bob", "RB", title="overdue", priority="medium", assignees=["ann"], dueAt=clock.iso(days=-2))
        clock.advance(seconds=1)
        make_task(w, "bob", "RB", title="not mine", assignees=["cy"])
        expect(w.api("put", "/tasks/RB-6/watch", "ann"), 200)
        mine = w.api("get", "/my-work", "ann").json()
        assert mine["totals"] == {"assigned": 4, "due": 2, "mentioned": 0, "watching": 5}
        assert mine["unavailable"] == []
        order = [f"{i['kind']}:{i['title']}" for i in mine["items"]]
        # urgent first (it is in assigned and watching), then medium, then low; the newest first among equals
        assert order[0].endswith("urgent") and order[1].endswith("urgent")
        match(mine["items"][0], {"id": "RB-2", "subtitle": "RB-2 · RateBell", "url": "/x/tasks?task=RB-2", "source": "tasks", "state": "Backlog", "priority": "urgent"})
        due = w.api("get", "/my-work?kind=due", "ann").json()
        assert [i["title"] for i in due["items"]] == ["overdue", "low and soon"]
        assert due["total"] == 2
        assigned = w.api("get", "/my-work?kind=assigned&size=3", "ann")
        assert [i["title"] for i in assigned.json()["items"]] == ["urgent", "overdue", "later"]
        assert assigned.json()["total"] == 4
        assert [i["title"] for i in w.api("get", "/my-work?kind=assigned&size=3&page=2", "ann").json()["items"]] == ["low and soon"]
        assert w.api("get", "/my-work", "dee").json()["total"] == 0
        match(w.api("get", "/my-work?kind=other", "ann").json(), {"error": "invalid_field", "field": "kind"})
        # a task in a project the person lost sight of leaves their work
        expect(w.api("put", "/projects/RB", "ann", {"private": True, "expectedVersion": 1}), 200)
        expect(w.api("put", "/projects/RB/members", "ann", {"members": [{"kind": "user", "subjectId": "bob", "role": "admin"}]}), 200)
        assert w.api("get", "/my-work", "ann").json()["total"] == 0
