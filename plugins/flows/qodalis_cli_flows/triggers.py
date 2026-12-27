"""Starts runs from events and schedules (contract sections 6 and 9a).  The event handler never waits for the store: a start is checked
against in-memory counters and put on a bounded queue that a background writer drains in batches."""

from __future__ import annotations

import asyncio
import uuid
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Callable, Optional

from qodalis_cli_server_abstractions import CliAttentionItem, ICliEventBus, has_cli_permission
from qodalis_cli_server_abstractions.events import CliEventSubscribeOptions, event_group_declaration, event_triggers, trigger_requirement
from qodalis_cli_server_abstractions.expressions import evaluate, is_truthy, parse_expression

from .guards import event_permission_refusal
from .clock import REAL_TIMER, FlowTimer, iso_utc, spawn
from .model import TRIGGER_NODE_ID
from .store import FlowsStore, Record

__all__ = ["FULL_RECONCILE_MS", "FlowTriggerIndex", "FlowTriggers", "INDEX_CHECK_MS", "INSERT_BATCH_SIZE", "MAX_PENDING_STARTS", "MAX_TRIGGER_HOPS", "schedule_job_id"]

#: An event is refused as a trigger when it is this many events deep (a loop through flows).
MAX_TRIGGER_HOPS = 8
#: A trigger error of a flow is written at most this often.
ERROR_WRITE_SECONDS = 60
MAX_PENDING_STARTS = 10_000
INSERT_BATCH_SIZE = 100
INDEX_CHECK_MS = 15_000
FULL_RECONCILE_MS = 300_000
_COUNT_REFRESH_MS = 1000
_LOCAL_CHANGE_EVENTS = frozenset(["flow:published", "flow:enabled", "flow:disabled", "flow:deleted", "flow:updated"])


def schedule_job_id(flow_id: str) -> str:
    return f"flows:{flow_id}"


class FlowTriggerIndex:
    """The enabled, published flows by trigger, held in memory: exact event type to triggers and namespace (``ns:*``) to triggers, so an
    event that matches nothing costs two lookups.  Built from ``store.list_trigger_flows()``."""

    def __init__(self) -> None:
        self._exact: dict[str, list[Record]] = {}
        self._namespaces: dict[str, list[Record]] = {}
        self._by_id: dict[str, Record] = {}
        self._schedules: list[Record] = []
        #: Event triggers left out because their filter does not parse (flow id to ``{name, message}``).
        self.bad_filters: dict[str, dict[str, str]] = {}
        self._plugin_rows: list[Record] = []

    def plugin_triggers(self) -> list[Record]:
        """The flows with a plugin trigger type (``trigger.task``) and the event patterns each listens to (the subscribers list shows them like
        event triggers): ``[{id, name, type, patterns}]``."""
        return self._plugin_rows

    def rebuild(self, rows: list[Record], plugins: Optional[dict[str, Record]] = None) -> None:
        """``plugins``: flow id to ``{"step": FlowStepType, "config": dict}`` for the flows whose trigger type a plugin added."""
        plugins = plugins or {}
        plugin_rows: list[Record] = []
        exact: dict[str, list[Record]] = {}
        namespaces: dict[str, list[Record]] = {}
        by_id: dict[str, Record] = {}
        schedules: list[Record] = []
        bad: dict[str, dict[str, str]] = {}
        for row in rows:
            by_id[row["id"]] = row
            trigger = row["trigger"]
            if trigger["type"] == "trigger.schedule":
                schedules.append(row)
            plugin = plugins.get(row["id"])
            if plugin is not None:
                patterns: list[str] = []
                try:
                    patterns = list(plugin["step"].event_trigger.events(plugin["config"]) or [])
                except Exception as err:  # noqa: BLE001
                    bad[row["id"]] = {"name": row["name"], "message": str(err)}
                if patterns:
                    plugin_rows.append({"id": row["id"], "name": row["name"], "type": trigger["type"], "patterns": list(dict.fromkeys(patterns))})
                for pattern in dict.fromkeys(patterns):
                    wildcard = pattern.endswith(":*")
                    (namespaces if wildcard else exact).setdefault(pattern[:-1] if wildcard else pattern, []).append({**row, "filter": None, "plugin": plugin})
                continue
            if trigger["type"] != "trigger.event" or not trigger.get("event"):
                continue
            entry = {**row, "filter": None}
            if trigger.get("filter"):
                try:
                    entry["filter"] = parse_expression(trigger["filter"])
                except Exception as err:  # noqa: BLE001
                    bad[row["id"]] = {"name": row["name"], "message": str(err)}
                    continue
            pattern = trigger["event"]
            wildcard = pattern.endswith(":*")
            (namespaces if wildcard else exact).setdefault(pattern[:-1] if wildcard else pattern, []).append(entry)
        self._exact, self._namespaces, self._by_id, self._schedules, self.bad_filters = exact, namespaces, by_id, schedules, bad
        self._plugin_rows = plugin_rows

    def match(self, event_type: str) -> list[Record]:
        """The triggers an event type matches: one lookup by the exact type, one by its namespace."""
        exact = self._exact.get(event_type)
        colon = event_type.find(":")
        ns = self._namespaces.get(event_type[: colon + 1]) if colon >= 0 else None
        if not exact:
            return ns or []
        return [*exact, *ns] if ns else exact

    def get(self, flow_id: str) -> Optional[Record]:
        return self._by_id.get(flow_id)

    def schedule_rows(self) -> list[Record]:
        return self._schedules

    def limits(self, flow_id: str) -> Optional[int]:
        """``maxConcurrentRuns`` of an enabled, published flow (a flow not in the index is unknown)."""
        row = self._by_id.get(flow_id)
        return row["limits"]["maxConcurrentRuns"] if row else None

    @property
    def size(self) -> int:
        return len(self._by_id)


