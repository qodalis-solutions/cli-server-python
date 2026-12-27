"""The extension points a plugin uses to add a step that parks on events (``ctx.events.wait``, ``resolve_wait``, ``parks_on_events``) and a trigger type that
starts runs from events (``event_trigger``, also named ``trigger.<name>``), with a fake plugin ``demo``; and the My work provider flows registers with a
service named ``tasks``, in either mounting order (Node: flows-plugin-extension.test.ts)."""

from __future__ import annotations

import asyncio
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from typing import Any, Iterator, Optional

import pytest
from fastapi import APIRouter
from fastapi.testclient import TestClient

from qodalis_cli import CliServerOptions, create_cli_server
from qodalis_cli_databases import sqlite_connection
from qodalis_cli_flows import SYSTEM_CALLER, CliFlowsBuilder
from qodalis_cli_flows.memory_store import MemoryFlowsStore
from qodalis_cli_flows.plugin_steps import step_name_problem
from qodalis_cli_flows.sql_store import SqlFlowsStore
from qodalis_cli_server_abstractions import FlowEventTriggerSpec, FlowEventWaitSpec, FlowStepType, MyWorkProvider
from qodalis_cli_server_abstractions.events import CliEventPublishOptions

from .tasks_api_helpers import _memoize_distributions

_memoize_distributions()
T = "2026-12-27T10:00:00.000Z"


def test_step_name_problem_for_a_trigger_type_of_a_plugin():
    trigger = FlowStepType(type="trigger.demo", title="t", group="trigger", ports=["out"], config_schema={}, event_trigger=FlowEventTriggerSpec(events=lambda c: [], accept=lambda e, c, f: None))
    assert "reserved prefix" in step_name_problem("trigger.demo", "demo")
    assert step_name_problem("trigger.demo", "demo", trigger) is None
    other_group = FlowStepType(type="trigger.demo", title="t", group="Demo", ports=["out"], config_schema={}, event_trigger=trigger.event_trigger)
    assert "reserved prefix" in step_name_problem("trigger.demo", "demo", other_group)
    assert "built-in" in step_name_problem("trigger.event", "demo", trigger)
    assert step_name_problem("demo.hold", "demo") is None


def _wait_row(id_: str, type_: str, token: str = "1", step: str = "w") -> dict[str, Any]:
    return {"id": id_, "runId": "r1", "stepId": step, "tokenId": token, "type": type_, "matchJson": "{}", "createdAt": T}


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["memory", "sql"])
async def test_insert_event_waits_replaces_the_visit_and_delete_drops_a_visit_by_run_step_and_token(kind):
    db: Optional[sqlite3.Connection] = None
    if kind == "sql":
        db = sqlite3.connect(":memory:", check_same_thread=False)
        adapter = sqlite_connection(db)
        store: Any = SqlFlowsStore(connection=adapter)
    else:
        store = MemoryFlowsStore()
    await store.ready()
    await store.insert_event_waits([_wait_row("a", "x:one"), _wait_row("b", "x:two")])
    await store.insert_event_waits([_wait_row("c", "x:two"), _wait_row("d", "x:three"), _wait_row("o", "x:two", "1", "other")])
    types = ["x:one", "x:two", "x:three"]
    assert sorted(w["id"] for w in await store.event_waits_of_types(types)) == ["c", "d", "o"]
    assert await store.delete_event_waits(run_id="r1", step_id="w", token_id="1") >= 0
    assert [w["id"] for w in await store.event_waits_of_types(types)] == ["o"]
    await store.insert_event_waits([])
    assert [w["id"] for w in await store.event_waits_of_types(types)] == ["o"]
    if db is not None:
        await adapter.drain()
        db.close()


