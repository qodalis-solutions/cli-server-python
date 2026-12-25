"""``control.waitForEvent`` (contract section 7d): the waiting runs are indexed by event type in memory, so an event costs a dict lookup and, only for a match,
one signal (a store write).  The index is rebuilt at start from the waiting step rows."""

from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Optional

from qodalis_cli_server_abstractions import FlowStepError, FlowStepWait
from qodalis_cli_server_abstractions.expressions import evaluate, is_truthy, parse_expression

from .clock import iso_utc, parse_iso
from .model import parse_duration
from .steps.control import MAX_WAIT_MS
from .store import FlowsStore, PageRequest

__all__ = ["EventWaiters"]

SWEEP_SECONDS = 60.0
RETRY_MS = [100, 500, 2000]
_FINISHED = ("completed", "failed", "cancelled", "timed_out")


@dataclass(eq=False)
class Waiter:
    run_id: str
    node_id: str
    visit: int
    pattern: str
    #: The deadline (ms since the epoch); after it the run leaves by ``timeout`` on its own and the waiter is dropped.
    until: float
    filter: Any = None
    #: Event paths and the values they must equal (rendered when the wait started).
    match: Optional[list[tuple[list[str], Any]]] = None
    tries: int = 0


def _match_entries(match: dict[str, Any]) -> list[tuple[list[str], Any]]:
    entries = []
    for path, value in match.items():
        trimmed = path[len("event."):] if path.startswith("event.") else path
        entries.append((trimmed.split("."), value))
    return entries


def _value_at(root: Any, path: list[str]) -> Any:
    value = root
    for key in path:
        value = value.get(key) if isinstance(value, dict) else None
    return value


def _same_value(a: Any, b: Any) -> bool:
    """Equal values; two scalars of different types (a number and its text) are equal when their text is.  No expression is evaluated."""
    if a is None or b is None:
        return False
    if isinstance(a, (dict, list)) and isinstance(b, (dict, list)):
        return json.dumps(a, sort_keys=False, separators=(",", ":")) == json.dumps(b, sort_keys=False, separators=(",", ":"))
    if isinstance(a, (dict, list)) or isinstance(b, (dict, list)):
        return a == b
    return _scalar_text(a) == _scalar_text(b)


def _scalar_text(v: Any) -> str:
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, float) and v.is_integer():
        return str(int(v))
    return str(v)


