"""Approvals in My work (spec sections 8 and 19): the flows plugin registers a provider with the tasks plugin; one item per open task for people the person
may act on, in the totals and the count, dropped from the cached count when a task opens or closes.  And each plugin alone: nothing registered, nothing
broken, flows' own Approvals unchanged (Node: tasks-flows-approvals.test.ts)."""

from __future__ import annotations

import re
from typing import Any

import pytest

from qodalis_server_flows import SYSTEM_CALLER
from qodalis_server_flows.store import PageRequest

from .tasks_api_helpers import expect, match
from .tasks_flows_helpers import ORDERS, Both, both

USERS = {
    "ann": ["tasks:use", "flows:tasks"],
    "bob": ["tasks:use", "flows:tasks"],
    "cy": ["tasks:use"],
    "dan": ["tasks:use", "flows:tasks", "ops:approve"],
}


def approval_flow(actors: dict, title: str = "Approve {{ trigger.input.what }}", due: str | None = None) -> dict:
    return {
        "schema": 1,
        "nodes": [
            {"id": "trigger", "type": "trigger.manual", "config": {"params": [{"name": "what", "type": "string", "default": "a refund"}]}},
            {"id": "ask", "type": "human.task", "config": {"title": title, "actors": actors, **({"due": due} if due else {})}},
            {"id": "yes", "type": "control.end", "config": {"output": {"result": "approved"}}},
            {"id": "no", "type": "control.end", "config": {"output": {"result": "rejected"}}},
        ],
        "edges": [{"id": "e1", "from": "trigger", "to": "ask", "port": "out"}, {"id": "e2", "from": "ask", "to": "yes", "port": "approve"}, {"id": "e3", "from": "ask", "to": "no", "port": "reject"}],
    }


def open_approval(w: Both, name: str, actors: dict, what: str = "a refund") -> dict:
    flow = w.run(w.flows.service.create(SYSTEM_CALLER, {"name": name, "definition": approval_flow(actors)}))
    w.run(w.flows.service.publish(SYSTEM_CALLER, flow["id"], {}))
    run_id = w.run(w.flows.service.start_run(name, {"input": {"what": what}}, SYSTEM_CALLER))["runId"]
    w.waiting_run(run_id)
    task = w.run(w.flows.store.list_tasks(run=run_id, paging=PageRequest.of(1, 5)))["items"][0]
    return {"runId": run_id, "taskId": task["id"]}


def count_of(w: Both, who: str) -> Any:
    return w.api("get", "/my-work/count", who).json()


@pytest.mark.parametrize("order", ORDERS)
def test_one_item_per_open_task_the_person_may_act_on_in_the_totals_and_the_count_nobody_else_sees_it(order):
    with both(order=order, users=USERS) as w:
        mine = open_approval(w, "for-ann", {"users": ["ann"]}, "Q4")
        open_approval(w, "for-ops", {"permission": "ops:approve"}, "the server")
        ann = w.api("get", "/my-work", "ann").json()
        assert ann["unavailable"] == []
        match(ann["totals"], {"assigned": 0, "approval": 1})
        assert ann["total"] == 1 and len(ann["items"]) == 1
        item = ann["items"][0]
        assert item.pop("createdAt")
        assert item == {"kind": "approval", "id": mine["taskId"], "title": "Approve Q4", "subtitle": "for-ann", "url": f"/x/flows/tasks/{mine['taskId']}", "dueAt": None, "priority": None, "state": "open", "source": "flows"}
        assert len(w.api("get", "/my-work?kind=approval", "ann").json()["items"]) == 1
        assert w.api("get", "/my-work?kind=assigned", "ann").json()["items"] == []
        for who in ("bob", "cy"):
            body = w.api("get", "/my-work", who).json()
            assert body["total"] == 0 and body["totals"]["approval"] == 0 and body["items"] == []
        dan = w.api("get", "/my-work", "dan").json()
        assert [i["subtitle"] for i in dan["items"]] == ["for-ops"]
        match(count_of(w, "dan"), {"total": 1, "totals": {"approval": 1}})


@pytest.mark.parametrize("order", ORDERS)
def test_a_task_someone_else_claimed_is_no_longer_an_item_or_a_count_for_the_other_actors(order):
    with both(order=order, users=USERS) as w:
        t = open_approval(w, "shared", {"users": ["ann", "bob"]})
        assert count_of(w, "bob")["totals"]["approval"] == 1
        expect(w.flow_api("post", f"/tasks/{t['taskId']}/claim", "ann"), 200)
        w.until(lambda: count_of(w, "bob")["totals"]["approval"] == 0, "the count of bob to drop", 2)
        assert w.api("get", "/my-work?kind=approval", "bob").json()["items"] == []
        ann = w.api("get", "/my-work?kind=approval", "ann").json()
        assert [i["state"] for i in ann["items"]] == ["claimed"]
        assert count_of(w, "ann")["totals"]["approval"] == 1


