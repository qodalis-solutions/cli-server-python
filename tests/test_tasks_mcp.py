"""The tasks MCP tools: their schemas and limits, which are read-only (the server's read-only switch hides and refuses the others), the answers
of each through the endpoint with the permissions and project roles of the routes, and the refusals a bad argument gets.  Port of
tasks-mcp.test.ts."""

from __future__ import annotations

import json
import re
from contextlib import contextmanager

import pytest

from qodalis_cli import CliMcpOptions

from .tasks_api_helpers import World, make_project, make_task, status_of, world

EXEC = "commands:execute"
USERS = {"ann": [EXEC, "tasks:use"], "vic": [EXEC, "tasks:use"], "mem": [EXEC, "tasks:use"], "out": [EXEC, "tasks:use"], "non": [EXEC]}
TOOLS = ["tasks_my_work", "tasks_list", "tasks_get", "tasks_create", "tasks_update", "tasks_move", "tasks_comment", "tasks_projects"]
READS = ["tasks_my_work", "tasks_list", "tasks_get", "tasks_projects"]
WRITES = ["tasks_create", "tasks_update", "tasks_move", "tasks_comment"]
MCP = "/api/qcli/mcp"
NOW = "2026-12-27T10:00:00.000Z"


class Rig:
    def __init__(self, w: World) -> None:
        self.w = w
        self._id = 0

    def rpc(self, method: str, params=None, who=None):
        self._id += 1
        res = self.w.client.post(MCP, headers=self.w.headers(who), json={"jsonrpc": "2.0", "id": self._id, "method": method, "params": params or {}})
        assert res.status_code == 200, res.text
        return res.json()

    def call(self, name: str, args: dict, who: str):
        return self.rpc("tools/call", {"name": name, "arguments": args}, who)["result"]

    def tools(self):
        return self.w.tasks.mcp_providers[0].get_tools()


@contextmanager
def start(store="memory", mcp=True):
    from datetime import datetime, timezone

    moment = datetime.fromisoformat(NOW.replace("Z", "+00:00")).astimezone(timezone.utc)
    with world(store, USERS, lambda b: b.set_clock(lambda: moment).set_time_zone("UTC"), mcp=mcp) as w:
        make_project(w, "ann")
        team = [{"kind": "user", "subjectId": s, "role": r} for s, r in [("ann", "admin"), ("vic", "viewer"), ("mem", "member")]]
        assert w.api("put", "/projects/RB/members", "ann", {"members": team}).status_code == 200
        assert w.api("post", "/projects/RB/labels", "ann", {"name": "Bug"}).status_code == 201
        yield Rig(w)


def test_eight_tools_the_reads_annotated_read_only_and_the_writes_not_with_the_limits_of_the_spec_in_their_schemas():
    with start() as rig:
        tools = rig.tools()
        assert [t.name for t in tools] == TOOLS
        for t in tools:
            assert t.input_schema["type"] == "object" and t.input_schema["additionalProperties"] is False
            assert len(t.description) > 30
            # the service decides, as for the routes
            assert t.required_permissions == []
        by = {t.name: t for t in tools}
        for n in READS:
            assert by[n].annotations == {"readOnlyHint": True}
        for n in WRITES:
            assert by[n].annotations["readOnlyHint"] is False
        s = {n: t.input_schema for n, t in by.items()}
        assert s["tasks_create"]["required"] == ["project", "title"]
        assert s["tasks_create"]["properties"]["title"] | {"type": "string", "minLength": 1, "maxLength": 300} == s["tasks_create"]["properties"]["title"]
        assert s["tasks_create"]["properties"]["description"]["maxLength"] == 50_000
        assert s["tasks_create"]["properties"]["assignees"]["type"] == "array" and s["tasks_create"]["properties"]["assignees"]["maxItems"] == 20
        assert s["tasks_create"]["properties"]["labels"]["maxItems"] == 10
        assert s["tasks_create"]["properties"]["priority"]["enum"] == ["none", "low", "medium", "high", "urgent"]
        assert (s["tasks_comment"]["properties"]["body"]["maxLength"], s["tasks_comment"]["properties"]["body"]["minLength"]) == (50_000, 1)
        assert s["tasks_update"]["required"] == ["ref"]
        assert s["tasks_update"]["properties"]["expectedVersion"]["type"] == "integer" and s["tasks_update"]["properties"]["expectedVersion"]["minimum"] == 1
        assert (s["tasks_list"]["properties"]["size"]["minimum"], s["tasks_list"]["properties"]["size"]["maximum"]) == (1, 100)
        assert s["tasks_list"]["properties"]["category"]["enum"] == ["todo", "active", "done", "open"]
        assert s["tasks_move"]["required"] == ["ref", "status"]


