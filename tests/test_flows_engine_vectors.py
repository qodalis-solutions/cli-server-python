"""The shared engine vectors (contract section 9): every case runs ``definition`` from ``trigger`` with a fake clock; none is skipped."""

from __future__ import annotations

import pytest

from .json_text import same_json

from qodalis_cli_server_abstractions import FlowStepError, FlowStepPort

from .flows_helpers import Env, fixture, hang

_DOC = fixture("2026-12-24-flows-engine-vectors.json")


def test_the_file_has_the_34_cases_of_the_contract():
    assert len(_DOC["cases"]) == 34


@pytest.mark.parametrize("case", _DOC["cases"], ids=[c["name"] for c in _DOC["cases"]])
async def test_vector(case):
    e = Env(start=case["clock"])
    calls: dict[str, int] = {}
    state = {"completed": 0, "run_id": ""}

    def scripted(node_id: str, script: list):
        async def executor(ctx):
            n = calls.get(node_id, 0)
            calls[node_id] = n + 1
            entry = script[min(n, len(script) - 1)]
            if entry.get("hang"):
                return await hang()(ctx)
            if entry.get("error"):
                raise FlowStepError(entry["error"]["code"], entry["error"]["message"])
            state["completed"] += 1
            if case.get("cancelAfterSteps") is not None and state["completed"] == case["cancelAfterSteps"]:
                await e.raw.request_cancel(state["run_id"])
            return FlowStepPort(port="out", output=entry.get("output"))

        return executor

    for node_id, script in (case.get("script") or {}).items():
        e.executors[node_id] = scripted(node_id, script)
    flow = await e.add_flow(case["definition"])
    run = await e.add_run(flow, trigger=case["trigger"], input=case["trigger"].get("input", {}))
    state["run_id"] = run["id"]
    done = await e.run_to_end(run["id"])
    want = case["expect"]
    assert done["status"] == want["status"]
    if "error" in want:
        for key, value in want["error"].items():
            assert done["error"][key] == value, key
    if "output" in want:
        assert same_json(done["output"], want["output"]), (done["output"], want["output"])
    if "vars" in want:
        assert same_json(done["state"]["vars"], want["vars"]), (done["state"]["vars"], want["vars"])
    rows = await e.steps(run["id"])
    assert [{"nodeId": r["nodeId"], "status": r["status"], "attempt": r["attempt"], "port": r["port"]} for r in rows] == [
        {"nodeId": s["nodeId"], "status": s["status"], "attempt": s["attempt"], "port": s.get("port")} for s in want["steps"]]
    assert [r["seq"] for r in rows] == list(range(1, len(rows) + 1))
