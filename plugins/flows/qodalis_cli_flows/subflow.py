"""``control.subflow`` (contract section 7d): starts another flow and, by default, waits for it through the signal of a step."""

from __future__ import annotations

import asyncio
from typing import Any, Optional

from qodalis_cli_server_abstractions import FlowStepError, FlowStepPort, FlowStepWait, has_cli_permission

from .service import SYSTEM_CALLER, FlowsCaller
from .store import FlowsStore, PageRequest, Record
from .triggers import MAX_TRIGGER_HOPS

__all__ = ["SubflowService"]

_FINISHED = ("completed", "failed", "cancelled", "timed_out")


class SubflowService:
    def __init__(self, service: Any, store: FlowsStore, logger: Any = None) -> None:
        self.service, self.store, self.logger = service, store, logger
        self._uses_subflow = {}

    async def execute(self, ctx: Any) -> Any:
        c = ctx.config
        flow = c["flow"] if isinstance(c.get("flow"), str) else ""
        hops = (ctx.context.run.get("hops") or 0) + 1
        if hops >= MAX_TRIGGER_HOPS:
            raise FlowStepError("too_deep", f"flows start each other {hops} levels deep (at most {MAX_TRIGGER_HOPS - 1})")
        wait = c.get("wait") is not False
        permissions = list(ctx.caller.permissions or [])
        caller = FlowsCaller(can=lambda p: has_cli_permission(permissions, p), user_id=ctx.caller.user_id, user_name=ctx.caller.user_name, permissions=permissions)
        try:
            started = await self.service().start_run(flow, {"input": {} if c.get("input") is None else c["input"]}, caller,
                                                    {"kind": "flow", "parent": {"runId": ctx.run_id, "nodeId": ctx.node_id, "visit": ctx.visit or 1}, "wait": wait, "hops": hops,
                                                     "correlationId": ctx.context.run["correlationId"],
                                                     **({"templatedName": True} if isinstance((ctx.raw_config or {}).get("flow"), str) and "{{" in ctx.raw_config["flow"] else {})})
        except Exception as err:  # noqa: BLE001
            code = getattr(err, "code", None)
            if code:
                raise FlowStepError(str(code), str(err)) from None
            raise
        if not wait:
            return FlowStepPort(port="out", output={"runId": started["runId"]})
        return FlowStepWait(signal=True, note={"runId": started["runId"], "flow": flow})

    #: Whether a published version has a ``control.subflow`` step, by ``<flow>:<version>``.
    _uses_subflow: dict[str, bool]
    _sweeping: Optional["asyncio.Task[None]"] = None

    def start(self, every_s: float = 300.0) -> None:
        """Looks every 5 minutes for parents that wait on a child that ended unseen (the signal was lost), and leaves them by the child's result."""
        if self._sweeping is not None or every_s <= 0:
            return

        async def loop() -> None:
            while True:
                await asyncio.sleep(every_s)
                try:
                    await self.sweep()
                except asyncio.CancelledError:
                    raise
                except Exception as err:  # noqa: BLE001
                    if self.logger is not None:
                        self.logger.warning("flows: looking at the children of waiting runs: %s", err)

        self._sweeping = asyncio.ensure_future(loop())

    def dispose(self) -> None:
        if self._sweeping is not None:
            self._sweeping.cancel()
            self._sweeping = None

    async def _has_subflow_step(self, flow_id: str, version: int) -> bool:
        if version == 0:
            return False
        key = f"{flow_id}:{version}"
        if key not in self._uses_subflow:
            found = await self.store.get_version(flow_id, version)
            self._uses_subflow[key] = any(n["type"] == "control.subflow" for n in found["definition"]["nodes"]) if found else False
        return self._uses_subflow[key]

    async def sweep(self) -> int:
        """One pass of the look; how many parents it signalled."""
        signalled = 0
        page = 1
        while True:
            runs = await self.store.list_runs(status="waiting", paging=PageRequest.of(page, 100))
            for run in runs["items"]:
                if not await self._has_subflow_step(run["flowId"], run["flowVersion"]):
                    continue
                for row in await self.store.steps_with_status(run["id"], ["waiting"]):
                    output = row.get("output")
                    child_id = output.get("runId") if row["type"] == "control.subflow" and isinstance(output, dict) else None
                    if not isinstance(child_id, str):
                        continue
                    child = await self.store.get_run(child_id)
                    parent = {"runId": run["id"], "nodeId": row["nodeId"], "visit": row["visit"]}
                    if child is None:
                        # The child was pruned or deleted: there is nothing left to wait for
                        if await self.service().signal(parent["runId"], parent["nodeId"], parent["visit"], {"port": "error", "error": {"code": "subflow_failed", "message": "the flow it started is gone"}}):
                            signalled += 1
                    elif child["status"] in _FINISHED:
                        await self._tell_parent(child, parent)
                        signalled += 1
            if page * 100 >= runs["total"]:
                break
            page += 1
        return signalled

    async def on_run_end(self, run: Record, flags: dict[str, bool]) -> None:
        """A run ended: tell the run that waits for it, and cancel the runs it was still waiting for."""
        trigger = run.get("trigger") if isinstance(run.get("trigger"), dict) else {}
        if trigger.get("kind") == "flow" and trigger.get("parent") and trigger.get("wait") is not False:
            await self._tell_parent(run, trigger["parent"])
        if flags.get("subflow"):
            await self._cancel_children(run["id"])

    async def _tell_parent(self, child: Record, parent: dict[str, Any]) -> None:
        if child["status"] == "completed":
            result: dict[str, Any] = {"port": "out", "output": child.get("output")}
        else:
            status = "timed out" if child["status"] == "timed_out" else child["status"]
            error = child.get("error")
            tail = f" ({error['code']}: {error['message']})" if error else ""
            result = {"port": "error", "error": {"code": "subflow_failed", "message": f"the flow {child['flowName']} {status}{tail}"}}
        # A parent that has not parked yet keeps the signal for its park (the store does it); False means the parent ended or moved on
        await self.service().signal(parent["runId"], parent["nodeId"], parent["visit"], result)

    async def _cancel_children(self, run_id: str) -> None:
        """The child a step of this run waits for (its row is ``waiting``, or closed with the run: ``cancelled`` or ``timed_out``)."""
        for row in await self.store.steps_with_status(run_id, ["waiting", "cancelled", "timed_out"]):
            output = row.get("output")
            child = output.get("runId") if row["type"] == "control.subflow" and row["status"] in ("waiting", "cancelled", "timed_out") and isinstance(output, dict) else None
            if isinstance(child, str):
                try:
                    await self.service().cancel(SYSTEM_CALLER, child)
                except Exception:  # noqa: BLE001
                    pass