def test_the_server_lists_all_eight_to_a_signed_in_account_with_read_only_on_only_the_four_reads_and_the_writes_are_refused_by_name():
    def names(rig, who):
        return [t["name"] for t in rig.rpc("tools/list", {}, who)["result"]["tools"] if t["name"].startswith("tasks_")]

    with start() as rig:
        assert sorted(names(rig, "ann")) == sorted(TOOLS)
    with start("memory", CliMcpOptions(read_only=True)) as ro:
        assert sorted(names(ro, "ann")) == sorted(READS)
        for name in WRITES:
            res = ro.rpc("tools/call", {"name": name, "arguments": {"ref": "RB-1", "project": "RB", "title": "x", "status": "Done", "body": "x"}}, "ann")
            assert re.search(r"not available: the MCP endpoint is read-only", res["error"]["message"]), name
        # the reads still answer
        assert ro.call("tasks_projects", {}, "ann")["isError"] is False


@pytest.mark.parametrize("store", ["memory", "sql"])
def test_create_get_list_update_move_comment_projects_and_my_work_with_the_permissions_and_answers_of_the_routes(store):
    with start(store) as rig:
        w, call = rig.w, rig.call
        created = call("tasks_create", {"project": "rb", "title": "Fix the login", "description": "see @mem", "assignees": ["@mem"], "labels": ["bug"], "priority": "high", "dueAt": "tomorrow", "status": "in progress"}, "ann")
        assert created["isError"] is False
        sc = created["structuredContent"]
        assert (sc["ref"], sc["title"], sc["priority"], sc["dueAt"], sc["status"]["name"], sc["version"]) == ("RB-1", "Fix the login", "high", "2026-12-28T00:00:00.000Z", "In progress", 1)
        assert [p["name"] for p in sc["assignees"]] == ["mem"] and [lb["name"] for lb in sc["labels"]] == ["Bug"]
        assert json.loads(created["content"][0]["text"])["ref"] == "RB-1"
        # it is the task of the route
        route = w.api("get", "/tasks/RB-1", "ann").json()
        route.pop("watching")
        assert sc == route

        got = call("tasks_get", {"ref": "rb-1"}, "mem")["structuredContent"]
        assert got["ref"] == "RB-1" and got["description"] == "see @mem" and got["watching"] is True
        assert got["comments"]["total"] == 0 and got["comments"]["items"] == []
        # a read never writes: mem's mention is still unread after tasks_get (and after the route's GET above)
        assert [i["id"] for i in w.api("get", "/my-work?kind=mentioned", "mem").json()["items"]] == ["RB-1"]

        commented = call("tasks_comment", {"ref": "RB-1", "body": "hello @ann"}, "mem")["structuredContent"]
        assert commented["body"] == "hello @ann" and commented["author"]["name"] == "mem"
        assert call("tasks_get", {"ref": "RB-1"}, "ann")["structuredContent"]["comments"]["total"] == 1

        updated = call("tasks_update", {"ref": "RB-1", "title": "Fix login", "dueAt": None, "addAssignees": ["ann"], "removeAssignees": ["mem"], "removeLabels": ["bug"], "priority": "low"}, "mem")
        assert updated["isError"] is False
        u = updated["structuredContent"]
        assert (u["title"], u["dueAt"], u["priority"], u["labels"], u["version"]) == ("Fix login", None, "low", [], 2) and [p["name"] for p in u["assignees"]] == ["ann"]
        stale = call("tasks_update", {"ref": "RB-1", "title": "Stale", "expectedVersion": 1}, "mem")
        assert stale["isError"] is True
        assert stale["structuredContent"]["error"] == "conflict" and stale["structuredContent"]["task"]["ref"] == "RB-1" and stale["structuredContent"]["task"]["version"] == 2
        fresh = call("tasks_update", {"ref": "RB-1", "status": "Review", "expectedVersion": 2}, "mem")["structuredContent"]
        assert fresh["status"]["name"] == "Review" and fresh["version"] == 3

        # my work: RB-1 is assigned to ann (and watched by her); the mention in mem's comment is unread: opening the task does not read it
        mine = call("tasks_my_work", {"kind": "assigned"}, "ann")["structuredContent"]
        assert mine["total"] == 1 and (mine["items"][0]["kind"], mine["items"][0]["id"], mine["items"][0]["source"]) == ("assigned", "RB-1", "tasks")
        totals = call("tasks_my_work", {}, "ann")["structuredContent"]["totals"]
        assert (totals["assigned"], totals["due"], totals["mentioned"], totals["watching"]) == (1, 0, 1, 1)
        make_task(w, "ann", "RB", title="Second")
        done = status_of(w.api("get", "/projects/RB", "ann").json(), "Done")
        moved = call("tasks_move", {"ref": "RB-1", "status": "done"}, "mem")["structuredContent"]
        assert moved["status"]["name"] == "Done" and moved["status"]["category"] == "done"
        between = call("tasks_move", {"ref": "RB-2", "status": done, "after": "RB-1"}, "mem")["structuredContent"]
        assert between["ref"] == "RB-2" and between["status"]["name"] == "Done"
        column = [t["ref"] for t in w.api("get", f"/projects/RB/board/{done}", "ann").json()["items"]]
        assert column == ["RB-1", "RB-2"]

        listed = call("tasks_list", {"project": "rb", "category": "done", "sort": "number", "size": 1}, "vic")["structuredContent"]
        assert listed["total"] == 2 and listed["items"][0]["ref"] == "RB-1"
        assert [t["ref"] for t in call("tasks_list", {"assignee": "me"}, "ann")["structuredContent"]["items"]] == ["RB-1"]
        projects = call("tasks_projects", {}, "out")["structuredContent"]
        assert projects["total"] == 1
        p = projects["items"][0]
        assert (p["key"], p["role"], p["labels"]) == ("RB", "viewer", ["Bug"])
        assert p["statuses"] == [{"name": n, "category": c} for n, c in [("Backlog", "todo"), ("To do", "todo"), ("In progress", "active"), ("Review", "active"), ("Done", "done"), ("Cancelled", "done")]]


