"""The step types flows can use: the built-in ones (metadata here; their executors come with the engine) and those plugins add."""

from __future__ import annotations

from dataclasses import dataclass, replace
from typing import Any, Callable, Optional

from qodalis_cli_server_abstractions import FlowStepType

from .step_cache import STEP_CACHE_NAMESPACE

__all__ = ["BuiltInStepDeps", "FlowStepRegistry", "register_built_in_steps"]

Schema = dict[str, Any]


class FlowStepRegistry:
    """The step types: ``register`` adds (or replaces) one, ``get``/``ports``/``node_ports`` read them, ``catalog`` lists them."""

    def __init__(self) -> None:
        self._steps: dict[str, tuple[FlowStepType, str]] = {}
        self._changes = 0

    def register(self, step: FlowStepType, plugin: str = "flows") -> None:
        """Adds a type, or replaces the one of the same name (a plugin collected again after ``server:plugins-changed``)."""
        self._steps[step.type] = (step, plugin)
        self._changes += 1

    def unregister(self, step_type: str) -> bool:
        self._changes += 1
        return self._steps.pop(step_type, None) is not None

    def signature(self) -> str:
        """Changes with every registration and with the availability of any type (the notify type follows its service), so a
        catalog built for one signature is good until the next: the ``ETag`` of ``GET /steps`` is derived from it."""
        out = str(self._changes)
        for step, _ in self._steps.values():
            out += "1" if (step.available() if step.available else True) else "0"
        return out

    def get(self, step_type: Any) -> Optional[FlowStepType]:
        entry = self._steps.get(step_type) if isinstance(step_type, str) else None
        return entry[0] if entry else None

    def has(self, step_type: str) -> bool:
        return step_type in self._steps

    def plugin_of(self, step_type: str) -> Optional[str]:
        entry = self._steps.get(step_type)
        return entry[1] if entry else None

    def is_available(self, step_type: Any) -> bool:
        """The type is registered and ``available`` (a type whose plugin is gone is listed but cannot be used)."""
        step = self.get(step_type)
        return step is not None and (step.available() if step.available else True)

    def ports(self, step_type: str, config: Optional[dict[str, Any]] = None) -> list[str]:
        """The output ports of a type for a config."""
        step = self.get(step_type)
        if step is None:
            return []
        return list(step.ports(config or {})) if callable(step.ports) else list(step.ports)

    def node_ports(self, step_type: str, config: Optional[dict[str, Any]] = None) -> list[str]:
        """The ports a node can have: its type's, plus ``error`` unless it is a trigger, ``control.end`` or ``control.fail``."""
        step = self.get(step_type)
        if step is None:
            return []
        ports = self.ports(step_type, config)
        return ports if step.group == "trigger" or step_type in ("control.end", "control.fail") else [*ports, "error"]

    def catalog(self) -> list[dict[str, Any]]:
        """``GET /flows/steps``: every type, sorted by group then type."""
        out: list[dict[str, Any]] = []
        for step, plugin in self._steps.values():
            entry: dict[str, Any] = {"type": step.type, "title": step.title, "group": step.group}
            if step.icon:
                entry["icon"] = step.icon
            if step.description:
                entry["description"] = step.description
            entry["ports"] = self.ports(step.type, {})
            entry["configSchema"] = step.config_schema
            if step.output_schema:
                entry["outputSchema"] = step.output_schema
            entry["requiredPermissions"] = list(step.required_permissions or [])
            if step.action_permissions is not None:
                entry["actionPermissions"] = list(step.action_permissions)
            if step.secrets:
                entry["secrets"] = True
            entry["available"] = step.available() if step.available else True
            reason = step.unavailable_reason() if step.unavailable_reason else None
            if reason:
                entry["unavailableReason"] = reason
            entry["plugin"] = plugin
            out.append(entry)
        out.sort(key=lambda e: (e["group"], e["type"]))
        return out


# ---------------------------------------------------------------------------------------------------------------------
# Built-in types


_EVENT_TYPES = {"provider": "event-types", "allowCustom": True}


def _string(title: str, **extra: Any) -> Schema:
    return {"type": "string", "title": title, **extra}


def _object(properties: dict[str, Schema], required: Optional[list[str]] = None) -> Schema:
    out: Schema = {"type": "object", "properties": properties}
    if required:
        out["required"] = required
    return out


