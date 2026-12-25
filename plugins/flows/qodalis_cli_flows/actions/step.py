"""The step type ``custom.<name>`` of an action definition: its settings are the inputs, ``execute`` renders ``run`` and calls the shared actions."""

from __future__ import annotations

import asyncio
import dataclasses
from dataclasses import dataclass
from typing import Any, Callable, Optional

from qodalis_cli_server_abstractions import FlowStepError, FlowStepPort, FlowStepType, has_cli_permission, missing_permissions
from qodalis_cli_server_abstractions.actions import (
    CliActionError, CommandActionDeps, CommandActionInput, HttpActionDeps, HttpActionInput, run_command_action, run_http_action)
from qodalis_cli_server_abstractions.expressions import evaluate, render_config

from ..steps.http import http_result_output
from .model import ACTION_PREFIX, DEFAULT_ACTION_GROUP, config_schema_of, required_permissions_of

__all__ = ["ActionStepDeps", "create_action_step"]

MAX_MESSAGE = 2000


@dataclass
class ActionStepDeps:
    """``executor()``: the command executor; ``http_fetch`` / ``http_hosts()``: the guarded client and allowed hosts; ``flows()``: ``start(flow, input, caller)``,
    ``wait(run_id, cancellation_event)`` and ``cancel(run_id)`` of the flows service."""

    executor: Callable[[], Any]
    http_fetch: Any = None
    http_hosts: Callable[[], list[str]] = lambda: []
    flows: Callable[[], Any] = lambda: None


#: The run id of a test of an action (``POST /actions/{id}/test``) starts with this: there is no flow run.
ACTION_TEST_RUN_PREFIX = "test:"

#: The commands of a run are command lines: split into words before a value goes in (contract section 22.3).
COMMAND_RUN_SCHEMA = {"properties": {"commands": {"items": {"format": "command"}}}}


def effective_permissions(using: Optional[list[str]], own: Optional[list[str]]) -> list[str]:
    """What the action holds while it runs: a permission only when the flow or job that uses it and the action's own list both hold it (each entry of
    either list that the other list grants; an action with no list holds nothing)."""
    a, b = list(using or []), list(own or [])
    out: list[str] = []
    for p in [*(x for x in a if has_cli_permission(b, x)), *(x for x in b if has_cli_permission(a, x))]:
        if p not in out:
            out.append(p)
    return out


def _input_of(definition: dict[str, Any], config: dict[str, Any]) -> dict[str, Any]:
    """The inputs a run sees: the rendered settings with the defaults of the definition filled in."""
    out: dict[str, Any] = {}
    for i in definition.get("inputs") or []:
        given = config.get(i["name"])
        out[i["name"]] = i.get("default") if given is None or given == "" else given
        if out[i["name"]] is None:
            out[i["name"]] = None
    return out


def create_action_step(definition: dict[str, Any], deps: ActionStepDeps) -> FlowStepType:
    name = definition["name"]

    async def execute(ctx: Any) -> Any:
        clock = lambda: ctx.now()  # noqa: E731
        inputs = _input_of(definition, ctx.config)
        context = {"input": inputs, "secrets": ctx.secrets if ctx.secrets is not None else {}, "run": ctx.context.run, "flow": ctx.flow}
        try:
            run = render_config(definition["run"], COMMAND_RUN_SCHEMA, context, clock)
        except Exception as err:  # noqa: BLE001
            raise FlowStepError("config_error", f"the action {name}: {err}") from None
        caller = dataclasses.replace(ctx.caller, permissions=effective_permissions(ctx.caller.permissions, definition.get("permissions")))
        result = await _execute(definition, run, dataclasses.replace(ctx, caller=caller), deps)
        output = result
        spec = definition.get("output")
        if isinstance(spec, (dict, list)):
            try:
                output = render_config(spec, None, {"input": inputs, "result": result}, clock)
            except Exception as err:  # noqa: BLE001
                raise FlowStepError("step_error", f"the action {name}: output: {err}") from None
        elif isinstance(spec, str) and spec.strip():
            try:
                output = evaluate(spec, {"input": inputs, "result": result}, clock)
            except Exception as err:  # noqa: BLE001
                raise FlowStepError("step_error", f"the action {name}: output: {err}") from None
        return FlowStepPort(port="out", output=output)

    return FlowStepType(
        type=f"{ACTION_PREFIX}{name}", title=definition.get("title") or name, group=definition.get("group") or DEFAULT_ACTION_GROUP, icon=definition.get("icon") or "🧩",
        description=definition.get("description"), ports=["out"], config_schema=config_schema_of(definition), required_permissions=required_permissions_of(definition), action_permissions=list(definition.get("permissions") or []), execute=execute)


