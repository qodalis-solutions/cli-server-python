"""A signal that arrives before its step is parked is kept (contract 7c/9): the step made something answerable (a task, a child run, an event wait) and is still
executing when the answer comes.  Forced by holding the checkpoint that parks the run; ports of Node's flows-signal-before-park tests."""

from __future__ import annotations

import asyncio
from typing import Any, Optional

import pytest

from qodalis_server import QdServerOptions, create_qd_server
from qodalis_server_flows import SYSTEM_CALLER, QdFlowsBuilder
from qodalis_server_flows.memory_store import MemoryFlowsStore
from qodalis_server_flows.service import FlowsCaller


class HoldStore(MemoryFlowsStore):
    """A store whose "run parks on a signal" write waits until the test lets it through."""

    def __init__(self) -> None:
        super().__init__()
        self._gate: Optional[asyncio.Event] = None
        self._open: Optional[asyncio.Event] = None
        self._only: Optional[str] = None
        self.reached = asyncio.Event()

    def hold_next(self, flow_name: Optional[str] = None) -> None:
        self._gate = self._open = asyncio.Event()
        self.reached = asyncio.Event()
        self._only = flow_name

    def release(self) -> None:
        if self._open is not None:
            self._open.set()

    async def save_run(self, run, claim_token, insert_steps=None, update_steps=None):
        tok = run["state"]["tokens"][0] if run["state"]["tokens"] else None
        parks = run["status"] == "waiting" and tok is not None and tok.get("signal") is True and (not self._only or run["flowName"] == self._only)
        if parks and self._gate is not None:
            gate, self._gate = self._gate, None
            self.reached.set()
            await gate.wait()
        return await super().save_run(run, claim_token, insert_steps, update_steps)


async def start(store: Optional[HoldStore] = None) -> tuple[HoldStore, Any, Any]:
    store = store or HoldStore()
    cli = create_qd_server(QdServerOptions(allow_anonymous_admin=True))
    flows = QdFlowsBuilder().use_store(store).set_console_dir(False).set_task_sweep(0).set_settings(lambda: {"maxParallelRuns": 10, "workerIntervalMs": 50}).build()
    cli.mount_plugin(flows)
    await flows.start()
    return store, cli, flows


def node(node_id: str, step_type: str, **config: Any) -> dict[str, Any]:
    return {"id": node_id, "type": step_type, "config": config}


def edge(a: str, b: str, port: str = "out") -> dict[str, Any]:
    return {"id": f"{a}_{b}_{port}", "from": a, "to": b, "port": port}


async def publish(flows: Any, name: str, definition: dict[str, Any]) -> None:
    f = await flows.service.create(SYSTEM_CALLER, {"name": name, "definition": definition})
    await flows.service.publish(SYSTEM_CALLER, f["id"], {})


async def finished(flows: Any, run_id: str, seconds: float = 5) -> dict[str, Any]:
    for _ in range(int(seconds / 0.02)):
        run = await flows.service.run(SYSTEM_CALLER, run_id)
        if run["status"] in ("completed", "failed", "cancelled", "timed_out"):
            return run
        await asyncio.sleep(0.02)
    return await flows.service.run(SYSTEM_CALLER, run_id)


ASK = {"schema": 1, "nodes": [node("trigger", "trigger.manual"), node("ask", "human.task", title="Approve?", actors={"users": ["ann"]}), node("yes", "control.end", output="approved"),
                              node("no", "control.end", output="rejected")], "edges": [edge("trigger", "ask"), edge("ask", "yes", "approve"), edge("ask", "no", "reject")]}
CHILD = {"schema": 1, "nodes": [node("trigger", "trigger.manual"), node("done", "control.end", output={"n": 7})], "edges": [edge("trigger", "done")]}
PARENT = {"schema": 1, "permissions": ["flows:run"], "nodes": [node("trigger", "trigger.manual"), node("call", "control.subflow", flow="child"),
                                                              node("done", "control.end", output="{{ steps.call.output.n }}")], "edges": [edge("trigger", "call"), edge("call", "done")]}
WAITER = {"schema": 1, "nodes": [node("trigger", "trigger.manual"), node("w", "control.waitForEvent", event="acme:ping", timeout="1h"),
                                 node("got", "control.end", output="{{ steps.w.output.event.data.n }}"), node("late", "control.end", output="timeout")],
          "edges": [edge("trigger", "w"), edge("w", "got"), edge("w", "late", "timeout")]}


