"""The second set of engine vectors (2026-12-24-flows-engine-vectors-2.json): signals, tasks, loops, event waits, subflows, log, check, run.error, limits,
custom actions.  Each case runs against the real flows plugin (memory store, a clock the case moves)."""

from __future__ import annotations

import asyncio
import json
import os
import re
from datetime import datetime, timezone
from typing import Any
from urllib.parse import urlparse

import pytest

from qodalis_server_flows.errors import FlowsError

from .json_text import same_json

from qodalis_server import QdServerOptions, create_qd_server
from qodalis_server_flows import SYSTEM_CALLER, QdFlowsBuilder
from qodalis_server_abstractions import COMMANDS_EXECUTOR_SERVICE, CliCommandProcessor, FlowStepType, FlowStepWait
from qodalis_server_abstractions.guarded_http import GuardedResponse

FILE = json.load(open(os.path.join(os.path.dirname(__file__), "fixtures", "flows", "2026-12-24-flows-engine-vectors-2.json")))
_UNITS = {"s": 1000, "m": 60_000, "h": 3_600_000, "d": 86_400_000}


def ms(text: str) -> float:
    m = re.fullmatch(r"(\d+(?:\.\d+)?)([smhd])", text)
    assert m, f"not a duration: {text}"
    return float(m.group(1)) * _UNITS[m.group(2)]


async def _park(context: Any) -> Any:
    return FlowStepWait(signal=True, note={"parked": True})


_SERVICE: dict = {}


async def _park_early(context: Any) -> Any:
    """Like ``demo.park``, but the signal arrives while the step still executes (before the run is parked): the step signals itself."""
    await _SERVICE["service"].signal(context.run_id, context.node_id, context.visit or 1, {"port": "out", "output": {"early": True}})
    return FlowStepWait(signal=True, note={"parked": True})


PARK_EARLY = FlowStepType(type="demo.park_early", title="Park after an early signal", group="demo", ports=["out"], config_schema={"type": "object", "properties": {}}, execute=_park_early)
PARK = FlowStepType(type="demo.park", title="Park", group="demo", ports=["out"], config_schema={"type": "object", "properties": {}}, execute=_park)


class Echo(CliCommandProcessor):
    command = "echo"
    description = "echo"
    accepts_value = True
    value_required = False

    async def handle_async(self, command: Any, cancellation_event: Any = None) -> str:
        return str(command.value or "")


