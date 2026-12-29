"""The ``todo`` command tree: every command through the server's execute route as a person with their permissions, the permission and project
role each needs (the service decides: the same answers as the routes), the ``--json`` shape of each, the v2 output blocks, the way refs, dates,
people, labels and statuses are written, and that every command calls the service methods the routes call.  Port of tasks-commands.test.ts."""

from __future__ import annotations

import json
import re
from datetime import datetime, timezone
from pathlib import Path

import pytest

from .command_helpers import run_command, sub_permissions
from .tasks_api_helpers import World, make_project, make_task, status_of, world

EXEC = "commands:execute"
USERS = {
    "ann": [EXEC, "tasks:use"], "vic": [EXEC, "tasks:use"], "mem": [EXEC, "tasks:use"], "pat": [EXEC, "tasks:use"],
    "out": [EXEC, "tasks:use"], "tad": [EXEC, "tasks:admin"], "non": [EXEC],
}
ROLES = {"members": [{"kind": "user", "subjectId": s, "role": r} for s, r in [("ann", "admin"), ("vic", "viewer"), ("mem", "member"), ("pat", "admin")]]}
STORES = ["memory", "sql"]


def clock_at(text: str):
    moment = datetime.fromisoformat(text.replace("Z", "+00:00")).astimezone(timezone.utc)
    return lambda: moment


def start(store: str, clock=None):
    """A context manager: the world with the project RB and its members."""
    from contextlib import contextmanager

    @contextmanager
    def cm():
        with world(store, USERS, (lambda b: b.set_clock(clock)) if clock else None) as w:
            make_project(w, "ann")
            assert w.api("put", "/projects/RB/members", "ann", ROLES).status_code == 200
            yield w

    return cm()


def run(w: World, line: str, who: str = "ann"):
    return run_command(w.client, w.cli, line, w.tokens[who], 2)


def as_json(w: World, line: str, who: str = "ann"):
    r = run(w, line, who)
    assert r.exit_code == 0, f"{line}: {r.text}"
    return json.loads(r.text)