def test_the_permissions_of_the_routes_a_viewer_reads_and_cannot_write_no_tasks_use_is_forbidden_a_hidden_project_is_not_found_like_a_missing_one():
    with start() as rig:
        w, call = rig.w, rig.call
        make_project(w, "ann", key="PR", name="Private", private=True)
        hidden = make_task(w, "ann", "PR", title="Hidden")
        make_task(w, "ann", "RB", title="Public")
        for name, args in [("tasks_create", {"project": "RB", "title": "x"}), ("tasks_update", {"ref": "RB-1", "title": "x"}), ("tasks_move", {"ref": "RB-1", "status": "Done"}), ("tasks_comment", {"ref": "RB-1", "body": "x"})]:
            viewer = call(name, args, "vic")
            assert viewer["isError"] is True, name
            assert viewer["structuredContent"]["error"] == "forbidden", name
            none = call(name, args, "non")
            assert none["structuredContent"]["error"] == "forbidden" and none["structuredContent"]["permission"] == "tasks:use", name
        assert call("tasks_get", {"ref": "RB-1"}, "vic")["isError"] is False
        for name in READS:
            assert call(name, {"ref": "RB-1"} if name == "tasks_get" else {}, "non")["structuredContent"]["error"] == "forbidden", name
        missing = call("tasks_get", {"ref": "PR-99"}, "out")
        unseen = call("tasks_get", {"ref": hidden["ref"]}, "out")
        assert unseen["isError"] is True
        assert unseen["structuredContent"] == missing["structuredContent"] == {"error": "not_found", "message": "not found"}
        assert call("tasks_create", {"project": "PR", "title": "x"}, "out")["structuredContent"] == {"error": "not_found", "message": "not found"}
        assert [p["key"] for p in call("tasks_projects", {}, "out")["structuredContent"]["items"]] == ["RB"]
        assert [t["ref"] for t in call("tasks_list", {}, "out")["structuredContent"]["items"]] == ["RB-1"]


