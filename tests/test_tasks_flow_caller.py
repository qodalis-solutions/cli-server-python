"""The caller kind ``flow`` of the tasks service (spec section 19): a step of a flow acts with the permissions the flow was granted, sees a project only
as a member of kind ``flow``, is shown as "Flow: <name>" as reporter, comment author and actor of the history, creates tasks with ``source: flows`` and the
run id, and publishes events that carry its identity and one more event of depth.  Members of kind ``flow`` are saved and listed like the others and go when
the flow is deleted (Node: tasks-flow-caller.test.ts)."""

from __future__ import annotations

from typing import Any

import pytest
from fastapi import APIRouter

from qodalis_cli_server_abstractions import has_cli_permission
from qodalis_cli_tasks.errors import TasksError
from qodalis_cli_tasks.service import TasksCaller

from .tasks_api_helpers import expect, make_project, make_task, match, status_of, world

FLOWS = {"f-nightly": "nightly", "f-other": "other"}
USERS = {"ann": ["tasks:use"], "bob": ["tasks:use"], "eve": ["tasks:use", "flows:read"]}


class FakeFlows:
    async def flow_names(self, ids: list[str]) -> dict[str, str]:
        return {i: FLOWS[i] for i in ids if i in FLOWS}


class FlowsPlugin:
    prefix = "/api/v1/qcli/flows-fake"

    def __init__(self) -> None:
        self.router = APIRouter()
        self.shared = [("flows", FakeFlows())]


def flow_caller(id_: str, permissions: list[str], **extra: Any) -> TasksCaller:
    """The caller a step of a run builds: the permissions the flow was granted, the flow, its run and how deep the run is."""
    name = FLOWS.get(id_, id_)
    return TasksCaller(user_name=f"flow:{name}", permissions=permissions, can=lambda p: has_cli_permission(permissions, p),
                       flow={"id": id_, "name": name, "runId": f"run-{id_}", "hops": 0, "correlationId": "corr-1", **extra})


def start(store: str):
    return world(store=store, users=USERS, configure=lambda b: None)


def as_member(w: Any, flow_id: str, role: str, key: str = "RB", extra: Any = None) -> Any:
    return w.api("put", f"/projects/{key}/members", "root", {"members": [{"kind": "user", "subjectId": "root", "role": "admin"}, {"kind": "flow", "subjectId": flow_id, "role": role}, *(extra or [])]})


def mounted(w: Any) -> None:
    """The fake flows plugin, after the tasks plugin is up: it only answers for names."""
    w.tasks.service._flows_fn = lambda: FakeFlows()


def call(w: Any, coro: Any) -> Any:
    return w.run(coro)


def raises(w: Any, coro: Any, **fields: Any) -> TasksError:
    with pytest.raises(TasksError) as info:
        w.run(coro)
    for k, v in fields.items():
        assert getattr(info.value, k) == v, (k, getattr(info.value, k))
    return info.value


STORES = ["memory", "sql"]


@pytest.mark.parametrize("store", STORES)
def test_a_flow_that_is_a_member_creates_a_task_shown_as_made_by_the_flow(store):
    with start(store) as w:
        mounted(w)
        make_project(w, "root")
        assert as_member(w, "f-nightly", "member").status_code == 200
        caller = flow_caller("f-nightly", ["tasks:use"])
        created = w.run(w.tasks.service.create_task(caller, {"project": "RB", "title": "From a flow", "source": "ignored", "sourceRef": "ignored"}))
        match(created, {"title": "From a flow", "source": "flows", "sourceRef": "run-f-nightly", "reporter": {"id": "flow:f-nightly", "name": "Flow: nightly"}})
        history = w.api("get", f"/tasks/{created['ref']}/activity", "root").json()["items"]
        assert [a["actor"] for a in history] == [{"id": "flow:f-nightly", "name": "Flow: nightly"}]
        comment = w.run(w.tasks.service.add_comment(caller, created["ref"], {"body": "done by the flow"}))
        assert comment["author"]["name"] == "Flow: nightly"
        comments = w.api("get", f"/tasks/{created['ref']}/comments", "root").json()["items"]
        match(comments[0]["author"], {"id": "flow:f-nightly", "name": "Flow: nightly"})


