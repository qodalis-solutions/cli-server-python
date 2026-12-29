"""The flow engine (contract section 9): advances a claimed run, token by token, until it waits or ends.  Checkpoints follow
section 9a: pure (``inline``) steps run in memory and their rows are buffered; one transaction before a step with side effects,
one after it, one at a wait and one at the end; nothing is written after the claim was lost.

Time goes through an injectable clock and :class:`FlowTimer` (tests drive both); a step is cancelled through the
``asyncio.Event`` of its context (abort, timeout, shutdown) and, should it ignore it, by cancelling its task."""

from __future__ import annotations

import asyncio
import copy
import json
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta, timezone
from typing import Any, Awaitable, Callable, Optional

from qodalis_cli_server_abstractions import (
    CliCaller,
    mark_flow_caller,
    FlowContext,
    FlowStepContext,
    FlowStepEnd,
    FlowStepError,
    FlowStepPort,
    FlowStepWait,
    ICliEventBus,
    cli_event_bus_with_source,
    missing_permissions,
)
from qodalis_cli_server_abstractions.events import CliEventAudience, CliEventPublishOptions
from qodalis_cli_server_abstractions.expressions import compact_json
from qodalis_cli_server_abstractions.js_compat import utf16_length

from .clock import REAL_TIMER, FlowTimer, RealTimer, iso_utc, parse_iso, spawn
from .compile import CompiledCache, CompiledGraph, CompiledNode, compile_definition
from .model import TRIGGER_NODE_ID
from .secrets import FlowSecretResolver, SecretMasker
from .steps.check_config import check_rendered_config
from .steps.registry import FlowStepRegistry
from .store import FINISHED_RUN_STATUSES, FlowsStore, PageRequest, Record
from .trace import DEBUG_PAUSE_MS, MAX_TRACE_VARS_BYTES, evaluations_of, new_trace, seal_trace
from .waiting import describe_wait, seal_wait_data

__all__ = [
    "FlowEngine",
    "FlowStepExecutor",
    "FlowTimer",
    "LEASE_MS",
    "LEASE_RENEW_MS",
    "MAX_OUTPUT_BYTES",
    "MAX_STATE_BYTES",
    "MAX_STEPS",
    "REAL_TIMER",
    "RealTimer",
    "iso_utc",
    "retry_delay_ms",
    "spawn",
]

FlowStepExecutor = Callable[[FlowStepContext], Awaitable[Any]]

LEASE_MS = 60_000
LEASE_RENEW_MS = 20_000
#: How often the worker looks for a cancel of the run while a step executes.
CANCEL_POLL_MS = 2_000
#: The default of the setting ``maxRunSteps``: the steps one run may enter (loops count each pass).
MAX_STEPS = 10_000
DEFAULT_MAX_RUN_DAYS = 30
#: The wake time of a wait for a signal that has no deadline: far enough never to be due.
NO_DEADLINE = "9999-12-31T23:59:59.999Z"
MAX_ROW_BYTES = 256 * 1024
ROW_PREVIEW_CHARS = 4096
MAX_OUTPUT_BYTES = 1024 * 1024
MAX_STATE_BYTES = 4 * 1024 * 1024
MAX_RETRY_DELAY_MS = 3_600_000
#: Failures a retry cannot change.
_NEVER_RETRIED = frozenset(["config_error", "permission_denied", "step_unavailable"])

def retry_delay_ms(strategy: str, delay_ms: float, attempt: int) -> float:
    """The delay before retry number ``attempt`` (1 for the first retry) of a policy, at most one hour."""
    ms = delay_ms * attempt if strategy == "linear" else delay_ms * 2 ** (attempt - 1) if strategy == "exponential" else delay_ms
    return min(ms, MAX_RETRY_DELAY_MS)


def _surely_under(value: Any, limit: int) -> bool:
    """True when ``value`` is certainly at most ``limit`` bytes as JSON: the C encoder's length (at most 4 bytes a character) is far under it.  The exact,
    slower ``compact_json`` (JavaScript number text) is only needed near the limit, so a loop over a long list does not pay it on every pass."""
    try:
        return len(json.dumps(value, ensure_ascii=False, separators=(",", ":"))) * 4 + 64 <= limit
    except (TypeError, ValueError):
        return False


def _size_of(value: Any, limit: Optional[int] = None) -> int:
    """The size in bytes as JSON; with ``limit``, a value surely under it answers 0 without the exact count."""
    if limit is not None and _surely_under(value, limit):
        return 0
    return len(compact_json(value).encode("utf-8", "surrogatepass"))


def _limit_row(value: Any) -> Any:
    """A row's input or output over 256 KB as JSON is replaced by a preview."""
    if value is None or _surely_under(value, MAX_ROW_BYTES):
        return value
    text = compact_json(value)
    if len(text.encode("utf-8", "surrogatepass")) <= MAX_ROW_BYTES:
        return value
    return {"truncated": True, "preview": text[:ROW_PREVIEW_CHARS]}


class _Aborted(Exception):
    pass


class _Cancelled(Exception):
    """The run's cancel was requested while a step executed: the step's event is set and its result discarded."""


@dataclass
class _Failure:
    code: str
    message: str
    #: What the step had when it failed (a command's exit code and text, an HTTP answer): kept on the row.
    output: Any = None
    has_output: bool = False


def _origin_of(tok: Record) -> Record:
    """The node a token came from and the port it left by (a loop tells its own body from the outside by them), kept when the token waits or retries."""
    return {"from": tok["from"], "via": tok.get("via")} if tok.get("from") is not None else {}