def demo_steps(seen: dict[str, list]) -> list[FlowStepType]:
    """The step ``demo.hold`` (parks on demo:ping / demo:gone) and the trigger ``trigger.demo`` (starts on demo:started with data.ok)."""

    async def hold(ctx: Any) -> Any:
        from qodalis_cli_server_abstractions import FlowStepWait

        key = str(ctx.config["key"])
        ms = 1000 if ctx.config.get("timeout") == "1s" else 60_000
        until = (ctx.now() + timedelta(milliseconds=ms)).astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"
        await ctx.events.wait([FlowEventWaitSpec("demo:ping", {"data.key": key}), FlowEventWaitSpec("demo:gone", {"data.key": key})], until=until, data={"key": key})
        return FlowStepWait(until=until, signal=True, note={"event": "demo:ping", "match": {"key": key}})

    def resolve(event: Any, wait: Any) -> Any:
        if event.type == "demo:gone":
            return {"port": "deleted", "output": {"key": wait.data["key"]}}
        return {"port": "out", "output": {"value": event.data["value"], "flow": wait.flow["name"], "permissions": wait.permissions}} if event.data["value"] > 1 else None

    def accept(event: Any, config: dict[str, Any], flow: dict[str, Any]) -> Any:
        seen["accepted"].append({"type": event.type, "flow": flow["name"]})
        return {"input": {"x": event.data.get("x"), "kind": config.get("kind", "started")}} if event.data.get("ok") is True else None

    return [
        FlowStepType(type="demo.hold", title="Hold", group="Demo", ports=["out", "timeout", "deleted"],
                     config_schema={"type": "object", "properties": {"key": {"type": "string"}, "timeout": {"type": "string"}}, "required": ["key"]},
                     parks_on_events=True, execute=hold, resolve_wait=resolve),
        FlowStepType(type="trigger.demo", title="Demo event", group="trigger", ports=["out"], config_schema={"type": "object", "properties": {"kind": {"type": "string"}}},
                     event_trigger=FlowEventTriggerSpec(events=lambda c: [f"demo:{c.get('kind') or 'started'}"], max_hops=2, accept=accept)),
    ]


PLAIN = {"type": "trigger.manual", "config": {}}


def nodes_for(type_: str, config: dict[str, Any], trigger: Optional[dict[str, Any]] = None) -> list[dict[str, Any]]:
    return [
        {"id": "trigger", **(trigger or PLAIN)},
        {"id": "step", "type": type_, "config": config},
        {"id": "ok", "type": "control.end", "config": {"output": {"port": "out", "got": "{{ steps.step.output }}"}}},
        {"id": "late", "type": "control.end", "config": {"output": {"port": "timeout"}}},
        {"id": "gone", "type": "control.end", "config": {"output": {"port": "deleted"}}},
    ]


EDGES = [{"id": "e1", "from": "trigger", "to": "step", "port": "out"}, {"id": "e2", "from": "step", "to": "ok", "port": "out"},
         {"id": "e3", "from": "step", "to": "late", "port": "timeout"}, {"id": "e4", "from": "step", "to": "gone", "port": "deleted"}]


