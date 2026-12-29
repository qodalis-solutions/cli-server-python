"""The trigger ``trigger.task`` with both plugins mounted, in either order: the kinds it listens to, its filters, the membership rule, the shape of the run's
input, no self-trigger, and a chain of flows that stops at depth 5 (Node: tasks-flows-trigger.test.ts)."""

from __future__ import annotations

from typing import Any

import pytest

from qodalis_server_flows import SYSTEM_CALLER

from .tasks_api_helpers import expect, match
from .tasks_flows_helpers import ORDERS, Both, both, status_id

USERS = {"ann": ["tasks:use", "flows:read"], "bob": ["tasks:use"]}
NOOP = [{"id": "noop", "type": "control.set", "config": {"values": {}}}]


def input_of(w: Both, flow: str, index: int = 0) -> Any:
    return w.get_run(w.runs_of(flow)[index]["id"])["input"]


def quiet(w: Both) -> None:
    w.sleep(0.5)
    w.run(w.flows.triggers.flush())


def index_has(w: Both, event: str, n: int) -> Any:
    return w.until(lambda: len(w.flows.triggers.index.match(event)) == n, "the index")


@pytest.mark.parametrize("order", ORDERS)
def test_starts_on_created_moved_to_a_status_by_name_to_a_category_and_commented_with_the_input(order):
    with both(order=order, users=USERS) as w:
        p = w.new_project("ann", "RB")

        def on(name: str, config: dict) -> str:
            id_ = w.publish_flow(name, {"type": "trigger.task", "config": {"project": "RB", **config}}, NOOP)
            w.add_flow_member("RB", id_)
            return id_

        on("on-created", {"on": ["created"]})
        on("on-review", {"on": ["moved"], "toStatus": "REVIEW"})
        on("on-done", {"on": ["moved"], "toCategory": "done"})
        on("on-comment", {"on": ["commented"]})
        index_has(w, "task:moved", 2)

        task = w.new_task("ann", "RB", title="Plan")
        w.until(lambda: len(w.runs_of("on-created")) == 1, "the created run")
        created = input_of(w, "on-created")
        match(created, {"event": "created", "task": {"ref": "RB-1", "title": "Plan", "status": {"name": "Backlog"}, "reporter": {"name": "ann"}, "projectKey": "RB"}, "actor": {"name": "ann", "kind": "user"}})
        assert "watching" not in created["task"] and "comment" not in created

        expect(w.api("post", f"/tasks/{task['ref']}/move", "ann", {"statusId": status_id(p, "Review")}), 200)
        w.until(lambda: len(w.runs_of("on-review")) == 1, "the review run")
        match(input_of(w, "on-review"), {"event": "moved", "task": {"status": {"name": "Review"}}})
        expect(w.api("post", f"/tasks/{task['ref']}/move", "ann", {"statusId": status_id(p, "Done")}), 200)
        w.until(lambda: len(w.runs_of("on-done")) == 1, "the done run")
        expect(w.api("post", f"/tasks/{task['ref']}/move", "ann", {"statusId": status_id(p, "Cancelled")}), 200)
        w.until(lambda: len(w.runs_of("on-done")) == 2, "the second done run (Cancelled is done too)")
        expect(w.api("post", f"/tasks/{task['ref']}/comments", "bob", {"body": "looks good"}), 403)
        comment = w.api("post", f"/tasks/{task['ref']}/comments", "ann", {"body": "looks good"})
        assert comment.status_code == 201
        w.until(lambda: len(w.runs_of("on-comment")) == 1, "the comment run")
        match(input_of(w, "on-comment"), {"event": "commented", "comment": {"id": comment.json()["id"], "body": "looks good", "author": {"name": "ann"}}, "task": {"ref": "RB-1"}})
        quiet(w)
        # an edited comment is not a new one; the moves to Review and the created event did not start the other flows
        expect(w.api("put", f"/tasks/{task['ref']}/comments/{comment.json()['id']}", "ann", {"body": "looks great"}), 200)
        quiet(w)
        assert len(w.runs_of("on-comment")) == 1 and len(w.runs_of("on-created")) == 1 and len(w.runs_of("on-review")) == 1
        run = w.runs_of("on-created")[0]
        assert w.get_run(run["id"])["trigger"]["input"]["task"]["ref"] == "RB-1"