@pytest.mark.parametrize("store", STORES)
def test_a_flow_whose_id_the_flows_plugin_no_longer_knows_reads_as_a_deleted_flow(store):
    with start(store) as w:
        mounted(w)
        make_project(w, "root")
        as_member(w, "f-nightly", "member")
        made = w.run(w.tasks.service.create_task(flow_caller("f-nightly", ["tasks:use"]), {"project": "RB", "title": "x"}))
        gone = FLOWS.pop("f-nightly")
        try:
            assert w.api("get", f"/tasks/{made['ref']}", "root").json()["reporter"]["name"] == "Flow: (deleted)"
        finally:
            FLOWS["f-nightly"] = gone


@pytest.mark.parametrize("store", STORES)
def test_the_events_of_a_step_carry_the_flow_the_run_the_correlation_id_and_one_more_level_of_depth(store):
    with start(store) as w:
        mounted(w)
        project = make_project(w, "root")
        as_member(w, "f-nightly", "member")
        task = make_task(w, "root", "RB")
        w.events.clear()
        caller = flow_caller("f-nightly", ["tasks:use"], hops=2)
        w.run(w.tasks.service.move_task(caller, task["ref"], {"statusId": status_of(project, "Done")}))
        w.drain_events()
        moved = next(e for e in w.events if e.type == "task:moved")
        assert moved.hops == 3
        assert moved.correlation_id == "corr-1"
        match(moved.data, {"actor": {"id": "flow:f-nightly", "name": "Flow: nightly", "flowId": "f-nightly", "runId": "run-f-nightly"}, "toStatusId": status_of(project, "Done"), "toCategory": "done"})
        # a person's change starts the chain at depth 0 and has no flow in its actor
        w.events.clear()
        w.api("post", f"/tasks/{task['ref']}/comments", "root", {"body": "hello"})
        w.drain_events()
        commented = next(e for e in w.events if e.type == "task:commented")
        assert commented.hops == 0
        assert "flowId" not in commented.data["actor"]


@pytest.mark.parametrize("store", STORES)
def test_permissions_no_tasks_use_is_forbidden_not_a_member_is_not_found_a_viewer_reads_and_cannot_write_tasks_admin_needs_no_membership(store):
    with start(store) as w:
        mounted(w)
        project = make_project(w, "root")
        make_project(w, "root", key="SEC", name="Secret", private=True)
        task = make_task(w, "root", "RB")
        secret = make_task(w, "root", "SEC")
        as_member(w, "f-nightly", "viewer")
        as_member(w, "f-nightly", "viewer", "SEC")
        done = status_of(project, "Done")
        svc = w.tasks.service

        err = raises(w, svc.get_task(flow_caller("f-nightly", ["flows:read"]), task["ref"]), status=403, code="forbidden")
        assert str(err) == "requires tasks:use"
        other = flow_caller("f-other", ["tasks:use"])
        raises(w, svc.get_task(other, task["ref"]), status=404)
        raises(w, svc.get_task(other, secret["ref"]), status=404)
        raises(w, svc.create_task(other, {"project": "RB", "title": "x"}), status=404)

        viewer = flow_caller("f-nightly", ["tasks:use"])
        assert w.run(svc.get_task(viewer, task["ref"]))["ref"] == task["ref"]
        assert w.run(svc.get_task(viewer, secret["ref"]))["ref"] == secret["ref"]
        raises(w, svc.move_task(viewer, task["ref"], {"statusId": done}), status=403)
        raises(w, svc.add_comment(viewer, task["ref"], {"body": "x"}), status=403)
        raises(w, svc.update_task_latest(viewer, task["ref"], {"title": "x"}), status=403)
        raises(w, svc.create_task(viewer, {"project": "RB", "title": "x"}), status=403)

        admin = flow_caller("f-other", ["tasks:admin"])
        assert w.run(svc.get_task(admin, secret["ref"]))["ref"] == secret["ref"]
        assert w.run(svc.add_comment(admin, secret["ref"], {"body": "as admin"}))["body"] == "as admin"


