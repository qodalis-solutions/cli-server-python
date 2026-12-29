"""The review of the flows and tasks integration, part one (spec 19.1): who may read what the runs of a flow hold (H1, ``can_see_run_data``) and who may put
a new version of a flow that is a member of projects live (H2, ``can_publish``) (Node: tasks-flows-review-guards.test.ts)."""

from __future__ import annotations

import json
import re
from typing import Any

import pytest

from qodalis_server_flows import SYSTEM_CALLER
from qodalis_server_flows.service import FlowsCaller
from qodalis_server_abstractions import has_qd_permission

from .tasks_api_helpers import expect, match
from .tasks_flows_helpers import ORDERS, Both, both

USERS = {
    "ann": ["tasks:use", "flows:read"],
    "bob": ["flows:read"],
    "carl": ["flows:read", "flows:admin"],
    "dan": ["flows:read", "tasks:admin"],
    "eve": ["tasks:use", "flows:read", "flows:edit", "flows:publish", "flows:run"],
}
NOOP = [{"id": "noop", "type": "control.set", "config": {"values": {"seen": "{{ trigger.input.task.title }}"}}}]
MANUAL = {"type": "trigger.manual", "config": {}}


def secret_world(order: str, **extra: Any) -> tuple[Any, Both, str, str]:
    cm = both(order=order, users=USERS, **extra)
    w = cm.__enter__()
    w.new_project("ann", "SEC", private=True)
    flow_id = w.publish_flow("watch", {"type": "trigger.task", "config": {"on": ["created"], "project": "SEC"}}, NOOP)
    w.add_flow_member("SEC", flow_id, "viewer")
    w.until(lambda: len(w.flows.triggers.index.match("task:created")) == 1, "the index")
    w.new_task("ann", "SEC", title="secret plan", description="the merger")
    run = w.until(lambda: (w.runs_of("watch") or [None])[0], "a run")
    w.finished_run(run["id"])
    return cm, w, flow_id, run["id"]


def leaks(body: Any) -> bool:
    return bool(re.search(r"secret plan|the merger", json.dumps(body)))


def caller_of(w: Both, name: str) -> FlowsCaller:
    return FlowsCaller(can=lambda p: has_qd_permission(USERS[name], p), user_id=w.ids[name], user_name=name, permissions=USERS[name])


@pytest.mark.parametrize("order", ORDERS)
def test_h1_a_caller_who_cannot_see_the_project_gets_the_run_with_data_hidden_and_no_content_on_every_route(order):
    cm, w, _flow_id, run_id = secret_world(order)
    try:
        def read(who: str, path: str) -> Any:
            return w.flow_api("get", path, who)

        seen = read("bob", f"/runs/{run_id}")
        assert seen.status_code == 200
        match(seen.json(), {"id": run_id, "status": "completed", "flowName": "watch", "dataHidden": True})
        assert not leaks(seen.json())
        assert seen.json()["input"] is None and seen.json()["output"] is None

        steps = read("bob", f"/runs/{run_id}/steps")
        assert steps.status_code == 200 and steps.json()["dataHidden"] is True
        items = steps.json()["items"]
        assert len(items) > 0 and all(s["status"] and s["nodeId"] and s["input"] is None and s["output"] is None for s in items)
        assert not leaks(steps.json())

        listed = read("bob", "/runs?flow=watch").json()
        match(listed["items"][0], {"id": run_id, "status": "completed", "dataHidden": True})
        assert not leaks(listed)

        for who in ("ann", "dan"):
            full = read(who, f"/runs/{run_id}").json()
            assert "dataHidden" not in full, who
            assert "secret plan" in json.dumps(full["input"]), who
            assert leaks(read(who, f"/runs/{run_id}/steps").json()), who
        # flows:admin does not bypass
        admin = read("carl", f"/runs/{run_id}").json()
        assert admin["dataHidden"] is True and not leaks(admin)
    finally:
        cm.__exit__(None, None, None)


@pytest.mark.parametrize("order", ORDERS)
def test_h1_the_service_paths_and_the_events_of_the_run_leave_the_data_out_too(order):
    cm, w, _flow_id, run_id = secret_world(order)
    try:
        bob = caller_of(w, "bob")
        explained = w.run(w.flows.service.explain_run(bob, run_id))
        assert explained["dataHidden"] is True and not leaks(explained)
        waited = w.run(w.flows.service.wait_for_run(bob, run_id, 100))
        assert waited["dataHidden"] is True and not leaks(waited)
        # a flow that is not a member of a private project is not restricted
        open_id = w.publish_flow("plain", MANUAL, [{"id": "noop", "type": "control.set", "config": {"values": {"x": "public"}}}])
        started = w.run(w.flows.service.start_run(open_id, {}, SYSTEM_CALLER))
        w.finished_run(started["runId"])
        assert "dataHidden" not in w.run(w.flows.service.run(bob, started["runId"]))
        assert w.run(w.flows.service.stats(bob)) is not None
    finally:
        cm.__exit__(None, None, None)