def test_bad_arguments_the_endpoint_refuses_the_unknown_the_missing_and_the_mistyped_the_service_the_values_out_of_range():
    with start() as rig:
        call = rig.call

        def refused(name, args):
            return rig.rpc("tools/call", {"name": name, "arguments": args}, "ann")["error"]["message"]

        assert re.search(r"missing required argument 'title'", refused("tasks_create", {"project": "RB"}))
        assert re.search(r"unknown argument 'nope'", refused("tasks_create", {"project": "RB", "title": "x", "nope": 1}))
        assert re.search(r"assignees.*array", refused("tasks_create", {"project": "RB", "title": "x", "assignees": "mem"}))
        assert re.search(r"must be one of", refused("tasks_create", {"project": "RB", "title": "x", "priority": "huge"}))
        assert re.search(r"size.*integer", refused("tasks_list", {"size": "ten"}))
        # the limits of the spec are enforced by the service whatever the schema says
        long = call("tasks_create", {"project": "RB", "title": "x" * 301}, "ann")["structuredContent"]
        assert (long["error"], long["field"]) == ("invalid_field", "title")
        assert call("tasks_create", {"project": "RB", "title": "x" * 300}, "ann")["isError"] is False
        many = call("tasks_create", {"project": "RB", "title": "y", "assignees": [f"u{i}" for i in range(21)]}, "ann")["structuredContent"]
        assert (many["error"], many["field"]) == ("invalid_field", "assignees")
        body = call("tasks_comment", {"ref": "RB-1", "body": "z" * 50_001}, "ann")["structuredContent"]
        assert (body["error"], body["field"]) == ("invalid_field", "body")
        due = call("tasks_create", {"project": "RB", "title": "d", "dueAt": "someday"}, "ann")["structuredContent"]
        assert (due["error"], due["field"]) == ("invalid_field", "dueAt")
        size = call("tasks_list", {"size": 500}, "ann")["structuredContent"]
        assert (size["error"], size["field"]) == ("invalid_field", "size")
        assert call("tasks_update", {"ref": "RB-1"}, "ann")["structuredContent"]["error"] == "invalid_request"
        status = call("tasks_move", {"ref": "RB-1", "status": "nowhere"}, "ann")["structuredContent"]
        assert (status["error"], status["field"]) == ("invalid_field", "status")
        assert len(rig.w.events) > 0


def test_a_server_without_sign_in_answers_as_the_system():
    with world(anonymous=True, mcp=True) as w:
        assert w.api("post", "/projects", None, {"key": "RB", "name": "RateBell"}).status_code == 201
        res = w.client.post(MCP, json={"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "tasks_create", "arguments": {"project": "RB", "title": "Anyone"}}}).json()["result"]
        assert res["isError"] is False
        assert res["structuredContent"]["ref"] == "RB-1"
