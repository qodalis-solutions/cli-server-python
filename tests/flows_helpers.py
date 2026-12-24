"""Shared fixtures of the flows tests: a recording event bus, callers, definitions and a fake clock with fake timers."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Optional

from qodalis_cli_flows.clock import FlowTimer
from qodalis_cli_flows.service import FlowsCaller
from qodalis_cli_server_abstractions.events import CliEventPublishOptions

PAGING_ALL = None


class RecordingBus:
    """An ``ICliEventBus`` that records what is published (with the envelope options)."""

    def __init__(self) -> None:
        self.events: list[dict[str, Any]] = []

    async def publish(self, type: str, data: Optional[dict[str, Any]] = None, audience: Any = None, *, options: Optional[CliEventPublishOptions] = None) -> None:  # noqa: A002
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

    async def drive(self, awaitable: Any, spins: int = 20000) -> None:
        task = asyncio.ensure_future(awaitable)
        for _ in range(spins):
            await flush()
            if task.done():
                break
            await flush()
            if task.done():
                break
            if not self.fire_next():
                await flush()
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
