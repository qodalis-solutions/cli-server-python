"""Debug runs (contract 23.2 and 23.3): the trace of a step, pausing, stepping and mocking, the debug endpoint, ``fromRun`` and the permission rules.
The engine runs on the memory store with a fake clock; a service on the same store starts the runs and answers the debugger."""

from __future__ import annotations

import pytest

from qodalis_server_flows.engine import FlowEngine
from qodalis_server_flows.service import FlowsService
from qodalis_server_flows.worker import FlowWorker

from .flows_helpers import ALL, Env, RecordingBus, chain, user
from .test_flows_service import Permissions, fails

CMD = {"permissions": ["commands:execute"]}
admin = user(*ALL, "commands:execute")


class Debugging:
    def __init__(self, store=None) -> None:
        self.e = Env(store=store)
        self.service = FlowsService(self.e.raw, self.e.registry, RecordingBus(), Permissions(), clock=self.e.time.now, on_run_queued=lambda: self.e.worker.wake(0))

    async def flow(self, definition: dict, name: str = "orders") -> None:
        created = await self.service.create(admin, {"name": name, "definition": definition})
        await self.service.publish(admin, created["id"], {})

    async def settle(self) -> None:
        for _ in range(8):
            await self.e.worker.tick()
            await self.e.time.drive(self.e.worker.settle())

    async def start(self, body: dict | None = None, name: str = "orders", caller=admin) -> str:
        run_id = (await self.service.start_run(name, {"debug": True, **(body or {})}, caller))["runId"]
        await self.settle()
        return run_id

    async def steps(self, run_id: str) -> list[dict]:
        return (await self.service.steps(admin, run_id, {"size": 100}))["items"]

    async def trace_of(self, run_id: str, node_id: str) -> dict:
        return next(r for r in await self.steps(run_id) if r["nodeId"] == node_id)["trace"]


def three() -> dict:
    return chain([("a", "control.set", {"values": {"url": "https://api/{{ trigger.input.id }}"}}), ("b", "control.if", {"condition": "vars.url == 'https://api/7'"}),
                  ("c", "control.set", {"values": {"hit": True}})]) | {"edges": [
                      {"id": "e1", "from": "trigger", "to": "a", "port": "out"}, {"id": "e2", "from": "a", "to": "b", "port": "out"}, {"id": "e3", "from": "b", "to": "c", "port": "true"}]}


async def test_an_ordinary_run_records_no_trace_and_is_not_a_debug_run():
    d = Debugging()
    await d.flow(three())
    run_id = (await d.service.start_run("orders", {"input": {"id": 7}}, admin))["runId"]
    await d.settle()
    assert all(r.get("trace") is None for r in await d.steps(run_id))
    assert (await d.service.run(admin, run_id))["debug"] is False


async def test_a_debug_run_traces_the_template_the_decision_and_the_events():
    d = Debugging()
    await d.flow(three())
    run_id = await d.start({"input": {"id": 7}})
    assert (await d.service.run(admin, run_id))["status"] == "completed"
    a = await d.trace_of(run_id, "a")
    assert a["evaluations"] == [{"path": "values.url", "source": "https://api/{{ trigger.input.id }}", "value": "https://api/7"}]
    assert [e["what"] for e in a["events"]] == ["started"] and a["mocked"] is False and a["vars"] == {}
    b = await d.trace_of(run_id, "b")
    assert b["decision"] == {"expression": "vars.url == 'https://api/7'", "value": True, "port": "true"}
    assert b["vars"] == {"url": "https://api/7"}


async def test_a_retry_and_a_wait_are_traced_with_their_events():
    d = Debugging()

    attempts: list[int] = []

    async def fail(ctx):
        from qodalis_server_abstractions import FlowStepError, FlowStepPort

        attempts.append(1)
        if len(attempts) == 1:
            raise FlowStepError("http_status", "the server answered 503")
        return FlowStepPort(port="out", output={})

    d.e.executors["a"] = fail
    definition = chain([("a", "action.command", {"command": "x"}), ("w", "control.wait", {"duration": "1m"})], **CMD)
    definition["nodes"][1]["policy"] = {"retries": 1, "retryDelay": "30s"}
    await d.flow(definition)
    run_id = (await d.service.start_run("orders", {"debug": True}, admin))["runId"]
    for _ in range(12):
        await d.e.worker.tick()
        await d.e.time.drive(d.e.worker.settle())
        got = await d.service.run(admin, run_id)
        if got["status"] != "waiting" or not got.get("wakeAt"):
            break
        d.e.time.ms = max(d.e.time.ms, __import__("datetime").datetime.fromisoformat(got["wakeAt"].replace("Z", "+00:00")).timestamp() * 1000)
    a = await d.trace_of(run_id, "a")
    whats = [e["what"] for e in a["events"]]
    assert whats[:3] == ["started", "retry scheduled", "started"] and "attempt 2" in a["events"][2]["detail"]
    assert "the server answered 503; next attempt at" in a["events"][1]["detail"]
    w = await d.trace_of(run_id, "w")
    assert [e["what"] for e in w["events"]] == ["started", "parked", "resumed"]


