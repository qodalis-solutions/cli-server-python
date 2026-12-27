"""A read never writes (spec section 17): opening a task through the route, ``tasks_get``, ``todo show`` or any internal lookup leaves the caller's
unread mentions as they are; only ``POST /my-work/mentions/read`` reads them.  And ``GET /people?project=``: who may be assigned and mentioned
(Node: tasks-reads-and-people.test.ts)."""

from __future__ import annotations

import pytest

from .command_helpers import run_command
from .tasks_api_helpers import expect, make_project, make_task, match, world

EXEC = "commands:execute"
pytestmark = pytest.mark.parametrize("store", ["memory", "sql"])


class Rig:
    def __init__(self, w):
        self.w = w
        self.n = 0

    def call(self, name, args):
        self.n += 1
        headers = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream", **self.w.headers("bob")}
        return self.w.client.post("/api/qcli/mcp", headers=headers, json={"jsonrpc": "2.0", "id": self.n, "method": "tools/call", "params": {"name": name, "arguments": args}}).json()["result"]

    def unread(self):
        return sorted(i["id"] for i in self.w.api("get", "/my-work?kind=mentioned", "bob").json()["items"])

    def run(self, line):
        return run_command(self.w.client, self.w.cli, line, self.w.tokens["bob"], output_version=2)


def started(w):
    make_project(w, "ann")
    expect(w.api("put", "/projects/RB/members", "ann", {"members": [{"kind": "user", "subjectId": s, "role": r} for s, r in (("ann", "admin"), ("bob", "member"))]}), 200)
    make_task(w, "ann", "RB", title="One", description="ask @bob")
    make_task(w, "ann", "RB", title="Two", description="ask @bob")
    return Rig(w)


def W(store):
    return world(store, {"ann": [EXEC, "tasks:use"], "bob": [EXEC, "tasks:use"]}, mcp=True)


def test_reads_leave_the_mentions_unread(store):
    with W(store) as w:
        r = started(w)
        assert r.unread() == ["RB-1", "RB-2"]
        one = w.api("get", "/tasks/RB-1", "bob").json()
        assert r.unread() == ["RB-1", "RB-2"]
        assert r.call("tasks_get", {"ref": "RB-1"})["isError"] is False
        assert r.unread() == ["RB-1", "RB-2"]
        assert r.run("todo show RB-1").exit_code == 0
        assert r.run("todo show RB-1 --json").exit_code == 0
        assert r.unread() == ["RB-1", "RB-2"]
        # the writes that look the task up to learn its project or its status
        assert r.run("todo toggle RB-1").exit_code == 0
        assert r.call("tasks_move", {"ref": "RB-1", "status": "In progress", "after": "RB-2"})["isError"] is False
        assert r.call("tasks_update", {"ref": "RB-1", "status": "Done", "expectedVersion": w.api("get", "/tasks/RB-1", "bob").json()["version"]})["isError"] is False
        assert r.run(f"todo edit {one['id']} --status \"To do\"").exit_code == 0
        assert r.run(f"todo edit {one['id']} -l +nolabel").exit_code == 1
        assert r.unread() == ["RB-1", "RB-2"]
        # the count and the badge agree
        assert w.api("get", "/my-work/count", "bob").json()["totals"]["mentioned"] == 2
        # only the call that says so reads them
        assert expect(w.api("post", "/my-work/mentions/read", "bob", {"refs": ["RB-1"]}), 200).json() == {"marked": 1, "mentioned": 1}
        assert r.unread() == ["RB-2"]


def test_only_the_mentioned_person_is_marked(store):
    with W(store) as w:
        started(w)
        # ann opening or marking changes nothing for bob
        expect(w.api("get", "/tasks/RB-1", "ann"), 200)
        assert expect(w.api("post", "/my-work/mentions/read", "ann", {"all": True}), 200).json() == {"marked": 0, "mentioned": 0}
        assert w.api("get", "/my-work/count", "bob").json()["totals"]["mentioned"] == 2