async def run_case(c: dict[str, Any]) -> dict[str, Any]:
    skew = 0.0
    requests: list[dict[str, Any]] = []
    base = datetime.fromisoformat(c["clock"].replace("Z", "+00:00")).timestamp()

    def now() -> datetime:
        return datetime.fromtimestamp(base + skew / 1000, tz=timezone.utc)

    async def fetch(url: str, *, method: str = "GET", headers: Any = None, body: Any = None, timeout: Any = None, max_body_bytes: Any = None, **_: Any) -> GuardedResponse:
        requests.append({"method": method, "url": url, "headers": {k: v for k, v in dict(headers or {}).items()}})
        answer = (c.get("http") or {}).get(urlparse(url).path) or {"status": 404, "body": "not found"}
        text = answer["body"] if isinstance(answer.get("body"), str) else json.dumps(answer.get("body"))
        kind = "text/plain" if isinstance(answer.get("body"), str) else "application/json"
        values = {k.lower(): v for k, v in {"content-type": kind, **(answer.get("headers") or {})}.items()}
        return GuardedResponse(status=answer.get("status", 200), headers=values, text=text)

    cli = create_qd_server(QdServerOptions(allow_anonymous_admin=True, configure=lambda b: b.add_processor(Echo())))
    people = c.get("people") or {}

    async def groups_of(user_id: str) -> list[str]:
        return list(people.get(user_id, []))

    from qodalis_server_flows.tasks.service import TaskDirectory

    builder = (QdFlowsBuilder().use_memory().set_console_dir(False).set_task_sweep(0).set_secrets(c.get("secrets") or {}).set_http_client(fetch).set_clock(now)
               .set_settings(lambda: {"httpAllowedHosts": ["stub.test"], "maxRunSeconds": 86_400, "maxRunDays": 30, "maxRunSteps": 10_000, **(c.get("settings") or {})})
               .set_task_directory(lambda: TaskDirectory(groups_of)).set_executor(lambda: cli.builder.plugin_services.get(COMMANDS_EXECUTOR_SERVICE)).add_step(PARK).add_step(PARK_EARLY)
               .set_event_catalog(lambda: cli.builder.plugin_services.get("events.catalog")))
    flows = builder.build()
    cli.mount_plugin(flows)
    await flows.start()
    service = flows.service
    _SERVICE["service"] = service
    flow_name = c.get("flowName") or "subject"
    try:
        for a in c.get("actions") or []:
            await flows.actions.create(SYSTEM_CALLER, {"definition": a})
        for other in c.get("otherFlows") or []:
            f = await service.create(SYSTEM_CALLER, {"name": other["name"], "definition": other["definition"]})
            await service.publish(SYSTEM_CALLER, f["id"], {})
        created = await service.create(SYSTEM_CALLER, {"name": flow_name, "definition": c["definition"]})
        if not c.get("draft"):
            await service.publish(SYSTEM_CALLER, created["id"], {})
        perms = c.get("permissions")
        caller = SYSTEM_CALLER
        if perms is not None:
            from qodalis_server_flows.service import FlowsCaller

            caller = FlowsCaller(can=lambda p: p in perms or p in ("flows:run", "flows:edit"), user_id="runner", user_name="runner", permissions=list(perms))
        started = await service.start_run(flow_name, {"input": (c.get("trigger") or {}).get("input") or {}, **({"version": "draft"} if c.get("draft") else {}),
                                                       **({"debug": True, **c["debug"]} if c.get("debug") is not None else {})}, caller)
        run_id = started["runId"]

        async def idle() -> None:
            stable, last = 0, ""
            for _ in range(600):
                await flows.tasks.sweep()
                everything = (await service.runs(SYSTEM_CALLER, {"size": 100}))["items"]
                state = ",".join(sorted(f"{r['id']}:{r['status']}" for r in everything))
                busy = any(r["status"] in ("queued", "running") for r in everything)
                stable = stable + 1 if state == last and not busy else 0
                last = state
                if stable >= 8:
                    return
                await asyncio.sleep(0.015)
            raise AssertionError("the runs did not settle")

        async def all_tasks() -> list[dict[str, Any]]:
            listed = await flows.tasks.list(SYSTEM_CALLER, {"scope": "all", "flow": flow_name, "status": "open,completed,cancelled,expired", "size": 100})
            return [t for t in listed["items"] if t["runId"] == run_id]

        async def task_of(node_id: str) -> Any:
            return next((t for t in await all_tasks() if t["nodeId"] == node_id), None)

        refusals: list[dict[str, Any]] = []
        pauses: list[str] = []

        async def note_pause() -> None:
            waiting = (await service.run(SYSTEM_CALLER, run_id)).get("waitingFor")
            if waiting and waiting["kind"] == "debugger" and waiting.get("nodeId"):
                pauses.append(waiting["nodeId"])

        await idle()
        if c.get("debug") is not None:
            await note_pause()
        for step in c.get("timeline") or []:
            if "advance" in step:
                skew += ms(step["advance"])
                flows.worker.wake(0)
            elif "event" in step:
                await cli.event_bus.publish(step["event"]["type"], step["event"].get("data") or {})
            elif "signal" in step:
                rows = [r for r in (await service.steps(SYSTEM_CALLER, run_id, {"size": 100}))["items"] if r["nodeId"] == step["signal"]["nodeId"] and r["status"] == "waiting"]
                await service.signal(run_id, step["signal"]["nodeId"], rows[-1]["visit"] if rows else 1, step["signal"]["result"])
            elif "completeTask" in step:
                t = await task_of(step["completeTask"]["nodeId"])
                by = step["completeTask"].get("by") or "ann"
                from qodalis_server_flows.service import FlowsCaller

                try:
                    await flows.tasks.complete(FlowsCaller(can=lambda p: True, user_id=by, user_name=by, permissions=["flows:tasks"]), t["id"],
                                               {"outcome": step["completeTask"].get("outcome"), "values": step["completeTask"].get("values")})
                except FlowsError as err:
                    # an answer the server refuses (a task past its due time): listed in ``refusals``, the run goes on
                    refusals.append({"nodeId": step["completeTask"]["nodeId"], "code": err.code, **({"status": err.details["status"]} if err.details and err.details.get("status") else {})})
            elif "cancelTask" in step:
                t = await task_of(step["cancelTask"]["nodeId"])
                await flows.tasks.cancel(SYSTEM_CALLER, t["id"])
            elif "cancelRun" in step:
                await service.cancel(SYSTEM_CALLER, run_id)
            elif "debugger" in step:
                await service.debug_action(SYSTEM_CALLER, run_id, {"action": step["debugger"], "breakpoints": step.get("breakpoints"), "mocks": step.get("mocks")})
            if not step.get("noSettle"):
                await idle()
            if c.get("debug") is not None:
                await note_pause()
        run = await service.run(SYSTEM_CALLER, run_id)
        rows = (await service.steps(SYSTEM_CALLER, run_id, {"size": 100}))["items"]
        tasks = await all_tasks()
        everything = (await service.runs(SYSTEM_CALLER, {"size": 100}))["items"]
        out: dict[str, Any] = {"status": run["status"]}
        if run.get("error"):
            out["error"] = {"code": run["error"]["code"], "message": run["error"]["message"], **({"nodeId": run["error"]["nodeId"]} if run["error"].get("nodeId") else {})}
        out["output"] = run.get("output")
        out["vars"] = (run.get("state") or {}).get("vars") or {}
        out["steps"] = [{"nodeId": r["nodeId"], "status": r["status"], "attempt": r["attempt"], **({"port": r["port"]} if r.get("port") else {}),
                        **({"error": {"code": r["error"]["code"]}} if r["status"] == "timed_out" and r.get("error") else {})} for r in rows]
        if refusals:
            out["refusals"] = refusals
        out["tasks"] = [{"nodeId": t["nodeId"], "status": t["status"], **({"outcome": t["outcome"]} if t.get("outcome") else {})} for t in tasks]
        out["requests"] = [{"method": r["method"], "url": r["url"], "headers": {k: v for k, v in r["headers"].items() if k.lower() != "idempotency-key"}} for r in requests]
        blob = json.dumps({"rows": rows, "run": run.get("state"), "output": run.get("output")})
        out["leaked"] = any(secret in blob for secret in (c.get("secrets") or {}).values())
        if c.get("debug") is not None:
            out["pauses"] = pauses
            out["traces"] = [{"nodeId": r["nodeId"], "evaluations": [{"path": e["path"], "value": e["value"]} for e in ((r.get("trace") or {}).get("evaluations") or [])],
                              **({"decision": r["trace"]["decision"]} if (r.get("trace") or {}).get("decision") else {}), **({"mocked": True} if (r.get("trace") or {}).get("mocked") else {}),
                              "events": [e["what"] for e in ((r.get("trace") or {}).get("events") or [])]} for r in rows]
        out["runs"] = sorted(({"flow": r["flowName"], "status": r["status"], "output": r.get("output")} for r in everything if r["id"] != run_id), key=lambda r: r["flow"])
        return out
    finally:
        await flows.dispose()