class EventWaiters:
    def __init__(self, service: Callable[[], Any], store: FlowsStore, event_bus: Any, clock: Callable[[], datetime], logger: Any = None) -> None:
        self.service, self.store, self.bus, self.clock, self.logger = service, store, event_bus, clock, logger
        self._exact: dict[str, set[Waiter]] = {}
        self._namespaces: dict[str, set[Waiter]] = {}
        self._unsubscribe: Optional[Callable[[], None]] = None
        self._timer: Optional["asyncio.Task[None]"] = None
        self._disposed = False
        self._tasks: set["asyncio.Task[None]"] = set()

    @property
    def size(self) -> int:
        return sum(len(s) for m in (self._exact, self._namespaces) for s in m.values())

    async def execute(self, ctx: Any) -> Any:
        c = ctx.config
        pattern = c["event"] if isinstance(c.get("event"), str) else ""
        ms = parse_duration(c.get("timeout"))
        if ms is None:
            raise FlowStepError("config_error", "timeout must be a duration such as 30s, 5m or 2d")
        if ms > MAX_WAIT_MS:
            raise FlowStepError("config_error", "a wait is at most 30 days")
        filter_text = c["filter"] if isinstance(c.get("filter"), str) and c["filter"].strip() else None
        match = c["match"] if isinstance(c.get("match"), dict) and c["match"] else None
        now_ms = ctx.now().timestamp() * 1000
        self._add(Waiter(ctx.run_id, ctx.node_id, ctx.visit or 1, pattern, now_ms + ms, parse_expression(filter_text) if filter_text else None, _match_entries(match) if match else None))
        note: dict[str, Any] = {"event": pattern}
        if filter_text:
            note["filter"] = filter_text
        if match:
            note["match"] = match
        return FlowStepWait(signal=True, until=iso_utc(datetime.fromtimestamp((now_ms + ms) / 1000, tz=timezone.utc)), note=note)

    # -- the index ----------------------------------------------------------------------------------------------------------

    def _bucket(self, pattern: str) -> set[Waiter]:
        namespace = pattern.endswith(":*")
        table = self._namespaces if namespace else self._exact
        key = pattern[:-1] if namespace else pattern
        return table.setdefault(key, set())

    def _add(self, waiter: Waiter) -> None:
        # A visit registers once (a retry of the step must not double it)
        bucket = self._bucket(waiter.pattern)
        for w in list(bucket):
            if w.run_id == waiter.run_id and w.node_id == waiter.node_id and w.visit == waiter.visit:
                bucket.discard(w)
        bucket.add(waiter)

    def _remove(self, waiter: Waiter) -> None:
        self._bucket(waiter.pattern).discard(waiter)

    async def start(self) -> None:
        await self._rebuild()
        if self._disposed:
            return
        self._unsubscribe = self.bus.subscribe("*", self._on_event)

        async def sweeping() -> None:
            while True:
                await asyncio.sleep(SWEEP_SECONDS)
                self.sweep()

        self._timer = asyncio.ensure_future(sweeping())

    def dispose(self) -> None:
        self._disposed = True
        if self._unsubscribe:
            self._unsubscribe()
            self._unsubscribe = None
        if self._timer:
            self._timer.cancel()
            self._timer = None
        for task in list(self._tasks):
            task.cancel()
        self._exact.clear()
        self._namespaces.clear()

    async def _rebuild(self) -> None:
        """Reads the waiting step rows once (at start): their ``note`` says what each run waits for."""
        page = 1
        while True:
            runs = await self.store.list_runs(status="waiting", paging=PageRequest.of(page, 100))
            for run in runs["items"]:
                steps = await self.store.list_steps(run["id"], PageRequest(1, 100, 0))
                for row in steps["items"]:
                    note = row.get("output")
                    if row["type"] != "control.waitForEvent" or row["status"] != "waiting" or not isinstance(note, dict) or not isinstance(note.get("event"), str):
                        continue
                    full = await self.store.get_run(run["id"])
                    until = parse_iso(full["wakeAt"]) if full and full.get("wakeAt") else None
                    try:
                        self._add(Waiter(run["id"], row["nodeId"], row["visit"], note["event"], until if until is not None else self.clock().timestamp() * 1000 + MAX_WAIT_MS,
                                         parse_expression(note["filter"]) if isinstance(note.get("filter"), str) else None,
                                         _match_entries(note["match"]) if isinstance(note.get("match"), dict) else None))
                    except Exception as err:  # noqa: BLE001
                        if self.logger is not None:
                            self.logger.warning("flows: not waiting for events in run %s: %s", run["id"], err)
            if page * 100 >= runs["total"]:
                break
            page += 1

    # -- events -------------------------------------------------------------------------------------------------------------

    def _on_event(self, event: Any) -> None:
        if self._disposed or self.size == 0:
            return
        candidates: list[Waiter] = list(self._exact.get(event.type, ()))
        colon = event.type.find(":")
        if colon > 0:
            candidates += list(self._namespaces.get(event.type[: colon + 1], ()))
        if not candidates:
            return
        now = self.clock().timestamp() * 1000
        root = {"type": event.type, "id": event.id, "data": event.data, "timestamp": event.timestamp, "source": event.source}
        for waiter in candidates:
            if waiter.until <= now:
                self._remove(waiter)
                continue
            if waiter.match and not all(_same_value(_value_at(root, path), value) for path, value in waiter.match):
                continue
            if waiter.filter is not None:
                try:
                    if not is_truthy(evaluate(waiter.filter, {"event": root, "data": event.data, "id": event.id, "timestamp": event.timestamp, "source": event.source})):
                        continue
                except Exception:  # noqa: BLE001
                    continue
            self._deliver(waiter, event)

    def _deliver(self, waiter: Waiter, event: Any) -> None:
        self._remove(waiter)
        output = {"event": {"type": event.type, "id": event.id, "data": event.data, "timestamp": event.timestamp, "source": event.source}}

        async def go() -> None:
            try:
                delivered = await self.service().signal(waiter.run_id, waiter.node_id, waiter.visit, {"port": "out", "output": output})
                if delivered or self._disposed or waiter.tries >= len(RETRY_MS):
                    return
                # The run may still be parking its step: try again shortly while it is alive
                run = await self.store.get_run(waiter.run_id)
                if run is None or run["status"] in _FINISHED:
                    return
                delay = RETRY_MS[waiter.tries]
                waiter.tries += 1
                await asyncio.sleep(delay / 1000)
                if not self._disposed:
                    self._deliver(waiter, event)
            except asyncio.CancelledError:
                raise
            except Exception as err:  # noqa: BLE001
                if self.logger is not None:
                    self.logger.warning("flows: delivering %s to run %s: %s", event.type, waiter.run_id, err)

        task = asyncio.ensure_future(go())
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    def sweep(self) -> None:
        """Drops the waiters whose deadline passed (their runs left by ``timeout``)."""
        now = self.clock().timestamp() * 1000
        for table in (self._exact, self._namespaces):
            for bucket in table.values():
                for w in [w for w in bucket if w.until <= now]:
                    bucket.discard(w)