async def test_pause_first_then_step_step_continue_and_the_pause_names_the_step():
    d = Debugging()
    await d.flow(three())
    run_id = await d.start({"input": {"id": 7}, "pause": "first"})
    got = await d.service.run(admin, run_id)
    assert got["status"] == "waiting" and got["waitingFor"]["kind"] == "debugger" and got["waitingFor"]["nodeId"] == "a"
    assert got["waitingFor"]["data"] == {"step": "a"} and got["waitingFor"]["detail"] == "paused before a" and await d.steps(run_id) == []
    await d.service.debug_action(admin, run_id, {"action": "step"})
    await d.settle()
    got = await d.service.run(admin, run_id)
    assert got["waitingFor"]["nodeId"] == "b" and [r["nodeId"] for r in await d.steps(run_id)] == ["a"]
    await d.service.debug_action(admin, run_id, {"action": "continue"})
    await d.settle()
    assert (await d.service.run(admin, run_id))["status"] == "completed" and [r["nodeId"] for r in await d.steps(run_id)] == ["a", "b", "c"]


async def test_pause_each_breakpoints_and_stop():
    d = Debugging()
    await d.flow(three())
    run_id = await d.start({"pause": "each", "input": {"id": 7}})
    for expected in ("b", "c"):
        await d.service.debug_action(admin, run_id, {"action": "step"})
        await d.settle()
        assert (await d.service.run(admin, run_id))["waitingFor"]["nodeId"] == expected
    await d.service.debug_action(admin, run_id, {"action": "stop"})
    await d.settle()
    assert (await d.service.run(admin, run_id))["status"] == "cancelled"
    other = await d.start({"breakpoints": ["c"], "input": {"id": 7}})
    got = await d.service.run(admin, other)
    assert got["waitingFor"]["nodeId"] == "c" and [r["nodeId"] for r in await d.steps(other)] == ["a", "b"]
    # the breakpoints in the answer replace the run's: none, so it runs to the end
    await d.service.debug_action(admin, other, {"action": "continue", "breakpoints": []})
    await d.settle()
    assert (await d.service.run(admin, other))["status"] == "completed"


async def test_a_pause_survives_a_restart_of_the_engine_and_ends_by_itself_after_an_hour_with_debug_timeout():
    d = Debugging()
    await d.flow(three())
    run_id = await d.start({"pause": "first"})
    # a second engine over the same store (a restarted server) answers the debugger
    engine = FlowEngine(d.e.raw, d.e.registry, d.e.compiled, d.e.time.now, d.e.bus, {"maxRunSeconds": 86_400, "workerIntervalMs": 2000}, executors=d.e.executors, timer=d.e.time.timer)
    worker = FlowWorker(d.e.raw, engine, d.e.time.now, {"workerIntervalMs": 2000, "maxParallelRuns": 10}, lambda f: 10, timer=d.e.time.timer)
    await d.service.debug_action(admin, run_id, {"action": "continue"})
    await worker.tick()
    await d.e.time.drive(worker.settle())
    assert (await d.service.run(admin, run_id))["status"] == "completed"
    silent = await d.start({"pause": "first"})
    d.e.time.ms += 3_600_000 + 1000
    await d.settle()
    got = await d.service.run(admin, silent)
    assert got["status"] == "cancelled" and got["error"]["code"] == "debug_timeout"