@pytest.mark.parametrize("order", ORDERS)
def test_a_claimed_and_a_finished_task_the_count_follows_at_once_although_it_is_cached(order):
    with both(order=order, users=USERS) as w:
        a = open_approval(w, "for-ann", {"users": ["ann"]})
        match(count_of(w, "ann"), {"total": 1, "totals": {"approval": 1}})
        b = open_approval(w, "for-ann-too", {"users": ["ann"]}, "another")
        w.until(lambda: count_of(w, "ann")["totals"]["approval"] == 2, "the count to follow the new task", 2)
        expect(w.flow_api("post", f"/tasks/{a['taskId']}/claim", "ann"), 200)
        claimed = next(i for i in w.api("get", "/my-work?kind=approval", "ann").json()["items"] if i["id"] == a["taskId"])
        assert claimed["state"] == "claimed"
        expect(w.flow_api("post", f"/tasks/{a['taskId']}/complete", "ann", {"outcome": "approve"}), 200)
        w.until(lambda: count_of(w, "ann")["totals"]["approval"] == 1, "the count to follow the decision", 2)
        assert [i["id"] for i in w.api("get", "/my-work", "ann").json()["items"]] == [b["taskId"]]
        expect(w.flow_api("post", f"/tasks/{b['taskId']}/complete", "ann", {"outcome": "reject"}), 200)
        w.until(lambda: count_of(w, "ann")["total"] == 0, "the count to reach zero", 2)
        assert w.api("get", "/my-work", "ann").json()["items"] == []
        assert w.get_run(a["runId"])["status"] == "completed"
        assert w.flow_api("get", "/tasks?status=completed", "ann").json()["total"] == 2


@pytest.mark.parametrize("order", ORDERS)
def test_a_task_with_a_deadline_shows_it_as_due_at_and_items_sit_with_the_tasks_of_the_person(order):
    with both(order=order, users=USERS) as w:
        w.new_project("ann", "RB")
        w.new_task("ann", "RB", title="mine", assignees=["ann"], priority="low")
        flow = w.run(w.flows.service.create(SYSTEM_CALLER, {"name": "dated", "definition": approval_flow({"users": ["ann"]}, "Approve it", "2d")}))
        w.run(w.flows.service.publish(SYSTEM_CALLER, flow["id"], {}))
        run_id = w.run(w.flows.service.start_run("dated", {}, SYSTEM_CALLER))["runId"]
        w.waiting_run(run_id)
        work = w.api("get", "/my-work", "ann").json()
        match(work["totals"], {"assigned": 1, "approval": 1})
        assert work["total"] == sum(work["totals"].values())
        approval = next(i for i in work["items"] if i["kind"] == "approval")
        assert re.match(r"^\d{4}-\d{2}-\d{2}T", approval["dueAt"])
        assert sorted(i["kind"] for i in work["items"]) == ["approval", "assigned", "watching"]


def test_tasks_alone_my_work_has_no_approvals_asking_for_the_kind_is_refused():
    with both(only="tasks", users=USERS) as w:
        w.new_project("ann", "RB")
        work = w.api("get", "/my-work", "ann").json()
        assert "approval" not in work["totals"] and work["unavailable"] == []
        assert w.api("get", "/my-work?kind=approval", "ann").status_code == 400
        assert w.tasks.service.my_work.sources() == []
        assert "approval" not in count_of(w, "ann")["totals"]


def test_flows_alone_approvals_work_as_before_the_catalog_has_no_tasks_steps_and_nothing_was_registered():
    with both(only="flows", users=USERS) as w:
        catalog = w.flows.service.step_catalog(SYSTEM_CALLER)
        assert not any(e["group"] == "Tasks" or e["type"] == "trigger.task" for e in catalog)
        mine = open_approval(w, "for-ann", {"users": ["ann"]})
        body = w.flow_api("get", "/tasks", "ann").json()
        assert body["total"] == 1 and body["items"][0]["id"] == mine["taskId"]
        assert w.flow_api("get", "/tasks/count", "ann").json()["open"] == 1
        flow = w.run(w.flows.service.create(SYSTEM_CALLER, {"name": "uses-tasks", "definition": {"schema": 1, "permissions": ["tasks:use"], "nodes": [
            {"id": "trigger", "type": "trigger.manual", "config": {}}, {"id": "s", "type": "tasks.create", "config": {"project": "RB", "title": "x"}}], "edges": [{"id": "e1", "from": "trigger", "to": "s", "port": "out"}]}}))
        assert "unknown_type" in [i["code"] for i in flow["issues"]]