class World:
    def __init__(self, client: TestClient, cli: Any, flows: Any, seen: dict[str, list]) -> None:
        self.client, self.cli, self.flows, self.seen = client, cli, flows, seen

    def run(self, coro: Any) -> Any:
        return self.client.portal.call(lambda: coro)

    def sleep(self, seconds: float) -> None:
        self.run(asyncio.sleep(seconds))

    def until(self, read: Any, seconds: float = 8) -> Any:
        import time

        end = time.time() + seconds
        while True:
            value = read()
            if value:
                return value
            assert time.time() < end, "timed out waiting"
            self.run(asyncio.sleep(0.02))

    def publish(self, name: str, nodes: list[dict[str, Any]], permissions: Optional[list[str]] = None, edges: Optional[list[dict[str, Any]]] = None) -> str:
        flow = self.run(self.flows.service.create(SYSTEM_CALLER, {"name": name, "definition": {"schema": 1, "permissions": permissions or [], "nodes": nodes, "edges": EDGES if edges is None else edges}}))
        assert [i for i in flow["issues"] if i["severity"] == "error"] == []
        self.run(self.flows.service.publish(SYSTEM_CALLER, flow["id"], {}))
        self.run(self.flows.service.set_enabled(SYSTEM_CALLER, flow["id"], True))
        return flow["id"]

    def runs(self, flow_id: str) -> list[dict[str, Any]]:
        return self.run(self.flows.service.runs(SYSTEM_CALLER, {"flow": flow_id, "size": 50}))["items"]

    def get(self, run_id: str) -> dict[str, Any]:
        return self.run(self.flows.service.run(SYSTEM_CALLER, run_id))

    def finished(self, run_id: str) -> dict[str, Any]:
        return self.until(lambda: (lambda r: r if r["status"] in ("completed", "failed", "cancelled", "timed_out") else None)(self.get(run_id)))

    def publish_event(self, type_: str, data: dict[str, Any], hops: Optional[int] = None) -> None:
        options = CliEventPublishOptions(hops=hops) if hops is not None else None
        self.run(self.cli.event_bus.publish(type_, data, None, options=options) if options else self.cli.event_bus.publish(type_, data))


class Plugin:
    """A fake plugin ``demo`` that shares flow steps."""

    def __init__(self, steps: list[FlowStepType]) -> None:
        self.prefix = "/api/v1/qcli/demo"
        self.router = APIRouter()
        self.flow_steps = {"plugin": "demo", "steps": steps}


@contextmanager
def start(order: tuple[str, ...] = ("demo", "flows")) -> Iterator[World]:
    cli = create_cli_server(CliServerOptions(allow_anonymous_admin=True))
    seen: dict[str, list] = {"accepted": []}
    demo = Plugin(demo_steps(seen))
    flows = CliFlowsBuilder().use_memory().set_console_dir(False).build()
    for name in order:
        cli.mount_plugin(demo if name == "demo" else flows)
    with TestClient(cli.app) as client:
        client.portal.call(flows.store.ready)
        yield World(client, cli, flows, seen)
        client.portal.call(flows.dispose)


ORDER_PARAMS = [("plugin first", ("demo", "flows")), ("flows first", ("flows", "demo"))]


@pytest.mark.parametrize("label,order", ORDER_PARAMS)
def test_a_step_that_parks_on_events_resolves_by_its_port_keeps_waiting_otherwise_and_leaves_no_row(label, order):
    with start(order) as w:
        flow_id = w.publish("holder", nodes_for("demo.hold", {"key": "k1"}))
        run_id = w.run(w.flows.service.start_run("holder", {}, SYSTEM_CALLER))["runId"]
        w.until(lambda: w.get(run_id)["status"] == "waiting")
        assert len(w.run(w.flows.store.event_waits_of_types(["demo:ping", "demo:gone"]))) == 2
        w.publish_event("demo:ping", {"key": "k1", "value": 1})
        w.publish_event("demo:ping", {"key": "other", "value": 5})
        w.run(asyncio.sleep(0.3))
        assert w.get(run_id)["status"] == "waiting"
        w.publish_event("demo:ping", {"key": "k1", "value": 2})
        run = w.finished(run_id)
        assert run["status"] == "completed"
        assert run["output"]["port"] == "out" and run["output"]["got"]["value"] == 2 and run["output"]["got"]["flow"] == "holder"
        w.until(lambda: len(w.run(w.flows.store.event_waits_of_types(["demo:ping", "demo:gone"]))) == 0)
        assert len(w.runs(flow_id)) == 1


