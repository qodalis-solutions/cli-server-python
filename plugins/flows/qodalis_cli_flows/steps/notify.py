"""``action.notify``: a system notification with the key ``flows:<flowId>:<nodeId>``, so a second run updates it instead of adding one."""

from __future__ import annotations

from typing import Any, Awaitable, Callable, Optional

from qodalis_cli_server_abstractions import FlowStepContext, FlowStepError, FlowStepPort

__all__ = ["create_notify_step"]


def create_notify_step(notifications: Callable[[], Optional[Any]]) -> Callable[[FlowStepContext], Awaitable[Any]]:
    async def execute(ctx: FlowStepContext) -> Any:
        service = notifications()
        if service is None:
            raise FlowStepError("step_unavailable", "the server has no notifications service")
        c = ctx.config
        key = f"flows:{ctx.flow['id']}:{ctx.node_id}"
        notification: dict[str, Any] = {
            "key": key, "kind": "flows.notify", "severity": c["severity"] if isinstance(c.get("severity"), str) and c["severity"] else "info",
            "title": str(c.get("title") if c.get("title") is not None else ""), "message": str(c.get("message") if c.get("message") is not None else ""),
            "data": {"flowId": ctx.flow["id"], "flowName": ctx.flow["name"], "runId": ctx.run_id, "nodeId": ctx.node_id},
        }
        if isinstance(c.get("link"), str) and c["link"]:
            notification["link"] = c["link"]
        if isinstance(c.get("requiredPermission"), str) and c["requiredPermission"]:
            notification["requiredPermission"] = c["requiredPermission"]
        try:
            service.notify(notification)
        except Exception as err:  # noqa: BLE001
            raise FlowStepError("step_error", str(err)) from None
        return FlowStepPort(port="out", output={"key": key})

    return execute
