"""Runners are for people (spec 7c): jobs, custom actions and subflow steps are checked when they are saved, not when they run; ports of Node's
flows-runners-at-save tests and the runners part of flows-tasks."""

from __future__ import annotations

import pytest

from qodalis_server_flows import SYSTEM_CALLER
from qodalis_server_flows.errors import FlowsError
from qodalis_server_flows.service import FlowsCaller
from qodalis_server_jobs.definitions.errors import JobDefinitionError
from qodalis_server_jobs.definitions.service import JobsCaller

from .flows_tasks_helpers import F, tasks_rig
from .jobs_helpers import start_jobs, wait_until


def caller(user_id: str, *permissions: str) -> FlowsCaller:
    return FlowsCaller(can=lambda p: p in permissions, user_id=user_id, user_name=user_id, permissions=list(permissions))


def jobs_caller(user_id: str, *permissions: str) -> JobsCaller:
    return JobsCaller(can=lambda p: p in permissions, user_id=user_id, user_name=user_id, permissions=list(permissions))


def flow_def(**extra):
    return {"schema": 1, "nodes": [{"id": "trigger", "type": "trigger.manual", "config": {}}, {"id": "done", "type": "control.end", "config": {"output": {"ok": True}}}],
            "edges": [{"id": "e1", "from": "trigger", "to": "done", "port": "out"}], **extra}


async def setup():
    h = await start_jobs(flows=True)
    # Only bob may start the gated flow; ann holds flows:run but is not a runner
    async def matcher(c, actors):
        return c.user_id in (actors.get("users") or [])

    h.flows.service.set_actor_matcher(matcher)
    for name, extra in (("gated", {"runners": {"users": ["bob"]}}), ("open", {})):
        flow = await h.flows.service.create(SYSTEM_CALLER, {"name": name, "definition": flow_def(**extra)})
        await h.flows.service.publish(SYSTEM_CALLER, flow["id"], {})
    return h


@pytest.mark.asyncio
async def test_a_job_of_kind_flow_needs_a_saver_who_is_a_runner_and_the_run_is_not_checked_again() -> None:
    h = await setup()
    try:
        def job(name, flow):
            return {"name": name, "interval": "1m", "permissions": ["flows:run"], "run": {"type": "flow", "flow": flow}}

        ann = jobs_caller("ann", "jobs:edit", "jobs:read", "flows:run")
        bob = jobs_caller("bob", "jobs:edit", "jobs:read", "flows:run")
        with pytest.raises(JobDefinitionError) as info:
            await h.jobs.definitions.create(ann, {"definition": job("by-ann", "gated")})
        assert info.value.status == 403 and info.value.code == "permission_escalation" and info.value.details == {"flow": "gated"} and "gated" in str(info.value)
        assert (await h.jobs.definitions.create(ann, {"definition": job("open-by-ann", "open")}))["name"] == "open-by-ann"
        assert (await h.jobs.definitions.create(bob, {"definition": job("by-bob", "gated")}))["name"] == "by-bob"
        # the job runs as itself (no user): the flow's runners do not stop it
        await h.jobs.scheduler.trigger("def:by-bob")
        await wait_until(lambda: _completed(h, "gated"))
    finally:
        await h.dispose()


async def _completed(h, flow):
    items = (await h.flows.service.runs(SYSTEM_CALLER, {"flow": flow}))["items"]
    return True if items and items[0]["status"] == "completed" else None


@pytest.mark.asyncio
async def test_a_custom_action_of_kind_flow_is_checked_on_create_and_update() -> None:
    h = await setup()
    try:
        action = {"name": "start_gated", "run": {"type": "flow", "flow": "gated"}}
        ann = caller("ann", "flows:edit", "flows:read", "flows:run")
        bob = caller("bob", "flows:edit", "flows:read", "flows:run")
        with pytest.raises(FlowsError) as info:
            await h.flows.actions.create(ann, {"definition": action})
        assert info.value.status == 403 and info.value.code == "permission_escalation" and info.value.details == {"flow": "gated"}
        made = await h.flows.actions.create(bob, {"definition": action})
        with pytest.raises(FlowsError) as again:
            await h.flows.actions.update(ann, "start_gated", {"definition": {**action, "title": "x"}, "expectedRevision": made["revision"]})
        assert again.value.code == "permission_escalation"
        assert (await h.flows.actions.create(ann, {"definition": {"name": "start_open", "run": {"type": "flow", "flow": "open"}}}))["name"] == "start_open"
    finally:
        await h.dispose()


@pytest.mark.asyncio
async def test_a_flow_with_a_run_flow_step_is_checked_when_published_and_the_subflow_then_starts_without_a_runner_check() -> None:
    h = await setup()
    try:
        parent = {"schema": 1, "nodes": [{"id": "trigger", "type": "trigger.manual", "config": {}}, {"id": "call", "type": "control.subflow", "config": {"flow": "gated"}}],
                  "permissions": ["flows:run"], "edges": [{"id": "e1", "from": "trigger", "to": "call", "port": "out"}]}
        ann = caller("ann", "flows:read", "flows:edit", "flows:publish", "flows:run")
        bob = caller("bob", "flows:read", "flows:edit", "flows:publish", "flows:run")
        by_ann = await h.flows.service.create(ann, {"name": "by-ann", "definition": parent})
        with pytest.raises(FlowsError) as info:
            await h.flows.service.publish(ann, by_ann["id"], {})
        assert info.value.status == 403 and info.value.code == "permission_escalation" and info.value.details == {"flow": "gated"}
        by_bob = await h.flows.service.create(bob, {"name": "by-bob", "definition": parent})
        await h.flows.service.publish(bob, by_bob["id"], {})
        started = await h.flows.service.start_run("by-bob", {}, ann)
        run = await h.flows.service.wait_for_run(SYSTEM_CALLER, started["runId"], timeout_ms=8000, poll_ms=20)
        assert run["status"] == "completed"
        with pytest.raises(FlowsError) as refused:
            await h.flows.service.start_run("gated", {}, ann)
        assert refused.value.code == "not_runner" and refused.value.status == 403
    finally:
        await h.dispose()


