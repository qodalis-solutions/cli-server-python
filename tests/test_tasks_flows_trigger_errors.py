"""The last trigger error of a ``trigger.task`` flow (refusals its owner must fix) and the Console module's menu badge declaration (Node: tasks-flows-trigger-errors.test.ts)."""

from __future__ import annotations

import pytest

from qodalis_server_flows import SYSTEM_CALLER
from qodalis_server_tasks.console_page import TASKS_CONSOLE_PAGE

from .tasks_api_helpers import match
from .tasks_flows_helpers import ORDERS, both

USERS = {"ann": ["tasks:use", "flows:read"]}
NOOP = [{"id": "noop", "type": "control.set", "config": {"values": {}}}]


def test_the_console_module_declares_the_menu_badge():
    assert TASKS_CONSOLE_PAGE["widgets"] == ["menu"]


@pytest.mark.parametrize("order", ORDERS)
def test_a_flow_without_tasks_use_is_forbidden_a_non_member_is_not_member_and_a_member_starts_and_has_none(order):
    with both(order=order, users=USERS) as w:
        w.new_project("ann", "RB")
        nogrant = w.publish_flow("nogrant", {"type": "trigger.task", "config": {"on": ["created"], "project": "RB"}}, NOOP, [])
        w.add_flow_member("RB", nogrant)
        lonely = w.publish_flow("lonely", {"type": "trigger.task", "config": {"on": ["created"], "project": "RB"}}, NOOP)
        fine = w.publish_flow("fine", {"type": "trigger.task", "config": {"on": ["created"], "project": "RB"}}, NOOP)
        w.add_flow_member("RB", fine)
        w.until(lambda: len(w.flows.triggers.index.match("task:created")) == 3, "the index")
        w.new_task("ann", "RB", title="a secret title")
        w.until(lambda: len(w.runs_of("fine")) == 1, "the member flow runs")

        def read(flow_id: str) -> dict:
            return w.until(lambda: w.run(w.flows.service.get(SYSTEM_CALLER, flow_id)).get("lastTriggerError"))

        match(read(nogrant), {"code": "forbidden", "message": "the flow is not granted tasks:use"})
        lonely_error = read(lonely)
        match(lonely_error, {"code": "not_member", "message": "the flow is not a member of the project RB"})
        assert "secret" not in str(lonely_error)
        assert "lastTriggerError" not in w.run(w.flows.service.get(SYSTEM_CALLER, fine))
        listed = w.flow_api("get", "", "root").json()["items"]
        assert next(f for f in listed if f["name"] == "lonely")["lastTriggerError"]["code"] == "not_member"
        # adding the flow and the next event starts it, which clears the error
        w.add_flow_member("RB", lonely)
        w.new_task("ann", "RB")
        w.until(lambda: len(w.runs_of("lonely")) >= 1, "the flow starts once a member")
        w.until(lambda: "lastTriggerError" not in w.run(w.flows.service.get(SYSTEM_CALLER, lonely)), "the error to clear")
