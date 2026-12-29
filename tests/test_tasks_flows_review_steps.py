"""The review of the flows and tasks integration, part two (spec 19.1): a trigger that fails for one flow never harms the others (H3) and warns when the
flow is set up wrong; commands run by a step act as the flow (M1); limits (M2); a retried step makes a task and a comment once and honours the abort
signal (M3); access lost during a wait, memberships removed and flows deleted with parked waits; leftover wait rows; the race guard of ``tasks.wait``
(Node: tasks-flows-review-steps.test.ts)."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from qodalis_server_flows import SYSTEM_CALLER
from qodalis_server_abstractions import FlowParkedWait, FlowStepEvents
from qodalis_server_abstractions.events.qd_event import create_qd_event
from qodalis_server_tasks.flow_rules import DEFAULT_FLOW_TASKS_PER_HOUR, DEFAULT_FLOW_TASKS_PER_RUN
from qodalis_server_tasks.service import SYSTEM_CALLER as TASKS_SYSTEM

from .tasks_api_helpers import expect, match
from .tasks_flows_helpers import ORDERS, Both, both, run_step, status_id, step_context, step_fails, step_of

USERS = {"ann": ["tasks:use", "flows:read"], "bob": ["tasks:use"]}
NOOP = [{"id": "noop", "type": "control.set", "config": {"values": {}}}]
MANUAL = {"type": "trigger.manual", "config": {}}
WAIT_TYPES = ["task:moved", "task:updated", "task:deleted"]


@pytest.mark.parametrize("order", ORDERS)
def test_h3_a_flow_without_tasks_use_starts_nothing_and_takes_nothing_with_it_the_warnings_tell_the_person_what_is_wrong(order):
    with both(order=order, users=USERS) as w:
        w.new_project("ann", "RB")
        w.new_project("ann", "XX")
        nogrant = w.publish_flow("nogrant", {"type": "trigger.task", "config": {"on": ["created"], "project": "RB"}}, NOOP, [])
        w.publish_flow("other", {"type": "trigger.event", "config": {"event": "task:created"}}, NOOP, [])
        w.add_flow_member("RB", nogrant)
        w.until(lambda: len(w.flows.triggers.index.match("task:created")) == 2, "the index")
        w.new_task("ann", "XX")
        w.new_task("ann", "RB")
        w.until(lambda: len(w.runs_of("other")) == 2, "both runs of the event flow")
        assert w.runs_of("nogrant") == []
        view = w.run(w.flows.service.get(SYSTEM_CALLER, nogrant))
        # the flow without tasks:use is refused, and its owner is told on the flow
        match(view["lastTriggerError"], {"code": "forbidden", "message": "the flow is not granted tasks:use"})
        codes = [i["code"] for i in view["issues"]]
        assert "tasks_use_missing" in codes
        assert next(i for i in view["issues"] if i["code"] == "tasks_use_missing")["severity"] == "warning"


@pytest.mark.parametrize("order", ORDERS)
def test_h3_a_flow_that_is_not_a_member_of_the_project_it_names_gets_the_warning_not_a_member_until_a_project_admin_adds_it(order):
    with both(order=order, users=USERS) as w:
        w.new_project("ann", "RB")
        id_ = w.publish_flow("lonely", {"type": "trigger.task", "config": {"on": ["created"], "project": "RB"}}, NOOP)
        first = w.run(w.flows.service.validate(SYSTEM_CALLER, id_))
        hit = [i for i in first["issues"] if i["code"] == "not_a_member"]
        assert len(hit) == 1
        match(hit[0], {"severity": "warning", "nodeId": "trigger", "field": "project"})
        assert first["valid"] is True
        w.add_flow_member("RB", id_)
        second = w.run(w.flows.service.validate(SYSTEM_CALLER, id_))
        assert "not_a_member" not in [i["code"] for i in second["issues"]]
        assert "not_a_member" not in [i["code"] for i in w.run(w.flows.service.get(SYSTEM_CALLER, id_))["issues"]]


@pytest.mark.parametrize("order", ORDERS)
def test_h3_accept_itself_answers_none_for_a_flow_with_no_grant_it_does_not_raise(order):
    with both(order=order, users=USERS) as w:
        w.new_project("ann", "RB")
        trigger = step_of(w, "trigger.task").event_trigger
        event = create_qd_event("task:created", {"projectKey": "RB", "ref": "RB-1"})
        result = trigger.accept(event, {"on": ["created"], "project": "RB"}, {"id": "f1", "name": "nogrant", "permissions": []})
        if asyncio.iscoroutine(result):
            result = w.run(result)
        assert result == {"refused": {"code": "forbidden", "message": "the flow is not granted tasks:use"}}
        assert trigger.matches(event, {"on": ["created"], "project": "RB"}, {"id": "f1", "name": "x"}) is True
        assert trigger.matches(event, {"on": ["created"], "project": "OTHER"}, {"id": "f1", "name": "x"}) is False
        assert trigger.matches(event, {"on": ["moved"], "project": "RB"}, {"id": "f1", "name": "x"}) is False


@pytest.mark.parametrize("order", ORDERS)
def test_m1_a_task_made_by_todo_add_in_a_step_is_made_by_the_flow_one_event_deeper_and_does_not_start_the_flow_again(order):
    with both(order=order, users=USERS, commands=True) as w:
        w.new_project("ann", "LP")
        looper = w.publish_flow("looper", {"type": "trigger.task", "config": {"on": ["created"], "project": "LP"}},
                                [{"id": "cmd", "type": "action.command", "config": {"command": 'todo add "again" -p LP'}}], ["tasks:use", "commands:execute"])
        w.add_flow_member("LP", looper)
        w.until(lambda: len(w.flows.triggers.index.match("task:created")) == 1, "the index")
        w.new_task("ann", "LP", title="start")
        run = w.until(lambda: (w.runs_of("looper") or [None])[0], "the first run")
        assert w.finished_run(run["id"])["status"] == "completed"
        w.sleep(0.7)
        assert len(w.runs_of("looper")) == 1
        second = w.api("get", "/tasks/LP-2", "ann").json()
        match(second, {"title": "again", "source": "flows", "reporter": {"name": "Flow: looper"}})
        created = [e for e in w.of_type("task:created") if e.data["ref"] == "LP-2"]
        assert len(created) == 1 and created[0].hops == 1
        assert created[0].data["actor"]["flowId"] == looper


@pytest.mark.parametrize("order", ORDERS)
def test_m1_a_command_of_a_flow_that_is_not_a_member_of_the_project_is_refused(order):
    with both(order=order, users=USERS, commands=True) as w:
        w.new_project("ann", "LP")
        w.publish_flow("outsider", MANUAL, [{"id": "cmd", "type": "action.command", "config": {"command": 'todo add "nope" -p LP'}}], ["tasks:use", "commands:execute"])
        run_id = w.start_run("outsider")
        assert w.finished_run(run_id)["status"] == "failed"
        assert w.api("get", "/tasks/LP-1", "ann").status_code == 404


def _maker(w: Both, name: str, count: int) -> str:
    return w.publish_flow(name, MANUAL, [{"id": f"make{i}", "type": "tasks.create", "config": {"project": "LM", "title": f"{name} {i}"}} for i in range(count)])


@pytest.mark.parametrize("order", ORDERS)
def test_m2_the_3rd_tasks_create_of_a_run_fails_with_limit_reached_when_flow_tasks_per_run_is_2(order):
    with both(order=order, users=USERS, tasks_settings={"flowTasksPerRun": 2, "flowTasksPerHour": 0}) as w:
        w.new_project("ann", "LM")
        id_ = _maker(w, "three", 3)
        w.add_flow_member("LM", id_)
        run = w.finished_run(w.start_run("three"))
        assert run["status"] == "failed"
        match(run["error"], {"code": "limit_reached", "nodeId": "make2"})
        assert w.api("get", "/tasks?project=LM", "ann").json()["total"] == 2


@pytest.mark.parametrize("order", ORDERS)
def test_m2_flow_tasks_per_hour_counts_over_runs_of_the_flow(order):
    with both(order=order, users=USERS, tasks_settings={"flowTasksPerRun": 0, "flowTasksPerHour": 3}) as w:
        w.new_project("ann", "LM")
        id_ = _maker(w, "two", 2)
        w.add_flow_member("LM", id_)
        assert w.finished_run(w.start_run("two"))["status"] == "completed"
        b = w.finished_run(w.start_run("two"))
        assert b["status"] == "failed" and b["error"]["code"] == "limit_reached"
        assert w.api("get", "/tasks?project=LM", "ann").json()["total"] == 3


def test_m2_the_defaults_are_100_per_run_and_1000_per_hour():
    assert [DEFAULT_FLOW_TASKS_PER_RUN, DEFAULT_FLOW_TASKS_PER_HOUR] == [100, 1000]


@pytest.mark.parametrize("store", ["memory", "sql"])
def test_m3_a_retried_step_makes_one_task_one_event_one_comment_and_an_aborted_step_writes_nothing(store):
    with both(store=store, users=USERS) as w:
        w.new_project("ann", "RB")
        id_ = w.publish_flow("retry", MANUAL, NOOP)
        w.add_flow_member("RB", id_)
        first = run_step(w, "tasks.create", id_, {"project": "RB", "title": "Once"})
        again = run_step(w, "tasks.create", id_, {"project": "RB", "title": "Once"})
        assert again.output["ref"] == first.output["ref"]
        assert first.output["sourceRef"] == "run-1:s:1"
        assert w.api("get", "/tasks?project=RB", "ann").json()["total"] == 1
        w.sleep(0.05)
        assert len(w.of_type("task:created")) == 1
        nxt = run_step(w, "tasks.create", id_, {"project": "RB", "title": "Once"}, idempotency_key="run-1:s:2", visit=2)
        assert nxt.output["ref"] != first.output["ref"]
        for _ in range(2):
            run_step(w, "tasks.comment", id_, {"ref": first.output["ref"], "body": "hello"}, idempotency_key="run-1:c:1")
        assert w.api("get", f"/tasks/{first.output['ref']}/comments", "ann").json()["total"] == 1
        w.sleep(0.05)
        assert len(w.of_type("task:commented")) == 1
        stopped = asyncio.Event()
        stopped.set()
        assert step_fails(w, "tasks.create", id_, {"project": "RB", "title": "Never"}, cancellation_event=stopped, idempotency_key="run-1:z:1").code == "aborted"
        assert step_fails(w, "tasks.comment", id_, {"ref": first.output["ref"], "body": "never"}, cancellation_event=stopped).code == "aborted"
        assert w.api("get", "/tasks?project=RB", "ann").json()["total"] == 2


@pytest.mark.parametrize("store", ["memory", "sql"])
def test_m3_a_real_run_names_run_node_and_visit_and_a_second_execution_of_the_same_visit_answers_the_existing_task(store):
    with both(store=store, users=USERS) as w:
        w.new_project("ann", "RB")
        id_ = w.publish_flow("twice", MANUAL, [{"id": "make", "type": "tasks.create", "config": {"project": "RB", "title": "Late"}}])
        w.add_flow_member("RB", id_)
        run = w.finished_run(w.start_run("twice"))
        task = w.api("get", "/tasks/RB-1", "ann").json()
        assert task["sourceRef"] == f"{run['id']}:make:1"
        # the retry: the same node and visit run again (a late commit, a step timeout); it answers the task that is there and makes none
        again = run_step(w, "tasks.create", id_, {"project": "RB", "title": "Late"}, idempotency_key=f"{run['id']}:make:1", visit=1)
        assert again.output["ref"] == "RB-1" and again.output["sourceRef"] == task["sourceRef"]
        assert w.api("get", "/tasks?project=RB", "ann").json()["total"] == 1


@pytest.mark.parametrize("store", ["memory", "sql"])
def test_m2_the_has_this_step_task_check_matches_the_key_exactly_visit_1_is_not_visit_10(store):
    with both(store=store, users=USERS, tasks_settings={"flowTasksPerRun": 1, "flowTasksPerHour": 0}) as w:
        w.new_project("ann", "RB")
        id_ = w.publish_flow("limited", MANUAL, NOOP)
        w.add_flow_member("RB", id_)
        made = run_step(w, "tasks.create", id_, {"project": "RB", "title": "ten"}, idempotency_key="run-1:s:10", visit=10)
        assert made.output["sourceRef"] == "run-1:s:10"
        # the run is at its limit; visit 1 is another step run, not the retry of visit 10
        assert step_fails(w, "tasks.create", id_, {"project": "RB", "title": "one"}, idempotency_key="run-1:s:1", visit=1).code == "limit_reached"
        # the retry of visit 10 still answers the task that is there, although the run is at its limit
        assert run_step(w, "tasks.create", id_, {"project": "RB", "title": "ten"}, idempotency_key="run-1:s:10", visit=10).output["ref"] == made.output["ref"]


def _parked(w: Both, name: str = "waiter") -> tuple[str, str, dict]:
    project = w.new_project("ann", "RB", private=True)
    w.new_task("ann", "RB")
    id_ = w.publish_flow(name, MANUAL, [{"id": "hold", "type": "tasks.wait", "config": {"ref": "RB-1", "category": "done", "timeout": "1h"}}])
    w.add_flow_member("RB", id_)
    run_id = w.start_run(name)
    w.waiting_run(run_id)
    return id_, run_id, project


@pytest.mark.parametrize("order", ORDERS)
def test_access_lost_removing_the_flow_from_the_project_fails_the_parked_wait_with_forbidden_at_once_and_drops_its_rows(order):
    with both(order=order, users=USERS) as w:
        _id, run_id, _project = _parked(w)
        assert len(w.run(w.flows.store.event_waits_of_types(["task:moved"]))) == 1
        members = [{"kind": m["kind"], "subjectId": m["subjectId"], "role": m["role"]} for m in w.api("get", "/projects/RB/members", "root").json()["items"] if m["kind"] != "flow"]
        expect(w.api("put", "/projects/RB/members", "root", {"members": members}), 200)
        run = w.finished_run(run_id)
        assert run["status"] == "failed" and run["error"]["code"] == "forbidden"
        assert w.run(w.flows.store.event_waits_of_types(WAIT_TYPES)) == []


@pytest.mark.parametrize("order", ORDERS)
def test_access_lost_taken_away_without_a_members_change_the_next_event_says_forbidden(order):
    with both(order=order, users=USERS) as w:
        id_, run_id, project = _parked(w)
        w.run(w.tasks.store.remove_members_of("flow", id_))
        expect(w.api("post", "/tasks/RB-1/move", "ann", {"statusId": status_id(project, "Review")}), 200)
        run = w.finished_run(run_id)
        assert run["status"] == "failed" and run["error"]["code"] == "forbidden"


@pytest.mark.parametrize("order", ORDERS)
def test_deleting_the_flow_with_a_parked_wait_cancels_the_run_drops_the_rows_and_removes_the_memberships(order):
    with both(order=order, users=USERS) as w:
        id_, _run_id, _project = _parked(w, "doomed")
        w.run(w.flows.service.remove(SYSTEM_CALLER, id_, {"force": True}))
        w.until(lambda: len(w.run(w.flows.store.event_waits_of_types(["task:moved"]))) == 0, "the rows to go")
        assert w.run(w.tasks.store.memberships_of("flow", id_)) == []


@pytest.mark.parametrize("order", ORDERS)
def test_a_wait_that_leaves_by_an_event_drops_the_rows_of_the_other_event_types_of_that_visit(order):
    with both(order=order, users=USERS) as w:
        project = w.new_project("ann", "RB")
        w.new_task("ann", "RB")
        w.new_task("ann", "RB")
        id_ = w.publish_flow("two-waits", MANUAL, [
            {"id": "first", "type": "tasks.wait", "config": {"ref": "RB-1", "category": "done", "timeout": "1h"}},
            {"id": "second", "type": "tasks.wait", "config": {"ref": "RB-2", "category": "done", "timeout": "1h"}}])
        w.add_flow_member("RB", id_)
        run_id = w.start_run("two-waits")
        w.waiting_run(run_id)
        assert len(w.run(w.flows.store.event_waits_of_types(WAIT_TYPES))) == 3
        expect(w.api("post", "/tasks/RB-1/move", "ann", {"statusId": status_id(project, "Done")}), 200)
        w.until(lambda: any(r["stepId"] == "second" for r in w.run(w.flows.store.event_waits_of_types(["task:moved"]))), "the second wait")
        rows = w.run(w.flows.store.event_waits_of_types(WAIT_TYPES))
        assert [r["stepId"] for r in rows] == ["second", "second", "second"]


@pytest.mark.parametrize("order", ORDERS)
def test_the_re_read_after_registering_sees_a_move_that_happened_before_the_wait_listened(order):
    with both(order=order, users=USERS) as w:
        project = w.new_project("ann", "RB")
        w.new_task("ann", "RB")
        id_ = w.publish_flow("racer", MANUAL, NOOP)
        w.add_flow_member("RB", id_)
        registered = {"n": 0}

        async def wait(specs: Any, until: str, data: Any = None) -> None:
            registered["n"] += 1
            # the task is moved after the step read it and before its wait listens: the event is lost to the wait
            await asyncio.get_running_loop().run_in_executor(None, lambda: expect(w.api("post", "/tasks/RB-1/move", "ann", {"statusId": status_id(project, "Done")}), 200))

        async def clear() -> None:
            return None

        events = FlowStepEvents(wait=wait, clear=clear)
        result = w.run(step_of(w, "tasks.wait").execute(step_context(id_, "racer", ["tasks:use"], {"ref": "RB-1", "category": "done", "timeout": "1m"}, events=events)))
        assert registered["n"] == 1
        assert result.port == "out"
        assert getattr(result, "wait", None) is None


@pytest.mark.parametrize("order", ORDERS)
def test_a_task_reopened_before_the_moved_event_is_judged_still_counts_the_move_is_judged_by_where_it_went(order):
    with both(order=order, users=USERS) as w:
        project = w.new_project("ann", "RB")
        w.new_task("ann", "RB")
        id_ = w.publish_flow("quick", MANUAL, [{"id": "hold", "type": "tasks.wait", "config": {"ref": "RB-1", "category": "done", "timeout": "1h"}}])
        w.add_flow_member("RB", id_)
        expect(w.api("post", "/tasks/RB-1/move", "ann", {"statusId": status_id(project, "Done")}), 200)
        expect(w.api("post", "/tasks/RB-1/move", "ann", {"statusId": status_id(project, "Review")}), 200)
        task = w.api("get", "/tasks/RB-1", "ann").json()
        event = create_qd_event("task:moved", {"taskId": task["id"], "ref": "RB-1", "projectKey": "RB", "toStatusId": status_id(project, "Done"), "toCategory": "done"})
        parked = FlowParkedWait(run_id="r", node_id="hold", visit=1, flow={"id": id_, "name": "quick"}, permissions=["tasks:use"], data={"taskId": task["id"], "ref": "RB-1", "target": {"category": "done"}})
        result = w.run(step_of(w, "tasks.wait").resolve_wait(event, parked))
        assert result is not None and result["port"] == "out"


@pytest.mark.parametrize("order", ORDERS)
def test_people_in_step_configs_assignees_as_ids_or_as_names_with_or_without_at(order):
    with both(order=order, users={**USERS, "cy": ["tasks:use"]}) as w:
        w.new_project("ann", "RB")
        id_ = w.publish_flow("people", MANUAL, NOOP)
        w.add_flow_member("RB", id_)
        by_id = run_step(w, "tasks.create", id_, {"project": "RB", "title": "ids", "assignees": [w.ids["bob"]]}, idempotency_key="r:a:1")
        assert [a["id"] for a in by_id.output["assignees"]] == [w.ids["bob"]]
        by_name = run_step(w, "tasks.create", id_, {"project": "RB", "title": "names", "assignees": ["@bob", "cy"]}, idempotency_key="r:a:2")
        assert sorted(a["id"] for a in by_name.output["assignees"]) == sorted([w.ids["bob"], w.ids["cy"]])
        run_step(w, "tasks.update", id_, {"ref": "RB-1", "assignees": [w.ids["cy"]]}, idempotency_key="r:u:1")
        updated = run_step(w, "tasks.update", id_, {"ref": "RB-1", "addAssignees": ["bob"]}, idempotency_key="r:u:2")
        assert sorted(a["id"] for a in updated.output["assignees"]) == sorted([w.ids["bob"], w.ids["cy"]])
        assert step_fails(w, "tasks.create", id_, {"project": "RB", "title": "x", "assignees": ["nobody"]}, idempotency_key="r:a:3").code == "invalid_field"


@pytest.mark.parametrize("order", ORDERS)
def test_l1_the_list_scope_of_a_flow_sees_no_public_project_a_flow_sees_a_project_only_as_a_member(order):
    from qodalis_server_tasks.service import TasksCaller

    with both(order=order, users=USERS) as w:
        w.new_project("ann", "PUB")
        caller = TasksCaller(user_name="flow:x", permissions=["tasks:use"], can=lambda p: p == "tasks:use", flow={"id": "f-x", "name": "x"})
        assert w.run(w.tasks.service.list_projects(caller, {}))["total"] == 0
        assert w.run(w.tasks.service.list_projects(TASKS_SYSTEM, {}))["total"] == 1


@pytest.mark.parametrize("order", ORDERS)
def test_l5_a_template_in_a_trigger_task_setting_is_an_error(order):
    with both(order=order, users=USERS) as w:
        flow = w.run(w.flows.service.create(SYSTEM_CALLER, {"name": "templated", "definition": {"schema": 1, "permissions": ["tasks:use"], "nodes": [
            {"id": "trigger", "type": "trigger.task", "config": {"on": ["created"], "project": "{{ vars.key }}"}}, {"id": "finish", "type": "control.end", "config": {}}],
            "edges": [{"id": "e1", "from": "trigger", "to": "finish", "port": "out"}]}}))
        assert any(i["severity"] == "error" and i.get("nodeId") == "trigger" and i.get("field") == "project" for i in flow["issues"])


@pytest.mark.parametrize("order", ORDERS)
def test_s1_two_todo_add_commands_in_one_run_make_two_tasks(order):
    """Only a step's own ``tasks.create`` (key ``<runId>:<nodeId>:<visit>``) is looked up; a command or tool gets ``sourceRef`` = the run id and is never deduplicated."""
    with both(order=order, users=USERS, commands=True) as w:
        w.new_project("ann", "LP")
        f = w.publish_flow("twice", MANUAL, [
            {"id": "a", "type": "action.command", "config": {"command": 'todo add "first" -p LP'}},
            {"id": "b", "type": "action.command", "config": {"command": 'todo add "second" -p LP'}},
        ], ["tasks:use", "commands:execute"])
        w.add_flow_member("LP", f)
        run = w.finished_run(w.start_run("twice"))
        assert run["status"] == "completed"
        titles = sorted(t["title"] for t in w.api("get", "/tasks?project=LP", "ann").json()["items"])
        assert titles == ["first", "second"]
        refs = {w.api("get", f"/tasks/LP-{n}", "ann").json()["sourceRef"] for n in (1, 2)}
        assert refs == {run["id"]}
        assert len(w.of_type("task:created")) == 2


@pytest.mark.parametrize("order", ORDERS)
def test_a_membership_of_a_flow_deleted_while_tasks_was_not_listening_is_pruned_by_the_cleanup_and_a_live_flow_stays(order):
    with both(order=order, users=USERS) as w:
        w.new_project("ann", "RB")
        live = w.publish_flow("alive", MANUAL, NOOP)
        w.add_flow_member("RB", live)
        project = w.run(w.tasks.store.get_project({"key": "RB"}))
        members = w.run(w.tasks.store.get_members(project["id"]))
        w.run(w.tasks.store.replace_members(project["id"], [*members, {"projectId": project["id"], "kind": "flow", "subjectId": "f-deleted-long-ago", "role": "member"}], "2026-12-27T10:00:00.000Z"))
        assert w.run(w.tasks.store.flow_member_ids()) == sorted([live, "f-deleted-long-ago"])
        w.run(w.tasks.cleanup())
        assert w.run(w.tasks.store.flow_member_ids()) == [live]