def _step_cache_schema() -> Schema:
    """The ``cache`` option of ``action.http`` (GET) and ``action.command`` (contract 35.6): the key is a template (an expression's value goes in ``{{ }}``), the entry lives ``ttlSeconds``."""
    return {
        "type": "object", "title": "Cache the result",
        "description": "Keeps a successful result under the key for ttlSeconds (1 to 86400): the same key answers from the cache without the call, with `cached: true` in the output. The key is evaluated per run; "
                       "the entries of a flow are dropped when it is published again, disabled or deleted. HTTP: GET only",
        "properties": {
            "key": _string("Key", description="A template, for example {{ trigger.input.code }}; text around a single placeholder keeps the key text"),
            "ttlSeconds": {"type": "integer", "title": "Lifetime (seconds)", "minimum": 1, "maximum": 86400},
        },
        "required": ["key", "ttlSeconds"],
    }


def _switch_ports(config: Optional[dict[str, Any]]) -> list[str]:
    cases = config.get("cases") if isinstance(config, dict) else None
    texts = [c for c in cases if isinstance(c, str)] if isinstance(cases, list) else []
    return [f"case:{c}" for c in dict.fromkeys(texts)] + ["default"]


@dataclass
class BuiltInStepDeps:
    """What the built-in action steps need.  A type whose dependency is missing is ``available: false`` with the reason.  Without ``deps``
    (a registry made only to validate definitions) the action types are metadata that stays available."""

    executor: Any = None
    #: ``{"fetch": guarded client or None, "allowed_hosts": callable}``; ``None``: the HTTP step is not configured.
    http: Optional[dict[str, Any]] = None
    event_bus: Any = None
    #: ``catalog(type)`` answers the permission of a declared event type.
    catalog: Optional[Callable[[str], Optional[str]]] = None
    notifications: Optional[Callable[[], Any]] = None
    #: The view of the cache namespace ``flows.steps`` that keeps step results (the ``cache`` option of ``action.http`` and ``action.command``); ``None``: the option is ignored.
    step_cache: Optional[Callable[[], Any]] = None
    #: The key the step results' entry keys are keyed with (contract 39), an async callable answering bytes; without it the ``cache`` option is ignored.
    step_cache_key: Optional[Callable[[], Any]] = None
    #: The server's cache service for the ``cache.invalidate`` step; the type is unavailable without it.
    cache_service: Optional[Callable[[], Any]] = None
    #: The plugin option ``cacheNamespaces``.
    cache_namespaces: Optional[Callable[[], list]] = None


