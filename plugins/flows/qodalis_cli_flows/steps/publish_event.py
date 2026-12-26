"""``action.publishEvent``: publishes an event in the run's chain (its correlation id, the trigger event as cause, one hop deeper)."""

from __future__ import annotations

import re
import time
import uuid
from typing import Any, Awaitable, Callable, Optional

from qodalis_cli_server_abstractions import FlowStepContext, FlowStepError, FlowStepPort, ICliEventBus
from qodalis_cli_server_abstractions.events import CliEventAudience, CliEventPublishOptions, cli_event_limit_problem, resolve_event_delay

__all__ = ["create_publish_event_step"]

#: ``namespace:name``: a namespace of letters, digits, ``_``, ``.`` and ``-``, then a colon and a name.
EVENT_TYPE = re.compile(r"^[A-Za-z][A-Za-z0-9_.-]*:[A-Za-z0-9_.:-]+$")


def create_publish_event_step(event_bus: ICliEventBus, catalog: Optional[Callable[[str], Any]] = None) -> Callable[[FlowStepContext], Awaitable[Any]]:
    """``catalog(type)``: the catalog entry of a declared event type (``publishable`` says a flow may publish it; the declaration, not the step, decides the audience), or ``None``."""

    async def execute(ctx: FlowStepContext) -> Any:
        event_type = str(ctx.config.get("event") if ctx.config.get("event") is not None else "")
        if not EVENT_TYPE.match(event_type):
            raise FlowStepError("config_error", f'event must be a type such as namespace:name, not "{event_type}"')
        data = ctx.config["data"] if isinstance(ctx.config.get("data"), dict) else {}
        # An event the bus would refuse (limits) fails the step: it never reports a publish that did not happen (contract 22)
        too_big = cli_event_limit_problem(event_type, data)
        if too_big:
            raise FlowStepError("invalid_event", too_big)
        declared = catalog(event_type) if catalog else None
        # A type another plugin declares is its own: a flow cannot forge it (a literal one is refused when saving as well)
        if declared is not None and getattr(declared, "publishable", False) is not True:
            raise FlowStepError("config_error", f"the event type {event_type} is reserved: only the plugin that declares it publishes it")
        trigger = ctx.context.trigger if isinstance(ctx.context.trigger, dict) else {}
        event_id = str(uuid.uuid4())
        cause = trigger.get("id") if trigger.get("kind") == "event" and isinstance(trigger.get("id"), str) else None
        run = ctx.context.run
        # ``delaySeconds`` (a number, 0 to 7 days) becomes the absolute time the event is due; the publish then waits in the scheduled events store (contract 28.1)
        raw_delay = ctx.config.get("delaySeconds")
        seconds: Any = None
        if raw_delay is not None and raw_delay != "":
            try:
                seconds = float(raw_delay) if isinstance(raw_delay, str) else raw_delay
            except ValueError:
                seconds = raw_delay
        delay = resolve_event_delay(None, seconds, time.time() * 1000)
        if not delay["ok"]:
            raise FlowStepError("config_error", delay["message"])
        # A delayed publish the server refuses (no store for it, too many scheduled) fails the step: it never reports a publish that cannot happen
        checked = getattr(event_bus, "publish_checked", None)
        publish = checked if delay.get("notBefore") and checked is not None else event_bus.publish
        try:
            await publish(
                event_type, data, None,
                options=CliEventPublishOptions(
                    id=event_id, source="jobs" if trigger.get("kind") == "job" else "flows", correlation_id=run.get("correlationId"), causation_id=cause,
                    hops=(run.get("hops") or 0) + 1, server_time=True, not_before=delay.get("notBefore"),
                ),
            )
        except Exception as err:  # noqa: BLE001
            code = getattr(err, "code", None)
            if isinstance(code, str) and code in ("invalid_event", "delay_needs_database", "too_many_scheduled"):
                raise FlowStepError(code, str(err) or "the event was refused") from err
            raise
        return FlowStepPort(port="out", output={"id": event_id, **({"notBefore": delay["notBefore"]} if delay.get("notBefore") else {})})

    return execute
