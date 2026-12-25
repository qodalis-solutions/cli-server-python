"""The control steps (their config is rendered and checked by the engine before they run).  They have no side effect: the engine runs
them in memory (``inline``)."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any, Awaitable, Callable

from qodalis_cli_server_abstractions import FlowStepContext, FlowStepEnd, FlowStepError, FlowStepPort, FlowStepWait
from qodalis_cli_server_abstractions.expressions import compact_json, is_truthy, iso_utc, to_text

from ..model import parse_duration

__all__ = ["CONTROL_EXECUTORS", "MAX_LOOP_ITEMS", "MAX_WAIT_MS"]

#: The longest a ``control.wait`` may wait.
MAX_WAIT_MS = 30 * 86_400_000
#: The most items a ``control.loop`` goes through.
MAX_LOOP_ITEMS = 1000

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


async def _assert(ctx: FlowStepContext) -> Any:
    if not is_truthy(ctx.config.get("condition")):
        message = ctx.config.get("message")
        raise FlowStepError("check_failed", message if isinstance(message, str) and message else "the check failed")
    return FlowStepPort(port="out", output={"result": True})


async def _log(ctx: FlowStepContext) -> Any:
    level = ctx.config.get("level") if isinstance(ctx.config.get("level"), str) else "info"
    message = to_text(ctx.config.get("message")) if ctx.config.get("message") is not None else ""
    data = ctx.config.get("data") if isinstance(ctx.config.get("data"), dict) else None
    line = f"{message} {compact_json(data)}" if data else message
    logger = ctx.logger
    if logger is not None:
        if level == "debug":
            logger.debug(line)
        elif level == "warning":
            logger.warn(line)
        elif level == "error":
            logger.error(line)
        else:
            logger.info(line)
    return FlowStepPort(port="out", output={"level": level, "message": message, **({"data": data} if data else {})})


async def _loop(ctx: FlowStepContext) -> Any:
    # The cursor lives in ``vars`` (saved with every checkpoint): present while the body runs, gone when the loop is done
    key = f"_loop_{ctx.node_id}"
    name = ctx.config["as"] if isinstance(ctx.config.get("as"), str) and ctx.config["as"] else "item"
    kept = ctx.context.vars.get(key)
    # The cursor is followed only when the token comes back from the loop's own body; entered from anywhere else the loop starts over with the items rendered now
    if ctx.from_body is not False and isinstance(kept, dict) and isinstance(kept.get("items"), list) and isinstance(kept.get("index"), int):
        items, index = kept["items"], kept["index"] + 1
    else:
        if not isinstance(ctx.config.get("items"), list):
            raise FlowStepError("config_error", "items must give a list")
        if len(ctx.config["items"]) > MAX_LOOP_ITEMS:
            raise FlowStepError("config_error", f"a loop has at most {MAX_LOOP_ITEMS} items")
        items, index = ctx.config["items"], 0
    if index >= len(items):
        return FlowStepPort(port="done", output={"count": len(items)}, vars={key: None})
    return FlowStepPort(port="each", output={"index": index, "count": len(items)}, vars={key: {"items": items, "index": index}, name: items[index], f"{name}_index": index})


CONTROL_EXECUTORS: dict[str, Executor] = {
    "control.set": _set, "control.if": _if, "control.switch": _switch, "control.wait": _wait, "control.end": _end, "control.fail": _fail,
    "control.assert": _assert, "action.log": _log, "control.loop": _loop,
}
