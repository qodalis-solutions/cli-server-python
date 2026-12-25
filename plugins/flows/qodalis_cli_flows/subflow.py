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
    def __init__(self, service: Any, store: FlowsStore, logger: Any = None, retry_ms: Optional[list[int]] = None) -> None:
        self.service, self.store, self.logger = service, store, logger
        self.retry_ms = retry_ms if retry_ms is not None else [0, 250, 1000, 3000, 10_000, 30_000]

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
                                                     "correlationId": ctx.context.run["correlationId"]})
        except Exception as err:  # noqa: BLE001
            code = getattr(err, "code", None)
            if code:
                raise FlowStepError(str(code), str(err)) from None
            raise
        if not wait:
            return FlowStepPort(port="out", output={"runId": started["runId"]})
        return FlowStepWait(signal=True, note={"runId": started["runId"]})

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
        # The parent may still be parking its step when a quick child ends: try again a few times
        for delay in self.retry_ms:
            if delay:
                await asyncio.sleep(delay / 1000)
            if await self.service().signal(parent["runId"], parent["nodeId"], parent["visit"], result):
                return
            run = await self.store.get_run(parent["runId"])
            if run is None or run["status"] in _FINISHED:
                return
        if self.logger is not None:
            self.logger.warning("flows: the run %s did not take the result of its subflow %s", parent["runId"], child["id"])

    async def _cancel_children(self, run_id: str) -> None:
        """The child a step of this run waits for (its row is ``waiting``, or closed with the run: ``cancelled`` or ``timed_out``)."""
        steps = await self.store.list_steps(run_id, PageRequest(1, 100, 0))
        for row in steps["items"]:
            output = row.get("output")
            child = output.get("runId") if row["type"] == "control.subflow" and row["status"] in ("waiting", "cancelled", "timed_out") and isinstance(output, dict) else None
            if isinstance(child, str):
                try:
                    await self.service().cancel(SYSTEM_CALLER, child)
                except Exception:  # noqa: BLE001
                    pass