@pytest.mark.parametrize("store", STORES)
class TestTodoCommands:
    def test_is_one_command_tree_named_todo_with_the_twelve_verbs_none_of_which_needs_a_permission_of_the_executor(self, store):
        with start(store) as w:
            root = w.cli.registry.find_processor("todo")
            assert root.module == "tasks"
            assert sorted(sub_permissions(w.cli, "todo")) == ["add", "assign", "board", "comment", "done", "edit", "ls", "move", "projects", "rm", "show", "toggle"]
            assert all(not p for p in sub_permissions(w.cli, "todo").values())
            assert len([p for p in w.cli.registry.processors if p.command == "todo"]) == 1
            assert root.expose_to_mcp is False
            assert run_command(w.client, w.cli, "help", w.tokens["ann"]).status < 500

    # [command line, the project role it needs]; {ref} is a task of RB
    @pytest.mark.parametrize("line,need", [
        ("todo ls", "use"), ("todo ls --all --project RB", "viewer"), ("todo projects", "use"), ("todo show {ref}", "viewer"), ("todo board RB", "viewer"),
        ('todo add "New one" -p RB', "member"), ('todo edit {ref} "Renamed"', "member"), ("todo done {ref}", "member"), ("todo toggle {ref}", "member"),
        ('todo move {ref} "In progress"', "member"), ("todo assign {ref} @mem", "member"), ('todo comment {ref} "hello"', "member"), ("todo rm {ref} --yes", "admin"),
    ])
    def test_needs_the_role(self, store, line, need):
        rank = {"none": 0, "use": 1, "viewer": 2, "member": 3, "admin": 4}
        actors = [("non", "none"), ("out", "use"), ("vic", "viewer"), ("mem", "member"), ("pat", "admin"), ("tad", "admin")]
        with start(store) as w:
            # `out` is an account with tasks:use who is no member: a viewer of the public project, who can see nothing private
            for who, role in actors:
                task = make_task(w, "ann", "RB", title="Subject")
                r = run(w, line.replace("{ref}", task["ref"]), who)
                effective = ("use" if need == "use" else "viewer") if who == "out" else role
                allowed = rank[effective] >= rank[need] and role != "none"
                assert r.exit_code == (0 if allowed else 1), f"{who} runs {line}: {r.text}"
                if not allowed:
                    assert re.search(r"requires tasks:use" if role == "none" else r"requires the project role", r.text), f"{who} runs {line}: {r.text}"

    def test_a_project_the_person_cannot_see_answers_exactly_as_one_that_does_not_exist_and_tasks_admin_is_an_administrator_everywhere(self, store):
        with start(store) as w:
            make_project(w, "ann", key="PR", name="Private", private=True)
            hidden = make_task(w, "ann", "PR", title="Hidden")
            missing = run(w, "todo show PR-99", "out")
            unseen = run(w, f"todo show {hidden['ref']}", "out")
            assert unseen.exit_code == 1
            assert unseen.text == missing.text == "Error: not found"
            assert run(w, "todo board PR", "out").text == "Error: not found"
            assert run(w, "todo add x -p PR", "out").text == "Error: not found"
            assert run(w, f"todo show {hidden['ref']}", "tad").exit_code == 0
            assert [p["key"] for p in as_json(w, "todo projects --json", "out")["items"]] == ["RB"]

    def test_json_is_the_answer_of_the_route(self, store):
        with start(store) as w:
            added = as_json(w, 'todo add "First" -p RB -a @mem --priority high --json')
            assert added["ref"] == "RB-1" and added["title"] == "First" and added["priority"] == "high" and added["version"] == 1
            assert [a["name"] for a in added["assignees"]] == ["mem"]
            assert added["status"]["name"] == "Backlog" and added["status"]["category"] == "todo"
            # a task read adds the caller's watching flag to what a write answers
            api = w.api("get", "/tasks/RB-1", "ann").json()
            assert api.pop("watching") is True
            assert added == api
            listed = as_json(w, "todo ls --all --json")
            assert listed["total"] == 1 and listed["items"][0]["ref"] == "RB-1"
            assert listed == w.api("get", "/tasks?sort=due", "ann").json()
            projects = as_json(w, "todo projects --json")
            assert projects["total"] == 1 and projects["items"][0]["key"] == "RB" and projects["items"][0]["role"] == "admin"
            assert projects["items"][0]["openCount"] == 1 and projects["items"][0]["taskCount"] == 1
            comment = as_json(w, 'todo comment RB-1 "A comment for @pat" --json')
            assert comment["body"] == "A comment for @pat" and comment["author"]["name"] == "ann"
            shown = as_json(w, "todo show rb-1 --json")
            assert shown["ref"] == "RB-1" and shown["description"] == "" and shown["watching"] is True
            assert shown["comments"]["total"] == 1 and shown["comments"]["items"][0]["body"] == "A comment for @pat"
            edited = as_json(w, "todo edit RB-1 --priority low --json")
            assert edited["priority"] == "low" and edited["version"] == 2
            assert as_json(w, 'todo move RB-1 "In progress" --json')["status"]["name"] == "In progress"
            assert sorted(a["name"] for a in as_json(w, "todo assign RB-1 @pat --json")["assignees"]) == ["mem", "pat"]
            done = as_json(w, "todo done RB-1 --json")["status"]
            assert done["name"] == "Done" and done["category"] == "done"
            back = as_json(w, "todo toggle RB-1 --json")["status"]
            assert back["name"] == "Backlog" and back["category"] == "todo"
            assert as_json(w, "todo board RB --json") == w.api("get", "/projects/RB/board", "ann").json()
            assert as_json(w, "todo rm RB-1 --yes --json") == {"deleted": "RB-1"}
            assert w.api("get", "/tasks/RB-1", "ann").status_code == 404

    def test_output_v2_blocks(self, store):
        with start(store) as w:
            make_task(w, "ann", "RB", title="Alpha", assignees=["mem"], priority="urgent", dueAt="2026-12-30")
            make_task(w, "ann", "RB", title="Beta")
            ls = run(w, "todo ls --all").body["outputs"][0]
            assert ls["type"] == "table"
            assert [[c["title"], c["type"]] for c in ls["columns"]] == [["Ref", "code"], ["Title", "text"], ["Status", "text"], ["Priority", "status"], ["Assignees", "text"], ["Labels", "tags"], ["Due", "datetime"]]
            assert len(ls["rows"]) == 2
            assert "Alpha" in ls["rows"][0]
            assert ls["rowCommands"] == ["todo show RB-1", "todo show RB-2"]
            assert ls["page"]["skip"] == 0 and ls["page"]["take"] == 20 and ls["page"]["total"] == 2
            assert w.api("post", "/tasks/RB-1/comments", "ann", {"body": "one"}).status_code == 201
            show = run(w, "todo show RB-1").body["outputs"]
            assert [b["type"] for b in show] == ["heading", "key-value", "table"]
            assert show[0]["text"] == "RB-1  Alpha"
            assert [e["key"] for e in show[1]["entries"]] == ["Project", "Status", "Priority", "Assignees", "Reporter", "Labels", "Due", "Parent", "Subtasks", "Watching", "Created", "Updated"]
            board = run(w, "todo board").body["outputs"]
            assert board[0]["type"] == "heading" and board[0]["text"] == "RB  RateBell"
            assert [b["text"] for b in board if b["type"] == "heading" and b.get("level") == 2] == ["Backlog (2)", "To do (0)", "In progress (0)", "Review (0)", "Done (0)", "Cancelled (0)"]
            assert len([b for b in board if b["type"] == "table"]) == 1
            projects = run(w, "todo projects").body["outputs"][0]
            assert [c["title"] for c in projects["columns"]] == ["Key", "Name", "Role", "Open", "Tasks", "Visibility", "State"]
            assert projects["rows"][0] == ["RB", "RateBell", "admin", 2, 2, "public", "active"]
            # the plain text of a v1 client is the same table
            plain = run_command(w.client, w.cli, "todo ls --all", w.tokens["ann"]).plain
            assert "RB-1" in plain and "Alpha" in plain

    def test_show_emits_the_datetime_entries_of_node_flat_as_key_value_entries(self, store):
        # Node sends {key, value: "<iso>", type: "datetime"} (and {key, value: ""} without a date); a nested {value: {value, type}} renders as [object Object]
        with start(store) as w:
            make_task(w, "ann", "RB", title="Alpha", dueAt="2026-12-30")
            make_task(w, "ann", "RB", title="Beta")
            alpha = w.api("get", "/tasks/RB-1", "ann").json()
            beta = w.api("get", "/tasks/RB-2", "ann").json()
            with_due = {e["key"]: e for e in run(w, "todo show RB-1").body["outputs"][1]["entries"]}
            assert with_due["Created"] == {"key": "Created", "value": alpha["createdAt"], "type": "datetime"}
            assert with_due["Updated"] == {"key": "Updated", "value": alpha["updatedAt"], "type": "datetime"}
            assert with_due["Due"] == {"key": "Due", "value": alpha["dueAt"], "type": "datetime"}
            without_due = {e["key"]: e for e in run(w, "todo show RB-2").body["outputs"][1]["entries"]}
            assert without_due["Created"] == {"key": "Created", "value": beta["createdAt"], "type": "datetime"}
            assert without_due["Due"] == {"key": "Due", "value": ""}

    def test_ls_filters_and_pages(self, store):
        with start(store, clock_at("2026-12-27T10:00:00.000Z")) as w:
            bug = w.api("post", "/projects/RB/labels", "ann", {"name": "Bug"}).json()["id"]
            done = status_of(w.api("get", "/projects/RB", "ann").json(), "Done")

            def t(title, **extra):
                return make_task(w, "ann", "RB", title=title, **extra)["ref"]

            t("mine late", assignees=["ann"], dueAt="2026-12-20")
            t("mine soon", assignees=["ann"], dueAt="2026-12-29", labels=[bug])
            t("mine undated", assignees=["ann"])
            t("mine done", assignees=["ann"], statusId=done)
            t("theirs", assignees=["mem"], priority="high")
            make_project(w, "ann", key="OT", name="Other")
            make_task(w, "ann", "OT", title="other project", assignees=["ann"])

            def titles(line, who="ann"):
                return [i["title"] for i in as_json(w, f"{line} --json", who)["items"]]

            # soonest first, tasks without a date last (their order among themselves is by id)
            for line in ("todo ls", "todo"):
                listed = titles(line)
                assert listed[:2] == ["mine late", "mine soon"]
                assert sorted(listed[2:]) == ["mine undated", "other project"]
            assert titles("todo ls -p rb") == ["mine late", "mine soon", "mine undated"]
            assert titles("todo ls --all --project OT") == ["other project"]
            assert titles("todo ls --assignee @mem") == ["theirs"]
            assert titles("todo ls --overdue") == ["mine late"]
            assert titles("todo ls --completed") == ["mine done"]
            assert titles("todo ls --all --pending --label bug") == ["mine soon"]
            assert titles("todo ls --status Done") == ["mine done"]
            assert titles("todo ls --all --priority high") == ["theirs"]
            assert titles("todo ls --all soon") == ["mine soon"]
            assert titles("todo ls --all RB-3") == ["mine undated"]
            assert titles("todo ls --all --sort title --size 2") == ["mine done", "mine late"]
            assert titles("todo ls --all --sort title --size 2 --page 2") == ["mine soon", "mine undated"]
            assert run(w, "todo ls --pending --completed").text == "Error: --pending and --completed exclude each other"
            assert run(w, "todo ls --overdue --assignee @nobody").text == "No tasks."

    def test_add(self, store):
        with start(store, clock_at("2026-12-27T10:00:00.000Z")) as w:
            assert w.api("post", "/projects/RB/labels", "ann", {"name": "Bug"}).status_code == 201
            assert w.api("post", "/projects/RB/labels", "ann", {"name": "UI"}).status_code == 201
            a = as_json(w, 'todo add "Fix the login page" -a @mem -a @pat -l bug,ui --due fri --priority high --status "in-progress" --json')
            assert a["ref"] == "RB-1" and a["title"] == "Fix the login page" and a["priority"] == "high" and a["dueAt"] == "2027-01-01T00:00:00.000Z"
            assert a["status"]["name"] == "In progress"
            assert sorted(p["name"] for p in a["assignees"]) == ["mem", "pat"]
            assert sorted(lb["name"] for lb in a["labels"]) == ["Bug", "UI"]
            assert as_json(w, "todo add two --due +3d --json")["dueAt"] == "2026-12-30T00:00:00.000Z"
            assert as_json(w, "todo add three --due tomorrow --json")["dueAt"] == "2026-12-28T00:00:00.000Z"
            # a due date is a day: an ISO time keeps its date part as written
            assert as_json(w, "todo add four --due 2026-12-30T08:15:00Z --json")["dueAt"] == "2026-12-30T00:00:00.000Z"
            assert as_json(w, "todo add four-b --due 2026-12-30T23:15:00-08:00 --json")["dueAt"] == "2026-12-30T00:00:00.000Z"
            text = run(w, 'todo add "Write the docs" -p rb')
            assert text.exit_code == 0 and text.text == "Created RB-6: Write the docs"
            assert re.match(r"^Error: .*someday is not a date.* \(dueAt\)$", run(w, "todo add five --due someday").text)
            assert re.search(r"nolabel is not a label of this project \(labels\)", run(w, "todo add six -l nolabel").text)
            assert run(w, "todo add").text == 'Error: give a title: todo add "title"'
            assert re.search(r"priority must be one of", run(w, "todo add seven --priority huge").text)
            # two projects: the project must be named
            make_project(w, "ann", key="OT", name="Other")
            assert run(w, "todo add eight").text == "Error: name the project with -p KEY (OT, RB)"
            assert as_json(w, "todo add eight -p OT --json")["ref"] == "OT-1"
            assert run(w, "todo add nine -p NOPE").text == "Error: not found"

    def test_due_passes_the_text_to_the_service(self, store):
        with start(store, clock_at("2026-12-27T10:00:00.000Z")) as w:
            # the commands pass the text to the service; none, clear and - are the command line's words for no date
            spy = []
            original = w.tasks.service.resolve_due_at
            w.tasks.service.resolve_due_at = lambda value, field="dueAt": (spy.append((value, field)), original(value, field))[1]
            try:
                assert as_json(w, "todo add b --due Fri --json")["dueAt"] == "2027-01-01T00:00:00.000Z"
            finally:
                w.tasks.service.resolve_due_at = original
            assert ("Fri", "dueAt") in spy
            assert as_json(w, "todo add c --due none --json")["dueAt"] is None

    def test_edit(self, store):
        with start(store, clock_at("2026-12-27T10:00:00.000Z")) as w:
            for name in ("bug", "ui", "docs"):
                assert w.api("post", "/projects/RB/labels", "ann", {"name": name}).status_code == 201
            as_json(w, 'todo add "Old title" -a @mem -l bug --due tomorrow --json')
            edited = as_json(w, 'todo edit rb-1 "New title" --due +3d --priority urgent -l +ui +docs -bug -a +@pat -@mem --json')
            assert edited["title"] == "New title" and edited["priority"] == "urgent" and edited["dueAt"] == "2026-12-30T00:00:00.000Z" and edited["version"] == 2
            assert sorted(lb["name"] for lb in edited["labels"]) == ["docs", "ui"]
            assert [p["name"] for p in edited["assignees"]] == ["pat"]
            # one write: one activity row of each change, a single new version
            rows = w.api("get", "/tasks/RB-1/activity", "ann").json()["items"]
            assert sorted(a["field"] for a in rows if a["kind"] == "changed") == ["assignees", "dueAt", "labels", "priority", "title"]
            for word in ("none", "CLEAR", "-"):
                as_json(w, "todo edit RB-1 --due +1w --json")
                assert as_json(w, f"todo edit RB-1 --due {word} --json")["dueAt"] is None, word
            assert re.search(r"\(dueAt\)$", run(w, "todo edit RB-1 --due 2026-02-31").text)
            assert sorted(lb["name"] for lb in as_json(w, "todo edit RB-1 -l bug -l -ui --json")["labels"]) == ["bug", "docs"]
            assert re.match(r"^Error: nothing to change", run(w, "todo edit RB-1").text)
            assert run(w, "todo edit").text == 'Error: name the task: todo edit <ref> ["new title"]'
            assert re.search(r"nobody cannot be named here", run(w, "todo edit RB-1 -a +@nobody").text)
            assert run(w, 'todo edit RB-99 "x"').text == "Error: not found"
            # a change that changes nothing writes nothing
            before = w.api("get", "/tasks/RB-1", "ann").json()["version"]
            run(w, 'todo edit RB-1 "New title"')
            assert w.api("get", "/tasks/RB-1", "ann").json()["version"] == before

    def test_done_toggle_move(self, store):
        with start(store) as w:
            project = w.api("get", "/projects/RB", "ann").json()
            t = make_task(w, "ann", "RB", title="T", statusId=status_of(project, "In progress"))
            assert run(w, f"todo done {t['ref']}").text == "RB-1 is done (Done)"
            assert w.api("get", "/tasks/RB-1", "ann").json()["completedAt"] is not None
            assert run(w, "todo toggle RB-1").text == "RB-1 is now Backlog"
            assert w.api("get", "/tasks/RB-1", "ann").json()["completedAt"] is None
            assert run(w, "todo toggle RB-1").text == "RB-1 is now Done"
            # the order of the workflow decides: put Cancelled before Done
            backlog, todo, doing, review, done, cancelled = [s["id"] for s in project["statuses"]]
            assert w.api("put", "/projects/RB/statuses/order", "ann", {"ids": [backlog, todo, doing, review, cancelled, done]}).status_code == 200
            run(w, "todo toggle RB-1")
            assert run(w, "todo done RB-1").text == "RB-1 is done (Cancelled)"
            for spelling in ("in-progress", "IN PROGRESS", "in_progress", '"In progress"'):
                assert run(w, f"todo move RB-1 {spelling}").text == "RB-1 moved to In progress"
            assert re.search(r"nowhere is not a status of RB \(Backlog, To do, In progress, Review, Cancelled, Done\)", run(w, "todo move RB-1 nowhere").text)
            assert run(w, "todo move RB-1").text == "Error: name the status: todo move <ref> <status>"
            # a task is addressed by its id too
            assert run(w, f"todo done {t['id']}").exit_code == 0

    def test_assign_comment_rm(self, store):
        with start(store) as w:
            make_task(w, "ann", "RB", title="T", assignees=["mem"])
            assert run(w, "todo assign RB-1 @pat").text == "RB-1 is assigned to mem, pat"
            assert run(w, "todo assign RB-1 @ann,@vic").text == "RB-1 is assigned to ann, mem, pat, vic"
            assert run(w, "todo assign RB-1 @vic --only").text == "RB-1 is assigned to vic"
            assert run(w, "todo assign RB-1").text == "Error: name who: todo assign <ref> @user"
            assert re.search(r"stranger cannot be named here", run(w, "todo assign RB-1 @stranger").text)
            assert run(w, 'todo comment RB-1 "see @pat"').text == "Commented on RB-1"
            assert [i["id"] for i in w.api("get", "/my-work?kind=mentioned", "pat").json()["items"]] == ["RB-1"]
            assert run(w, "todo comment RB-1").text == 'Error: give the comment: todo comment <ref> "text"'
            assert run(w, "todo rm RB-1", "pat").text == "Error: this deletes RB-1: add --yes to confirm"
            assert run(w, "todo rm RB-1 --yes", "pat").text == "RB-1 is deleted."
            assert run(w, "todo show RB-1").text == "Error: not found"

    def test_board_without_a_key_takes_the_only_project_and_says_which_to_name_when_there_are_several(self, store):
        with start(store) as w:
            assert run(w, "todo board").exit_code == 0
            make_project(w, "ann", key="OT", name="Other")
            assert run(w, "todo board").text == "Error: name the project with -p KEY (OT, RB)"
            first = run(w, "todo board ot").body["outputs"][0]
            assert first["type"] == "heading" and first["text"] == "OT  Other"
            assert run(w, "todo board --project OT").body["outputs"][0]["text"] == "OT  Other"

    def test_every_command_calls_the_service_methods_the_routes_call_with_nothing_else(self, store):
        with start(store) as w:
            t = make_task(w, "ann", "RB", title="T")
            service = w.tasks.service
            calls: list[str] = []
            controller = (Path(__file__).parent.parent / "plugins" / "tasks" / "qodalis_server_tasks" / "controller.py").read_text(encoding="utf-8")
            names = set(re.findall(r"service\.(\w+)\(", controller)) | {"update_task_latest", "delete_task_latest"}
            for name in names:
                original = getattr(service, name)

                def spy(*args, __name=name, __original=original, **kwargs):
                    calls.append(__name)
                    return __original(*args, **kwargs)

                setattr(service, name, spy)

            def expect_calls(line, want):
                calls.clear()
                r = run(w, line)
                assert r.exit_code == 0, f"{line}: {r.text}"
                assert sorted(set(calls)) == sorted(want), line

            expect_calls("todo ls", ["list_tasks"])
            expect_calls('todo add "A"', ["list_projects", "create_task"])
            expect_calls(f"todo show {t['ref']}", ["get_task", "list_comments"])
            expect_calls(f'todo edit {t["ref"]} "B" --priority low', ["update_task_latest"])
            expect_calls(f"todo done {t['ref']}", ["list_statuses", "move_task"])
            expect_calls(f"todo toggle {t['ref']}", ["get_task", "list_statuses", "move_task"])
            expect_calls(f'todo move {t["ref"]} "In progress"', ["list_statuses", "move_task"])
            expect_calls(f"todo assign {t['ref']} @mem", ["update_task_latest"])
            expect_calls(f'todo comment {t["ref"]} "x"', ["add_comment"])
            expect_calls("todo board RB", ["board"])
            expect_calls("todo projects", ["list_projects"])
            expect_calls(f"todo rm {t['ref']} --yes", ["delete_task_latest"])

    def test_a_caller_that_sends_only_structured_args_and_positionals_is_understood(self, store):
        with start(store) as w:
            res = w.client.post("/api/v1/qd/execute", headers=w.headers("ann"), json={
                "command": "todo", "chainCommands": ["add"], "rawCommand": "", "positionals": ["From a script"], "args": {"project": "RB", "label": [], "priority": "low"}, "outputVersion": 2})
            assert res.json()["exitCode"] == 0, res.text
            task = w.api("get", "/tasks/RB-1", "ann").json()
            assert task["title"] == "From a script" and task["priority"] == "low"