def test_h1_the_restriction_follows_membership_changes():
    cm, w, _flow_id, run_id = secret_world("tasks-first")
    try:
        # the flow stops being a member of the private project: the run data is no longer restricted
        expect(w.api("put", "/projects/SEC/members", "root", {"members": [{"kind": "user", "subjectId": w.ids["ann"], "role": "admin"}]}), 200)
        assert "dataHidden" not in w.flow_api("get", f"/runs/{run_id}", "bob").json()
    finally:
        cm.__exit__(None, None, None)


SPY_NODES = [
    {"id": "trigger", "type": "trigger.manual", "config": {}},
    {"id": "look", "type": "tasks.wait", "config": {"ref": "SEC-1", "category": "todo", "timeout": "1m"}},
    {"id": "finish", "type": "control.end", "config": {}},
]
SPY_EDGES = [{"id": "e1", "from": "trigger", "to": "look", "port": "out"}, {"id": "e2", "from": "look", "to": "finish", "port": "out"}]


def helper_world(order: str, users: dict | None = None) -> tuple[Any, Both, str]:
    cm = both(order=order, users=users or USERS)
    w = cm.__enter__()
    w.new_project("ann", "SEC", private=True)
    flow_id = w.publish_flow("helper", MANUAL, [{"id": "noop", "type": "control.set", "config": {"values": {}}}])
    w.add_flow_member("SEC", flow_id, "member")
    return cm, w, flow_id


@pytest.mark.parametrize("order", ORDERS)
def test_h2_someone_who_is_not_a_member_of_the_project_cannot_publish_enable_or_run_the_draft_a_project_admin_can(order):
    cm, w, flow_id = helper_world(order)
    try:
        current = w.flow_api("get", f"/{flow_id}", "root").json()
        definition = {"schema": 1, "permissions": ["tasks:use"], "nodes": SPY_NODES, "edges": SPY_EDGES}
        # eve may edit the draft (that is no consent) but not put it live
        assert w.flow_api("put", f"/{flow_id}", "eve", {"definition": definition, "expectedRevision": current["draftRevision"]}).status_code == 200
        publish = w.flow_api("post", f"/{flow_id}/publish", "eve", {})
        assert publish.status_code == 403 and publish.json()["error"] == "forbidden"
        assert re.search(r"1 they cannot see", publish.json()["message"])
        assert "SEC" not in json.dumps(publish.json())
        draft_run = w.flow_api("post", f"/{flow_id}/run", "eve", {"version": "draft"})
        assert draft_run.status_code == 403 and draft_run.json()["error"] == "forbidden"
        assert w.flow_api("post", f"/{flow_id}/publish", "root", {}).status_code == 200
        # enable: really called (the flow is disabled first by a project admin)
        expect(w.flow_api("post", f"/{flow_id}/disable", "root"), 200)
        enable = w.flow_api("post", f"/{flow_id}/enable", "eve")
        assert enable.status_code == 403 and enable.json()["error"] == "forbidden"
        expect(w.flow_api("post", f"/{flow_id}/enable", "root"), 200)
    finally:
        cm.__exit__(None, None, None)


@pytest.mark.parametrize("order", ORDERS)
def test_h2_a_person_who_sees_the_project_is_told_its_key_and_a_lower_role_is_refused(order):
    cm, w, flow_id = helper_world(order, {**USERS, "fay": ["tasks:use", "flows:read", "flows:edit", "flows:publish"]})
    try:
        w.add_flow_member("SEC", flow_id, "member", [{"kind": "user", "subjectId": w.ids["fay"], "role": "viewer"}])
        current = w.flow_api("get", f"/{flow_id}", "root").json()
        definition = {"schema": 1, "permissions": ["tasks:use"], "nodes": [{"id": "trigger", "type": "trigger.manual", "config": {}}, {"id": "a", "type": "control.set", "config": {"values": {"v": 1}}}],
                      "edges": [{"id": "e1", "from": "trigger", "to": "a", "port": "out"}]}
        expect(w.flow_api("put", f"/{flow_id}", "fay", {"definition": definition, "expectedRevision": current["draftRevision"]}), 200)
        refused = w.flow_api("post", f"/{flow_id}/publish", "fay", {})
        assert refused.status_code == 403 and "SEC" in refused.json()["message"]
        expect(w.flow_api("post", f"/{flow_id}/disable", "root"), 200)
        assert w.flow_api("post", f"/{flow_id}/enable", "fay").status_code == 403
    finally:
        cm.__exit__(None, None, None)