async def _execute(definition: dict[str, Any], run: dict[str, Any], ctx: Any, deps: ActionStepDeps) -> Any:
    kind = definition["run"]["type"]
    if kind == "command":
        executor = deps.executor()
        if executor is None:
            raise FlowStepError("step_unavailable", "the server has no command executor (commands.executor)")
        commands = [str(c) for c in (run.get("commands") if isinstance(run.get("commands"), list) else [])]
        for command in commands:
            missing = missing_permissions(executor.required_permissions(command), ctx.caller.permissions)
            if missing:
                raise FlowStepError("permission_denied", f"the flow does not grant {', '.join(missing)}, which the command needs")
        result = await run_command_action(CommandActionDeps(executor=executor), CommandActionInput(commands=commands, continue_on_error=run.get("continueOnError") is True), ctx.caller, ctx.cancellation_event)
        output = {"exitCode": result.exit_code, "outputs": result.outputs, "text": result.text}
        if result.exit_code != 0:
            raise FlowStepError("command_failed", result.text[:MAX_MESSAGE] or f"the command exited with {result.exit_code}", output)
        return output
    if kind == "http":
        if not has_cli_permission(ctx.caller.permissions, "http:request"):
            raise FlowStepError("permission_denied", "the flow and the action together do not grant http:request")
        headers: dict[str, str] = {}
        if isinstance(run.get("headers"), dict):
            import json

            for key, value in run["headers"].items():
                if value is not None:
                    headers[key] = value if isinstance(value, str) else json.dumps(value)
        try:
            answer = await run_http_action(
                HttpActionDeps(fetch=deps.http_fetch),
                HttpActionInput(method=run["method"].upper() if isinstance(run.get("method"), str) and run["method"] else "GET", url=str(run.get("url") or ""), headers=headers, body=run.get("body"),
                                expect_status=run.get("expectStatus") if isinstance(run.get("expectStatus"), list) else None, allowed_hosts=deps.http_hosts(),
                                idempotency_key=ctx.idempotency_key, timeout_ms=ctx.timeout_ms), ctx.cancellation_event)
        except CliActionError as err:
            output = http_result_output(err.output) if hasattr(err.output, "status") else err.output
            raise FlowStepError(err.code, err.message, output) from None
        return http_result_output(answer)
    flows = deps.flows()
    if flows is None:
        raise FlowStepError("step_unavailable", "the flows service is not available")
    if not has_cli_permission(ctx.caller.permissions, "flows:run"):
        raise FlowStepError("permission_denied", "the flow does not grant flows:run")
    flow_name = str(run.get("flow") or "")
    try:
        templated = isinstance(definition["run"].get("flow"), str) and "{{" in definition["run"]["flow"]
        started = await flows.start(flow_name, run.get("input") if isinstance(run.get("input"), dict) else {}, ctx.caller,
                                    {"templatedName": templated, "manual": ctx.run_id.startswith(ACTION_TEST_RUN_PREFIX)})
    except Exception as err:  # noqa: BLE001
        code = getattr(err, "code", None)
        raise FlowStepError(code if code in ("permission_denied", "not_runner", "forbidden") else "step_error", str(err)) from None
    if run.get("wait") is False:
        return {"runId": started["runId"], "status": "started"}
    waiter = asyncio.ensure_future(_cancel_on(ctx.cancellation_event, flows, started["runId"]))
    try:
        done = await flows.wait(started["runId"], ctx.cancellation_event)
        output = {"runId": started["runId"], "status": done["status"], "output": done.get("output")}
        if done["status"] != "completed":
            err = done.get("error") or {}
            raise FlowStepError("step_error", f"the flow {flow_name} {done['status']}{': ' + err['message'] if err.get('message') else ''}", output)
        return output
    finally:
        waiter.cancel()


async def _cancel_on(event: asyncio.Event, flows: Any, run_id: str) -> None:
    await event.wait()
    try:
        await flows.cancel(run_id)
    except Exception:  # noqa: BLE001
        pass