async def test_a_mock_ends_the_step_by_its_port_with_its_output_and_is_never_executed():
    d = Debugging()
    executed: list[str] = []

    async def real(ctx):
        executed.append("real")
        from qodalis_server_abstractions import FlowStepPort

        return FlowStepPort(port="out", output={"text": "real"})

    d.e.executors["call"] = real
    definition = chain([("call", "action.command", {"command": "x"}), ("done", "control.end", {"output": "{{ steps.call.output.text }}"})], **CMD)
    await d.flow(definition)
    run_id = await d.start({"mocks": {"call": {"port": "out", "output": {"text": "fake"}}}})
    got = await d.service.run(admin, run_id)
    assert got["status"] == "completed" and got["output"] == "fake" and executed == []
    trace = await d.trace_of(run_id, "call")
    assert trace["mocked"] is True and [e["what"] for e in trace["events"]] == ["started", "mocked"]


async def test_the_debug_options_are_checked_against_the_definition_and_the_permissions():
    d = Debugging()
    await d.flow(three())
    await fails(d.service.start_run("orders", {"pause": "first"}, admin), 400, "invalid_request")
    await fails(d.service.start_run("orders", {"debug": True, "pause": "sometimes"}, admin), 400, "invalid_request")
    await fails(d.service.start_run("orders", {"debug": True, "breakpoints": ["nope"]}, admin), 400, "invalid_request")
    await fails(d.service.start_run("orders", {"debug": True, "breakpoints": "a"}, admin), 400, "invalid_request")
    await fails(d.service.start_run("orders", {"debug": True, "mocks": {"nope": {"port": "out"}}}, admin), 400, "invalid_request")
    await fails(d.service.start_run("orders", {"debug": True, "mocks": {"b": {"port": "sideways"}}}, admin), 400, "invalid_request")
    await fails(d.service.start_run("orders", {"debug": True, "mocks": {"trigger": {"port": "out"}}}, admin), 400, "invalid_request")
    runner = user("flows:read", "flows:run")
    await fails(d.service.start_run("orders", {"debug": True}, runner), 403, "forbidden")
    assert (await d.service.start_run("orders", {}, runner))["runId"]


async def test_the_debug_endpoint_refuses_an_ordinary_run_and_a_run_that_is_not_paused_and_needs_edit_and_run():
    d = Debugging()
    await d.flow(three())
    ordinary = (await d.service.start_run("orders", {}, admin))["runId"]
    await fails(d.service.debug_action(admin, ordinary, {"action": "step"}), 409, "not_debug")
    done = await d.start({})
    await fails(d.service.debug_action(admin, done, {"action": "step"}), 409, "not_paused")
    paused = await d.start({"pause": "first"})
    await fails(d.service.debug_action(admin, paused, {"action": "dance"}), 400, "invalid_request")
    await fails(d.service.debug_action(admin, paused, {"action": "step", "mocks": {"nope": {"port": "out"}}}), 400, "invalid_request")
    await fails(d.service.debug_action(user("flows:read", "flows:run"), paused, {"action": "step"}), 403, "forbidden")
    await fails(d.service.debug_action(user("flows:read", "flows:edit"), paused, {"action": "step"}), 403, "forbidden")
    await d.service.debug_action(admin, paused, {"action": "stop"})


async def test_from_run_takes_the_input_and_trigger_payload_of_another_run_also_without_debug():
    d = Debugging()
    await d.flow(three())
    first = (await d.service.start_run("orders", {"input": {"id": 7}}, admin))["runId"]
    await d.settle()
    second = (await d.service.start_run("orders", {"fromRun": first, "input": {"id": 99}}, admin))["runId"]
    await d.settle()
    got = await d.service.run(admin, second)
    assert got["input"] == {"id": 7} and got["trigger"]["data"] == {"id": 7} and got["debug"] is False and got["status"] == "completed"
    await fails(d.service.start_run("orders", {"fromRun": "nope"}, admin), 404, "not_found")
    await fails(d.service.start_run("orders", {"fromRun": 5}, admin), 400, "invalid_request")


async def test_a_debug_run_is_listed_with_its_filter_and_a_mock_may_be_given_by_the_debugger_answer():
    d = Debugging()
    await d.flow(three())
    run_id = await d.start({"pause": "first"})
    assert [r["id"] for r in (await d.service.runs(admin, {"debug": "true"}))["items"]] == [run_id]
    assert [r["id"] for r in (await d.service.runs(admin, {"waitingFor": "debugger"}))["items"]] == [run_id]
    await d.service.debug_action(admin, run_id, {"action": "continue", "mocks": {"b": {"port": "false"}}})
    await d.settle()
    assert [r["nodeId"] for r in await d.steps(run_id)] == ["a", "b"] and (await d.service.run(admin, run_id))["status"] == "completed"
