"""``action.http``: one call through the shared, SSRF-guarded HTTP action; its errors keep their codes."""

from __future__ import annotations

import json
from typing import Any, Awaitable, Callable, Optional

from qodalis_cli_server_abstractions import (
    CliActionError,
    FlowStepContext,
    FlowStepError,
    FlowStepPort,
    HttpActionDeps,
    HttpActionInput,
    run_http_action,
)
from qodalis_cli_server_abstractions.expressions import compact_json

__all__ = ["create_http_step", "http_result_output"]


def http_result_output(result: Any) -> dict[str, Any]:
    out: dict[str, Any] = {"status": result.status, "headers": result.headers, "body": result.body}
    if result.truncated is not None:
        out["truncated"] = result.truncated
    return out


def create_http_step(allowed_hosts: Callable[[], list[str]], fetch: Optional[Any] = None) -> Callable[[FlowStepContext], Awaitable[Any]]:
    """``fetch``: the guarded client (default: the shared one); tests inject one that reaches a local server."""

    async def execute(ctx: FlowStepContext) -> Any:
        c = ctx.config
        headers: dict[str, str] = {}
        if isinstance(c.get("headers"), dict):
            for name, value in c["headers"].items():
                if value is not None:
                    headers[name] = value if isinstance(value, str) else compact_json(value)
        expect = c.get("expectStatus")
        try:
            result = await run_http_action(
                HttpActionDeps(fetch=fetch),
                HttpActionInput(
                    method=c["method"] if isinstance(c.get("method"), str) and c["method"] else "GET", url=str(c.get("url") if c.get("url") is not None else ""),
                    headers=headers, body=c.get("body"), expect_status=list(expect) if isinstance(expect, list) else None, allowed_hosts=allowed_hosts(),
                    idempotency_key=ctx.idempotency_key, timeout_ms=ctx.timeout_ms),
                ctx.cancellation_event)
            return FlowStepPort(port="out", output=http_result_output(result))
        except CliActionError as err:
            output = http_result_output(err.output) if hasattr(err.output, "status") else err.output
            raise FlowStepError(err.code, err.message, output) from None

    return execute
