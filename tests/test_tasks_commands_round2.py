"""The commands and tools after the second review (spec section 17): an unknown option is an error, one status-name matcher everywhere,
``task:moved`` from every command and tool that changes a status, the retry of a command that writes on the version it read, a scoped API token
cannot use the tools, "your only project" counts only projects the person can write to, and the ``todo`` tree is not offered twice.
Port of tasks-commands-round2.test.ts."""

from __future__ import annotations

import json
import re
from contextlib import contextmanager
from datetime import datetime, timezone

import pytest

from .command_helpers import run_command
from .tasks_api_helpers import TASKS, World, make_project, make_task, status_of, world

EXEC = "commands:execute"
USERS = {"ann": [EXEC, "tasks:use"], "bob": [EXEC, "tasks:use"], "cy": [EXEC, "tasks:use"], "tad": [EXEC, "tasks:admin"]}
TOOLS = ["tasks_my_work", "tasks_list", "tasks_get", "tasks_create", "tasks_update", "tasks_move", "tasks_comment", "tasks_projects"]
MCP = "/api/qcli/mcp"
STORES = ["memory", "sql"]


class Rig:
    def __init__(self, w: World) -> None:
        self.w = w
        self._id = 0

    def call_with(self, token: str, name: str, args: dict):
        self._id += 1
        res = self.w.client.post(MCP, headers={"Authorization": f"Bearer {token}"}, json={"jsonrpc": "2.0", "id": self._id, "method": "tools/call", "params": {"name": name, "arguments": args}})
        return res.json()["result"]

    def call(self, name: str, args: dict, who: str):
        return self.call_with(self.w.tokens[who], name, args)

    def run(self, line: str, who: str = "ann"):
        return run_command(self.w.client, self.w.cli, line, self.w.tokens[who], 2)


@contextmanager
def start(store: str):
    moment = datetime(2026, 12, 27, 10, 0, tzinfo=timezone.utc)
    with world(store, USERS, lambda b: b.set_clock(lambda: moment).set_time_zone("UTC"), mcp=True) as w:
        make_project(w, "ann")
        members = [{"kind": "user", "subjectId": s, "role": r} for s, r in [("ann", "admin"), ("bob", "member")]]
        assert w.api("put", "/projects/RB/members", "ann", {"members": members}).status_code == 200
        yield Rig(w)