@dataclass
class _Pending:
    flow_id: str
    run: Record
    #: The permission the event's data needs (a declared type with a permission in its audience): checked against the flow's as the start is written.
    needs: Optional[str] = None
    #: A plugin's trigger type decides (``accept``) whether this start happens and with which input: ``(entry, event)``.
    accept: Optional[tuple[Record, Any]] = None


@dataclass
class _Drops:
    name: str
    buckets: dict[int, int] = field(default_factory=dict)


class FlowTriggers:
    """``scheduler``: the shared ``jobs.scheduler`` (without it schedule triggers are unavailable); ``audit``: an async or sync callable;
    ``wake``: wakes the worker after runs were inserted."""

    def __init__(self, store: FlowsStore, event_bus: ICliEventBus, clock: Callable[[], Any], index: Optional[FlowTriggerIndex] = None, scheduler: Any = None,
                 logger: Any = None, audit: Optional[Callable[[dict[str, Any]], Any]] = None, wake: Optional[Callable[[], None]] = None, timer: Optional[FlowTimer] = None,
                 max_pending: int = MAX_PENDING_STARTS, batch_size: int = INSERT_BATCH_SIZE, index_check_ms: float = INDEX_CHECK_MS,
                 full_reconcile_ms: float = FULL_RECONCILE_MS,
                 events: Optional[Callable[[str], Any]] = None, permissions_of: Optional[Callable[[str, int], Any]] = None,
                 count: Optional[Callable[[str, str], None]] = None, step_type: Optional[Callable[[str], Any]] = None) -> None:
        #: The step type of a name (the registry): a trigger type a plugin added has an ``event_trigger``.
        self.step_type = step_type
        self._plugin_configs: dict[str, dict[str, Any]] = {}
        #: Flows whose stored trigger error this process knows of (from the index and from its own writes): only they are cleared when a run starts.
        self._with_error: set[str] = set()
        #: When this process last tried to store an error for a flow (seconds): a busy stream does not even ask the store more than once a minute.
        self._error_tried: dict[str, float] = {}
        #: Tells the events subscribers service what an event did to a flow (contract 27.1): ``count(flow_id, "started" | "failed")``.
        self.count = count
        self.store = store
        self.bus = event_bus
        self.clock = clock
        self.index = index or FlowTriggerIndex()
        self.scheduler = scheduler
        self.logger = logger
        self.audit = audit
        self.wake = wake
        self.timer = timer or REAL_TIMER
        self.max_pending = max_pending
        self.batch_size = batch_size
        self.index_check_ms = index_check_ms
        self.full_reconcile_ms = full_reconcile_ms
        #: The declaration of an event type (the server's catalog), and the permissions a published flow version declares.
        self.events = events
        self.permissions_of = permissions_of
        self._permission_cache: dict[str, list[str]] = {}
        self._warned: set[str] = set()
        self._queue: list[_Pending] = []
        self._pending: dict[str, int] = {}
        self._counts: dict[str, dict[str, int]] = {}
        self._drops: dict[str, _Drops] = {}
        self._refused_at: dict[str, int] = {}
        self._jobs: dict[str, str] = {}
        self._unsubscribe: Optional[Callable[[], None]] = None
        self._check_handle: Any = None
        self._drain_handle: Any = None
        self._sync_handle: Any = None
        self._refresh_handle: Any = None
        self._stale: set[str] = set()
        self._stamp: Optional[dict[str, Any]] = None
        self._ticks = 0
        self._draining = False
        self._syncing: Optional["asyncio.Future[None]"] = None
        self._sync_again = False
        self._disposed = False
        self._started = False
        self._job_tasks: set["asyncio.Task[Any]"] = set()
        #: Starts dropped over the life of the process (queue full, maxQueued, overlap skip), for tests and diagnostics.
        self.dropped = 0
        #: The most starts the queue held at once.
        self.peak_pending = 0

    @property
    def queued_starts(self) -> int:
        return len(self._queue)

    # -- lifecycle --------------------------------------------------------------------------------------------------------

    async def start(self) -> None:
        if self._started:
            return
        self._started = True
        await self.sync()
        if self._disposed:
            return
        # One copy of the server starts the runs of each event (the runs keep their dedup key, so a repeated delivery starts nothing twice).
        # A batch group: every event passes through here, the few that match start runs; one call takes what is ready
        if hasattr(self.bus, "subscribe_batch"):
            self._unsubscribe = self.bus.subscribe_batch("*", self._start_from_events, CliEventSubscribeOptions(group="flows.triggers", source="qodalis-cli-server-plugin-flows", max_batch=200, max_attempts=5, **event_group_declaration("flows.triggers")))
        else:
            self._unsubscribe = self.bus.subscribe("*", lambda event: self._start_from_events([event]), CliEventSubscribeOptions(group="flows.triggers", source="qodalis-cli-server-plugin-flows", max_attempts=5, **event_group_declaration("flows.triggers")))
        self._schedule_check()

    async def dispose(self) -> None:
        """Stops listening, drops queued starts and unregisters the schedule jobs; leaves no timer."""
        self._disposed = True
        if self._unsubscribe:
            self._unsubscribe()
            self._unsubscribe = None
        for handle in (self._check_handle, self._drain_handle, self._sync_handle, self._refresh_handle):
            if handle is not None:
                self.timer.clear(handle)
        self._check_handle = self._drain_handle = self._sync_handle = self._refresh_handle = None
        self._stale.clear()
        self._queue.clear()
        self._pending.clear()
        for flow_id in list(self._jobs):
            await self._remove_job(flow_id)
        for task in list(self._job_tasks):
            await asyncio.gather(task, return_exceptions=True)

    def _schedule_check(self) -> None:
        def fire() -> None:
            if self._disposed:
                return

            async def run() -> None:
                try:
                    await self._check()
                finally:
                    if not self._disposed:
                        self._schedule_check()

            spawn(run(), lambda e: self._warn("checking the trigger index", e))

        self._check_handle = self.timer.set(fire, self.index_check_ms)

    async def _check(self) -> None:
        """Every 15 s: one query for the change stamp, a rebuild only when it moved; a full reconcile every 5 minutes."""
        self._ticks += 1
        every = max(1, round(self.full_reconcile_ms / self.index_check_ms))
        try:
            if self._ticks % every == 0:
                return await self.sync()
            await self._refresh_counts(list(self._counts))
            stamp = await self.store.change_stamp()
            if self._stamp is None or stamp["count"] != self._stamp["count"] or stamp["latest"] != self._stamp["latest"]:
                await self.sync()
        except Exception as err:  # noqa: BLE001
            self._warn("checking the trigger index", err)

    def sync(self) -> "asyncio.Future[None]":
        """Rebuilds the index from the store and reconciles the schedule jobs (only those that changed).  Concurrent calls are merged."""
        if self._syncing is not None:
            self._sync_again = True
            return self._syncing

        async def run() -> None:
            try:
                while True:
                    self._sync_again = False
                    # The stamp first: a change made while the rows are read is seen by the next check
                    stamp = await self.store.change_stamp()
                    rows = await self.store.list_trigger_flows()
                    plugins = await self._plugin_triggers(rows)
                    if self._disposed:
                        return
                    self.index.rebuild(rows, plugins)
                    self._with_error.update(r["id"] for r in rows if r.get("hasTriggerError"))
                    self._stamp = stamp
                    await self._reconcile_jobs()
                    for flow_id, entry in self.index.bad_filters.items():
                        if self.logger:
                            self.logger.warning("flows: flow %s (%s): its trigger filter does not parse: %s", entry["name"], flow_id, entry["message"])
                    if not (self._sync_again and not self._disposed):
                        return
            finally:
                self._syncing = None

        self._syncing = asyncio.ensure_future(run())
        return self._syncing

    async def _plugin_triggers(self, rows: list[Record]) -> dict[str, Record]:
        """The trigger configs of the flows whose trigger type a plugin added (read from the published version, once per version)."""
        out: dict[str, Record] = {}
        wanted: set[str] = set()
        for row in rows:
            step = self.step_type(row["trigger"]["type"]) if self.step_type else None
            if step is None or step.event_trigger is None or (step.available is not None and step.available() is False):
                continue
            key = f"{row['id']}:{row['publishedVersion']}"
            wanted.add(key)
            config = self._plugin_configs.get(key)
            if config is None:
                version = await self.store.get_version(row["id"], row["publishedVersion"])
                node = next((n for n in (version["definition"]["nodes"] if version else []) if n.get("id") == TRIGGER_NODE_ID), None)
                config = (node or {}).get("config") or {}
                self._plugin_configs[key] = config
            out[row["id"]] = {"step": step, "config": config}
        for key in list(self._plugin_configs):
            if key not in wanted:
                del self._plugin_configs[key]
        return out

    # -- events -----------------------------------------------------------------------------------------------------------

    async def _start_from_events(self, events: list[Any]) -> None:
        """The handler of the group ``flows.triggers`` (contract 21.4): returns when the runs its events start are stored, and raises when the store fails, so
        the transport delivers the events again (the runs keep their dedup key: a repeat starts nothing twice).  Most events match no trigger and cost no
        store call; the rest are written in one insert per batch, inside the delivery.  A handler that is stopping raises: returning would acknowledge events
        whose runs were never started (contract 22)."""
        if self._disposed:
            raise RuntimeError("flows is stopping: the events are delivered again")
        mine: list[_Pending] = []
        for event in events:
            self._on_event(event, mine)
        if not mine:
            return
        try:
            for i in range(0, len(mine), self.batch_size):
                if self._disposed:
                    raise RuntimeError("flows is stopping: the events are delivered again")
                batch = await self._accepted(await self._permitted(mine[i:i + self.batch_size], True), True)
                flow_ids = list(dict.fromkeys(s.flow_id for s in batch))
                if batch:
                    try:
                        await self.store.insert_runs([s.run for s in batch])
                    except Exception:
                        self._count_all(batch, "failed")
                        raise
                    self._count_all(batch, "started")
                    await self._clear_errors(flow_ids)
                try:
                    fresh = await self.store.run_counts(flow_ids)
                    for flow_id in flow_ids:
                        self._counts[flow_id] = fresh.get(flow_id) or {"queued": 0, "active": 0}
                except Exception as err:  # noqa: BLE001
                    self._warn("refreshing the run counters", err)
                if self.wake:
                    self.wake()
        finally:
            for start in mine:
                left = self._pending.get(start.flow_id, 1) - 1
                if left > 0:
                    self._pending[start.flow_id] = left
                else:
                    self._pending.pop(start.flow_id, None)

    def _count_all(self, starts: list, outcome: str) -> None:
        """Counting never fails a delivery."""
        if self.count is None:
            return
        for start in starts:
            try:
                self.count(start.flow_id, outcome)
            except Exception:  # noqa: BLE001
                pass

    def _on_event(self, event: Any, sink: Optional[list[_Pending]] = None) -> None:
        """What the handler does for one event: no store call, no await.  ``sink`` takes the starts (the batch handler writes them); without one they are queued for the writer."""
        if self._disposed:
            return
        # ``flow:*`` types belong to the flows plugin (the bus refuses another source), so no source check is needed
        if event.type in _LOCAL_CHANGE_EVENTS:
            self._schedule_sync()
        matches = self.index.match(event.type)
        for trigger in matches:
            self._consider(trigger, event, sink)

    def _schedule_count_refresh(self, flow_id: str) -> None:
        self._stale.add(flow_id)
        if self._refresh_handle is not None:
            return

        def fire() -> None:
            self._refresh_handle = None
            ids = list(self._stale)
            self._stale.clear()
            if not self._disposed:
                spawn(self._refresh_counts(ids), lambda e: self._warn("refreshing the run counters", e))

        self._refresh_handle = self.timer.set(fire, _COUNT_REFRESH_MS)

    async def _refresh_counts(self, flow_ids: list[str]) -> None:
        if not flow_ids:
            return
        try:
            fresh = await self.store.run_counts(flow_ids)
            for flow_id in flow_ids:
                self._counts[flow_id] = fresh.get(flow_id) or {"queued": 0, "active": 0}
        except Exception as err:  # noqa: BLE001
            self._warn("refreshing the run counters", err)

    def _schedule_sync(self) -> None:
        if self._sync_handle is not None:
            return

        def fire() -> None:
            self._sync_handle = None
            if not self._disposed:
                spawn(self.sync(), lambda e: self._warn("re-syncing the triggers", e))

        self._sync_handle = self.timer.set(fire, 0)

    def _consider(self, trigger: Record, event: Any, sink: Optional[list[_Pending]] = None) -> None:
        # A flow never starts from its own run events
        if event.type.startswith("flow:run-") and event.data.get("flowId") == trigger["id"]:
            return
        plugin = trigger.get("plugin")
        ast = trigger.get("filter")
        if ast is not None and plugin is None:
            try:
                if not is_truthy(evaluate(ast, {"event": event.type, "data": event.data, "id": event.id, "timestamp": event.timestamp, "source": event.source})):
                    return
            except Exception:  # noqa: BLE001
                return
        # A plugin trigger's own cheap test first: an event of another project never uses a slot of the flow, is never counted and never refused
        prefilter = plugin["step"].event_trigger.matches if plugin is not None else None
        if prefilter is not None:
            try:
                if not prefilter(event, plugin["config"], {"id": trigger["id"], "name": trigger["name"]}):
                    return
            except Exception:  # noqa: BLE001
                return
        # A type that never triggers, or never for a flow, starts nothing; one that needs a permission is checked as the start is written
        needs: Optional[str] = None
        declared = self.events(event.type) if self.events else None
        if declared is not None:
            if not event_triggers(declared):
                return
            need = trigger_requirement(declared)
            if not need["ok"]:
                return
            needs = need.get("permission")
            # The permissions of the published version, when already known, are judged now: before admission, so a refused flow never uses a slot or counts a drop.
            # An unknown version is read and judged when the start is written
            known = self._permission_cache.get(f"{trigger['id']}:{trigger['publishedVersion']}") if needs else None
            if known is not None and not has_cli_permission(known, needs):
                self._warn_once(f"{trigger['name']} is not started by {event.type}: its data needs {needs}, which the flow does not declare")
                if plugin is not None:
                    self._record(trigger["id"], event_permission_refusal(needs))
                return
        hops = event.hops or 0
        max_hops = (plugin["step"].event_trigger.max_hops if plugin is not None else None) or MAX_TRIGGER_HOPS
        if hops >= max_hops:
            return self._refuse(trigger, event, max_hops)
        if not self._admit(trigger):
            return
        if len(self._queue) + len(sink or ()) >= self.max_pending:
            self._drop(trigger)
            return
        run = self._new_run(trigger, iso_utc(self.clock()), f"event:{trigger['id']}:{event.id}",
                            {"kind": "event", "event": event.type, "data": event.data, "id": event.id, "timestamp": event.timestamp, "source": event.source},
                            event.data, event.correlation_id or str(uuid.uuid4()), hops)
        start = _Pending(trigger["id"], run, needs, (trigger, event) if plugin is not None else None)
        (sink if sink is not None else self._queue).append(start)
        self.peak_pending = max(self.peak_pending, len(self._queue) + len(sink or ()))
        self._pending[trigger["id"]] = self._pending.get(trigger["id"], 0) + 1
        if sink is None:
            self._schedule_drain()

    def _admit(self, trigger: Record) -> bool:
        """``overlap: skip`` and ``maxQueued`` against the counters (the store's counts as of the last batch plus the starts still queued here)."""
        c = self._counts.get(trigger["id"]) or {"queued": 0, "active": 0}
        waiting = self._pending.get(trigger["id"], 0)
        limits = trigger["limits"]
        if (limits["overlap"] == "skip" and c["queued"] + c["active"] + waiting >= limits["maxConcurrentRuns"]) or c["queued"] + waiting >= limits["maxQueued"]:
            # The counters only ever fall when the store says so: look again soon, so a finished run frees its slot
            self._schedule_count_refresh(trigger["id"])
            return self._drop(trigger)
        return True

    @staticmethod
    def _new_run(trigger: Record, now: str, dedup_key: str, payload: dict[str, Any], run_input: Any, correlation_id: str, hops: int) -> Record:
        return {
            "id": str(uuid.uuid4()), "flowId": trigger["id"], "flowName": trigger["name"], "flowVersion": trigger["publishedVersion"], "status": "queued", "error": None,
            "correlationId": correlation_id, "hops": hops, "cancelRequested": False, "startedBy": None, "createdAt": now, "startedAt": None, "completedAt": None,
            "trigger": payload, "input": run_input,
            # The initial variables come from the version when the engine first advances the run
            "state": {"tokens": [{"id": str(uuid.uuid4()), "nodeId": TRIGGER_NODE_ID, "visit": 1, "attempt": 1}], "vars": {}, "steps": {}, "visits": {}, "stepCount": 0},
            "output": None, "draftDefinition": None, "dedupKey": dedup_key, "wakeAt": None, "claimToken": None, "leaseUntil": None,
        }

    # -- drops and refusals -----------------------------------------------------------------------------------------------

    def _minute(self) -> int:
        return int(self.clock().timestamp() * 1000 // 60_000)

    def _drop(self, trigger: Record) -> bool:
        """Counts a dropped start per flow (hourly window); always False, so callers can ``return self._drop(...)``."""
        self.dropped += 1
        entry = self._drops.setdefault(trigger["id"], _Drops(trigger["name"]))
        entry.name = trigger["name"]
        minute = self._minute()
        entry.buckets[minute] = entry.buckets.get(minute, 0) + 1
        return False

    def _refuse(self, trigger: Record, event: Any, max_hops: int = MAX_TRIGGER_HOPS) -> None:
        self.dropped += 1
        minute = self._minute()
        if self._refused_at.get(trigger["id"]) == minute:
            return
        self._refused_at[trigger["id"]] = minute
        if self.audit is None:
            return

        async def write() -> None:
            result = self.audit({
                "event": "flows.trigger.refused", "username": "flows", "actor": "flows", "target": f"flow:{trigger['name']}",
                "details": f"Refused {event.type}: it is {event.hops} events deep (at most {max_hops - 1})",
                "properties": {"flowId": trigger["id"], "event": event.type, "eventId": event.id, "hops": event.hops},
            })
            if asyncio.iscoroutine(result) or isinstance(result, asyncio.Future):
                await result

        spawn(write(), lambda e: self._warn("auditing a refused trigger", e))

    def attention_items(self) -> list[CliAttentionItem]:
        """One "needs attention" item per flow that dropped starts in the last hour, one per unusable trigger."""
        now = self.clock()
        minute = self._minute()
        items: list[CliAttentionItem] = []
        for flow_id in list(self._drops):
            entry = self._drops[flow_id]
            total = 0
            for bucket in list(entry.buckets):
                if bucket <= minute - 60:
                    del entry.buckets[bucket]
                else:
                    total += entry.buckets[bucket]
            if total == 0:
                del self._drops[flow_id]
                continue
            items.append(CliAttentionItem(id=f"flows.dropped:{flow_id}", level="warning", title=f"{entry.name} dropped {total:,} starts in the last hour",
                                          detail="Its queue limit (maxQueued), its overlap setting or the start queue was full", count=total, time=iso_utc(now), path=f"/flows/{entry.name}"))
        for flow_id, entry in self.index.bad_filters.items():
            items.append(CliAttentionItem(id=f"flows.filter:{flow_id}", level="error", title=f"{entry['name']}: the trigger filter does not parse",
                                          detail=f"{entry['message']}. The trigger is switched off until the filter is fixed.", path=f"/flows/{entry['name']}"))
        if self.scheduler is None:
            for row in self.index.schedule_rows():
                items.append(CliAttentionItem(id=f"flows.schedule:{row['id']}", level="warning", title=f"{row['name']}: its schedule trigger is not running",
                                              detail="The jobs plugin is not installed, so schedule triggers are unavailable", path=f"/flows/{row['name']}"))
        return items

    # -- the writer -------------------------------------------------------------------------------------------------------

    def _schedule_drain(self) -> None:
        if self._drain_handle is not None or self._draining:
            return

        def fire() -> None:
            self._drain_handle = None
            spawn(self._drain(), lambda e: self._warn("writing starts", e))

        self._drain_handle = self.timer.set(fire, 0)

    async def _drain(self) -> None:
        """Inserts the queued starts in batches (one ``insert_runs`` each), refreshes the counters of their flows, wakes the worker."""
        if self._draining or self._disposed:
            return
        self._draining = True
        try:
            while self._queue and not self._disposed:
                taken, self._queue = self._queue[: self.batch_size], self._queue[self.batch_size:]
                batch = await self._accepted(await self._permitted(taken))
                flow_ids = list(dict.fromkeys(s.flow_id for s in batch))
                try:
                    await self.store.insert_runs([s.run for s in batch])
                    self._count_all(batch, "started")
                    await self._clear_errors(flow_ids)
                except Exception as err:  # noqa: BLE001
                    self._warn(f"inserting {len(batch)} runs", err)
                    self._count_all(batch, "failed")
                    for start in batch:
                        self._drop({"id": start.flow_id, "name": start.run["flowName"]})
                try:
                    fresh = await self.store.run_counts(flow_ids)
                    for flow_id in flow_ids:
                        self._counts[flow_id] = fresh.get(flow_id) or {"queued": 0, "active": 0}
                except Exception as err:  # noqa: BLE001
                    self._warn("refreshing the run counters", err)
                # Every start taken is released, also the ones that were not started (a flow without the permission, a failed read)
                for start in taken:
                    left = self._pending.get(start.flow_id, 1) - 1
                    if left > 0:
                        self._pending[start.flow_id] = left
                    else:
                        self._pending.pop(start.flow_id, None)
                if self.wake:
                    self.wake()
        finally:
            self._draining = False
            if self._queue and not self._disposed:
                self._schedule_drain()

    async def _held(self, flow_id: str, version: int, strict: bool, name: str) -> Optional[list[str]]:
        """The permissions of a published version, cached; ``None`` when the read failed (a failed read is not remembered)."""
        key = f"{flow_id}:{version}"
        held = self._permission_cache.get(key)
        if held is not None:
            return held
        read: Optional[list[str]] = None
        try:
            if self.permissions_of is not None:
                read = await self.permissions_of(flow_id, version)
        except Exception as err:  # noqa: BLE001
            if strict:
                raise
            self._warn(f"reading the permissions of {name}", err)
            return None
        held = list(read or [])
        if len(self._permission_cache) > 1000:
            self._permission_cache.clear()
        self._permission_cache[key] = held
        return held

    async def _accepted(self, starts: list[_Pending], strict: bool = False) -> list[_Pending]:
        """The starts of a plugin's trigger type go through its ``accept``, which decides and gives the run's input (a start without one passes).  An
        ``accept`` that raises starts nothing for that flow and never takes the other flows' starts of the batch with it; a failed read of the flow's
        permissions raises when ``strict`` (the batch handler), so the events are delivered again."""
        if not any(s.accept for s in starts):
            return starts
        kept: list[_Pending] = []
        for start in starts:
            if start.accept is None:
                kept.append(start)
                continue
            entry, event = start.accept
            permissions = await self._held(start.run["flowId"], start.run["flowVersion"], strict, start.run["flowName"]) or []
            try:
                decided = entry["plugin"]["step"].event_trigger.accept(event, entry["plugin"]["config"], {"id": entry["id"], "name": entry["name"], "permissions": permissions})
                if asyncio.iscoroutine(decided) or isinstance(decided, asyncio.Future):
                    decided = await decided
                if not decided:
                    continue
                if decided.get("refused"):
                    # A refusal the flow's owner must fix: shown on the flow (an admission refusal is no error)
                    self._record(entry["id"], {"message": decided["refused"]["message"], "code": decided["refused"]["code"]})
                    continue
                start.run["input"] = decided.get("input")
                start.run["trigger"] = {"kind": "event", "event": event.type, "data": event.data, "id": event.id, "timestamp": event.timestamp, "source": event.source, "input": decided.get("input")}
                kept.append(start)
            except Exception as err:  # noqa: BLE001
                self._trigger_failed(entry, event, err)
        return kept

    def _record(self, flow_id: str, error: dict[str, str]) -> None:
        """Stores a trigger error without holding the event path back; a failure of the store is logged."""
        spawn(self.record_error(flow_id, error), lambda e: self._warn("storing the last trigger error", e))

    async def record_error(self, flow_id: str, error: dict[str, str]) -> None:
        """Stores a trigger error with the flow, never more than once a minute per flow: this process checks its own clock, the store checks the stored ``at``, so
        several copies write no more often than one."""
        now = self.clock()
        tried = self._error_tried.get(flow_id)
        if tried is not None and (now.timestamp() - tried) * 1000 < ERROR_WRITE_SECONDS * 1000:
            return
        self._error_tried[flow_id] = now.timestamp()
        self._with_error.add(flow_id)
        await self.store.record_trigger_error(flow_id, {"message": error["message"], "at": iso_utc(now), **({"code": error["code"]} if error.get("code") else {})}, ERROR_WRITE_SECONDS * 1000)

    async def _clear_errors(self, flow_ids: list[str]) -> None:
        """Clears the stored trigger error of flows this process knows have one (a run was started by their trigger): the others cost no statement."""
        known = [i for i in flow_ids if i in self._with_error]
        if not known:
            return
        for flow_id in known:
            self._with_error.discard(flow_id)
            self._error_tried.pop(flow_id, None)
        try:
            await self.store.clear_trigger_error(known)
        except Exception as err:  # noqa: BLE001
            self._warn("clearing the last trigger error", err)

    def _trigger_failed(self, entry: Record, event: Any, err: BaseException) -> None:
        message = str(err)
        self._record(entry["id"], {"message": message, "code": "error"})
        if self.count is not None:
            try:
                self.count(entry["id"], "failed")
            except Exception:  # noqa: BLE001
                pass
        self._warn_once(f"the trigger of {entry['name']} on {event.type} failed: {message}")

    async def _permitted(self, starts: list[_Pending], strict: bool = False) -> list[_Pending]:
        """The starts whose flow holds the permission their event's data needs (a start without such a need is kept as is)."""
        if not any(s.needs for s in starts):
            return starts
        kept: list[_Pending] = []
        for start in starts:
            if not start.needs:
                kept.append(start)
                continue
            held = await self._held(start.run["flowId"], start.run["flowVersion"], strict, start.run["flowName"])
            if held is None:
                continue
            if has_cli_permission(held, start.needs):
                kept.append(start)
            else:
                # Never started: the counters are released by the caller with the rest of the batch
                event = (start.run.get("trigger") or {}).get("event")
                if start.accept is not None:
                    self._record(start.flow_id, event_permission_refusal(start.needs))
                self._warn_once(f"{start.run['flowName']} is not started by {event}: its data needs {start.needs}, which the flow does not declare")
        return kept

    def _warn_once(self, message: str) -> None:
        if message in self._warned:
            return
        self._warned.add(message)
        if self.logger is not None:
            self.logger.warning("flows: %s", message)

    async def flush(self) -> None:
        """Resolves when the queue is empty and the writer is idle (tests and shutdown)."""
        if self._drain_handle is not None:
            self.timer.clear(self._drain_handle)
            self._drain_handle = None
        while self._queue or self._draining:
            if not self._draining:
                await self._drain()
            else:
                await asyncio.sleep(0)

    # -- schedules --------------------------------------------------------------------------------------------------------

    async def _reconcile_jobs(self) -> None:
        scheduler = self.scheduler
        if scheduler is None:
            return
        wanted = {row["id"]: row for row in self.index.schedule_rows()}
        for flow_id in list(self._jobs):
            if flow_id not in wanted:
                await self._remove_job(flow_id)
        for row in wanted.values():
            trigger = row["trigger"]
            cron = trigger.get("cron") or ""
            time_zone = trigger.get("timeZone")
            state = f"{cron}|{time_zone or ''}|{row['name']}"
            known = self._jobs.get(row["id"])
            if known == state:
                continue
            job_id = schedule_job_id(row["id"])
            description = f"Runs the flow {row['name']} ({cron})"
            try:
                if known is None:
                    from qodalis_cli_server_abstractions import CliJobOptions, ICliJob

                    triggers = self
                    flow_id, name = row["id"], row["name"]

                    class _ScheduleJob(ICliJob):
                        async def execute_async(self, context: Any, cancellation_event: Any) -> None:
                            run_id = await triggers.fire(flow_id)
                            if run_id:
                                context.properties["runId"] = run_id
                            context.logger.info(f"Flow {name} started run {run_id}" if run_id else f"Flow {name}: no run started")

                    scheduler.register(_ScheduleJob(), CliJobOptions(
                        id=job_id, name=f"Flows: {name}", description=description, group="flows", tags=["flows", f"flow:{name}"], schedule=cron,
                        time_zone=time_zone, max_retries=0, overlap_policy="skip", enabled=True))
                else:
                    await scheduler.update_options(job_id, schedule=cron, time_zone=time_zone, description=description)
                self._jobs[row["id"]] = state
            except Exception as err:  # noqa: BLE001
                self._warn(f"registering job {job_id}", err)

    async def _remove_job(self, flow_id: str) -> None:
        try:
            if self.scheduler is not None:
                await self.scheduler.unregister(schedule_job_id(flow_id))
        except Exception as err:  # noqa: BLE001
            self._warn(f"unregistering job {schedule_job_id(flow_id)}", err)
        self._jobs.pop(flow_id, None)

    async def fire(self, flow_id: str) -> Optional[str]:
        """The schedule's job body: queues a run of the published version, once per occurrence even when two instances fire."""
        row = self.index.get(flow_id)
        if row is None or self._disposed:
            return None
        now = self.clock()
        scheduled_at = iso_utc(now.replace(second=0, microsecond=0))
        counts = (await self.store.run_counts([flow_id])).get(flow_id) or {"queued": 0, "active": 0}
        limits = row["limits"]
        if (limits["overlap"] == "skip" and counts["queued"] + counts["active"] >= limits["maxConcurrentRuns"]) or counts["queued"] >= limits["maxQueued"]:
            self._drop(row)
            return None
        # The fixed input of the trigger is in the published document: one read per occurrence (a schedule fires rarely)
        version = await self.store.get_version(flow_id, row["publishedVersion"])
        trigger_node = next((n for n in (version["definition"]["nodes"] if version else []) if n.get("id") == "trigger"), None)
        configured = (trigger_node or {}).get("config", {}).get("input")
        fixed = configured if isinstance(configured, dict) else {}
        run = self._new_run(row, iso_utc(now), f"schedule:{flow_id}:{scheduled_at}", {"kind": "schedule", "scheduledAt": scheduled_at, "input": {**fixed, "scheduledAt": scheduled_at}},
                            {**fixed, "scheduledAt": scheduled_at}, str(uuid.uuid4()), 0)
        if not await self.store.insert_run(run):
            return None
        if self.wake:
            self.wake()
        return run["id"]

    def _warn(self, what: str, err: BaseException) -> None:
        if self.logger is not None:
            self.logger.warning("flows: %s: %s", what, err)