@pytest.mark.parametrize("store", STORES)
def test_members_of_kind_flow_are_saved_listed_with_the_flows_name_need_an_existing_flow_and_flows_read_to_be_added_by_a_person(store):
    with start(store) as w:
        mounted(w)
        make_project(w, "root")
        expect(w.api("put", "/projects/RB/members", "root", {"members": [{"kind": "user", "subjectId": "root", "role": "admin"}, {"kind": "user", "subjectId": "eve", "role": "admin"}, {"kind": "user", "subjectId": "bob", "role": "admin"}]}), 200)
        member = {"kind": "flow", "subjectId": "f-nightly", "role": "member"}
        bob = w.api("put", "/projects/RB/members", "bob", {"members": [{"kind": "user", "subjectId": "bob", "role": "admin"}, member]})
        assert bob.status_code == 400
        match(bob.json(), {"error": "invalid_field", "field": "members[1].subjectId"})
        unknown = w.api("put", "/projects/RB/members", "eve", {"members": [{"kind": "user", "subjectId": "eve", "role": "admin"}, {"kind": "flow", "subjectId": "f-nope", "role": "member"}]})
        assert unknown.status_code == 400
        ok = w.api("put", "/projects/RB/members", "eve", {"members": [{"kind": "user", "subjectId": "eve", "role": "admin"}, {"kind": "user", "subjectId": "bob", "role": "admin"}, member]})
        assert ok.status_code == 200, ok.text
        assert {"kind": "flow", "subjectId": "f-nightly", "name": "nightly", "role": "member"} in ok.json()["items"]
        # a person without flows:read keeps the flow members that were already there when saving the list again
        again = w.api("put", "/projects/RB/members", "bob", {"members": [{"kind": "user", "subjectId": "bob", "role": "admin"}, {"kind": "user", "subjectId": "eve", "role": "admin"}, member]})
        assert again.status_code == 200, again.text
        # a flow cannot be the only admin
        lonely = w.api("put", "/projects/RB/members", "eve", {"members": [{"kind": "flow", "subjectId": "f-nightly", "role": "admin"}]})
        assert lonely.status_code == 400
        # the project view and the people list know nothing of flows
        assert sorted(p["name"] for p in w.api("get", "/people?project=RB", "root").json()["items"]) == ["ann", "bob", "eve", "root"]


@pytest.mark.parametrize("store", STORES)
def test_deleting_a_flow_removes_its_memberships_and_tells_the_boards(store):
    with start(store) as w:
        mounted(w)
        make_project(w, "root")
        make_project(w, "root", key="OPS", name="Ops")
        as_member(w, "f-nightly", "member")
        as_member(w, "f-nightly", "admin", "OPS")
        as_member(w, "f-other", "member", "OPS", [{"kind": "flow", "subjectId": "f-nightly", "role": "member"}])
        w.events.clear()
        w.run(w.tasks.service.on_flow_deleted("f-nightly"))
        for key in ("RB", "OPS"):
            flows = [m["subjectId"] for m in w.api("get", f"/projects/{key}/members", "root").json()["items"] if m["kind"] == "flow"]
            assert flows == (["f-other"] if key == "OPS" else [])
        w.drain_events()
        assert sorted(e.data["projectKey"] for e in w.of_type("task:project-changed")) == ["OPS", "RB"]
        raises(w, w.tasks.service.get_task(flow_caller("f-nightly", ["tasks:use"]), "RB-1"), status=404)