RUN_PERMS = {"ann": ["flows:read", "flows:run"], "bob": ["flows:read", "flows:run"], "cara": ["flows:read", "flows:run", "flows:admin", "flows:edit", "flows:publish", "flows:tasks"], "dave": ["flows:read"]}


def test_without_runners_anyone_with_flows_run_starts_it_and_with_runners_only_a_match_or_flows_admin_and_the_list_and_view_say_can_run() -> None:
    import tests.flows_tasks_helpers as h

    saved = h.PERMS
    h.PERMS = RUN_PERMS
    try:
        for runners in (None, {"users": ["ann"], "groups": ["bobs"]}):
            with tasks_rig() as r:
                r.make("gated", flow_def(**({"runners": runners} if runners else {})))
                if runners is None:
                    assert r.api("post", "/gated/run", "ann", {}).status_code == 202
                    assert r.api("get", "/gated", "ann").json()["canRun"] is True
                    assert r.api("get", "/gated", "dave").json()["canRun"] is False
                else:
                    for who in ("ann", "bob", "cara"):
                        assert r.api("post", "/gated/run", who, {}).status_code == 202, who
                    assert r.api("post", "/gated/run", "dave", {}).status_code == 403
                    lists = {who: next(f for f in r.api("get", "", who).json()["items"] if f["name"] == "gated")["canRun"] for who in ("ann", "bob", "cara", "dave")}
                    assert lists == {"ann": True, "bob": True, "cara": True, "dave": False}
    finally:
        h.PERMS = saved


def test_a_caller_who_is_not_a_runner_is_refused_with_403_not_runner_and_the_permission_form_opens_it() -> None:
    import tests.flows_tasks_helpers as h

    saved = h.PERMS
    h.PERMS = {"ann": ["flows:read", "flows:run"]}
    try:
        with tasks_rig() as r:
            flow = r.make("only-bob", flow_def(runners={"users": ["bob"]}))
            res = r.api("post", "/only-bob/run", "ann", {})
            assert res.status_code == 403 and res.json()["error"] == "not_runner"
            assert r.api("get", "/only-bob", "ann").json()["canRun"] is False

            async def reopen():
                current = await r.flows.service.get(SYSTEM_CALLER, flow["id"])
                await r.flows.service.save_draft(SYSTEM_CALLER, flow["id"], {"definition": flow_def(runners={"permission": "flows:run"}), "expectedRevision": current["draftRevision"]})
                await r.flows.service.publish(SYSTEM_CALLER, flow["id"], {})

            r.call(reopen())
            assert r.api("post", "/only-bob/run", "ann", {}).status_code == 202
    finally:
        h.PERMS = saved


@pytest.mark.asyncio
async def test_testing_an_action_of_kind_flow_checks_the_tester_against_the_runners_of_the_target_as_a_manual_start_would() -> None:
    h = await setup()
    try:
        bob = caller("bob", "flows:edit", "flows:read", "flows:run")
        ann = caller("ann", "flows:edit", "flows:read", "flows:run")
        await h.flows.actions.create(bob, {"definition": {"name": "start_gated", "permissions": ["flows:run"], "run": {"type": "flow", "flow": "gated"}}})
        with pytest.raises(FlowsError) as refused:
            await h.flows.actions.test(ann, "start_gated", {})
        assert (refused.value.status, refused.value.code) == (403, "not_runner")
        assert (await h.flows.actions.test(bob, "start_gated", {}))["status"] == "completed"
        # a templated name is checked as the flow starts: the tester is not a runner either
        await h.flows.actions.create(bob, {"definition": {"name": "start_any", "permissions": ["flows:run"], "inputs": [{"name": "f", "type": "string"}], "run": {"type": "flow", "flow": "{{ input.f }}"}}})
        result = await h.flows.actions.test(ann, "start_any", {"input": {"f": "gated"}})
        assert result["status"] == "failed" and result["error"]["code"] == "not_runner"
        assert (await h.flows.actions.test(ann, "start_any", {"input": {"f": "open"}}))["status"] == "completed"
    finally:
        await h.dispose()


@pytest.mark.asyncio
async def test_a_job_of_kind_flow_whose_flow_name_is_a_template_starts_only_a_flow_that_names_no_runners() -> None:
    h = await setup()
    try:
        bob = jobs_caller("bob", "jobs:edit", "jobs:read", "flows:run")

        def job(name, f):
            return {"name": name, "interval": "1h", "permissions": ["flows:run"], "params": [{"name": "f", "type": "string", "default": f}], "run": {"type": "flow", "flow": "{{ params.f }}"}}

        await h.jobs.definitions.create(bob, {"definition": job("any-gated", "gated")})
        await h.jobs.definitions.create(bob, {"definition": job("any-open", "open")})
        await h.jobs.scheduler.trigger("def:any-gated")
        await h.jobs.scheduler.trigger("def:any-open")
        await wait_until(lambda: _completed(h, "open"))
        # the same job reaches the gated flow only when it names the flow itself; with a template it is permission_denied
        assert (await h.flows.service.runs(SYSTEM_CALLER, {"flow": "gated"}))["total"] == 0
    finally:
        await h.dispose()
