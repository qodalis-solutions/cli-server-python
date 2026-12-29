"""Shared fixtures of the flows tests: a recording event bus, callers, definitions and a fake clock with fake timers."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Optional

from qodalis_server_flows.clock import FlowTimer
from qodalis_server_flows.service import FlowsCaller
from qodalis_server_abstractions.events import QdEventPublishOptions

PAGING_ALL = None


class RecordingBus:
    """An ``IQdEventBus`` that records what is published (with the envelope options)."""

    def __init__(self) -> None:
        self.events: list[dict[str, Any]] = []

    async def publish(self, type: str, data: Optional[dict[str, Any]] = None, audience: Any = None, *, options: Optional[QdEventPublishOptions] = None) -> None:  # noqa: A002
        self.events.append({"type": type, "data": data or {}, "audience": audience, "options": options})

    def subscribe(self, pattern: str, handler: Any) -> Callable[[], None]:
        return lambda: None

    @property
    def types(self) -> list[str]:
        return [e["type"] for e in self.events]


def user(*permissions: str) -> FlowsCaller:
    return FlowsCaller(can=lambda p: p in permissions, user_id="u1", user_name="alice", permissions=list(permissions))


ALL = ["flows:read", "flows:edit", "flows:publish", "flows:run", "flows:admin"]
admin = user(*ALL)


def simple(**extra: Any) -> dict[str, Any]:
    return {
        "schema": 1,
        "nodes": [{"id": "trigger", "type": "trigger.manual", "config": {}}, {"id": "set", "type": "control.set", "config": {"values": {"a": 1}}}, {"id": "done", "type": "control.end", "config": {}}],
        "edges": [{"id": "e1", "from": "trigger", "to": "set", "port": "out"}, {"id": "e2", "from": "set", "to": "done", "port": "out"}],
        **extra,
    }


def command() -> dict[str, Any]:
    return {
        "schema": 1,
        "nodes": [{"id": "trigger", "type": "trigger.manual", "config": {}}, {"id": "say", "type": "action.command", "config": {"command": "echo hi"}}],
        "edges": [{"id": "e1", "from": "trigger", "to": "say", "port": "out"}],
        "permissions": ["commands:execute"],
    }


def chain(steps: list[tuple], **extra: Any) -> dict[str, Any]:
    """trigger -> steps[0] -> steps[1] ...; each step is ``(id, type)`` or ``(id, type, config)``."""
    nodes = [{"id": "trigger", "type": "trigger.manual", "config": {}}] + [{"id": s[0], "type": s[1], "config": s[2] if len(s) > 2 else {}} for s in steps]
    edges = [{"id": f"e{i + 1}", "from": "trigger" if i == 0 else steps[i - 1][0], "to": s[0], "port": "out"} for i, s in enumerate(steps)]
    return {"schema": 1, "nodes": nodes, "edges": edges, **extra}


class FakeTime:
    """A fake clock with fake timers: ``fire_next`` moves the clock to the earliest timer and fires it; ``drive`` lets a task settle,
    firing timers when everything else is idle."""

    def __init__(self, start: str = "2026-12-24T10:00:00.000Z") -> None:
        self.ms = datetime.fromisoformat(start.replace("Z", "+00:00")).timestamp() * 1000
        self._timers: list[tuple[int, float, Callable[[], Any]]] = []
        self._next = 1
        outer = self

        class _Timer(FlowTimer):
            def set(self, callback: Callable[[], Any], ms: float) -> Any:
                handle = outer._next
                outer._next += 1
                outer._timers.append((handle, outer.ms + ms, callback))
                return handle

            def clear(self, handle: Any) -> None:
                outer._timers = [t for t in outer._timers if t[0] != handle]

        self.timer = _Timer()

    def now(self) -> datetime:
        return datetime.fromtimestamp(self.ms / 1000, tz=timezone.utc)

    @property
    def pending(self) -> int:
        return len(self._timers)

    def advance(self, ms: float) -> None:
        self.ms += ms

    def fire_next(self) -> bool:
        if not self._timers:
            return False
        self._timers.sort(key=lambda t: (t[1], t[0]))
        _, at, callback = self._timers.pop(0)
        self.ms = max(self.ms, at)
        callback()
        return True

    async def advance(self, ms: float) -> None:
        """Moves the clock by ``ms``, firing the timers that fall due (in order), letting tasks settle between them."""
        until = self.ms + ms
        while True:
            self._timers.sort(key=lambda t: (t[1], t[0]))
            if not self._timers or self._timers[0][1] > until:
                break
            self.fire_next()
            await flush()
            await flush()
        self.ms = until
        await flush()

    async def drive(self, awaitable: Any, spins: int = 20000) -> None:
        task = asyncio.ensure_future(awaitable)
        for _ in range(spins):
            # Timers fire only when everything else is idle: give the loop many turns first
            for _ in range(30):
                await asyncio.sleep(0)
                if task.done():
                    break
            if task.done():
                break
            self.fire_next()
        if not task.done():
            task.cancel()
            raise AssertionError("stuck: the awaitable did not settle")
        await task


async def flush() -> None:
    """One turn of the event loop (several, so a chain of ready callbacks completes)."""
    for _ in range(3):
        await asyncio.sleep(0)


def iso(ms: float) -> str:
    return (datetime.fromtimestamp(ms / 1000, tz=timezone.utc)).strftime("%Y-%m-%dT%H:%M:%S.") + f"{int(ms) % 1000:03d}Z"


# -- the engine harness --------------------------------------------------------------------------------------------------

import copy
import json
import os

from qodalis_server_flows.compile import CompiledCache
from qodalis_server_flows.engine import FlowEngine
from qodalis_server_flows.memory_store import MemoryFlowsStore
from qodalis_server_flows.secrets import create_secret_resolver
from qodalis_server_flows.steps.registry import FlowStepRegistry, register_built_in_steps
from qodalis_server_flows.store import FINISHED_RUN_STATUSES, PageRequest
from qodalis_server_flows.worker import FlowWorker


class Counting:
    """Wraps a store and records the name of every async method called on it."""

    def __init__(self, store: Any) -> None:
        self._store = store
        self.calls: list[str] = []

    def __getattr__(self, name: str) -> Any:
        value = getattr(self._store, name)
        if name.startswith("_") or name == "kind" or not callable(value):
            return value

        def wrapped(*args: Any, **kwargs: Any) -> Any:
            self.calls.append(name)
            return value(*args, **kwargs)

        return wrapped


def hang():
    """An executor that never answers until it is told to stop (then it raises, as a cancelled request would)."""

    async def executor(ctx: Any) -> Any:
        await ctx.cancellation_event.wait()
        raise RuntimeError("aborted")

    return executor


def cmd(output: Any = None):
    async def executor(ctx: Any) -> Any:
        from qodalis_server_abstractions import FlowStepPort

        return FlowStepPort(port="out", output={"exitCode": 0, "outputs": [], "text": "ok"} if output is None else output)

    return executor


class Env:
    def __init__(self, start: str = "2026-12-24T10:00:00.000Z", max_run_seconds: int = 86_400, max_run_days: Optional[int] = None, max_run_steps: Optional[int] = None, max_parallel_runs: int = 10, secrets: Optional[dict] = None,
                 executors: Optional[dict] = None, store: Optional[MemoryFlowsStore] = None, register: Optional[Callable[[FlowStepRegistry], None]] = None) -> None:
        self.time = FakeTime(start)
        self.raw = store or MemoryFlowsStore()
        self.counted = Counting(self.raw)
        self.store = self.counted
        self.registry = FlowStepRegistry()
        register_built_in_steps(self.registry)
        if register:
            register(self.registry)
        self.compiled = CompiledCache(self.registry)
        self.bus = RecordingBus()
        self.executors: dict = executors if executors is not None else {}
        self.engine = FlowEngine(self.store, self.registry, self.compiled, self.time.now, self.bus, {"maxRunSeconds": max_run_seconds, "workerIntervalMs": 2000, **({"maxRunDays": max_run_days} if max_run_days else {}), **({"maxRunSteps": max_run_steps} if max_run_steps else {})},
                                 secrets=create_secret_resolver(host=secrets, env={}) if secrets else None, executors=self.executors, timer=self.time.timer,
                                 wake=lambda ms: self.worker.wake(ms))
        self.worker = FlowWorker(self.store, self.engine, self.time.now, {"workerIntervalMs": 2000, "maxParallelRuns": max_parallel_runs},
                                 lambda flow_id: self.compiled.max_concurrent_runs(flow_id), timer=self.time.timer)
        self._seq = 0

    @property
    def calls(self) -> list[str]:
        return self.counted.calls

    @property
    def events(self) -> list[dict]:
        return self.bus.events

    async def add_flow(self, definition: dict, name: Optional[str] = None) -> dict:
        self._seq += 1
        name = name or f"flow{self._seq}"
        created = self.time.now().strftime("%Y-%m-%dT%H:%M:%S.000Z")
        flow = {
            "id": f"id-{name}", "name": name, "title": name, "description": "", "enabled": True, "publishedVersion": 1, "hasDraftChanges": False,
            "trigger": {"type": definition["nodes"][0]["type"]}, "limits": {"maxConcurrentRuns": 10, "overlap": "queue", "maxQueued": 1000},
            "origin": "ui", "originSource": None, "originDetail": None, "contentHash": None, "missing": False, "enabledBySource": False, "lastRun": None,
            "createdAt": created, "createdBy": None, "updatedAt": created, "updatedBy": None, "draft": definition, "draftRevision": 1,
        }
        await self.raw.insert_flow(flow)
        await self.raw.insert_version({"flowId": flow["id"], "version": 1, "definition": definition, "note": None, "publishedAt": created, "publishedBy": None})
        return flow

    async def add_run(self, flow: dict, **over: Any) -> dict:
        version = over.get("flowVersion", 1)
        found = await self.raw.get_version(flow["id"], version)
        definition = found["definition"] if found else flow["draft"]
        self._seq += 1
        run = {
            "id": f"run-{self._seq}", "flowId": flow["id"], "flowName": flow["name"], "flowVersion": 1, "status": "queued", "error": None, "correlationId": f"corr-{self._seq}",
            "hops": 0, "cancelRequested": False, "startedBy": None, "createdAt": self.time.now().strftime("%Y-%m-%dT%H:%M:%S.000Z"), "startedAt": None, "completedAt": None,
            "trigger": {"kind": "manual", "input": {}, "data": {}}, "input": {}, "output": None, "draftDefinition": None, "dedupKey": None, "wakeAt": None, "claimToken": None,
            "leaseUntil": None,
            "state": {"tokens": [{"id": "t1", "nodeId": "trigger", "visit": 1, "attempt": 1}], "vars": copy.deepcopy(definition.get("variables") or {}), "steps": {}, "visits": {}, "stepCount": 0},
        }
        run.update(over)
        await self.raw.insert_run(run)
        return run

    async def run_to_end(self, run_id: str, limit: int = 200) -> dict:
        """Ticks and lets the run advance until it is finished (advancing the clock to each wake-up)."""
        for _ in range(limit):
            await self.worker.tick()
            await self.time.drive(self.worker.settle())
            run = await self.raw.get_run(run_id)
            if run["status"] in FINISHED_RUN_STATUSES:
                return run
            if run["status"] == "waiting" and run["wakeAt"]:
                self.time.ms = max(self.time.ms, datetime.fromisoformat(run["wakeAt"].replace("Z", "+00:00")).timestamp() * 1000)
        raise AssertionError("the run did not finish")

    async def steps(self, run_id: str, size: int = 100) -> list[dict]:
        return (await self.raw.list_steps(run_id, PageRequest(1, size, 0)))["items"]


def fixture(name: str) -> Any:
    with open(os.path.join(os.path.dirname(__file__), "fixtures", "flows", name), encoding="utf-8") as f:
        return json.load(f)