@pytest.mark.parametrize("label,order", ORDER_PARAMS)
def test_a_second_event_type_of_the_same_wait_leaves_by_another_port_and_a_wait_that_passes_its_time_leaves_by_timeout(label, order):
    with start(order) as w:
        w.publish("holder", nodes_for("demo.hold", {"key": "k2"}))
        a = w.run(w.flows.service.start_run("holder", {}, SYSTEM_CALLER))["runId"]
        w.until(lambda: w.get(a)["status"] == "waiting")
        w.publish_event("demo:gone", {"key": "k2"})
        assert w.finished(a)["output"]["port"] == "deleted"
        w.publish("short", nodes_for("demo.hold", {"key": "k3", "timeout": "1s"}))
        b = w.run(w.flows.service.start_run("short", {}, SYSTEM_CALLER))["runId"]
        assert w.finished(b)["output"]["port"] == "timeout"


@pytest.mark.parametrize("label,order", ORDER_PARAMS)
def test_a_trigger_type_of_a_plugin_starts_a_run_with_the_input_accept_gave_only_for_events_it_takes_and_drops_an_event_as_deep_as_max_hops(label, order):
    with start(order) as w:
        flow_id = w.publish("starter", nodes_for("control.set", {"values": {}}, {"type": "trigger.demo", "config": {"kind": "started"}})[:3], edges=EDGES[:2])
        w.until(lambda: len(w.flows.triggers.index.match("demo:started")) > 0)
        w.publish_event("demo:started", {"ok": False, "x": 0})
        w.publish_event("demo:started", {"ok": True, "x": 7})
        w.publish_event("demo:other", {"ok": True, "x": 8})
        w.publish_event("demo:started", {"ok": True, "x": 9}, hops=2)
        w.until(lambda: len(w.runs(flow_id)) >= 1)
        w.run(asyncio.sleep(0.3))
        runs = w.runs(flow_id)
        assert len(runs) == 1
        assert w.get(runs[0]["id"])["input"] == {"x": 7, "kind": "started"}
        assert [a["type"] for a in w.seen["accepted"]] == ["demo:started", "demo:started"]
        assert w.run(w.flows.service.get(SYSTEM_CALLER, flow_id))["trigger"]["type"] == "trigger.demo"


class FakeTasks:
    """The part of the service ``tasks`` flows registers with."""

    def __init__(self, registered: list[Any]) -> None:
        outer = registered

        class MyWork:
            def register(self, provider: Any) -> Any:
                outer.append(provider)
                return lambda: outer.remove(provider)

        self.my_work = MyWork()


class TasksPlugin:
    def __init__(self, registered: list[Any]) -> None:
        self.prefix = "/api/v1/qcli/tasks-fake"
        self.router = APIRouter()
        self.shared = [("tasks", FakeTasks(registered))]


@pytest.mark.parametrize("label,order", [("tasks first", ("tasks", "flows")), ("flows first", ("flows", "tasks"))])
def test_my_work_provider_is_registered_once_in_either_mounting_order(label, order):
    cli = create_cli_server(CliServerOptions(allow_anonymous_admin=True))
    registered: list[Any] = []
    flows = CliFlowsBuilder().use_memory().set_console_dir(False).build()
    for name in order:
        cli.mount_plugin(TasksPlugin(registered) if name == "tasks" else flows)
    with TestClient(cli.app) as client:
        client.portal.call(flows.store.ready)
        assert len(registered) == 1
        assert registered[0].source == "flows" and registered[0].kinds == ["approval"]
        assert registered[0].invalidate_on == ["flow:task-created", "flow:task-completed", "flow:task-cancelled", "flow:task-expired", "flow:task-claimed"]
        client.portal.call(flows.dispose)
        assert registered == []


def test_nothing_is_registered_without_a_tasks_service():
    cli = create_cli_server(CliServerOptions(allow_anonymous_admin=True))
    flows = CliFlowsBuilder().use_memory().set_console_dir(False).build()
    cli.mount_plugin(flows)
    with TestClient(cli.app) as client:
        client.portal.call(flows.store.ready)
        assert not any(s["group"] == "Tasks" for s in flows.service.step_catalog(SYSTEM_CALLER))
        client.portal.call(flows.dispose)
