"""The control steps (their config is rendered and checked by the engine before they run).  They have no side effect: the engine runs
them in memory (``inline``)."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any, Awaitable, Callable

from qodalis_cli_server_abstractions import FlowStepContext, FlowStepEnd, FlowStepError, FlowStepPort, FlowStepWait
from qodalis_cli_server_abstractions.expressions import is_truthy, iso_utc, to_text

from ..model import parse_duration

__all__ = ["CONTROL_EXECUTORS", "MAX_WAIT_MS"]

#: The longest a ``control.wait`` may wait.
MAX_WAIT_MS = 30 * 86_400_000

Executor = Callable[[FlowStepContext], Awaitable[Any]]


async def _set(ctx: FlowStepContext) -> Any:
    values = ctx.config.get("values") if isinstance(ctx.config.get("values"), dict) else {}
    return FlowStepPort(port="out", output=values, vars=dict(values))


async def _if(ctx: FlowStepContext) -> Any:
    result = is_truthy(ctx.config.get("condition"))
    return FlowStepPort(port="true" if result else "false", output={"result": result})


async def _switch(ctx: FlowStepContext) -> Any:
    cases = [c for c in ctx.config["cases"] if isinstance(c, str)] if isinstance(ctx.config.get("cases"), list) else []
    text = to_text(ctx.config.get("value"))
    if text in cases:
        return FlowStepPort(port=f"case:{text}", output={"matched": text})
    return FlowStepPort(port="default", output={"matched": "default"})


def _present(value: Any) -> bool:
    return value is not None and value != ""


async def _wait(ctx: FlowStepContext) -> Any:
    config = ctx.config
    has_duration, has_until = _present(config.get("duration")), _present(config.get("until"))
    if has_duration == has_until:
        raise FlowStepError("config_error", "control.wait needs exactly one of duration and until")
    current = ctx.now()
    now_ms = current.timestamp() * 1000
    if has_duration:
        ms = parse_duration(config.get("duration"))
        if ms is None:
            raise FlowStepError("config_error", "duration must be a duration such as 30s, 5m or 1.5h")
        at = now_ms + ms
    else:
        until = config.get("until")
        try:
            if not isinstance(until, str):
                raise ValueError
            parsed = datetime.fromisoformat(until.replace("Z", "+00:00"))
            at = (parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)).timestamp() * 1000
        except ValueError:
            raise FlowStepError("config_error", "until must be an ISO date and time") from None
    if at - now_ms > MAX_WAIT_MS:
        raise FlowStepError("config_error", "a wait is at most 30 days")
    # A time in the past resumes at once
    if at <= now_ms:
        return FlowStepPort(port="out", output={"resumedAt": iso_utc(current)})
    return FlowStepWait(until=iso_utc(datetime.fromtimestamp(at / 1000, tz=timezone.utc)))


async def _end(ctx: FlowStepContext) -> Any:
    return FlowStepEnd(end="completed", output=ctx.config.get("output"))


async def _fail(ctx: FlowStepContext) -> Any:
    message = ctx.config.get("message")
    return FlowStepEnd(end="failed", error={"code": "failed", "message": message if isinstance(message, str) else str(message if message is not None else "failed")})


CONTROL_EXECUTORS: dict[str, Executor] = {
    "control.set": _set, "control.if": _if, "control.switch": _switch, "control.wait": _wait, "control.end": _end, "control.fail": _fail,
}