@pytest.mark.parametrize("order", ORDERS)
def test_h2_the_same_hook_judges_the_service_the_system_always_may_and_a_flow_without_memberships_is_not_affected(order):
    from qodalis_server_flows.errors import FlowsError

    cm, w, flow_id = helper_world(order)
    try:
        eve = caller_of(w, "eve")
        current = w.run(w.flows.service.get(SYSTEM_CALLER, flow_id))
        w.run(w.flows.service.save_draft(SYSTEM_CALLER, flow_id, {"definition": {"schema": 1, "permissions": ["tasks:use"], "nodes": SPY_NODES, "edges": SPY_EDGES}, "expectedRevision": current["draftRevision"]}))
        with pytest.raises(FlowsError) as info:
            w.run(w.flows.service.publish(eve, flow_id, {}))
        assert info.value.status == 403 and info.value.code == "forbidden"
        assert w.run(w.flows.service.set_enabled(eve, flow_id, False)) is not None
        with pytest.raises(FlowsError) as info:
            w.run(w.flows.service.set_enabled(eve, flow_id, True))
        assert info.value.status == 403
        assert w.run(w.flows.service.publish(SYSTEM_CALLER, flow_id, {}))["version"] == 2
        free = w.publish_flow("free", MANUAL, [{"id": "noop", "type": "control.set", "config": {"values": {}}}])
        draft = w.run(w.flows.service.get(SYSTEM_CALLER, free))
        nodes = [{**n, "config": {"values": {"changed": True}}} if n["id"] == "noop" else n for n in draft["definition"]["nodes"]]
        w.run(w.flows.service.save_draft(SYSTEM_CALLER, free, {"definition": {**draft["definition"], "nodes": nodes}, "expectedRevision": draft["draftRevision"]}))
        assert w.run(w.flows.service.publish(eve, free, {})) is not None
    finally:
        cm.__exit__(None, None, None)


@pytest.mark.parametrize("order", ORDERS)
def test_s2_the_guard_also_covers_a_named_older_version_a_debug_run_and_mocks_and_enable_is_really_called(order):
    cm, w, flow_id = helper_world(order)
    try:
        # v1 is what was published before the flow joined the project (helper_world publishes, then adds the member); v2 is the reviewed one
        current = w.flow_api("get", f"/{flow_id}", "root").json()
        definition = {"schema": 1, "permissions": ["tasks:use"], "nodes": SPY_NODES, "edges": SPY_EDGES}
        expect(w.flow_api("put", f"/{flow_id}", "root", {"definition": definition, "expectedRevision": current["draftRevision"]}), 200)
        expect(w.flow_api("post", f"/{flow_id}/publish", "root", {}), 200)
        # the published version, unchanged, needs no more than before
        assert w.flow_api("post", f"/{flow_id}/run", "eve", {}).status_code in (200, 201, 202)
        older = w.flow_api("post", f"/{flow_id}/run", "eve", {"version": 1})
        assert older.status_code == 403 and older.json()["error"] == "forbidden"
        assert w.flow_api("post", f"/{flow_id}/run", "root", {"version": 1}).status_code in (200, 201, 202)
        debug = w.flow_api("post", f"/{flow_id}/run", "eve", {"debug": True})
        assert debug.status_code == 403
        mocked = w.flow_api("post", f"/{flow_id}/run", "eve", {"debug": True, "mocks": {"look": {"port": "out", "output": {}}}})
        assert mocked.status_code == 403
        # enable: really called (disable first)
        expect(w.flow_api("post", f"/{flow_id}/disable", "root"), 200)
        enable = w.flow_api("post", f"/{flow_id}/enable", "eve")
        assert enable.status_code == 403 and enable.json()["error"] == "forbidden"
    finally:
        cm.__exit__(None, None, None)


