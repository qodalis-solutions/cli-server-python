"""``control.waitForEvent`` (contract section 8): a wait is a row of ``FlowEventWaits``, written when the step parks and deleted when it leaves.
The group ``flows.waits`` takes the events it is given in batches (at most 200), reads the waits of their types in one query, evaluates ``match`` and
the filter, and signals each matching run.  Nothing is kept in memory and nothing is rebuilt at start, so any copy of the server can deliver; a wait
can be satisfied by an event published just before it began (queue latency)."""

from __future__ import annotations

import asyncio
import inspect
import json
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Optional

from qodalis_cli_server_abstractions import FlowParkedWait, FlowStepError, FlowStepEvents, FlowStepWait, has_cli_permission
from qodalis_cli_server_abstractions.events import CliEventSubscribeOptions, check_event_trigger, event_group_declaration, event_triggers, trigger_requirement
from qodalis_cli_server_abstractions.expressions import evaluate, is_truthy, parse_expression

from .clock import iso_utc, spawn
from .model import parse_duration
from .steps.control import MAX_WAIT_MS
from .store import FlowsStore

__all__ = ["EventWaiters", "WAITS_GROUP"]

SWEEP_SECONDS = 600.0
#: A wait is at most 30 days: older rows belong to runs that are gone.
STALE_MS = 31 * 86_400_000
WAITS_GROUP = "flows.waits"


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
        return json.dumps(a, separators=(",", ":")) == json.dumps(b, separators=(",", ":"))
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
    def __init__(self, service: Callable[[], Any], store: FlowsStore, event_bus: Any, clock: Callable[[], datetime], logger: Any = None,
                 events: Optional[Callable[[str], Any]] = None, count: Optional[Callable[[str, str], None]] = None,
                 registry: Any = None) -> None:
        #: The step registry: a wait a plugin's step registered is judged by the ``resolve_wait`` of its type.
        self.registry = registry
        #: Tells the events subscribers service what an event did to the flow of a run (contract 27.1): ``count(flow_id, "resumed" | "failed")``.
        self.count = count
        self.service, self.store, self.bus, self.clock, self.logger, self.events = service, store, event_bus, clock, logger, events
        self._unsubscribe: Optional[Callable[[], None]] = None
        self._timer: Optional["asyncio.Task[None]"] = None
        self._disposed = False
        #: Events skipped for lack of a permission (counted, each run and type warned once).
        self.skipped = 0
        self._warned: set[str] = set()

    def events_for(self, run_id: str, node_id: str, visit: int, step_type: str, flow: dict[str, str], permissions: list[str], now: Callable[[], datetime]) -> FlowStepEvents:
        """The event waits of one visit of a plugin's step (``FlowStepContext.events``): ``wait`` writes one row per event type in one write (replacing
        the visit's earlier rows), ``clear`` drops them.  The rows are judged by ``resolve_wait`` of the step type when an event arrives."""
        token_id = str(visit)

        async def wait(specs: list[Any], until: str, data: Any = None) -> None:
            try:
                until_ms = datetime.fromisoformat(str(until).replace("Z", "+00:00")).timestamp() * 1000
            except ValueError:
                raise FlowStepError("config_error", "until must be an ISO time") from None
            created_at = iso_utc(now())
            rows = []
            for spec in specs:
                event = spec.event if hasattr(spec, "event") else spec.get("event")
                match = spec.match if hasattr(spec, "match") else spec.get("match")
                filter_text = spec.filter if hasattr(spec, "filter") else spec.get("filter")
                if not isinstance(event, str) or not event or "*" in event:
                    raise FlowStepError("config_error", f"an event wait names one event type, not a pattern ({event})")
                stored: dict[str, Any] = {}
                if match:
                    stored["match"] = match
                if filter_text:
                    stored["filter"] = filter_text
                stored["until"] = until_ms
                stored["permissions"] = list(permissions)
                step: dict[str, Any] = {"type": step_type, "flow": flow}
                if data is not None:
                    step["data"] = data
                stored["step"] = step
                rows.append({"id": str(uuid.uuid4()), "runId": run_id, "stepId": node_id, "tokenId": token_id, "type": event,
                             "matchJson": json.dumps(stored, separators=(",", ":")), "createdAt": created_at})
            if rows:
                await self.store.insert_event_waits(rows)
            else:
                await self.store.delete_event_waits(run_id=run_id, step_id=node_id, token_id=token_id)

        async def clear() -> None:
            await self.store.delete_event_waits(run_id=run_id, step_id=node_id, token_id=token_id)

        return FlowStepEvents(wait=wait, clear=clear)

    async def _count_run(self, run_id: str, outcome: str) -> None:
        """Tells the subscribers service what an event did to the flow of a run (one store read, only when something listens); never fails a delivery."""
        if self.count is None:
            return
        try:
            run = await self.store.get_run(run_id)
            if run:
                self.count(run["flowId"], outcome)
        except Exception:  # noqa: BLE001
            pass

    async def execute(self, ctx: Any) -> Any:
        c = ctx.config
        pattern = c["event"] if isinstance(c.get("event"), str) else ""
        # One event type: a wait row is found by the type of the event that arrives, so a pattern could never be satisfied
        if "*" in pattern:
            raise FlowStepError("config_error", f"event is one event type, not a pattern ({pattern})")
        ms = parse_duration(c.get("timeout"))
        if ms is None:
            raise FlowStepError("config_error", "timeout must be a duration such as 30s, 5m or 2d")
        if ms > MAX_WAIT_MS:
            raise FlowStepError("config_error", "a wait is at most 30 days")
        filter_text = c["filter"] if isinstance(c.get("filter"), str) and c["filter"].strip() else None
        if filter_text:
            parse_expression(filter_text)
        match = c["match"] if isinstance(c.get("match"), dict) and c["match"] else None
        now_ms = ctx.now().timestamp() * 1000
        stored: dict[str, Any] = {}
        if match:
            stored["match"] = match
        if filter_text:
            stored["filter"] = filter_text
        stored["until"] = now_ms + ms
        stored["permissions"] = list(getattr(ctx.caller, "permissions", None) or [])
        await self.store.insert_event_wait({
            "id": str(uuid.uuid4()), "runId": ctx.run_id, "stepId": ctx.node_id, "tokenId": str(ctx.visit or 1), "type": pattern,
            "matchJson": json.dumps(stored, separators=(",", ":")), "createdAt": iso_utc(ctx.now()),
        })
        note: dict[str, Any] = {"event": pattern}
        if filter_text:
            note["filter"] = filter_text
        if match:
            note["match"] = match
        return FlowStepWait(signal=True, until=iso_utc(datetime.fromtimestamp((now_ms + ms) / 1000, tz=timezone.utc)), note=note)

    async def start(self) -> None:
        if self._disposed:
            return
        # One handler of the group acts on each event, wherever it was published; a batch group: one call at a time per copy with what is ready
        if hasattr(self.bus, "subscribe_batch"):
            self._unsubscribe = self.bus.subscribe_batch("*", self._collect, CliEventSubscribeOptions(group=WAITS_GROUP, source="qodalis-cli-server-plugin-flows", max_batch=200, max_attempts=5, **event_group_declaration(WAITS_GROUP)))
        else:
            self._unsubscribe = self.bus.subscribe("*", lambda event: self._collect([event]), CliEventSubscribeOptions(group=WAITS_GROUP, source="qodalis-cli-server-plugin-flows", max_attempts=5, **event_group_declaration(WAITS_GROUP)))

        async def sweeping() -> None:
            while True:
                await asyncio.sleep(SWEEP_SECONDS)
                await self.sweep()

        self._timer = asyncio.ensure_future(sweeping())

    def dispose(self) -> None:
        self._disposed = True
        if self._unsubscribe:
            self._unsubscribe()
            self._unsubscribe = None
        if self._timer:
            self._timer.cancel()
            self._timer = None

    async def run_ended(self, run_id: str) -> None:
        """Drops the waits of a run that ended, by its id: whichever process ends the run (the one that wrote the row, another copy, a restarted one) does it."""
        await self.store.delete_event_waits(run_id=run_id)

    async def sweep(self) -> None:
        """Drops waits older than any wait can be (their runs are gone)."""
        try:
            await self.store.delete_event_waits(created_before=iso_utc(self.clock() - timedelta(milliseconds=STALE_MS)))
        except Exception as err:  # noqa: BLE001
            if self.logger is not None:
                self.logger.warning("flows: sweeping the event waits failed: %s", err)

    # -- events -------------------------------------------------------------------------------------------------------------

    async def _collect(self, events: list[Any]) -> None:
        """One call of the batch group: what the transport had ready (at most 200 events), in one read of the waits.  No timer.  A handler that is
        stopping raises, so the events are delivered again (contract 22)."""
        if self._disposed:
            raise RuntimeError("flows is stopping: the events are delivered again")
        relevant = []
        for event in events:
            declared = self.events(event.type) if self.events else None
            if declared is None or (event_triggers(declared) and trigger_requirement(declared)["ok"]):
                relevant.append(event)
        if relevant:
            await self._process(relevant)

    async def _process(self, events: list[Any]) -> None:
        types = list({e.type for e in events})
        rows = await self.store.event_waits_of_types(types)
        if not rows:
            return
        now = self.clock().timestamp() * 1000
        done: set[str] = set()
        failure: Optional[BaseException] = None
        # The visits of plugin steps that left: all their rows go, also those of event types this batch did not carry
        left: dict[str, dict[str, str]] = {}
        for event in events:
            for row in rows:
                if row["id"] in done or row["type"] != event.type:
                    continue
                try:
                    stored = json.loads(row["matchJson"])
                except ValueError:
                    done.add(row["id"])
                    continue
                if stored.get("until", 0) <= now:
                    done.add(row["id"])
                    continue
                # A permission-scoped type (or an internal one: events:admin) reaches only a run whose flow holds that permission; the wait stays
                permissions = stored.get("permissions") or []
                refused = check_event_trigger(self.events(event.type) if self.events else None, lambda p, held=permissions: has_cli_permission(held, p))
                if refused:
                    self.skipped += 1
                    key = f"{row['runId']}:{event.type}"
                    if key not in self._warned:
                        if len(self._warned) >= 1000:  # a key per run and type: forget the old ones rather than grow
                            self._warned.clear()
                        self._warned.add(key)
                        if self.logger is not None:
                            self.logger.warning("flows: run %s does not wait for %s: %s", row["runId"], event.type, refused["message"])
                    continue
                root = {"type": event.type, "id": event.id, "data": event.data, "timestamp": event.timestamp, "source": event.source}
                match = stored.get("match")
                if match and not all(_same_value(_value_at(root, path), value) for path, value in _match_entries(match)):
                    continue
                if stored.get("filter"):
                    try:
                        if not is_truthy(evaluate(parse_expression(stored["filter"]), {"event": root, "data": event.data, "id": event.id, "timestamp": event.timestamp, "source": event.source})):
                            continue
                    except Exception:  # noqa: BLE001
                        continue
                result: dict[str, Any] = {"port": "out", "output": {"event": root}}
                step = stored.get("step")
                if step:
                    # A wait of a plugin's step: the step type judges the event (it may keep waiting)
                    step_type = self.registry.get(step["type"]) if self.registry is not None else None
                    if step_type is None or step_type.resolve_wait is None:
                        if self.logger is not None:
                            self.logger.warning("flows: run %s waits for %s in a step (%s) that cannot judge it", row["runId"], event.type, step["type"])
                        continue
                    try:
                        judged = step_type.resolve_wait(event, FlowParkedWait(run_id=row["runId"], node_id=row["stepId"], visit=int(row["tokenId"]), flow=step["flow"],
                                                                              permissions=list(stored.get("permissions") or []), data=step.get("data")))
                        if inspect.isawaitable(judged):
                            judged = await judged
                    except Exception as err:  # noqa: BLE001
                        if self.logger is not None:
                            self.logger.warning("flows: judging %s for run %s: %s", event.type, row["runId"], err)
                        failure = failure or err
                        continue
                    if not judged:
                        continue
                    result = judged
                try:
                    # False: the run is no longer waiting there (it timed out or ended): the row goes either way
                    await self.service().signal(row["runId"], row["stepId"], int(row["tokenId"]), result)
                    if self.count is not None:
                        spawn(self._count_run(row["runId"], "resumed"), lambda _e: None)
                except Exception as err:  # noqa: BLE001
                    if self.count is not None:
                        spawn(self._count_run(row["runId"], "failed"), lambda _e: None)
                    # A store that failed is not a run that is gone: the row stays and the delivery fails, so the transport delivers the events again and the
                    # run is resumed (a lost resume would leave it to time out)
                    if self.logger is not None:
                        self.logger.warning("flows: delivering %s to run %s: %s", event.type, row["runId"], err)
                    failure = failure or err
                    continue
                done.add(row["id"])
                # The other waits of the same visit are not needed any more
                if step:
                    for other in rows:
                        if other["runId"] == row["runId"] and other["stepId"] == row["stepId"] and other["tokenId"] == row["tokenId"]:
                            done.add(other["id"])
                    left[f"{row['runId']}:{row['stepId']}:{row['tokenId']}"] = {"run_id": row["runId"], "step_id": row["stepId"], "token_id": row["tokenId"]}
        if done:
            await self.store.delete_event_waits(ids=list(done))
        for visit in left.values():
            await self.store.delete_event_waits(**visit)
        if failure is not None:
            raise failure
