"""Cancelling a run aborts the cancellation event of the step that is executing (contract section 9): the step ends cancelled, the run cancelled."""

from __future__ import annotations

import asyncio

import pytest

from qodalis_cli_flows import SYSTEM_CALLER
from qodalis_cli_server_abstractions import FlowStepPort, FlowStepType

from .flows_actions_helpers import actions_rig

DEF = {"schema": 1, "nodes": [{"id": "trigger", "type": "trigger.manual", "config": {}}, {"id": "hang", "type": "demo.hang", "config": {}},
                              {"id": "after", "type": "control.set", "config": {"values": {"x": 1}}}, {"id": "done", "type": "control.end", "config": {}}],
       "edges": [{"id": "e1", "from": "trigger", "to": "hang", "port": "out"}, {"id": "e2", "from": "hang", "to": "after", "port": "out"}, {"id": "e3", "from": "after", "to": "done", "port": "out"}]}


@pytest.mark.parametrize("obeys", [True, False])
def test_a_running_step_is_aborted_or_left_to_finish_and_the_row_and_the_run_end_cancelled(obeys: bool) -> None:
    seen = {"started": False, "aborted": False, "finished_after_cancel": False}

    async def hang(ctx):
        seen["started"] = True
        if obeys:
            await ctx.cancellation_event.wait()
            seen["aborted"] = True
            raise RuntimeError("aborted")
        await asyncio.sleep(0.5)
        seen["finished_after_cancel"] = True
        return FlowStepPort(port="out", output="late")

    step = FlowStepType(type="demo.hang", title="Hang", group="demo", ports=["out"], config_schema={"type": "object", "properties": {}}, execute=hang)

    def configure(b):
        b.add_step(step).set_settings(lambda: {"cancelPollMs": 50})

    with actions_rig(configure) as r:
        r.publish("hanger", DEF)
        svc = r.flows.service

        async def go():
            started = await svc.start_run("hanger", {}, SYSTEM_CALLER)
            run_id = started["runId"]
            for _ in range(400):
                if seen["started"]:
                    break
                await asyncio.sleep(0.01)
            assert seen["started"]
            await svc.cancel(SYSTEM_CALLER, run_id)
            run = await svc.run(SYSTEM_CALLER, run_id)
            for _ in range(800):
                if run["status"] == "cancelled":
                    break
                await asyncio.sleep(0.01)
                run = await svc.run(SYSTEM_CALLER, run_id)
            assert run["status"] == "cancelled"
            assert [[s["nodeId"], s["status"]] for s in (await svc.steps(SYSTEM_CALLER, run_id, {}))["items"]] == [["hang", "cancelled"]]
            if obeys:
                assert seen["aborted"]
            else:
                await asyncio.sleep(0.8)
                # Python differs from Node here on purpose: a step that ignores its event is cancelled as a task (``asyncio`` cancellation), where Node can
                # only leave the promise to finish; either way its result is discarded and the run does not go on
                assert seen["finished_after_cancel"] is False
                assert (await svc.run(SYSTEM_CALLER, run_id))["status"] == "cancelled"
                assert [s["nodeId"] for s in (await svc.steps(SYSTEM_CALLER, run_id, {}))["items"]] == ["hang"]

        r.client.portal.call(go)