@pytest.mark.parametrize("store", STORES)
class TestRound2:
    def test_an_unknown_option_is_an_error_with_exit_code_1_never_ignored_a_title_that_starts_with_a_dash_is_still_a_title(self, store):
        with start(store) as r:
            w = r.w
            make_task(w, "ann", "RB", title="One", assignees=["ann"])
            ls = r.run("todo ls --asignee bob")
            assert [ls.exit_code, ls.text] == [1, "Error: unknown option --asignee"]
            edit = r.run("todo edit RB-1 --prio high")
            assert [edit.exit_code, edit.text] == [1, "Error: unknown option --prio"]
            # several, with a value glued by `=`, on every command
            add = r.run('todo add "x" --foo=1 --bar')
            assert [add.exit_code, add.text] == [1, "Error: unknown option --foo, --bar"]
            for line in ["todo done RB-1 --now", "todo show RB-1 --full", "todo rm RB-1 --force", "todo move RB-1 Done --fast", "todo assign RB-1 @bob --all",
                         'todo comment RB-1 "hi" --loud', "todo board RB --wide", "todo projects --all"]:
                res = r.run(line)
                assert res.exit_code == 1, line
                assert re.match(r"^Error: unknown option --", res.text), line
            # nothing was written by the refused ones
            assert w.api("get", "/tasks", "ann").json()["total"] == 1
            # known options and a title that starts with a dash still work
            assert r.run("todo ls --all --json").exit_code == 0
            dash = r.run('todo add "-minus one" -p RB')
            assert dash.exit_code == 0
            assert w.api("get", "/tasks?q=minus", "ann").json()["items"][0]["title"] == "-minus one"

    def test_one_status_name_matcher_in_every_command(self, store):
        with start(store) as r:
            w = r.w
            t = make_task(w, "ann", "RB", title="One")

            def status():
                return w.api("get", f"/tasks/{t['ref']}", "ann").json()["status"]["name"]

            for line, name in [("todo move RB-1 in-progress", "In progress"), ("todo move RB-1 TO_DO", "To do"),
                               ("todo edit RB-1 --status IN_PROGRESS", "In progress"), ('todo edit RB-1 --status "to-do"', "To do")]:
                res = r.run(line)
                assert res.exit_code == 0, f"{line}: {res.text}"
                assert status() == name, line
            added = r.run("todo add two -p RB --status in-progress --json")
            assert json.loads(added.text)["status"]["name"] == "In progress"
            # the names that do not match say so
            assert re.search(r"nowhere is not a status of RB", r.run("todo move RB-1 nowhere").text)

    def test_the_tools_match_status_names_the_same_way_as_the_commands(self, store):
        with start(store) as r:
            w = r.w
            t = make_task(w, "ann", "RB", title="One")
            make_task(w, "ann", "RB", title="Two")
            project = w.api("get", "/projects/RB", "ann").json()

            def status(ref):
                return w.api("get", f"/tasks/{ref}", "ann").json()["status"]["name"]

            moved = r.call("tasks_move", {"ref": "RB-1", "status": "in-progress"}, "ann")
            assert moved["isError"] is False
            assert status("RB-1") == "In progress"
            # before/after (it compared the lower-case names before, so `in-progress` failed here)
            placed = r.call("tasks_move", {"ref": "RB-2", "status": "In_Progress", "after": "RB-1"}, "ann")
            assert placed["isError"] is False, placed
            assert status("RB-2") == "In progress"
            column = [x["ref"] for x in w.api("get", f"/projects/RB/board/{status_of(project, 'In progress')}", "ann").json()["items"]]
            assert column == ["RB-1", "RB-2"]
            # a version: the same matcher
            version = w.api("get", f"/tasks/{t['ref']}", "ann").json()["version"]
            updated = r.call("tasks_update", {"ref": "RB-1", "status": "to-do", "expectedVersion": version}, "ann")
            assert updated["isError"] is False, updated
            assert status("RB-1") == "To do"
            # and a status that does not exist is a field error, not a crash
            bad = r.call("tasks_move", {"ref": "RB-1", "status": "nowhere", "after": "RB-2"}, "ann")
            assert bad["isError"] is True
            assert bad["structuredContent"]["error"] == "invalid_field" and bad["structuredContent"]["field"] == "status"

    def test_every_status_change_of_a_command_or_a_tool_publishes_task_moved_and_bumps_the_version(self, store):
        with start(store) as r:
            w = r.w
            project = w.api("get", "/projects/RB", "ann").json()
            make_task(w, "ann", "RB", title="One")

            def moves():
                return w.of_type("task:moved")

            def version():
                return w.api("get", "/tasks/RB-1", "ann").json()["version"]

            def doing(what, change, from_, to):
                w.drain_events()
                before = len(moves())
                v = version()
                change()
                w.drain_events()
                after = moves()
                assert len(after) == before + 1, what
                data = after[-1].data
                assert data["ref"] == "RB-1" and data["fromStatusId"] == status_of(project, from_) and data["toStatusId"] == status_of(project, to), what
                assert version() > v, what

            doing("todo move", lambda: r.run('todo move RB-1 "In progress"'), "Backlog", "In progress")
            doing("todo done", lambda: r.run("todo done RB-1"), "In progress", "Done")
            doing("todo toggle (back)", lambda: r.run("todo toggle RB-1"), "Done", "Backlog")
            doing("todo toggle (to done)", lambda: r.run("todo toggle RB-1"), "Backlog", "Done")
            doing("todo edit --status", lambda: r.run('todo edit RB-1 --status "To do"'), "Done", "To do")
            doing("tasks_update { status }", lambda: r.call("tasks_update", {"ref": "RB-1", "status": "In progress"}, "ann"), "To do", "In progress")
            doing("tasks_update { status, expectedVersion }", lambda: r.call("tasks_update", {"ref": "RB-1", "status": "Done", "expectedVersion": version()}, "ann"), "In progress", "Done")
            doing("tasks_move", lambda: r.call("tasks_move", {"ref": "RB-1", "status": "Backlog"}, "ann"), "Done", "Backlog")
            make_task(w, "ann", "RB", title="Two")
            doing("tasks_move with after", lambda: r.call("tasks_move", {"ref": "RB-1", "status": "In progress", "after": "RB-2"}, "ann"), "Backlog", "In progress")
            # a command that does not change the status publishes no move
            before = len(moves())
            r.run('todo edit RB-1 "Renamed"')
            w.drain_events()
            assert len(moves()) == before

    def test_a_command_writes_on_the_version_it_read_a_concurrent_write_is_kept_after_3_conflicts_it_fails(self, store):
        with start(store) as r:
            w = r.w
            make_task(w, "ann", "RB", title="One", priority="none")
            real = w.tasks.store
            original = real.update_task
            state = {"concurrent": 0}

            async def patched(id_, change):
                # A write of someone else lands after the command read the task and before it writes
                if state["concurrent"] > 0:
                    state["concurrent"] -= 1
                    current = await real.get_task({"id": id_})
                    await original(id_, {"expectedVersion": current["version"], "set": {"priority": "low"}, "activity": [], "watchers": [], "mentions": [], "now": "2026-12-27T10:00:01.000Z"})
                return await original(id_, change)

            real.update_task = patched
            state["concurrent"] = 1
            res = r.run('todo edit RB-1 "New title" --json')
            assert res.exit_code == 0, res.text
            task = w.api("get", "/tasks/RB-1", "ann").json()
            # the title of the command and the priority of the other write, on version 3
            assert [task["title"], task["priority"], task["version"]] == ["New title", "low", 3]
            # three conflicts in a row: the command gives up
            state["concurrent"] = 5
            failed = r.run('todo edit RB-1 "Never"')
            assert failed.exit_code == 1
            assert re.match(r"^Error: it was changed by someone else", failed.text)
            assert w.api("get", "/tasks/RB-1", "ann").json()["title"] == "New title"

    def test_a_scoped_api_token_without_tasks_use_cannot_use_any_tool_though_its_owner_holds_tasks_use(self, store):
        with start(store) as r:
            w = r.w
            make_task(w, "ann", "RB", title="One")
            assert r.call("tasks_list", {}, "ann")["isError"] is False
            created = w.client.post("/api/v1/qcli/tokens", headers=w.headers("ann"), json={"name": "scoped", "permissions": [EXEC]})
            assert created.status_code == 201
            token = created.json()["token"]
            assert re.match(r"^qcli_pat_", token)
            args = {"tasks_my_work": {}, "tasks_list": {}, "tasks_get": {"ref": "RB-1"}, "tasks_create": {"project": "RB", "title": "x"}, "tasks_update": {"ref": "RB-1", "title": "x"},
                    "tasks_move": {"ref": "RB-1", "status": "Done"}, "tasks_comment": {"ref": "RB-1", "body": "x"}, "tasks_projects": {}}
            for name in TOOLS:
                res = r.call_with(token, name, args[name])
                assert res["isError"] is True, name
                assert res["structuredContent"]["error"] == "forbidden" and res["structuredContent"]["permission"] == "tasks:use", name
            # and the routes say the same to that token
            assert w.client.get(f"{TASKS}/tasks", headers={"Authorization": f"Bearer {token}"}).status_code == 403
            # nothing was written
            assert w.api("get", "/tasks", "ann").json()["total"] == 1
            # a token that carries tasks:use works
            wide = w.client.post("/api/v1/qcli/tokens", headers=w.headers("ann"), json={"name": "wide", "permissions": [EXEC, "tasks:use"]})
            assert wide.status_code == 201
            assert r.call_with(wide.json()["token"], "tasks_list", {})["isError"] is False

    def test_your_only_project_counts_the_projects_you_can_write_to(self, store):
        with start(store) as r:
            w = r.w
            # cy sees RB (public) as a viewer; cy has one project of their own
            assert re.search(r"there is no project to add the task to", r.run('todo add "x"', "cy").text)
            assert w.api("post", "/projects", "cy", {"key": "CY", "name": "Cy own"}).status_code == 201
            added = r.run('todo add "Mine" --json', "cy")
            assert added.exit_code == 0, added.text
            assert json.loads(added.text)["projectKey"] == "CY"
            # `todo board` without a key takes the same project
            assert r.run("todo board", "cy").exit_code == 0
            # a second project of their own: they must say which
            assert w.api("post", "/projects", "cy", {"key": "C2", "name": "Cy two"}).status_code == 201
            assert re.search(r"name the project with -p KEY \(CY, C2\)", r.run('todo add "y"', "cy").text)
            # an archived one does not count
            assert w.api("post", "/projects/C2/archive", "cy").status_code == 200
            assert r.run('todo add "z"', "cy").exit_code == 0

    def test_the_todo_tree_is_not_offered_as_mcp_tools_next_to_tasks_the_tasks_tools_are(self, store):
        with start(store) as r:
            res = r.w.client.post(MCP, headers=r.w.headers("ann"), json={"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}})
            names = [t["name"] for t in res.json()["result"]["tools"]]
            assert [n for n in names if n.startswith("todo")] == []
            for tool in TOOLS:
                assert tool in names
            # the commands still run in the terminal
            assert r.run("todo ls").exit_code == 0