def register_built_in_steps(registry: FlowStepRegistry, schedule_available: Optional[Callable[[], bool]] = None, deps: Optional[BuiltInStepDeps] = None) -> None:
    """Registers the metadata of the built-in step types (their ``execute`` comes with the engine).  ``schedule_available``:
    ``trigger.schedule`` is available only with the jobs plugin (default: available)."""

    def trigger(**step: Any) -> None:
        registry.register(FlowStepType(group="trigger", ports=["out"], **step))

    trigger(type="trigger.manual", title="Manual", icon="▶️",
            description="Starts when someone runs the flow: the Console, `flows run`, the API, MCP or a job",
            config_schema=_object({
                "params": {"type": "array", "title": "Parameters", "description": "What a run is asked for (name, title, type, required, default, options): the values arrive as trigger.input. Instead of an input schema",
                           "items": {"type": "object", "additionalProperties": True}},
                "inputSchema": {"type": "object", "title": "Input schema", "description": "The schema (subset) the run input is checked against; not together with parameters"},
            }))
    trigger(type="trigger.event", title="Event", icon="⚡", description="Starts when a matching event is published and the filter is true",
            config_schema=_object({
                "event": _string("Event", format="event-type", choices=_EVENT_TYPES, description="An exact event type, or `ns:*`"),
                "filter": _string("Filter", format="expression", description="An expression over { event, data, id, timestamp, source }"),
            }, ["event"]))
    trigger(type="trigger.schedule", title="Schedule", icon="⏰", description="Starts when the time comes (needs the jobs plugin)",
            config_schema=_object({
                "cron": _string("Cron", format="cron", description="5 fields: minute hour day-of-month month day-of-week"),
                "timeZone": _string("Time zone", format="time-zone", choices={"provider": "time-zones", "allowCustom": True}, description="An IANA time zone, UTC by default"),
                "input": {"type": "object", "title": "Input", "description": "Fixed values passed to every run as trigger.input (the run also gets scheduledAt)"},
            }, ["cron"]),
            available=schedule_available)
    trigger(type="trigger.webhook", title="Webhook", icon="🪝",
            description="Starts when `POST /api/qcli/flows/hooks/<token>` is called (the token is the credential; `GET /flows/{id}/webhook` shows it to who may edit). The JSON body is trigger.data, the headers trigger.headers",
            config_schema=_object({"secret": _string("Secret", description="Optional: calls must carry X-Signature: sha256=<hmac of the body>. Write {{ secrets.NAME }} to use a secret of the server")}))

    registry.register(FlowStepType(
        type="control.set", title="Set variables", group="control", icon="📝", description="Sets variables: the rendered values are merged into `vars`",
        ports=["out"], inline=True,
        config_schema=_object({"values": {"type": "object", "title": "Values", "description": "Name to value; strings are templates"}}, ["values"]),
        output_schema={"type": "object"}))
    registry.register(FlowStepType(
        type="control.if", title="If", group="control", icon="🔀", description="Follows `true` or `false` by the truthiness of the condition",
        ports=["true", "false"], inline=True, config_schema=_object({"condition": _string("Condition", format="expression")}, ["condition"]),
        output_schema=_object({"result": {"type": "boolean"}})))
    registry.register(FlowStepType(
        type="control.switch", title="Switch", group="control", icon="🔱", description="Follows the case equal to the value's text, else `default`",
        ports=_switch_ports, inline=True,
        config_schema=_object({"value": _string("Value", format="expression"), "cases": {"type": "array", "title": "Cases", "items": {"type": "string"}}}, ["value", "cases"]),
        output_schema=_object({"matched": {"type": "string"}})))
    registry.register(FlowStepType(
        type="control.wait", title="Wait", group="control", icon="⏳", description="Waits for a duration, or until a time (at most 30 days); exactly one of the two",
        ports=["out"],
        config_schema=_object({
            "duration": _string("Duration", format="duration", description="For example 30s, 5m, 1.5h"),
            "until": _string("Until", description="A template giving an ISO time"),
        }),
        output_schema=_object({"resumedAt": {"type": "string"}})))
    registry.register(FlowStepType(
        type="control.end", title="End", group="control", icon="🏁", description="Completes the run with this output", ports=[], inline=True,
        config_schema=_object({"output": {"title": "Output", "description": "Any JSON value; strings are templates"}})))
    registry.register(FlowStepType(
        type="control.fail", title="Fail", group="control", icon="🛑", description='Fails the run with `{ code: "failed", message }`', ports=[], inline=True,
        config_schema=_object({"message": _string("Message")}, ["message"])))

    registry.register(FlowStepType(
        type="action.log", title="Write to the log", group="action", icon="📜", description="Writes a line to the server log (source flows) and to the run's step row",
        ports=["out"], inline=True,
        config_schema=_object({
            "level": _string("Level", enum=["debug", "info", "warning", "error"], default="info"),
            "message": _string("Message", description="A template"),
            "data": {"type": "object", "title": "Data", "description": "Values to log with the message; strings are templates"},
        }, ["message"]),
        output_schema=_object({"level": {"type": "string"}, "message": {"type": "string"}, "data": {"type": "object"}})))
    registry.register(FlowStepType(
        type="control.assert", title="Check", group="control", icon="✅",
        description="Continues when the condition is true; otherwise fails the step with `check_failed` (the error branch or the run decides)", ports=["out"], inline=True,
        config_schema=_object({"condition": _string("Condition", format="expression"), "message": _string("Message", description="What a failure says")}, ["condition"]),
        output_schema=_object({"result": {"type": "boolean"}})))
    registry.register(FlowStepType(
        type="control.subflow", title="Run a flow", group="control", icon="🔁",
        description="Starts another flow with this input. With `wait` (default) the step ends with that run's output, or fails with `subflow_failed`; cancelling this run cancels it. "
                    "Counts against the depth limit of flows that start flows",
        ports=["out"], required_permissions=["flows:run"],
        config_schema=_object({"flow": _string("Flow", format="flow", choices={"provider": "flows"}), "input": {"type": "object", "title": "Input", "description": "Strings are templates"},
                               "wait": {"type": "boolean", "title": "Wait", "default": True}}, ["flow"]),
        output_schema={"type": "object"}))
    registry.register(FlowStepType(
        type="control.loop", title="For each", group="control", icon="🔂",
        description="Goes through a list, one item at a time: leaves by `each` with `vars.<as>` and `vars.<as>_index` set (lead the body back to this step), then by `done` with `{ count }`. "
                    "At most 1,000 items; every pass counts toward the run's step limit",
        ports=["each", "done"], inline=True,
        config_schema=_object({"items": _string("Items", format="expression", description="An expression giving a list"),
                               "as": _string("Variable", description="The variable name of the current item (default item)", default="item")}, ["items"]),
        output_schema=_object({"index": {"type": "integer"}, "count": {"type": "integer"}})))
    registry.register(FlowStepType(
        type="control.waitForEvent", title="Wait for an event", group="control", icon="📡",
        description="Waits until an event matches (a type or `ns:*`, the `match` values and the filter, an expression over `event`), at most `timeout` (30 days at most); then leaves by `out` with `{ event }`, or by `timeout`",
        ports=["out", "timeout"],
        config_schema=_object({
            "event": _string("Event", format="event-type", choices=_EVENT_TYPES, description="An exact event type, or `ns:*`"),
            "match": {"type": "object", "title": "Match", "additionalProperties": True,
                      "description": "Event paths and the values they must equal, for example data.jobId: abc; the values are templates rendered when the wait starts, compared by equality when an event arrives"},
            "filter": _string("Filter", format="event-filter", description="An expression over { event: { type, id, data, timestamp, source }, data }; written without braces"),
            "timeout": _string("Timeout", format="duration", description="How long to wait, for example 30m or 2d (at most 30 days)"),
        }, ["event", "timeout"]),
        output_schema=_object({"event": {"type": "object"}})))
    registry.register(FlowStepType(
        type="action.command", secrets=True, title="Run a command", group="action", icon="💻",
        description="Runs a terminal command as the flow; a non-zero exit is the error `command_failed`", ports=["out"],
        required_permissions=["commands:execute"], config_schema=_object({"command": _string("Command", format="command"), "cache": _step_cache_schema()}, ["command"]),
        output_schema=_object({"exitCode": {"type": "integer"}, "outputs": {"type": "array"}, "text": {"type": "string"}, "cached": {"type": "boolean", "description": "true when the result came from the cache"}})))
    registry.register(FlowStepType(
        type="action.http", secrets=True, title="HTTP request", group="action", icon="🌐",
        description="Calls an HTTP API (public hosts only; `httpAllowedHosts` narrows them)", ports=["out"], required_permissions=["http:request"],
        config_schema=_object({
            "method": _string("Method", enum=["GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"], default="GET"),
            "url": _string("URL"),
            "headers": {"type": "object", "title": "Headers"},
            "body": {"title": "Body", "description": "A string is sent as is, anything else as JSON"},
            "expectStatus": {"type": "array", "title": "Expected status", "description": 'Codes or classes such as 200, "2xx"; default 2xx', "items": {"type": "string"}},
            "cache": _step_cache_schema(),
        }, ["url"]),
        output_schema=_object({"status": {"type": "integer"}, "headers": {"type": "object"}, "body": {}, "truncated": {"type": "boolean"},
                               "cached": {"type": "boolean", "description": "true when the result came from the cache"}})))
    registry.register(FlowStepType(
        type="cache.invalidate", title="Invalidate the cache", group="action", icon="🧹",
        description=f"Deletes cache entries of a namespace by tag and by key: `{STEP_CACHE_NAMESPACE}` (the results kept by the `cache` option of steps) or a namespace named in the plugin option `cacheNamespaces`. "
                    "At most 50 tags and 50 keys; the flow must grant flows:cache",
        ports=["out"], required_permissions=["flows:cache"],
        config_schema=_object({
            "namespace": _string("Namespace", verbatim=True, choices={"provider": "flows.cache-namespaces"}, description="flows.steps, or a namespace of the option cacheNamespaces; written out, not a template"),
            "tags": {"type": "array", "title": "Tags", "description": "Tags of the namespace; every entry with one is deleted (at most 50)", "items": {"type": "string"}},
            "keys": {"type": "array", "title": "Keys", "description": "Keys of the namespace (at most 50)", "items": {"type": "string"}},
        }, ["namespace"]),
        output_schema=_object({"namespace": {"type": "string"}, "deleted": {"type": "integer"}})))
    registry.register(FlowStepType(
        type="action.publishEvent", title="Publish an event", group="action", icon="📣", description="Publishes an event on the server's bus (source `flows`)",
        ports=["out"], required_permissions=["events:publish"],
        config_schema=_object({
            "event": _string("Event", format="event-type", choices=_EVENT_TYPES), "data": {"type": "object", "title": "Data"},
            "delaySeconds": {"type": "number", "title": "Delay (seconds)", "description": "Deliver the event after this many seconds, at most 7 days: it waits in the scheduled events store until it is due", "minimum": 0, "maximum": 604800},
        }, ["event"]),
        output_schema=_object({"id": {"type": "string"}, "notBefore": {"type": "string"}})))
    registry.register(FlowStepType(
        type="action.notify", title="Notify", group="action", icon="🔔", description="Creates a system notification with the key `flows:<flowId>:<nodeId>`",
        ports=["out"],
        config_schema=_object({
            "severity": _string("Severity", enum=["info", "warning", "error"], default="info"),
            "title": _string("Title"),
            "message": _string("Message", format="multiline"),
            "link": _string("Link"),
            "requiredPermission": _string("Required permission", format="permission", choices={"provider": "permissions", "allowCustom": True}),
        }, ["title", "message"]),
        output_schema=_object({"key": {"type": "string"}})))

    if deps is not None:
        from .command import create_command_step
        from .http import create_http_step
        from .notify import create_notify_step
        from .publish_event import create_publish_event_step

        def attach(step_type: str, ready: bool, reason: str, make: Callable[[], Any]) -> None:
            step = registry.get(step_type)
            if step is None:
                return
            registry.register(replace(step, execute=make()) if ready else replace(step, available=lambda: False, unavailable_reason=lambda: reason), "flows")

        from .cache_invalidate import create_cache_invalidate_step
        from .step_cache import with_step_cache

        step_cache = lambda: deps.step_cache() if deps.step_cache is not None else None  # noqa: E731

        async def step_key() -> Any:
            return await deps.step_cache_key() if deps.step_cache_key is not None else None

        attach("action.command", deps.executor is not None, "the server has no command executor (commands.executor)", lambda: with_step_cache(create_command_step(deps.executor), step_cache, "command", step_key))
        attach("action.http", deps.http is not None, "the HTTP step is not configured", lambda: with_step_cache(create_http_step(deps.http["allowed_hosts"], deps.http.get("fetch")), step_cache, "http", step_key))
        # The cache service may come up after the types are registered: the type follows it
        invalidate = registry.get("cache.invalidate")
        if invalidate is not None:
            service = lambda: deps.cache_service() if deps.cache_service is not None else None  # noqa: E731
            registry.register(replace(invalidate, execute=create_cache_invalidate_step(service, lambda: (deps.cache_namespaces() if deps.cache_namespaces is not None else []) or []),
                                      available=lambda: service() is not None, unavailable_reason=lambda: None if service() is not None else "the server has no cache service"), "flows")
        attach("action.publishEvent", deps.event_bus is not None, "the server has no event bus", lambda: create_publish_event_step(deps.event_bus, deps.catalog))
        # Notifications may come up after the types are registered: the type follows the service
        notify = registry.get("action.notify")
        if notify is not None:
            get = deps.notifications or (lambda: None)
            registry.register(replace(notify, execute=create_notify_step(get), available=lambda: get() is not None,
                                      unavailable_reason=lambda: None if get() is not None else "the server has no notifications service"), "flows")

    # The control steps carry their executors (pure: the engine runs them in memory)
    from .control import CONTROL_EXECUTORS

    for step_type, execute in CONTROL_EXECUTORS.items():
        step = registry.get(step_type)
        if step is not None:
            registry.register(replace(step, execute=execute), "flows")
