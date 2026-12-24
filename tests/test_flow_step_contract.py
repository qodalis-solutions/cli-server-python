"""The step contract a plugin implements without depending on the flows package."""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone

from qodalis_cli_server_abstractions import (
    CliCaller,
    FlowContext,
    FlowStepContext,
    FlowStepEnd,
    FlowStepError,
    FlowStepPort,
    FlowStepType,
    FlowStepWait,
)


def test_a_step_type_is_a_registry_entry_with_defaults():
    step = FlowStepType(type="demo.echo", title="Echo", group="demo", ports=["out"], config_schema={"type": "object", "properties": {}})
    assert (step.required_permissions, step.available, step.inline, step.execute, step.output_schema) == ([], None, None, None, None)


def test_ports_may_be_a_function_of_the_config():
    step = FlowStepType(type="demo.pick", title="Pick", group="demo", ports=lambda config: [f"case:{c}" for c in config.get("cases", [])], config_schema={})
    assert step.ports({"cases": ["a", "b"]}) == ["case:a", "case:b"]


async def test_a_step_executes_with_a_context_and_answers_a_port_a_wait_or_an_end():
    async def execute(ctx: FlowStepContext):
        if ctx.config.get("wait"):
            return FlowStepWait(until="2026-12-24T10:00:00.000Z")
        if ctx.config.get("end"):
            return FlowStepEnd(end="failed", error={"code": "failed", "message": "no"})
        return FlowStepPort(port="out", output={"n": 1}, vars={"v": 2})

    step = FlowStepType(type="demo.x", title="X", group="demo", ports=["out"], config_schema={}, execute=execute)
    context = FlowContext(flow={"id": "f", "name": "n", "version": 1})
    ctx = FlowStepContext(
        config={}, context=context, idempotency_key="r1:n1:1", cancellation_event=asyncio.Event(),
        caller=CliCaller(user_id="u", user_name="n"), logger=None, now=lambda: datetime(2026, 12, 24, tzinfo=timezone.utc),
        flow={"id": "f", "name": "n", "version": 1}, run_id="r1", node_id="n1", timeout_ms=1000,
    )
    assert await step.execute(ctx) == FlowStepPort(port="out", output={"n": 1}, vars={"v": 2})
    ctx.config = {"wait": True}
    assert (await step.execute(ctx)).until.endswith("Z")
    ctx.config = {"end": True}
    assert (await step.execute(ctx)).end == "failed"


def test_the_context_is_what_expressions_read_and_secrets_only_when_set():
    context = FlowContext(trigger={"kind": "manual"}, vars={"a": 1})
    assert sorted(context.to_dict()) == ["flow", "run", "steps", "trigger", "vars"]
    context.secrets = {"token": "x"}
    assert context.to_dict()["secrets"] == {"token": "x"}


def test_a_step_fails_by_raising_a_flow_step_error():
    err = FlowStepError("http_status", "HTTP 404", {"status": 404})
    assert (err.code, err.message, err.output, str(err)) == ("http_status", "HTTP 404", {"status": 404}, "HTTP 404")
