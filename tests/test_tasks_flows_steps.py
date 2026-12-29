"""The steps ``tasks.create``, ``tasks.update``, ``tasks.move``, ``tasks.comment``, ``tasks.wait`` and the trigger ``trigger.task`` (spec section 19) with
both plugins mounted, in either order: the catalog, a flow that works through three projects, the failure codes, the one retry on a conflict, the wait
(already there, timeout, deleted, after a restart) and the flow YAML (Node: tasks-flows-steps.test.ts)."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from qodalis_server_flows import SYSTEM_CALLER
from qodalis_server_flows.wait_for_event import EventWaiters
from qodalis_server_abstractions.events.qd_event import create_qd_event
from qodalis_server_tasks.errors import TasksError

from .tasks_api_helpers import expect, match
from .tasks_flows_helpers import ORDERS, both, run_step, status_id, step_fails

USERS = {"ann": ["tasks:use", "flows:read"], "bob": ["tasks:use"]}
NOOP = [{"id": "noop", "type": "control.set", "config": {"values": {}}}]
MANUAL = {"type": "trigger.manual", "config": {}}


@pytest.mark.parametrize("order", ORDERS)
def test_the_catalog_lists_the_steps_in_the_group_tasks_and_the_trigger_and_validation_asks_for_tasks_use_and_checks_the_config(order):
    with both(order=order, users=USERS) as w:
        catalog = w.flows.service.step_catalog(SYSTEM_CALLER)

        def by_type(t: str) -> Any:
            return next(e for e in catalog if e["type"] == t)

        for type_ in ("tasks.create", "tasks.update", "tasks.move", "tasks.comment", "tasks.wait"):
            match(by_type(type_), {"group": "Tasks", "plugin": "tasks", "available": True, "requiredPermissions": ["tasks:use"]})
            assert by_type(type_)["configSchema"]["type"] == "object"
        assert by_type("tasks.wait")["ports"] == ["out", "timeout", "deleted"]
        assert by_type("tasks.create")["ports"] == ["out"]
        match(by_type("trigger.task"), {"group": "trigger", "plugin": "tasks", "ports": ["out"]})
        assert by_type("tasks.create")["configSchema"]["properties"]["project"]["format"] == "task-project"
        assert by_type("tasks.move")["configSchema"]["properties"]["status"]["format"] == "task-status"
        assert by_type("trigger.task")["configSchema"]["required"] == ["on", "project"]

        def nodes(trigger: dict, config: dict) -> list:
            return [{"id": "trigger", **trigger}, {"id": "s", "type": "tasks.move", "config": config}, {"id": "end", "type": "control.end", "config": {}}]

        edges = [{"id": "e1", "from": "trigger", "to": "s", "port": "out"}, {"id": "e2", "from": "s", "to": "end", "port": "out"}]

        def made(name: str, permissions: list, trigger: dict, config: dict) -> Any:
            return w.run(w.flows.service.create(SYSTEM_CALLER, {"name": name, "definition": {"schema": 1, "permissions": permissions, "nodes": nodes(trigger, config), "edges": edges}}))

        assert "missing_permission" in [i["code"] for i in made("no-permission", [], MANUAL, {"ref": "RB-1", "status": "Done"})["issues"]]
        bad = made("bad-trigger", ["tasks:use"], {"type": "trigger.task", "config": {"on": ["deleted"], "toStatus": "Done"}}, {"ref": "RB-1", "status": "Done"})
        assert sorted({str(i.get("field")).split(".")[0] for i in bad["issues"] if i.get("nodeId") == "trigger"}) == ["on", "project", "toStatus"]
        good = made("good", ["tasks:use"], {"type": "trigger.task", "config": {"on": ["moved"], "project": "RB", "toCategory": "done"}}, {"ref": "{{ trigger.input.task.ref }}", "status": "Done"})
        # no error, and the one warning the guard gives: the flow is not a member of RB (yet)
        assert [(i["code"], i["severity"]) for i in good["issues"]] == [("not_a_member", "warning")]
        wait_nodes = [{"id": "trigger", **MANUAL}, {"id": "s", "type": "tasks.wait", "config": {"ref": "RB-1", "status": "Done", "category": "done"}}, {"id": "end", "type": "control.end", "config": {}}]
        bad_wait = w.run(w.flows.service.create(SYSTEM_CALLER, {"name": "bad-wait", "definition": {"schema": 1, "permissions": ["tasks:use"], "nodes": wait_nodes, "edges": edges}}))
        assert "s.category" in [f"{i.get('nodeId')}.{i.get('field')}" for i in bad_wait["issues"]]


@pytest.mark.parametrize("order", ORDERS)
def test_a_flow_that_works_through_three_projects(order):
    with both(order=order, store="sql", users=USERS) as w:
        w.new_project("ann", "AAA")
        b = w.new_project("ann", "BBB")
        flow_id = w.publish_flow(
            "follow-up", {"type": "trigger.task", "config": {"on": ["created"], "project": "AAA"}},
            [
                {"id": "make", "type": "tasks.create", "config": {"project": "BBB", "title": "Follow up: {{ trigger.input.task.title }}", "description": "From {{ trigger.input.task.ref }}", "priority": "high", "due": "+3d"}},
                {"id": "note", "type": "tasks.comment", "config": {"ref": "{{ trigger.input.task.ref }}", "body": "Follow-up {{ steps.make.output.ref }} created"}},
                {"id": "hold", "type": "tasks.wait", "config": {"ref": "{{ steps.make.output.ref }}", "category": "done", "timeout": "1m"}},
                {"id": "close", "type": "tasks.move", "config": {"ref": "{{ trigger.input.task.ref }}", "status": "done"}},
            ],
            extra_edges=[{"id": "e90", "from": "hold", "to": "late", "port": "timeout"}, {"id": "e91", "from": "hold", "to": "late", "port": "deleted"}],
            extra_nodes=[{"id": "late", "type": "control.fail", "config": {"message": "the follow-up did not finish"}}],
        )
        w.add_flow_member("AAA", flow_id)
        w.add_flow_member("BBB", flow_id)
        w.new_task("ann", "AAA", title="Ship it")
        run_id = w.until(lambda: (w.runs_of("follow-up") or [None])[0], "a run of the flow")["id"]
        w.waiting_run(run_id)
        second = w.api("get", "/tasks/BBB-1", "ann").json()
        match(second, {"title": "Follow up: Ship it", "description": "From AAA-1", "priority": "high", "source": "flows", "sourceRef": f"{run_id}:make:1", "reporter": {"name": "Flow: follow-up"}})
        import re

        assert re.match(r"^\d{4}-\d{2}-\d{2}T00:00:00.000Z$", second["dueAt"])
        comments = w.api("get", "/tasks/AAA-1/comments", "ann").json()["items"]
        assert [[c["author"]["name"], c["body"]] for c in comments] == [["Flow: follow-up", "Follow-up BBB-1 created"]]
        assert w.api("get", "/tasks/AAA-1", "ann").json()["status"]["name"] != "Done"
        expect(w.api("post", "/tasks/BBB-1/move", "ann", {"statusId": status_id(b, "Done")}), 200)
        assert w.finished_run(run_id)["status"] == "completed"
        after = w.api("get", "/tasks/AAA-1", "ann").json()
        match(after["status"], {"name": "Done", "category": "done"})
        history = w.api("get", "/tasks/AAA-1/activity", "ann").json()["items"]
        assert [h["actor"]["name"] for h in history if h["kind"] == "changed" and h["field"] == "status"] == ["Flow: follow-up"]
        w.sleep(0.05)
        assert [[e.data["ref"], e.hops] for e in w.of_type("task:created")] == [["AAA-1", 0], ["BBB-1", 1]]
        assert len(w.runs_of("follow-up")) == 1


@pytest.mark.parametrize("order", ORDERS)
def test_failures_leave_the_step_with_the_error_code_of_the_cause(order):
    with both(order=order, users=USERS) as w:
        w.new_project("ann", "RB")
        w.api("put", "/projects/RB/members", "ann", {"members": [{"kind": "user", "subjectId": "ann", "role": "admin"}]})
        real = w.publish_flow("unit", MANUAL, NOOP)
        assert step_fails(w, "tasks.create", real, {"project": "RB", "title": "x"}).code == "not_found"
        w.add_flow_member("RB", real, "member", who="ann")
        made = run_step(w, "tasks.create", real, {"project": "RB", "title": "Made by a step"})
        assert made.port == "out"
        match(made.output, {"ref": "RB-1", "title": "Made by a step", "status": {"name": "Backlog"}, "source": "flows"})
        err = step_fails(w, "tasks.create", real, {"project": "RB", "title": "x"}, ["flows:read"])
        assert (err.code, err.message) == ("forbidden", "requires tasks:use")
        assert step_fails(w, "tasks.move", real, {"ref": "RB-99", "status": "Done"}).code == "not_found"
        assert step_fails(w, "tasks.move", real, {"ref": "RB-1", "status": "Nowhere"}).code == "invalid_field"
        assert step_fails(w, "tasks.create", real, {"project": "RB", "title": "x", "priority": "huge"}).code == "invalid_field"
        assert step_fails(w, "tasks.update", real, {"ref": "RB-1"}).code == "invalid_request"
        assert step_fails(w, "tasks.comment", real, {"ref": "RB-1", "body": "   "}).code == "invalid_field"
        assert step_fails(w, "tasks.update", real, {"ref": "RB-1", "due": "someday"}).code == "invalid_field"
        w.new_project("ann", "PRV", private=True)
        assert step_fails(w, "tasks.create", real, {"project": "PRV", "title": "x"}).code == "not_found"
        w.add_flow_member("RB", real, "viewer", who="ann")
        assert step_fails(w, "tasks.comment", real, {"ref": "RB-1", "body": "hi"}).code == "forbidden"
        assert run_step(w, "tasks.wait", real, {"ref": "RB-1", "category": "todo"}).port == "out"
        w.add_flow_member("RB", real, "member", who="ann")
        expect(w.api("post", "/projects/RB/archive", "ann"), 200)
        assert step_fails(w, "tasks.comment", real, {"ref": "RB-1", "body": "hi"}).code == "project_archived"


@pytest.mark.parametrize("order", ORDERS)
def test_update_and_move_apply_to_the_current_version_and_retry_once_on_a_conflict(order):
    with both(order=order, users=USERS) as w:
        w.new_project("ann", "RB")
        real = w.publish_flow("unit", MANUAL, NOOP)
        w.add_flow_member("RB", real, "member")
        w.new_task("ann", "RB", title="one")
        service = w.tasks.service
        original = service.update_task_latest
        calls = {"n": 0, "fail": 1}

        async def flaky_update(*args: Any, **kwargs: Any) -> Any:
            calls["n"] += 1
            if calls["fail"] > 0:
                calls["fail"] -= 1
                raise TasksError.conflict({"task": {}})
            return await original(*args, **kwargs)

        service.update_task_latest = flaky_update  # type: ignore[method-assign]
        ok = run_step(w, "tasks.update", real, {"ref": "RB-1", "title": "two"})
        assert ok.output["title"] == "two" and calls["n"] == 2
        calls.update(n=0, fail=2)
        assert step_fails(w, "tasks.update", real, {"ref": "RB-1", "title": "three"}).code == "conflict"
        assert calls["n"] == 2
        service.update_task_latest = original  # type: ignore[method-assign]
        original_move = service.move_task
        moves = {"n": 0}

        async def flaky_move(*args: Any, **kwargs: Any) -> Any:
            moves["n"] += 1
            if moves["n"] == 1:
                raise TasksError.conflict({"task": {}})
            return await original_move(*args, **kwargs)

        service.move_task = flaky_move  # type: ignore[method-assign]
        assert run_step(w, "tasks.move", real, {"ref": "RB-1", "status": "In progress"}).output["status"]["name"] == "In progress"
        assert moves["n"] == 2
        service.move_task = original_move  # type: ignore[method-assign]
        dated = run_step(w, "tasks.update", real, {"ref": "RB-1", "due": "tomorrow", "start": "today", "priority": "urgent", "addLabels": [], "assignees": ["ann"]})
        match(dated.output, {"priority": "urgent", "assignees": [{"name": "ann"}]})
        assert dated.output["dueAt"].endswith("T00:00:00.000Z")
        cleared = run_step(w, "tasks.update", real, {"ref": "RB-1", "clearDue": True, "clearStart": True})
        match(cleared.output, {"dueAt": None, "startAt": None})


WAIT_TYPES = ["task:moved", "task:updated", "task:deleted"]


@pytest.mark.parametrize("order", ORDERS)
def test_tasks_wait_already_there_timeout_deleted_and_nothing_is_polled(order):
    with both(order=order, users=USERS) as w:
        b = w.new_project("ann", "RB")
        flow_id = w.publish_flow(
            "waiter", {"type": "trigger.manual", "config": {"params": [{"name": "ref", "title": "Task", "type": "string"}, {"name": "timeout", "title": "Time", "type": "string"}]}},
            [{"id": "hold", "type": "tasks.wait", "config": {"ref": "{{ trigger.input.ref }}", "status": "review", "timeout": "{{ trigger.input.timeout }}"}}],
            extra_edges=[{"id": "e90", "from": "hold", "to": "late", "port": "timeout"}, {"id": "e91", "from": "hold", "to": "gone", "port": "deleted"}],
            extra_nodes=[{"id": "late", "type": "control.end", "config": {"output": {"left": "timeout"}}}, {"id": "gone", "type": "control.end", "config": {"output": {"left": "deleted"}}}])
        w.add_flow_member("RB", flow_id)

        def start(ref: str, timeout: str = "1m") -> str:
            return w.start_run("waiter", {"input": {"ref": ref, "timeout": timeout}})

        there = w.new_task("ann", "RB", title="already", statusId=status_id(b, "Review"))
        quick = w.finished_run(start(there["ref"]))
        assert quick["error"] is None and quick["output"]["ok"] is True
        slow = w.new_task("ann", "RB", title="slow")
        late = w.finished_run(start(slow["ref"], "1s"))
        assert late["output"]["left"] == "timeout"
        assert w.run(w.flows.store.event_waits_of_types(WAIT_TYPES)) == []
        doomed = w.new_task("ann", "RB", title="doomed")
        run_id = start(doomed["ref"])
        w.waiting_run(run_id)
        rows = w.run(w.flows.store.event_waits_of_types(WAIT_TYPES))
        assert sorted(r["type"] for r in rows) == ["task:deleted", "task:moved", "task:updated"]
        import json

        match(json.loads(rows[0]["matchJson"])["step"], {"type": "tasks.wait", "flow": {"name": "waiter"}})
        w.api("delete", f"/tasks/{doomed['ref']}", "ann", {"expectedVersion": 1})
        assert w.finished_run(run_id)["output"]["left"] == "deleted"
        assert w.run(w.flows.store.event_waits_of_types(WAIT_TYPES)) == []


@pytest.mark.parametrize("order", ORDERS)
def test_a_wait_is_rows_of_the_store_a_copy_of_the_server_that_never_saw_the_step_delivers_the_event(order):
    with both(order=order, users=USERS) as w:
        b = w.new_project("ann", "RB")
        flow_id = w.publish_flow("waiter", MANUAL, [{"id": "hold", "type": "tasks.wait", "config": {"ref": "RB-1", "status": "Review", "timeout": "1m"}}])
        w.add_flow_member("RB", flow_id)
        w.new_task("ann", "RB", title="one")
        w.new_task("ann", "RB", title="two")
        run_id = w.start_run("waiter")
        w.waiting_run(run_id)
        expect(w.api("post", "/tasks/RB-2/move", "ann", {"statusId": status_id(b, "Review")}), 200)
        expect(w.api("post", "/tasks/RB-1/move", "ann", {"statusId": status_id(b, "In progress")}), 200)
        w.sleep(0.4)
        assert w.get_run(run_id)["status"] == "waiting"
        fresh = EventWaiters(service=lambda: w.flows.service, store=w.flows.store, event_bus=w.cli.event_bus, clock=lambda: __import__("datetime").datetime.now(__import__("datetime").timezone.utc), registry=w.flows.registry)
        expect(w.api("post", "/tasks/RB-1/move", "ann", {"statusId": status_id(b, "Review")}), 200)
        task_id = w.api("get", "/tasks/RB-1", "ann").json()["id"]
        w.run(fresh._process([create_qd_event("task:moved", {"taskId": task_id})]))
        assert w.finished_run(run_id)["status"] == "completed"


@pytest.mark.parametrize("order", ORDERS)
def test_the_picker_is_the_flows_list_a_person_without_flows_read_gets_none_and_cannot_add_a_flow(order):
    with both(order=order, users={**USERS, "cy": ["tasks:use"]}) as w:
        w.new_project("ann", "RB")
        flow_id = w.publish_flow("nightly-sync", MANUAL, NOOP)
        w.publish_flow("other-thing", MANUAL, NOOP)
        found = w.flow_api("get", "?q=nightly&size=10", "ann").json()
        assert [f["name"] for f in found["items"]] == ["nightly-sync"]
        assert w.flow_api("get", "?q=nightly", "cy").status_code == 403
        members = [{"kind": "user", "subjectId": "ann", "role": "admin"}, {"kind": "flow", "subjectId": found["items"][0]["id"], "role": "member"}]
        assert w.api("put", "/projects/RB/members", "ann", {"members": members}).status_code == 200
        expect(w.api("put", "/projects/RB/members", "ann", {"members": [*members[:1], {"kind": "user", "subjectId": "cy", "role": "admin"}]}), 200)
        assert w.api("put", "/projects/RB/members", "cy", {"members": members}).status_code == 400
        expect(w.api("put", "/projects/RB/members", "ann", {"members": members}), 200)
        assert {"kind": "flow", "subjectId": flow_id, "name": "nightly-sync", "role": "member"} in w.api("get", "/projects/RB/members", "ann").json()["items"]
        w.run(w.flows.service.remove(SYSTEM_CALLER, flow_id, {"force": True}))
        w.until(lambda: all(m["kind"] != "flow" for m in w.api("get", "/projects/RB/members", "ann").json()["items"]), "the membership to go with the flow")


def test_a_flow_with_the_trigger_and_tasks_wait_writes_and_reads_back_in_yaml():
    import re

    with both(users=USERS) as w:
        w.publish_flow(
            "yamlish", {"type": "trigger.task", "config": {"on": ["moved"], "project": "RB", "toCategory": "done"}},
            [{"id": "hold", "type": "tasks.wait", "config": {"ref": "{{ trigger.input.task.ref }}", "status": "Review", "timeout": "1m"}},
             {"id": "go", "type": "tasks.move", "config": {"ref": "{{ trigger.input.task.ref }}", "status": "Done"}}],
            extra_edges=[{"id": "e90", "from": "hold", "to": "late", "port": "timeout"}, {"id": "e91", "from": "hold", "to": "go", "port": "deleted"}],
            extra_nodes=[{"id": "late", "type": "control.end", "config": {}}])
        yaml = w.run(w.flows.service.to_yaml(SYSTEM_CALLER, {"ids": ["yamlish"]}))["yaml"]
        assert "type: trigger.task" in yaml
        assert re.search(r"on_timeout: late\n\s+on_deleted: go", yaml), yaml
        back = w.run(w.flows.service.yaml_check(SYSTEM_CALLER, {"yaml": yaml}))
        assert back["errors"] == []
        definition = back["flows"][0]["definition"]
        match(next(n for n in definition["nodes"] if n["id"] == "trigger"), {"type": "trigger.task", "config": {"on": ["moved"], "project": "RB", "toCategory": "done"}})
        assert sorted([e["port"], e["to"]] for e in definition["edges"] if e["from"] == "hold") == [["deleted", "go"], ["out", "go"], ["timeout", "late"]]