def test_marked_counts_only_the_callers_rows_that_changed(store):
    with W(store) as w:
        started(w)
        make_project(w, "ann", key="PR", name="Private", private=True)
        expect(w.api("put", "/projects/PR/members", "ann", {"members": [{"kind": "user", "subjectId": "ann", "role": "admin"}, {"kind": "user", "subjectId": "bob", "role": "member"}]}), 200)
        secret = make_task(w, "ann", "PR", title="Secret", description="for @bob")
        # bob is removed from the private project: the mention is in a task he cannot see now
        expect(w.api("put", "/projects/PR/members", "ann", {"members": [{"kind": "user", "subjectId": "ann", "role": "admin"}]}), 200)
        gone = make_task(w, "ann", "RB", title="Gone", description="ask @bob")
        expect(w.api("delete", f"/tasks/{gone['ref']}?expectedVersion={gone['version']}", "ann"), 204)
        res = expect(w.api("post", "/my-work/mentions/read", "bob", {"all": True}), 200)
        assert res.json() == {"marked": 2, "mentioned": 0}
        # by ref: what cannot be seen is skipped and counts for nothing; a task already read neither
        assert expect(w.api("post", "/my-work/mentions/read", "bob", {"refs": [secret["ref"], "RB-1", "RB-9"]}), 200).json() == {"marked": 0, "mentioned": 0}
        # the hidden mention is still unread for when bob can see the task again
        expect(w.api("put", "/projects/PR/members", "ann", {"members": [{"kind": "user", "subjectId": "ann", "role": "admin"}, {"kind": "user", "subjectId": "bob", "role": "member"}]}), 200)
        assert [i["id"] for i in w.api("get", "/my-work?kind=mentioned", "bob").json()["items"]] == ["PR-1"]


# ------------------------------------------------------------------------------------------------------------------ people


def people_world(store):
    w_ctx = world(store, {"ann": ["tasks:use"], "bob": ["tasks:use"], "cy": ["tasks:use"], "dee": ["tasks:use"], "tad": ["tasks:admin"], "non": ["commands:execute"], "off": ["tasks:use"]})
    return w_ctx


def names(res):
    return [p["name"] for p in res.json()["items"]]


def disable_off(w):
    expect(w.client.put("/api/v1/qcli/users/off", headers=w.headers("root"), json={"disabled": True}), 200)
    w.call(w.tasks.service.cache.local.delete_by_tag, "directory")


def test_people_of_a_project_that_is_not_private(store):
    with people_world(store) as w:
        disable_off(w)
        make_project(w, "ann")
        expect(w.api("put", "/projects/RB/members", "ann", {"members": [{"kind": "user", "subjectId": "ann", "role": "admin"}]}), 200)
        res = expect(w.api("get", "/people?project=RB", "bob"), 200)
        # not the disabled account, not the one without tasks permissions; root holds everything (``*``), tasks:admin included
        assert names(res) == ["ann", "bob", "cy", "dee", "root", "tad"]
        assert res.json()["total"] == 6
        # the same set may be assigned and mentioned
        t = make_task(w, "ann", "RB", title="x", assignees=["dee", "tad"], description="@cy")
        assert sorted(a["name"] for a in t["assignees"]) == ["dee", "tad"]
        assert w.api("post", "/tasks", "ann", {"project": "RB", "title": "y", "assignees": ["off"]}).status_code == 400
        assert w.api("post", "/tasks", "ann", {"project": "RB", "title": "y", "description": "hi @non"}).status_code == 400
        assert w.api("post", "/tasks", "ann", {"project": "RB", "title": "y", "description": "hi @tad"}).status_code == 201


def test_people_of_a_private_project(store):
    with people_world(store) as w:
        disable_off(w)
        make_project(w, "ann", key="PR", name="Private", private=True)
        expect(w.api("put", "/projects/PR/members", "ann", {"members": [
            {"kind": "user", "subjectId": "ann", "role": "admin"}, {"kind": "user", "subjectId": "bob", "role": "member"}, {"kind": "group", "subjectId": "cys", "role": "viewer"}]}), 200)
        res = expect(w.api("get", "/people?project=PR", "ann"), 200)
        assert names(res) == ["ann", "bob", "cy", "root", "tad"]
        # dee holds tasks:use but is no member: nothing here is seen and nobody is named
        assert w.api("get", "/people?project=PR", "dee").status_code == 404
        assert w.api("post", "/tasks", "ann", {"project": "PR", "title": "y", "assignees": ["dee"]}).status_code == 400
        # an administrator sees it too
        assert names(expect(w.api("get", "/people?project=PR", "tad"), 200)) == ["ann", "bob", "cy", "root", "tad"]


def test_people_pages_and_filters(store):
    with people_world(store) as w:
        disable_off(w)
        make_project(w, "ann")
        page = expect(w.api("get", "/people?project=RB&size=2&page=2", "ann"), 200)
        assert [page.json()["total"], names(page)] == [6, ["cy", "dee"]]
        assert names(expect(w.api("get", "/people?project=RB&q=DE", "ann"), 200)) == ["dee"]
        match(w.api("get", "/people", "ann").json(), {"error": "invalid_field", "field": "project"})
        assert w.api("get", "/people?project=ZZ", "ann").status_code == 404
        assert w.api("get", "/people?project=RB", "non").status_code == 403
