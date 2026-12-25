"""The flow engine (contract section 9): advances a claimed run, token by token, until it waits or ends.  Checkpoints follow
section 9a: pure (``inline``) steps run in memory and their rows are buffered; one transaction before a step with side effects,
one after it, one at a wait and one at the end; nothing is written after the claim was lost.

Time goes through an injectable clock and :class:`FlowTimer` (tests drive both); a step is cancelled through the
``asyncio.Event`` of its context (abort, timeout, shutdown) and, should it ignore it, by cancelling its task."""

from __future__ import annotations

import asyncio
import copy
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta, timezone
from typing import Any, Awaitable, Callable, Optional

from qodalis_cli_server_abstractions import (
    CliCaller,
    FlowContext,
    FlowStepContext,
    FlowStepEnd,
    FlowStepError,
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
MAX_STEPS = 1000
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


def _size_of(value: Any) -> int:
    return len(compact_json(value).encode("utf-8", "surrogatepass"))


def _limit_row(value: Any) -> Any:
    """A row's input or output over 256 KB as JSON is replaced by a preview."""
    if value is None:
        return None
    text = compact_json(value)
    if len(text.encode("utf-8", "surrogatepass")) <= MAX_ROW_BYTES:
        return value
    return {"truncated": True, "preview": text[:ROW_PREVIEW_CHARS]}


class _Aborted(Exception):
    pass


@dataclass
class _Failure:
    code: str
    message: str
    #: What the step had when it failed (a command's exit code and text, an HTTP answer): kept on the row.
    output: Any = None
    has_output: bool = False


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
            state=copy.deepcopy(run["state"]), abort=abort, masker=SecretMasker(), cancel=run["cancelRequested"], announce_start=run["startedAt"] is None,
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
            if self._timed_out(w):
                return await self._finish(w, "timed_out", error={"code": "run_timeout", "message": f"the run is older than {self.settings['maxRunSeconds']} seconds"})
            if tok["nodeId"] == TRIGGER_NODE_ID:
                self._move(w, tok, TRIGGER_NODE_ID, "out")
                continue
            node = graph.nodes.get(tok["nodeId"])
            if node is None:
                return await self._finish(w, "failed", error={"code": "step_error", "message": f"the node {tok['nodeId']} is not in the definition", "nodeId": tok["nodeId"]})
            entered = state["visits"].get(node.id, 0) >= tok["visit"]
            if entered and tok.get("wait"):
                await self._resume_wait(w, node, tok)
                continue
            if not node.inline and not w.cancel and await self.store.is_cancel_requested(w.run["id"]):
                w.cancel = True
                continue
            if not entered and state["stepCount"] >= MAX_STEPS:
                return await self._finish(w, "failed", error={"code": "step_limit", "message": f"a run may enter at most {MAX_STEPS} steps", "nodeId": node.id})
            if not await self._run_node(w, node, tok, entered):
                return

    def _timed_out(self, w: _Work) -> bool:
        started = parse_iso(w.run["startedAt"] or self._iso())
        return self._now().timestamp() * 1000 - started > self.settings["maxRunSeconds"] * 1000

    @staticmethod
    def _move(w: _Work, tok: Record, node_id: str, port: str) -> None:
        nxt = w.graph.next(node_id, port)
        w.state["tokens"] = [{"id": tok["id"], "nodeId": nxt, "visit": w.state["visits"].get(nxt, 0) + 1, "attempt": 1}] if nxt else []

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
                context["secrets"] = w.masker.reader(self.secrets)
                rendered = node.render(context, self._now)
                problems = [i for i in check_rendered_config(node.schema, rendered) if i.get("severity") == "error"] if node.schema else []
                if problems:
                    failure = _Failure("config_error", "; ".join(p["message"] for p in problems))
            except Exception as err:  # noqa: BLE001 - a template that does not parse or evaluate is a config error
                failure = _Failure("config_error", str(err))
        row["input"] = _limit_row(w.masker.value(rendered))
        self._set_row(w, row)

        if failure is not None:
            return await self._fail_step(w, node, tok, row, failure)

        if not node.inline and not await self._checkpoint(w):
            return False

        try:
            if node.inline:
                result = await execute(self._step_context(w, node, rendered, asyncio.Event()))
            else:
                result = await self._run_step(w, node, execute, rendered)
        except _Aborted:
            return False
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

    def _step_context(self, w: _Work, node: CompiledNode, config: dict[str, Any], cancellation: asyncio.Event) -> FlowStepContext:
        name = f"flow:{w.run['flowName']}"
        return FlowStepContext(
            config=config, context=self._context(w), secrets=w.masker.reader(self.secrets), idempotency_key=f"{w.run['id']}:{node.id}:{w.state['visits'].get(node.id)}",
            cancellation_event=cancellation, timeout_ms=int(node.policy.timeout_ms),
            caller=CliCaller(user_id=name, user_name=name, permissions=list(w.graph.permissions)),
            logger=_MaskedLogger(self.logger, w.masker), now=self._now,
            flow={"id": w.run["flowId"], "name": w.run["flowName"], "version": w.run["flowVersion"]}, run_id=w.run["id"], node_id=node.id,
        )

    async def _run_step(self, w: _Work, node: CompiledNode, execute: FlowStepExecutor, config: dict[str, Any]) -> Any:
        """Runs a step with its timeout, renewing the lease while it works; raises :class:`_Aborted` when the engine is stopped or the
        claim is lost.  No task of this method outlives it."""
        ctrl = asyncio.Event()
        loop = asyncio.get_running_loop()
        gate: "asyncio.Future[str]" = loop.create_future()
        state = {"finished": False, "timed_out": False}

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

        timeout_handle = self.timer.set(on_timeout, node.policy.timeout_ms)
        outer = asyncio.ensure_future(watch_outer())
        lease: dict[str, Any] = {"handle": None, "task": None}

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
        pending = asyncio.ensure_future(execute(self._step_context(w, node, config, ctrl)))
        try:
            await asyncio.wait({pending, gate}, return_when=asyncio.FIRST_COMPLETED)
            if gate.done():
                if gate.result() == "timeout":
                    raise FlowStepError("step_timeout", f"the step did not finish within {node.policy.timeout_ms / 1000:g} seconds")
                raise _Aborted()
            return pending.result()
        finally:
            state["finished"] = True
            self.timer.clear(timeout_handle)
            self.timer.clear(lease["handle"])
            for task in (pending, outer, lease["task"]):
                if task is not None and not task.done():
                    task.cancel()
            for task in (pending, outer, lease["task"]):
                if task is not None:
                    try:
                        await task
                    except BaseException:  # noqa: BLE001 - the step's own failure after an abort is not ours to report
                        pass

    async def _apply_result(self, w: _Work, node: CompiledNode, tok: Record, row: Record, result: Any) -> bool:
        state = w.state
        if isinstance(result, FlowStepWait):
            row.update(status="waiting", completedAt=None, error=None)
            self._set_row(w, row)
            state["tokens"] = [{"id": tok["id"], "nodeId": node.id, "visit": tok["visit"], "attempt": tok["attempt"], "wait": True}]
            return await self._park(w, result.until)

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
        if _size_of(output) > MAX_OUTPUT_BYTES:
            return await self._fail_step(w, node, tok, row, _Failure("step_error", "the step output is larger than 1 MB"))
        row.update(status="completed", port=result.port, output=_limit_row(w.masker.value(output)), error=None, completedAt=self._iso())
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
        if failure.has_output:
            row["output"] = _limit_row(w.masker.value(failure.output))
        policy = node.policy
        if not end_run and failure.code not in _NEVER_RETRIED and tok["attempt"] <= policy.retries:
            row.update(status="waiting", completedAt=None)
            self._set_row(w, row)
            w.state["tokens"] = [{"id": tok["id"], "nodeId": node.id, "visit": tok["visit"], "attempt": tok["attempt"] + 1}]
            delay = retry_delay_ms(policy.retry_strategy, policy.retry_delay_ms, tok["attempt"])
            return await self._park(w, self._iso(self._now() + timedelta(milliseconds=delay)))
        row.update(status="failed", port=None, completedAt=self._iso())
        self._set_row(w, row)
        # What the step had when it failed (an HTTP answer, a command's text) is readable by the error branch; over 1 MB only a preview is kept
        entry: Record = {"error": error}
        if failure.has_output:
            entry["output"] = failure.output if _size_of(failure.output) <= MAX_OUTPUT_BYTES else {"truncated": True, "preview": compact_json(failure.output)[:ROW_PREVIEW_CHARS]}
        w.state["steps"][node.id] = entry
        if end_run or policy.on_error == "fail":
            w.state["tokens"] = []
            await self._finish(w, "failed", error={**error, "nodeId": node.id})
            return False
        self._move(w, tok, node.id, "out" if policy.on_error == "continue" else "error")
        if not node.inline and not await self._checkpoint(w):
            return False
        return True

    async def _resume_wait(self, w: _Work, node: CompiledNode, tok: Record) -> None:
        row = dict(await self._load_row(w, w.state["stepCount"], node, tok["attempt"]))
        resumed = self._iso()
        row.update(status="completed", port="out", output={"resumedAt": resumed}, error=None, completedAt=resumed)
        self._set_row(w, row)
        w.state["steps"][node.id] = {"output": {"resumedAt": resumed}}
        self._move(w, tok, node.id, "out")

    async def _park(self, w: _Work, wake_at: str) -> bool:
        """The run waits: one checkpoint with the buffered rows, the claim released, and a wake-up when it is due soon."""
        if not await self._checkpoint(w, status="waiting", wakeAt=wake_at, claimToken=None, leaseUntil=None):
            return False
        await self._emit(w, "flow:run-waiting")
        delay = parse_iso(wake_at) - self._now().timestamp() * 1000
        if self.wake is not None and delay <= self.settings["workerIntervalMs"]:
            self.wake(max(0.0, delay))
        return False

    # -- the end ----------------------------------------------------------------------------------------------------------

    async def _finish(self, w: _Work, status: str, output: Any = None, error: Optional[Record] = None) -> None:
        err = {**error, "message": w.masker.text(error["message"])} if error else None
        ok = await self._checkpoint(w, status=status, output=output, error=err, completedAt=self._iso(), wakeAt=None, claimToken=None, leaseUntil=None)
        if ok:
            await self._emit(w, "flow:run-failed" if status == "timed_out" else f"flow:run-{status}")

    # -- checkpoints ------------------------------------------------------------------------------------------------------

    async def _checkpoint(self, w: _Work, **patch: Any) -> bool:
        """One transaction: the run, the buffered rows and the state, on the claim.  False when the claim was lost (nothing was written)."""
        if w.lost:
            return False
        if not w.trimmed and _size_of(w.state) > MAX_STATE_BYTES:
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
        insert: list[Record] = []
        update: list[Record] = []
        for seq in sorted(w.dirty):
            (update if seq in w.persisted else insert).append(w.rows[seq])
        status = patch.get("status", "running")
        nxt: Record = {**w.run, "status": status, "state": w.state, "wakeAt": None, **patch}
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

    async def _emit(self, w: _Work, event_type: str, status: Optional[str] = None) -> None:
        data = {"flowId": w.run["flowId"], "name": w.run["flowName"], "runId": w.run["id"], "status": status or w.run["status"]}
        if w.run.get("error"):
            data["error"] = w.run["error"]
        try:
            await self.bus.publish(event_type, data, CliEventAudience(permission="flows:read"),
                                   options=CliEventPublishOptions(correlation_id=w.run["correlationId"], hops=w.run["hops"]))
        except Exception as err:  # noqa: BLE001 - an event never fails a run
            if self.logger is not None:
                self.logger.warning("flows: publishing %s failed: %s", event_type, err)