@pytest.mark.parametrize("order", ORDERS)
def test_fires_only_for_a_project_the_flow_is_a_member_of_any_role_and_only_for_the_project_it_names(order):
    with both(order=order, users=USERS) as w:
        w.new_project("ann", "RB")
        w.new_project("ann", "OPS")
        id_ = w.publish_flow("watcher", {"type": "trigger.task", "config": {"on": ["created"], "project": "RB"}}, NOOP)
        index_has(w, "task:created", 1)
        w.new_task("ann", "RB", title="before the membership")
        quiet(w)
        assert w.runs_of("watcher") == []
        w.add_flow_member("RB", id_, "viewer")
        w.add_flow_member("OPS", id_, "member")
        w.new_task("ann", "OPS", title="another project")
        w.new_task("ann", "RB", title="after, as a viewer")
        w.until(lambda: len(w.runs_of("watcher")) == 1, "the run of a viewer flow")
        quiet(w)
        assert len(w.runs_of("watcher")) == 1
        assert input_of(w, "watcher")["task"]["title"] == "after, as a viewer"
        # removing it from the project stops it
        expect(w.api("put", "/projects/RB/members", "ann", {"members": [{"kind": "user", "subjectId": "ann", "role": "admin"}]}), 200)
        w.new_task("ann", "RB", title="after it left")
        quiet(w)
        assert len(w.runs_of("watcher")) == 1
        # tasks:admin granted to the flow does not make it a member
        w.publish_flow("admin-watcher", {"type": "trigger.task", "config": {"on": ["created"], "project": "RB"}}, NOOP, ["tasks:use", "tasks:admin"])
        w.sleep(0.3)
        w.new_task("ann", "RB", title="the admin flow is not a member")
        quiet(w)
        assert w.runs_of("admin-watcher") == []


@pytest.mark.parametrize("order", ORDERS)
def test_a_flow_never_starts_itself_with_its_own_change_and_a_chain_of_flows_stops_at_depth_5(order):
    with both(order=order, users=USERS) as w:
        w.new_project("ann", "AAA")
        w.new_project("ann", "BBB")
        own = w.publish_flow("selfish", {"type": "trigger.task", "config": {"on": ["created"], "project": "AAA"}}, [{"id": "again", "type": "tasks.create", "config": {"project": "AAA", "title": "made by the flow"}}])
        w.add_flow_member("AAA", own)
        w.new_task("ann", "AAA", title="by a person")
        w.until(lambda: len(w.runs_of("selfish")) >= 1 and w.api("get", "/tasks/AAA-2", "ann").status_code == 200, "the flow made its task")
        quiet(w)
        assert len(w.runs_of("selfish")) == 1
        assert w.api("get", "/tasks?project=AAA", "ann").json()["total"] == 2
        w.run(w.flows.service.set_enabled(SYSTEM_CALLER, own, False))
        w.sleep(0.2)

        a = w.publish_flow("ping", {"type": "trigger.task", "config": {"on": ["created"], "project": "AAA"}}, [{"id": "make", "type": "tasks.create", "config": {"project": "BBB", "title": "ping from {{ trigger.input.task.ref }}"}}])
        b = w.publish_flow("pong", {"type": "trigger.task", "config": {"on": ["created"], "project": "BBB"}}, [{"id": "make", "type": "tasks.create", "config": {"project": "AAA", "title": "pong from {{ trigger.input.task.ref }}"}}])
        for flow_id in (a, b):
            w.add_flow_member("AAA", flow_id)
            w.add_flow_member("BBB", flow_id)
        index_has(w, "task:created", 2)
        w.events.clear()
        dropped = w.flows.triggers.dropped
        w.new_task("ann", "BBB", title="the first of the chain")
        w.until(lambda: len(w.runs_of("ping")) + len(w.runs_of("pong")) >= 5, "five runs")
        quiet(w)
        pings, pongs = w.runs_of("ping"), w.runs_of("pong")
        assert len(pings) + len(pongs) == 5
        assert sorted(r["hops"] for r in pongs) == [0, 2, 4]
        assert sorted(r["hops"] for r in pings) == [1, 3]
        for r in [*pings, *pongs]:
            assert w.finished_run(r["id"])["status"] == "completed"
        assert [e.hops for e in w.of_type("task:created")] == [0, 1, 2, 3, 4, 5]
        assert w.flows.triggers.dropped > dropped
        assert w.api("get", "/tasks?project=AAA", "ann").json()["total"] == 2 + 3
        assert w.api("get", "/tasks?project=BBB", "ann").json()["total"] == 1 + 2