@dataclass
class _Work:
    """What one ``advance`` of a run holds."""

    run: Record
    token: str
    graph: CompiledGraph
    state: Record
    abort: asyncio.Event
    masker: SecretMasker
    rows: dict[int, Record] = field(default_factory=dict)
    dirty: set[int] = field(default_factory=set)
    persisted: set[int] = field(default_factory=set)
    cancel: bool = False
    lost: bool = False
    announce_start: bool = False
    trimmed: bool = False
    #: When this server picked the run up (a start or a resume after a wait): ``maxRunSeconds`` counts from here.
    resumed_at: float = 0.0
    #: The active time earlier claims used (``state.activeMs`` when the run was claimed).
    active_base: float = 0.0


def _is_object(value: Any) -> bool:
    return isinstance(value, dict)


def _node_kinds(graph: CompiledGraph, registry: Any = None) -> dict[str, bool]:
    kinds = getattr(graph, "_kinds", None)
    if kinds is None:
        types = {n.type for n in graph.nodes.values()}
        # A plugin's step that parks on events (``parks_on_events``) owes the same cleanup as ``control.waitForEvent``
        parks = registry is not None and any((registry.get(t) is not None and registry.get(t).parks_on_events is True) for t in types)
        kinds = {"task": "human.task" in types, "subflow": "control.subflow" in types, "eventWait": "control.waitForEvent" in types or parks}
        try:
            graph._kinds = kinds  # type: ignore[attr-defined]
        except AttributeError:  # pragma: no cover - a frozen graph
            pass
    return kinds


class _MaskedLogger:
    def __init__(self, logger: Any, masker: SecretMasker) -> None:
        self._logger = logger
        self._masker = masker

    def _log(self, name: str, message: Any, *args: Any) -> None:
        if self._logger is None:
            return
        method = getattr(self._logger, name, None) or getattr(self._logger, "warning" if name == "warn" else name, None)
        if method is None:
            return
        mask = lambda v: self._masker.text(v) if isinstance(v, str) else v  # noqa: E731
        method(self._masker.text(str(message)), *[mask(a) for a in args])

    def debug(self, message: Any, *args: Any) -> None:
        self._log("debug", message, *args)

    def info(self, message: Any, *args: Any) -> None:
        self._log("info", message, *args)

    def warn(self, message: Any, *args: Any) -> None:
        self._log("warn", message, *args)

    warning = warn

    def error(self, message: Any, *args: Any) -> None:
        self._log("error", message, *args)