async def task_before_park(flows: Any, store: HoldStore) -> dict[str, Any]:
    await publish(flows, "ask", ASK)
    store.hold_next()
    run_id = (await flows.service.start_run("ask", {}, SYSTEM_CALLER))["runId"]
    await asyncio.wait_for(store.reached.wait(), 5)
    task = (await flows.tasks.list(SYSTEM_CALLER, {"scope": "all", "run": run_id, "size": 10}))["items"][0]
    assert (await flows.service.run(SYSTEM_CALLER, run_id))["status"] == "running"
    await flows.tasks.complete(FlowsCaller(can=lambda p: True, user_id="ann", user_name="ann", permissions=["flows:tasks"]), task["id"], {"outcome": "approve"})
    store.release()
    return await finished(flows, run_id, 3)


async def child_before_park(flows: Any, store: HoldStore, cli: Any) -> dict[str, Any]:
    await publish(flows, "child", CHILD)
    await publish(flows, "parent", PARENT)
    store.hold_next("parent")
    run_id = (await flows.service.start_run("parent", {}, SYSTEM_CALLER))["runId"]
    await asyncio.wait_for(store.reached.wait(), 5)
    await asyncio.sleep(0.4)
    store.release()
    return await finished(flows, run_id, 3)


async def event_before_park(flows: Any, store: HoldStore, cli: Any) -> dict[str, Any]:
    await publish(flows, "waiter", WAITER)
    store.hold_next()
    run_id = (await flows.service.start_run("waiter", {}, SYSTEM_CALLER))["runId"]
    await asyncio.wait_for(store.reached.wait(), 5)
    await cli.event_bus.publish("acme:ping", {"n": 42})
    await asyncio.sleep(0.1)
    store.release()
    return await finished(flows, run_id, 3)


SCENARIOS = {"task": (lambda f, s, c: task_before_park(f, s), "approved"), "child": (child_before_park, 7), "event": (event_before_park, 42)}


@pytest.mark.asyncio
@pytest.mark.parametrize("name", list(SCENARIOS))
async def test_a_signal_that_comes_before_the_step_is_parked_is_kept_and_the_run_goes_on(name: str) -> None:
    store, cli, flows = await start()
    try:
        run = await SCENARIOS[name][0](flows, store, cli)
        assert (run["status"], run["output"]) == ("completed", SCENARIOS[name][1])
    finally:
        await flows.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize("name", list(SCENARIOS))
async def test_with_the_recording_disabled_the_run_waits_forever(name: str, monkeypatch: pytest.MonkeyPatch) -> None:
    """The same orders with the store's recording switched off (the old behaviour): the answer is lost."""
    original = MemoryFlowsStore.signal_run

    async def without_recording(self: Any, run_id: str, node_id: str, visit: int, result: Any, wake_at: str) -> str:
        outcome = await original(self, run_id, node_id, visit, result, wake_at)
        if outcome == "recorded":
            self._pending.clear()
            return "not_waiting"
        return outcome

    monkeypatch.setattr(MemoryFlowsStore, "signal_run", without_recording)
    store, cli, flows = await start()
    try:
        run = await SCENARIOS[name][0](flows, store, cli)
        assert run["status"] == "waiting"
    finally:
        await flows.dispose()


@pytest.mark.asyncio
async def test_a_signal_for_a_step_the_run_is_not_on_or_after_it_ended_is_not_kept() -> None:
    store, cli, flows = await start()
    try:
        await publish(flows, "quick", {"schema": 1, "nodes": [node("trigger", "trigger.manual"), node("done", "control.end")], "edges": [edge("trigger", "done")]})
        run_id = (await flows.service.start_run("quick", {}, SYSTEM_CALLER))["runId"]
        assert (await finished(flows, run_id))["status"] == "completed"
        assert await flows.service.signal(run_id, "done", 1, {"port": "out"}) is False
        assert await flows.service.signal(run_id, "nope", 1, {"port": "out"}) is False
        # not kept for another step or visit of a run that is still executing either
        await publish(flows, "ask", ASK)
        store.hold_next()
        run2 = (await flows.service.start_run("ask", {}, SYSTEM_CALLER))["runId"]
        await asyncio.wait_for(store.reached.wait(), 5)
        assert await flows.service.signal(run2, "other", 1, {"port": "approve"}) is False
        assert await flows.service.signal(run2, "ask", 2, {"port": "approve"}) is False
        store.release()
    finally:
        await flows.dispose()
