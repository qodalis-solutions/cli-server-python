"""A step that parks on events and leaves by its timeout drops the event-wait rows of that visit at once, not when the run ends (a plugin's step with
``ctx.events.wait`` and ``control.waitForEvent``), on the memory and the SQL store (Node: flows-wait-rows-timeout.test.ts)."""

from __future__ import annotations

import sqlite3
from datetime import timedelta, timezone
from typing import Any

import pytest
from fastapi.testclient import TestClient

from qodalis_cli import CliServerOptions, create_cli_server
from qodalis_cli_databases import sqlite_connection
from qodalis_cli_flows import SYSTEM_CALLER, CliFlowsBuilder
from qodalis_cli_server_abstractions import FlowEventWaitSpec, FlowStepType, FlowStepWait

from .tasks_api_helpers import _memoize_distributions
from .test_flows_plugin_extension import Plugin, World
from .tasks_helpers import close_db, sqlite_adapter

_memoize_distributions()


def hold_step() -> FlowStepType:
    async def execute(ctx: Any) -> Any:
        seconds = 1 if ctx.config.get("timeout") == "1s" else 600
        until = (ctx.now() + timedelta(seconds=seconds)).astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"
        await ctx.events.wait([FlowEventWaitSpec("demo:ping")], until=until)
        return FlowStepWait(signal=True, until=until, note={"event": "demo:ping"})

    return FlowStepType(type="demo.hold", title="Hold", group="Demo", ports=["out", "timeout"], parks_on_events=True, execute=execute, resolve_wait=lambda e, w: {"port": "out", "output": {}},
                        config_schema={"type": "object", "properties": {"key": {"type": "string"}, "timeout": {"type": "string"}}, "required": ["key"]})


@pytest.mark.parametrize("kind", ["memory", "sqlite"])
@pytest.mark.parametrize("step", [{"type": "demo.hold", "config": {"key": "a", "timeout": "1s"}}, {"type": "control.waitForEvent", "config": {"event": "demo:ping", "timeout": "1s"}}],
                         ids=["plugin step", "control.waitForEvent"])
def test_the_rows_of_the_visit_are_gone_once_it_left_by_timeout_while_the_run_goes_on_waiting(kind, step):
    cli = create_cli_server(CliServerOptions(allow_anonymous_admin=True))
    db = None
    builder = CliFlowsBuilder().set_console_dir(False)
    if kind == "sqlite":
        db = sqlite3.connect(":memory:", check_same_thread=False)
        builder.use_connection(sqlite_adapter(db))
    else:
        builder.use_memory()
    flows = builder.build()
    cli.mount_plugin(Plugin([hold_step()]))
    cli.mount_plugin(flows)
    try:
        with TestClient(cli.app) as client:
            client.portal.call(flows.store.ready)
            w = World(client, cli, flows, {})
            definition = {"schema": 1, "nodes": [
                {"id": "trigger", "type": "trigger.manual", "config": {}}, {"id": "first", **step},
                {"id": "second", "type": "demo.hold", "config": {"key": "b"}}, {"id": "end", "type": "control.end", "config": {}}],
                "edges": [{"id": "e1", "from": "trigger", "to": "first", "port": "out"}, {"id": "e2", "from": "first", "to": "second", "port": "timeout"}, {"id": "e3", "from": "second", "to": "end", "port": "out"}]}
            created = w.run(flows.service.create(SYSTEM_CALLER, {"name": "f", "definition": definition}))
            w.run(flows.service.publish(SYSTEM_CALLER, created["id"], {}))
            run_id = w.run(flows.service.start_run("f", {}, SYSTEM_CALLER))["runId"]
            # `second` parks after `first` timed out; `first`'s rows must already be gone while the run is alive
            w.until(lambda: any(r["stepId"] == "second" for r in w.run(flows.store.event_waits_of_types(["demo:ping"]))), seconds=15)
            rows = w.run(flows.store.event_waits_of_types(["demo:ping"]))
            assert w.get(run_id)["status"] == "waiting"
            assert [r["stepId"] for r in rows if r["runId"] == run_id] == ["second"]
            client.portal.call(flows.dispose)
    finally:
        if db is not None:
            import asyncio

            asyncio.run(close_db(db))