class FlowEngine:
    """Advances claimed runs.  ``settings``: ``maxRunSeconds``, ``workerIntervalMs``.  ``executors``: a test hook, a scripted executor
    per node id used instead of its step type's ``execute``.  ``wake(after_ms)``: called when a run waits for a time due within the
    worker interval."""

    versions: Any = None
    #: Told when a run ended, only for runs that can have something to clean up (a graph with a task or subflow step, or a run another run started).
    on_run_end: Optional[Callable[[Record, dict[str, bool]], Any]] = None
    #: The event waits of a step that parks on events (``FlowStepContext.events``): the flows plugin's ``EventWaiters.events_for``.  Called with
    #: ``(run_id, node_id, visit, step_type, flow, permissions, now)``.
    event_waits: Optional[Callable[..., Any]] = None
    #: True when a guard of another plugin may hide the data of a flow's runs (events of its runs then carry no error text): ``restricts(flow)``.
    restricts: Optional[Callable[[dict[str, Any]], Any]] = None

    async def _version(self, run: Any) -> Any:
        if self.versions is not None:
            return await self.versions.get(run["flowId"], run["flowVersion"])
        return await self.store.get_version(run["flowId"], run["flowVersion"])

    def __init__(self, store: FlowsStore, registry: FlowStepRegistry, compiled: CompiledCache, clock: Callable[[], datetime], event_bus: ICliEventBus,
                 settings: Optional[dict[str, Any]] = None, logger: Any = None, secrets: Optional[FlowSecretResolver] = None,
                 executors: Optional[dict[str, FlowStepExecutor]] = None, timer: Optional[FlowTimer] = None,
                 wake: Optional[Callable[[float], None]] = None) -> None:
        self.store = store
        self.registry = registry
        self.compiled = compiled
        self.clock = clock
        self.bus = cli_event_bus_with_source(event_bus, "flows")
        self.settings = {"maxRunSeconds": 86_400, "workerIntervalMs": 2000, **(settings or {})}
        self.logger = logger
        self.secrets = secrets
        self.executors = executors if executors is not None else {}
        self.timer = timer or REAL_TIMER
        self.wake = wake
        self._compiling: dict[str, "asyncio.Future[Optional[CompiledGraph]]"] = {}

    def _now(self) -> datetime:
        return self.clock()

    def _iso(self, moment: Optional[datetime] = None) -> str:
        return iso_utc(moment or self._now())

    # -- entry ------------------------------------------------------------------------------------------------------------

    async def advance(self, run: Record, claim_token: str, abort: asyncio.Event) -> None:
        """Advances a claimed run until it waits or ends.  ``abort``: set when the server shuts down."""
        key = CompiledCache.key(run["flowId"], run["flowVersion"], run["id"])
        graph = await self._graph_for(key, run)
        missing = graph is None
        started = {**run, "startedAt": run["startedAt"] or self._iso()}
        w = _Work(
            run=started, token=claim_token, graph=graph or compile_definition({"schema": 1, "nodes": [], "edges": []}, self.registry),
            state=copy.deepcopy(run["state"]), abort=abort, masker=SecretMasker(), cancel=run["cancelRequested"], announce_start=run["startedAt"] is None, resumed_at=self._now().timestamp() * 1000, active_base=float(run["state"].get("activeMs") or 0),
        )
        # A run created without reading the definition (event and schedule starts) begins with its initial variables
        tokens = w.state["tokens"]
        if w.state["stepCount"] == 0 and tokens and tokens[0]["nodeId"] == TRIGGER_NODE_ID and not w.state["vars"]:
            w.state["vars"] = copy.deepcopy(w.graph.variables)
        try:
            if missing:
                await self._finish(w, "failed", error={"code": "definition_missing", "message": f"the definition of version {run['flowVersion']} of flow {run['flowName']} is gone"})
            else:
                await self._loop(w)
        finally:
            if run["flowVersion"] == 0 and w.run["status"] in FINISHED_RUN_STATUSES:
                self.compiled.drop(key)

    async def _graph_for(self, key: str, run: Record) -> Optional[CompiledGraph]:
        """The compiled graph of the run's version: from the cache, else compiled once however many runs ask at the same time."""
        hit = self.compiled.peek(key)
        if hit is not None:
            return hit
        pending = self._compiling.get(key)
        if pending is None:
            pending = asyncio.get_running_loop().create_future()
            self._compiling[key] = pending
            try:
                if run["flowVersion"] == 0:
                    definition = run.get("draftDefinition")
                else:
                    version = await self._version(run)
                    definition = version["definition"] if version else None
                pending.set_result(self.compiled.compile(key, run["flowId"], definition) if definition else None)
            except BaseException as err:
                pending.set_exception(err)
                raise
            finally:
                self._compiling.pop(key, None)
            return pending.result()
        return await pending

    # -- the loop ---------------------------------------------------------------------------------------------------------

    async def _loop(self, w: _Work) -> None:
        graph, state = w.graph, w.state
        while True:
            if w.abort.is_set() or w.lost:
                return
            if not state["tokens"]:
                return await self._finish(w, "completed", output=None)
            tok = state["tokens"][0]
            if w.cancel:
                return await self._finish(w, "cancelled")
            late = self._timed_out(w)
            if late:
                days = self.settings.get("maxRunDays", DEFAULT_MAX_RUN_DAYS)
                message = f"the run is older than {days:g} days" if late == "life" else f"the run was active for more than {self.settings['maxRunSeconds']:g} seconds"
                return await self._finish(w, "timed_out", error={"code": "run_timeout", "message": message})
            if tok["nodeId"] == TRIGGER_NODE_ID:
                self._move(w, tok, TRIGGER_NODE_ID, "out")
                continue
            node = graph.nodes.get(tok["nodeId"])
            if node is None:
                return await self._finish(w, "failed", error={"code": "step_error", "message": f"the node {tok['nodeId']} is not in the definition", "nodeId": tok["nodeId"]})
            entered = state["visits"].get(node.id, 0) >= tok["visit"]
            if entered and tok.get("wait"):
                if not await self._resume_wait(w, node, tok):
                    return
                continue
            if not node.inline and not w.cancel and await self.store.is_cancel_requested(w.run["id"]):
                w.cancel = True
                continue
            max_steps = self.settings.get("maxRunSteps") or MAX_STEPS
            if not entered and state["stepCount"] >= max_steps:
                return await self._finish(w, "failed", error={"code": "step_limit", "message": f"a run may enter at most {max_steps} steps", "nodeId": node.id})
            if w.run.get("debug") and not entered and not await self._debug_gate(w, node, tok):
                return
            if not await self._run_node(w, node, tok, entered):
                return

    async def _debug_gate(self, w: _Work, node: CompiledNode, tok: Record) -> bool:
        """A debug run before a step (contract 23.3): a token that was paused here is released by the debugger's answer (``step``, ``continue`` or ``stop``;
        silence for an hour cancels the run with ``debug_timeout``), and a run that should pause (first, each, a breakpoint, after a ``step``) parks as a
        signal wait with the step not yet run.  False when the run stopped here."""
        dbg = w.state.setdefault("debug", {"breakpoints": [], "mocks": {}})
        if tok.get("pause"):
            answer = tok.get("result")
            if not answer:
                await self._finish(w, "cancelled", error={"code": "debug_timeout", "message": "the run stood paused for more than an hour", "nodeId": node.id})
                return False
            out = answer.get("output") if _is_object(answer.get("output")) else {}
            if out.get("breakpoints") is not None:
                dbg["breakpoints"] = out["breakpoints"]
            if out.get("mocks") is not None:
                dbg["mocks"] = out["mocks"]
            w.state["tokens"] = [{"id": tok["id"], "nodeId": tok["nodeId"], "visit": tok["visit"], "attempt": tok["attempt"], **_origin_of(tok)}]
            if out.get("action") == "stop":
                await self._finish(w, "cancelled")
                return False
            if out.get("action") == "continue":
                dbg.pop("pause", None)
                dbg["stepping"] = False
            else:
                dbg["stepping"] = True
            dbg["released"] = f"{node.id}:{tok['visit']}"
            return True
        if dbg.get("released") == f"{node.id}:{tok['visit']}":
            return True
        pause = dbg.get("stepping") is True or dbg.get("pause") == "each" or (dbg.get("pause") == "first" and w.state["stepCount"] == 0) or node.id in dbg["breakpoints"]
        if not pause:
            return True
        w.state["tokens"] = [{"id": tok["id"], "nodeId": tok["nodeId"], "visit": tok["visit"], "attempt": tok["attempt"], "wait": True, "signal": True, "pause": True, **_origin_of(tok)}]
        await self._park(w, self._iso(self._now() + timedelta(milliseconds=DEBUG_PAUSE_MS)))
        return False

    def _decide(self, w: _Work, node: CompiledNode, row: Record, port: str, output: Any) -> None:
        """What a step decided (23.2): the test of an ``if``, the value a ``switch`` read, a loop's turn."""
        trace = self._trace(w, row)
        # A mocked step evaluated nothing: the port is the mock's
        if trace is None or trace["mocked"]:
            return
        config = node.config if isinstance(node.config, dict) else {}
        inputs = row.get("input") if _is_object(row.get("input")) else {}
        if node.type == "control.if":
            result = output.get("result") if _is_object(output) else None
            trace["decision"] = {"expression": str(config.get("condition") or ""), "value": result, "port": port}
        elif node.type == "control.switch":
            trace["decision"] = {"expression": str(config.get("value") or ""), "value": inputs.get("value"), "port": port}
        elif node.type == "control.loop":
            trace["decision"] = {"expression": "items", "value": output, "port": port}

    @staticmethod
    def _trace(w: _Work, row: Record) -> Optional[Record]:
        """The trace of a debug run's step row (created with the first thing recorded)."""
        if not w.run.get("debug"):
            return None
        if row.get("trace") is None:
            row["trace"] = new_trace()
        return row["trace"]

    def _trace_event(self, w: _Work, row: Record, what: str, detail: Optional[str] = None) -> None:
        trace = self._trace(w, row)
        if trace is not None:
            trace["events"].append({"at": self._iso(), "what": what, **({"detail": w.masker.text(detail)} if detail is not None else {})})

    def _timed_out(self, w: _Work) -> Any:
        """``maxRunSeconds`` bounds the time since the run started or was last picked up (waits and tasks do not use it up); ``maxRunDays`` bounds the whole
        life.  ``"life"``, ``"active"`` or ``False``."""
        now = self._now().timestamp() * 1000
        started = parse_iso(w.run["startedAt"] or self._iso())
        if now - started > self.settings.get("maxRunDays", DEFAULT_MAX_RUN_DAYS) * 86_400_000:
            return "life"
        return "active" if w.active_base + (now - w.resumed_at) > self.settings["maxRunSeconds"] * 1000 else False

    @staticmethod
    def _move(w: _Work, tok: Record, node_id: str, port: str) -> None:
        nxt = w.graph.next(node_id, port)
        w.state["tokens"] = [{"id": tok["id"], "nodeId": nxt, "visit": w.state["visits"].get(nxt, 0) + 1, "attempt": 1, "from": node_id, "via": port}] if nxt else []

    # -- rows -------------------------------------------------------------------------------------------------------------

    def _new_row(self, w: _Work, seq: int, node: CompiledNode, attempt: int) -> Record:
        return {"runId": w.run["id"], "seq": seq, "nodeId": node.id, "type": node.type, "status": "running", "visit": w.state["visits"].get(node.id, 1),
                "attempt": attempt, "port": None, "input": None, "output": None, "error": None, "startedAt": self._iso(), "completedAt": None}

    async def _load_row(self, w: _Work, seq: int, node: CompiledNode, attempt: int) -> Record:
        cached = w.rows.get(seq)
        if cached is not None:
            return cached
        page = await self.store.list_steps(w.run["id"], PageRequest(seq, 1, seq - 1))
        found = page["items"][0] if page["items"] else None
        return found if found and found["seq"] == seq and found["nodeId"] == node.id else self._new_row(w, seq, node, attempt)

    @staticmethod
    def _set_row(w: _Work, row: Record) -> None:
        w.rows[row["seq"]] = row
        w.dirty.add(row["seq"])

    # -- one node ---------------------------------------------------------------------------------------------------------

    def _context(self, w: _Work) -> FlowContext:
        run = {"id": w.run["id"], "correlationId": w.run["correlationId"], "hops": w.run["hops"]}
        if w.run["startedAt"]:
            run["startedAt"] = w.run["startedAt"]
        if w.state.get("lastError"):
            run["error"] = w.state["lastError"]
        return FlowContext(trigger=w.run["trigger"], steps=w.state["steps"], vars=w.state["vars"], run=run,
                           flow={"id": w.run["flowId"], "name": w.run["flowName"], "version": w.run["flowVersion"]})

    async def _run_node(self, w: _Work, node: CompiledNode, tok: Record, entered: bool) -> bool:
        """Returns False when the run stopped here (finished, waiting, aborted or claim lost)."""
        state = w.state
        if not entered:
            state["visits"][node.id] = tok["visit"]
            state["stepCount"] += 1
            seq = state["stepCount"]
            row = self._new_row(w, seq, node, tok["attempt"])
        else:
            seq = state["stepCount"]
            row = {**await self._load_row(w, seq, node, tok["attempt"]), "status": "running", "attempt": tok["attempt"], "port": None, "error": None, "completedAt": None}

        if w.run.get("debug"):
            trace = self._trace(w, row)
            if not trace.get("vars"):
                text = compact_json(w.state["vars"])
                trace["vars"] = {"truncated": True} if len(text) > MAX_TRACE_VARS_BYTES else w.masker.value(json.loads(text))
            self._trace_event(w, row, "started", f"attempt {tok['attempt']}" if tok["attempt"] > 1 else None)
            mock = (w.state.get("debug") or {}).get("mocks", {}).get(node.id)
            if mock:
                trace["mocked"] = True
                self._trace_event(w, row, "mocked", f"port {mock['port']}")
                row["input"] = None
                self._set_row(w, row)
                return await self._apply_result(w, node, tok, row, FlowStepPort(port=mock["port"], output=mock.get("output")))
        step = self.registry.get(node.type)
        scripted = self.executors.get(node.id)
        execute = scripted or (step.execute if step else None)
        rendered: Optional[dict[str, Any]] = None
        failure: Optional[_Failure] = None
        missing = missing_permissions(step.required_permissions or [], w.graph.permissions) if step else []
        if step is None or (scripted is None and not self.registry.is_available(node.type)) or execute is None:
            why = step.unavailable_reason() if step and step.unavailable_reason else None
            failure = _Failure("step_unavailable", f"the step type {node.type} is not available{': ' + why if why else ''}")
        elif missing:
            # The flow must grant what its steps need, checked again at run time (the definition may predate a type's new requirement)
            failure = _Failure("permission_denied", f"the flow does not grant {', '.join(missing)}, which {node.type} needs")
        else:
            try:
                context = self._context(w).to_dict()
                if step.secrets:
                    context["secrets"] = w.masker.reader(self.secrets, {"id": w.run["flowId"], "name": w.run["flowName"]})
                rendered = node.render(context, self._now)
                problems = [i for i in check_rendered_config(node.schema, rendered) if i.get("severity") == "error"] if node.schema else []
                if problems:
                    failure = _Failure("config_error", "; ".join(p["message"] for p in problems))
            except Exception as err:  # noqa: BLE001 - a template that does not parse or evaluate is a config error
                failure = _Failure("config_error", str(err))
        row["input"] = _limit_row(w.masker.value(rendered))
        if w.run.get("debug") and rendered is not None and failure is None:
            self._trace(w, row)["evaluations"] = evaluations_of(node.config, rendered, node.schema, lambda v: w.masker.value(v))
        self._set_row(w, row)

        if failure is not None:
            return await self._fail_step(w, node, tok, row, failure)

        if not node.inline and not await self._checkpoint(w):
            return False

        try:
            # A built-in inline step is pure and runs in place; an inline step a plugin added has the step timeout and the abort signal like any other
            # (only its checkpoint is shared with the steps around it)
            if node.inline and self.registry.plugin_of(node.type) == "flows":
                result = await execute(self._step_context(w, node, rendered, asyncio.Event()))
            else:
                result = await self._run_step(w, node, execute, rendered)
        except _Aborted:
            return False
        except _Cancelled:
            # The step ends cancelled; the loop then ends the run cancelled
            self._trace_event(w, row, "aborted", "the run was cancelled")
            row.update(status="cancelled", completedAt=self._iso(), error=None)
            self._set_row(w, row)
            return True
        except asyncio.CancelledError:
            raise
        except Exception as err:  # noqa: BLE001 - a step's failure is the run's data
            if w.lost or w.abort.is_set():
                return False
            return await self._fail_step(w, node, tok, row, self._to_failure(err))
        return await self._apply_result(w, node, tok, row, result)

    @staticmethod
    def _to_failure(err: BaseException) -> _Failure:
        if isinstance(err, FlowStepError):
            return _Failure(err.code, err.message, err.output, err.output is not None)
        return _Failure("step_error", str(err) or type(err).__name__)

    @staticmethod
    def _from_body(w: _Work, node: CompiledNode) -> bool:
        """Whether the token of a loop comes back from the loop's own body.  Not when it comes from outside it, nor over the ``each`` port of another loop
        (the loop is then inside that one, and starts over with each of its iterations)."""
        tok = w.state["tokens"][0] if w.state["tokens"] else None
        if not tok or not tok.get("from") or node.body is None or tok["from"] not in node.body:
            return False
        other = w.graph.nodes.get(tok["from"])
        return not (tok.get("via") == "each" and tok["from"] != node.id and other is not None and other.type == "control.loop")

    def _step_context(self, w: _Work, node: CompiledNode, config: dict[str, Any], cancellation: asyncio.Event) -> FlowStepContext:
        name = f"flow:{w.run['flowName']}"
        return FlowStepContext(
            config=config, raw_config=node.config, context=self._context(w), secrets=w.masker.reader(self.secrets, {"id": w.run["flowId"], "name": w.run["flowName"]}), idempotency_key=f"{w.run['id']}:{node.id}:{w.state['visits'].get(node.id)}",
            cancellation_event=cancellation, timeout_ms=int(node.policy.timeout_ms), visit=w.state["visits"].get(node.id),
            # ``flow`` says that a command or a tool this step runs acts as the flow (plugins that know flows, tasks among them, check its
            # memberships and count one more level of depth)
            caller=mark_flow_caller(CliCaller(user_id=name, user_name=name, permissions=list(w.graph.permissions),
                                              flow={"id": w.run["flowId"], "name": w.run["flowName"], "runId": w.run["id"], "hops": w.run["hops"], "correlationId": w.run["correlationId"]})),
            logger=_MaskedLogger(self.logger, w.masker), now=self._now, debug=bool(w.run.get("debug")),
            flow={"id": w.run["flowId"], "name": w.run["flowName"], "version": w.run["flowVersion"]}, run_id=w.run["id"], node_id=node.id,
            **({"from_body": self._from_body(w, node)} if node.body is not None else {}),
            **({"events": self.event_waits(w.run["id"], node.id, w.state["visits"].get(node.id), node.type, {"id": w.run["flowId"], "name": w.run["flowName"]}, list(w.graph.permissions), self._now)}
               if self.event_waits is not None and (self.registry.get(node.type) is not None and self.registry.get(node.type).parks_on_events) else {}),
        )

    async def _run_step(self, w: _Work, node: CompiledNode, execute: FlowStepExecutor, config: dict[str, Any]) -> Any:
        """Runs a step with its timeout, renewing the lease while it works; raises :class:`_Aborted` when the engine is stopped or the
        claim is lost.  No task of this method outlives it."""
        ctrl = asyncio.Event()
        loop = asyncio.get_running_loop()
        gate: "asyncio.Future[str]" = loop.create_future()
        state = {"finished": False, "timed_out": False, "cancelled": False}

        def open_gate(reason: str) -> None:
            if not gate.done():
                gate.set_result(reason)
            ctrl.set()

        def on_timeout() -> None:
            state["timed_out"] = True
            open_gate("timeout")

        async def watch_outer() -> None:
            await w.abort.wait()
            open_gate("abort")

        def schedule_poll() -> None:
            def fire() -> None:
                if state["finished"]:
                    return
                poll["task"] = asyncio.ensure_future(poll_once())

            poll["handle"] = self.timer.set(fire, self.settings.get("cancelPollMs", CANCEL_POLL_MS))

        async def poll_once() -> None:
            try:
                if await self.store.is_cancel_requested(w.run["id"]):
                    state["cancelled"] = True
                    w.cancel = True
                    open_gate("cancelled")
                    return
            except Exception as err:  # noqa: BLE001
                if self.logger is not None:
                    self.logger.warning("flows: looking for a cancel of run %s failed: %s", w.run["id"], err)
            if not state["finished"]:
                schedule_poll()

        timeout_handle = self.timer.set(on_timeout, node.policy.timeout_ms)
        outer = asyncio.ensure_future(watch_outer())
        lease: dict[str, Any] = {"handle": None, "task": None}
        poll: dict[str, Any] = {"handle": None, "task": None}

        async def renew_once() -> None:
            try:
                until = self._iso(self._now() + timedelta(milliseconds=LEASE_MS))
                if not await self.store.renew_lease(w.run["id"], w.token, until):
                    w.lost = True
                    open_gate("lost")
                    return
            except Exception as err:  # noqa: BLE001
                if self.logger is not None:
                    self.logger.warning("flows: renewing the lease of run %s failed: %s", w.run["id"], err)
            if not state["finished"]:
                schedule_renew()

        def schedule_renew() -> None:
            def fire() -> None:
                if state["finished"]:
                    return
                lease["task"] = asyncio.ensure_future(renew_once())

            lease["handle"] = self.timer.set(fire, LEASE_RENEW_MS)

        schedule_renew()
        schedule_poll()
        pending = asyncio.ensure_future(execute(self._step_context(w, node, config, ctrl)))
        try:
            await asyncio.wait({pending, gate}, return_when=asyncio.FIRST_COMPLETED)
            # A step that returned a result in the same moment as a timeout, a cancel check or a stop keeps it (it is not run again).  A step
            # that failed then is taken as having reacted to the signal, and a lost claim discards any result: nothing it saved would be kept
            returned = pending.done() and not pending.cancelled() and pending.exception() is None
            if gate.done() and not (returned and gate.result() != "lost"):
                if gate.result() == "timeout":
                    raise FlowStepError("step_timeout", f"the step did not finish within {node.policy.timeout_ms / 1000:g} seconds")
                if gate.result() == "cancelled":
                    raise _Cancelled()
                raise _Aborted()
            return pending.result()
        finally:
            state["finished"] = True
            self.timer.clear(timeout_handle)
            self.timer.clear(lease["handle"])
            self.timer.clear(poll["handle"])
            for task in (pending, outer, lease["task"], poll["task"]):
                if task is not None and not task.done():
                    task.cancel()
            for task in (pending, outer, lease["task"], poll["task"]):
                if task is not None:
                    try:
                        await task
                    except BaseException:  # noqa: BLE001 - the step's own failure after an abort is not ours to report
                        pass

    async def _apply_result(self, w: _Work, node: CompiledNode, tok: Record, row: Record, result: Any) -> bool:
        state = w.state
        if isinstance(result, FlowStepWait):
            # A signal wait without a deadline lasts until the signal (the claim query never sees a far date as due)
            wake_at = result.until or NO_DEADLINE
            row.update(status="waiting", completedAt=None, error=None)
            if result.note is not None:
                row["output"] = _limit_row(w.masker.value(result.note))
            note = result.note if _is_object(result.note) else {}
            self._trace_event(w, row, "parked", f"event {note['event']}" if note.get("event") else f"signal{', until ' + result.until if result.until else ''}" if result.signal else f"until {wake_at}")
            self._set_row(w, row)
            parked = {"id": tok["id"], "nodeId": node.id, "visit": tok["visit"], "attempt": tok["attempt"], "wait": True, **_origin_of(tok)}
            if result.signal:
                parked["signal"] = True
            state["tokens"] = [parked]
            return await self._park(w, wake_at)

        if isinstance(result, FlowStepEnd):
            if result.end == "completed":
                output = result.output
                row.update(status="completed", port=None, output=_limit_row(w.masker.value(output)), completedAt=self._iso())
                self._set_row(w, row)
                state["steps"][node.id] = {"output": output}
                state["tokens"] = []
                await self._finish(w, "completed", output=output)
                return False
            error = result.error or {}
            return await self._fail_step(w, node, tok, row, _Failure(error.get("code", "failed"), error.get("message", "failed")), end_run=True)

        output = result.output
        if _size_of(output, MAX_OUTPUT_BYTES) > MAX_OUTPUT_BYTES:
            return await self._fail_step(w, node, tok, row, _Failure("step_error", "the step output is larger than 1 MB"))
        row.update(status="completed", port=result.port, output=_limit_row(w.masker.value(output)), error=None, completedAt=self._iso())
        if w.run.get("debug"):
            self._decide(w, node, row, result.port, output)
        # A step with the ``cache`` option that answered from the cache (contract 35.6)
        if node.config.get("cache") and isinstance(output, dict) and output.get("cached") is True:
            self._trace_event(w, row, "from cache")
        self._set_row(w, row)
        state["steps"][node.id] = {"output": output}
        if result.vars:
            state["vars"].update(result.vars)
        self._move(w, tok, node.id, result.port)
        # The result of a step with side effects is durable before the next one starts
        if not node.inline and not await self._checkpoint(w):
            return False
        return True

    async def _fail_step(self, w: _Work, node: CompiledNode, tok: Record, row: Record, failure: _Failure, end_run: bool = False) -> bool:
        """A step failed: retry later, or end the row ``failed`` and let ``onError`` decide (``end_run``: ``control.fail`` always
        fails the run)."""
        error = {"code": failure.code, "message": w.masker.text(failure.message)}
        row["error"] = error
        if failure.code == "step_timeout":
            self._trace_event(w, row, "timed out", error["message"])
        if failure.has_output:
            row["output"] = _limit_row(w.masker.value(failure.output))
        policy = node.policy
        if not end_run and failure.code not in _NEVER_RETRIED and tok["attempt"] <= policy.retries:
            row.update(status="waiting", completedAt=None)
            delay = retry_delay_ms(policy.retry_strategy, policy.retry_delay_ms, tok["attempt"])
            self._trace_event(w, row, "retry scheduled", f"{error['message']}; next attempt at {self._iso(self._now() + timedelta(milliseconds=delay))}")
            self._set_row(w, row)
            w.state["tokens"] = [{"id": tok["id"], "nodeId": node.id, "visit": tok["visit"], "attempt": tok["attempt"] + 1, **_origin_of(tok)}]
            return await self._park(w, self._iso(self._now() + timedelta(milliseconds=delay)))
        row.update(status="failed", port=None, completedAt=self._iso())
        self._set_row(w, row)
        # What the step had when it failed (an HTTP answer, a command's text) is readable by the error branch; over 1 MB only a preview is kept
        entry: Record = {"error": error}
        if failure.has_output:
            entry["output"] = failure.output if _size_of(failure.output, MAX_OUTPUT_BYTES) <= MAX_OUTPUT_BYTES else {"truncated": True, "preview": compact_json(failure.output)[:ROW_PREVIEW_CHARS]}
        w.state["steps"][node.id] = entry
        if end_run or policy.on_error == "fail":
            w.state["tokens"] = []
            await self._finish(w, "failed", error={**error, "nodeId": node.id})
            return False
        w.state["lastError"] = {"step": node.id, "code": error["code"], "message": error["message"]}
        self._move(w, tok, node.id, "out" if policy.on_error == "continue" else "error")
        if not node.inline and not await self._checkpoint(w):
            return False
        return True

    async def _resume_wait(self, w: _Work, node: CompiledNode, tok: Record) -> bool:
        """Completes the node that waited; False when the run ended instead (a failed wait with no branch)."""
        row = dict(await self._load_row(w, w.state["stepCount"], node, tok["attempt"]))
        if tok.get("signal"):
            delivered = tok.get("result")
            if delivered and delivered.get("error"):
                return await self._fail_step(w, node, tok, row, _Failure(delivered["error"]["code"], delivered["error"]["message"]))
            # Woken by a signal: its result decides the port; woken by the clock: the step timed out
            if w.run.get("debug"):
                self._trace_event(w, row, "resumed", f"signal: {delivered['port']}" if delivered else "timer")
                if not delivered:
                    self._trace_event(w, row, "timed out", "no signal came before the deadline")
                if node.type == "human.task":
                    self._trace(w, row)["decision"] = {"expression": "outcome", "value": (delivered or {"port": "timeout"})["port"], "port": (delivered or {"port": "timeout"})["port"]}
            # Left by the clock: the rows of this visit's event waits were never delivered, so they go now (not when the run ends)
            if not delivered and (node.type == "control.waitForEvent" or getattr(self.registry.get(node.type), "parks_on_events", False) is True):
                await self.store.delete_event_waits(run_id=w.run["id"], step_id=node.id, token_id=str(w.state["visits"].get(node.id, 1)))
            delivered = delivered or {"port": "timeout", "output": {"timedOut": True}}
            out = delivered.get("output")
            row.update(status="completed", port=delivered["port"], output=_limit_row(w.masker.value(out)), error=None, completedAt=self._iso())
            self._set_row(w, row)
            w.state["steps"][node.id] = {"output": out}
            if delivered.get("vars"):
                w.state["vars"].update(delivered["vars"])
            self._move(w, tok, node.id, delivered["port"])
            return True
        resumed = self._iso()
        self._trace_event(w, row, "resumed", "timer")
        row.update(status="completed", port="out", output={"resumedAt": resumed}, error=None, completedAt=resumed)
        self._set_row(w, row)
        w.state["steps"][node.id] = {"output": {"resumedAt": resumed}}
        self._move(w, tok, node.id, "out")
        return True

    async def _park(self, w: _Work, wake_at: str) -> bool:
        """The run waits: one checkpoint with the buffered rows, the claim released, and a wake-up when it is due soon."""
        # maxRunDays bounds every wait: a run is due at the latest the moment it is older than the days it may live (then it ends timed_out)
        started = parse_iso(w.run["startedAt"]) if w.run.get("startedAt") else self._now().timestamp() * 1000
        life_end = self._iso(datetime.fromtimestamp((started + self.settings.get("maxRunDays", DEFAULT_MAX_RUN_DAYS) * 86_400_000 + 1) / 1000, tz=timezone.utc))
        if life_end < wake_at:
            wake_at = life_end
        # What it waits for, written with the park and cleared by the claim that resumes it (contract 23.1)
        tok = w.state["tokens"][0] if w.state["tokens"] else None
        node = w.graph.nodes.get(tok["nodeId"]) if tok else None
        kind = ("debugger" if tok and tok.get("pause") else "retry" if not tok or not tok.get("wait") else "task" if node and node.type == "human.task"
                else "event" if node and (node.type == "control.waitForEvent" or (self.registry.get(node.type) is not None and self.registry.get(node.type).parks_on_events is True)) else "subflow" if node and node.type == "control.subflow" else "timer")
        raw = next((n for n in w.graph.definition.get("nodes", []) if tok and n["id"] == tok["nodeId"]), None) if getattr(w.graph, "definition", None) else None
        step_name = (raw or {}).get("title") or (tok["nodeId"] if tok else "")
        why = describe_wait(kind, w.rows.get(w.state["stepCount"]) if tok else None, tok["attempt"] - 1 if tok else None, node.policy.retries if node else None, wake_at, step_name)
        if not await self._checkpoint(w, status="waiting", wakeAt=wake_at, claimToken=None, leaseUntil=None, waitKind=kind, waitNodeId=tok["nodeId"] if tok else None,
                                      waitSince=self._iso(), waitRef=why.get("ref"), waitDetail=why.get("detail"), waitData=seal_wait_data(why.get("data"))):
            return False
        await self._emit(w, "flow:run-waiting")
        delay = parse_iso(wake_at) - self._now().timestamp() * 1000
        # A signal wait may have been handed a signal that came before the park (the store did it in the checkpoint): look at once
        signalled = bool(w.state["tokens"] and w.state["tokens"][0].get("signal"))
        if self.wake is not None and (signalled or delay <= self.settings["workerIntervalMs"]):
            self.wake(0.0 if signalled else max(0.0, delay))
        return False

    # -- the end ----------------------------------------------------------------------------------------------------------

    async def _finish(self, w: _Work, status: str, output: Any = None, error: Optional[Record] = None) -> None:
        err = {**error, "message": w.masker.text(error["message"])} if error else None
        if status in ("cancelled", "timed_out"):
            await self._close_waiting_row(w, status, err)
        completed_at = self._iso()
        # What the end owes others happens before the final save: if this process dies in between, the run is claimed again and ends again
        if self.on_run_end is not None and not w.lost:
            flags = _node_kinds(w.graph, self.registry)
            trigger = w.run.get("trigger")
            child = _is_object(trigger) and trigger.get("kind") == "flow"
            if flags["task"] or flags["subflow"] or flags["eventWait"] or child:
                result = self.on_run_end({**w.run, "status": status, "output": output, "error": err, "completedAt": completed_at, "state": w.state}, flags)
                if asyncio.iscoroutine(result):
                    await result
        ok = await self._checkpoint(w, status=status, output=output, error=err, completedAt=completed_at, wakeAt=None, claimToken=None, leaseUntil=None)
        if ok:
            await self._emit(w, "flow:run-failed" if status == "timed_out" else f"flow:run-{status}")

    async def _close_waiting_row(self, w: _Work, status: str, error: Optional[Record]) -> None:
        """A run that ends while a step waits closes that step with it: ``cancelled`` for a cancelled run, ``timed_out`` (with the run's error) for a limit."""
        tok = w.state["tokens"][0] if w.state["tokens"] else None
        node = w.graph.nodes.get(tok["nodeId"]) if tok else None
        if tok is None or node is None:
            return
        # A step waits for a signal or a time (``wait``), or for its next attempt after a failure: either way its row is the latest one, still ``waiting``
        row = dict(await self._load_row(w, w.state["stepCount"], node, tok["attempt"]))
        if row["status"] != "waiting" or row["nodeId"] != node.id or row["visit"] != tok["visit"]:
            return
        row.update(status=status, completedAt=self._iso())
        if status == "timed_out" and error:
            row["error"] = {"code": error["code"], "message": error["message"]}
        self._set_row(w, row)

    # -- checkpoints ------------------------------------------------------------------------------------------------------

    async def _checkpoint(self, w: _Work, **patch: Any) -> bool:
        """One transaction: the run, the buffered rows and the state, on the claim.  False when the claim was lost (nothing was written)."""
        if w.lost:
            return False
        if not w.trimmed and _size_of(w.state, MAX_STATE_BYTES) > MAX_STATE_BYTES:
            w.trimmed = True
            w.state.update(steps={}, vars={}, tokens=[])
            await self._finish(w, "failed", error={"code": "state_too_large", "message": "the run state is larger than 4 MB"})
            return False
        # Secret values read during the run leave the state and the output before they are saved.  The working state is masked too,
        # so a later step that reads an earlier step's output or a variable sees ``***`` where the secret was (the same as after a
        # resume): a flow passes a secret on through ``secrets.<NAME>`` in the config that needs it.
        if w.masker.size:
            masked = w.masker.value({"vars": w.state["vars"], "steps": w.state["steps"]})
            w.state["vars"] = masked["vars"]
            w.state["steps"] = masked["steps"]
            if patch.get("output") is not None:
                patch["output"] = w.masker.value(patch["output"])
        # The active time used so far goes into the state with every checkpoint: another claim (after a crash, or after a wait) goes on from it
        w.state["activeMs"] = w.active_base + max(0.0, self._now().timestamp() * 1000 - w.resumed_at)
        insert: list[Record] = []
        update: list[Record] = []
        for seq in sorted(w.dirty):
            if w.rows[seq].get("trace"):
                w.rows[seq]["trace"] = seal_trace(w.rows[seq]["trace"])
            (update if seq in w.persisted else insert).append(w.rows[seq])
        status = patch.get("status", "running")
        nxt: Record = {**w.run, "status": status, "state": w.state, "wakeAt": None, "waitKind": None, "waitNodeId": None, "waitSince": None, "waitRef": None,
                       "waitDetail": None, "waitData": None, **patch}
        nxt["claimToken"] = patch["claimToken"] if "claimToken" in patch else w.token
        nxt["leaseUntil"] = patch["leaseUntil"] if "leaseUntil" in patch else (self._iso(self._now() + timedelta(milliseconds=LEASE_MS)) if status == "running" else None)
        if not await self.store.save_run(nxt, w.token, insert, update):
            w.lost = True
            return False
        w.persisted.update(w.dirty)
        w.dirty.clear()
        w.run = nxt
        if w.announce_start:
            w.announce_start = False
            await self._emit(w, "flow:run-started", "running")
        return True

    async def _restricted(self, w: _Work) -> bool:
        """True when a guard of another plugin may hide the data of this flow's runs: the error text then stays out of the events (anyone with flows:read gets them)."""
        if self.restricts is None:
            return False
        try:
            result = self.restricts({"id": w.run["flowId"], "name": w.run["flowName"]})
            if asyncio.iscoroutine(result) or isinstance(result, asyncio.Future):
                result = await result
            return result is True
        except Exception:  # noqa: BLE001
            return True

    async def _emit(self, w: _Work, event_type: str, status: Optional[str] = None) -> None:
        data = {"flowId": w.run["flowId"], "name": w.run["flowName"], "runId": w.run["id"], "status": status or w.run["status"]}
        if w.run.get("error"):
            data["error"] = {**w.run["error"], "message": "[hidden]"} if await self._restricted(w) else w.run["error"]
        try:
            await self.bus.publish(event_type, data, CliEventAudience(permission="flows:read"),
                                   options=CliEventPublishOptions(correlation_id=w.run["correlationId"], hops=w.run["hops"]))
        except Exception as err:  # noqa: BLE001 - an event never fails a run
            if self.logger is not None:
                self.logger.warning("flows: publishing %s failed: %s", event_type, err)