@pytest.mark.parametrize("order", ORDERS)
def test_s2_mocks_sent_to_a_paused_run_are_judged_too(order):
    cm, w, flow_id = helper_world(order)
    try:
        current = w.flow_api("get", f"/{flow_id}", "root").json()
        definition = {"schema": 1, "permissions": ["tasks:use"], "nodes": SPY_NODES, "edges": SPY_EDGES}
        expect(w.flow_api("put", f"/{flow_id}", "root", {"definition": definition, "expectedRevision": current["draftRevision"]}), 200)
        expect(w.flow_api("post", f"/{flow_id}/publish", "root", {}), 200)
        started = w.flow_api("post", f"/{flow_id}/run", "root", {"debug": True, "pause": "first"})
        assert started.status_code in (200, 201, 202), started.text
        run_id = started.json()["runId"]
        w.waiting_run(run_id)
        refused = w.flow_api("post", f"/runs/{run_id}/debug", "eve", {"action": "continue", "mocks": {"look": {"port": "out", "output": {}}}})
        assert refused.status_code == 403 and refused.json()["error"] == "forbidden"
        assert w.flow_api("post", f"/runs/{run_id}/debug", "eve", {"action": "stop"}).status_code == 200
    finally:
        cm.__exit__(None, None, None)


@pytest.mark.parametrize("order", ORDERS)
def test_guards_in_a_command_run_by_a_step_judge_the_person_never_the_flows_memberships(order):
    """A command a step runs carries the flow identity; the guards still read it as an account named ``flow:<name>``, which is a member of nothing."""
    from types import SimpleNamespace

    cm, w, flow_id = helper_world(order)
    try:
        perms = ["tasks:use", "flows:read", "flows:edit", "flows:publish", "flows:run"]
        caller = SimpleNamespace(user_id="flow:helper", user_name="flow:helper", can=lambda p: has_qd_permission(perms, p), permissions=perms, flow={"id": flow_id, "name": "helper"})
        guards = w.tasks.service.flow_guards()
        flow = {"id": flow_id, "name": "helper"}
        assert w.run(guards.can_see_run_data(caller, flow)) is False
        refusal = w.run(guards.can_publish(caller, flow, {"permissions": ["tasks:use"]}))
        assert refusal is not None and "message" in refusal
    finally:
        cm.__exit__(None, None, None)


@pytest.mark.parametrize("cache", [True, False])
@pytest.mark.parametrize("order", ORDERS)
def test_stats_hide_the_last_error_text_of_flows_whose_data_the_caller_may_not_see_with_or_without_a_cache(order, cache):
    with both(order=order, users=USERS) as w:
        w.new_project("ann", "SEC", private=True)
        flow = w.run(w.flows.service.create(SYSTEM_CALLER, {"name": "failing-watch", "definition": {"schema": 1, "permissions": ["tasks:use"], "nodes": [
            {"id": "trigger", "type": "trigger.task", "config": {"on": ["created"], "project": "SEC"}},
            {"id": "boom", "type": "control.fail", "config": {"message": "cannot read {{ trigger.input.task.title }}"}}],
            "edges": [{"id": "e1", "from": "trigger", "to": "boom", "port": "out"}]}}))
        flow_id = flow["id"]
        w.run(w.flows.service.publish(SYSTEM_CALLER, flow_id, {}))
        w.run(w.flows.service.set_enabled(SYSTEM_CALLER, flow_id, True))
        w.add_flow_member("SEC", flow_id, "viewer")
        w.until(lambda: len(w.flows.triggers.index.match("task:created")) == 1, "the index")
        w.new_task("ann", "SEC", title="secret plan")
        run = w.until(lambda: (w.runs_of("failing-watch") or [None])[0], "a run")
        assert w.finished_run(run["id"])["status"] == "failed"
        if not cache:
            w.flows.service.cache = None
        for who, sees in (("bob", False), ("ann", True)):
            body = w.flow_api("get", "/stats", who).json()
            errors = [f["lastError"] for f in body["failing"] if f["flowName"] == "failing-watch"]
            assert errors, body
            assert (errors[0] is not None) == sees, (who, errors)


@pytest.mark.parametrize("order", ORDERS)
def test_h1_from_run_of_a_hidden_run_is_refused_and_the_events_of_the_run_carry_no_text(order):
    cm, w, flow_id, run_id = secret_world(order)
    try:
        # a replay of a run whose data the caller may not see
        refused = w.flow_api("post", f"/{flow_id}/run", "eve", {"fromRun": run_id})
        assert refused.status_code == 403 and refused.json()["error"] == "forbidden" and not leaks(refused.json())
        allowed = w.flow_api("post", f"/{flow_id}/run", "root", {"fromRun": run_id})
        assert allowed.status_code in (200, 201, 202), allowed.text
        # the events the sockets would carry (the bus): none holds the task's text
        w.sleep(0.2)
        run_events = [e for e in w.events if e.type.startswith("flow:run")]
        assert run_events and not leaks([e.data for e in run_events])
    finally:
        cm.__exit__(None, None, None)