@pytest.mark.parametrize("index", range(len(FILE["cases"])))
@pytest.mark.asyncio
async def test_engine_vector_2(index: int) -> None:
    c = FILE["cases"][index]
    actual = await run_case(c)
    want = c["expect"]
    assert actual["status"] == want["status"], c["name"]
    if want.get("error"):
        got = {"code": actual.get("error", {}).get("code"), **({"nodeId": actual.get("error", {}).get("nodeId")} if want["error"].get("nodeId") else {}),
               **({"message": actual.get("error", {}).get("message")} if want["error"].get("message") is not None else {})}
        assert got == want["error"], c["name"]
    else:
        assert "error" not in actual, c["name"]
    assert same_json(actual["output"], want["output"]), c["name"]
    assert same_json(actual["vars"], want["vars"]), c["name"]
    assert actual["steps"] == want["steps"], c["name"]
    if want.get("refusals"):
        assert actual.get("refusals") == want["refusals"], c["name"]
    assert actual["tasks"] == want["tasks"], c["name"]
    assert same_json(actual["runs"], want["runs"]), c["name"]
    if want.get("requests") is not None:
        assert actual["requests"] == want["requests"], c["name"]
    if want.get("leaked") is not None:
        assert actual["leaked"] is want["leaked"], c["name"]
