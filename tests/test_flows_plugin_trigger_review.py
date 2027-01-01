"""The review of the plugin extension points of flows (spec 19.1), with a fake plugin ``demo``: a trigger whose ``accept`` raises never fails the batch or
takes other flows' starts with it (H3); the synchronous ``matches`` runs before a flow is counted or admitted (M4); flows with a plugin trigger are listed in
``GET /events/subscribers``; the trigger's last error is shown on the flow; a step whose ``resolve_wait`` raises keeps its row and is delivered again;
``fail_event_waits`` ends the parked waits of a step type (Node: flows-plugin-trigger-review.test.ts)."""

from __future__ import annotations

import pytest
import asyncio
from contextlib import contextmanager
from datetime import timedelta, timezone
from typing import Any, Iterator, Optional

from fastapi import APIRouter
from fastapi.testclient import TestClient

from qodalis_server import QdServerOptions, create_qd_server
from qodalis_server_flows import SYSTEM_CALLER, QdFlowsBuilder
from qodalis_server_abstractions import FlowEventTriggerSpec, FlowEventWaitSpec, FlowStepType, FlowStepWait

from .tasks_api_helpers import _memoize_distributions
from .test_flows_plugin_extension import Plugin, World

_memoize_distributions()


def demo_steps(seen: dict[str, Any]) -> list[FlowStepType]:
    def accept(event: Any, config: dict[str, Any], flow: dict[str, Any]) -> Any:
        seen["accepted"].append({"flow": flow["name"], "type": event.type})
        if config.get("boom") is True:
            raise RuntimeError("requires tasks:use")
        if config.get("refuse"):
            return {"refused": {"code": str(config["refuse"]), "message": f"refused: {config['refuse']}"}}
        return {"input": {"project": event.data.get("project")}}

    def matches(event: Any, config: dict[str, Any], flow: dict[str, Any]) -> bool:
        return str(event.data.get("project")) == str(config.get("project"))

    schema = {"type": "object", "properties": {"project": {"type": "string"}, "boom": {"type": "boolean"}, "refuse": {"type": "string"}}}
    trigger = FlowStepType(type="trigger.demo", title="Demo event", group="trigger", ports=["out"], config_schema=schema,
                           event_trigger=FlowEventTriggerSpec(events=lambda c: ["demo:changed"], matches=matches, accept=accept))
    loose = FlowStepType(type="trigger.loose", title="Loose", group="trigger", ports=["out"], config_schema=schema,
                         event_trigger=FlowEventTriggerSpec(events=lambda c: ["demo:changed"], accept=accept))

    async def hold(ctx: Any) -> Any:
        until = (ctx.now() + timedelta(seconds=60)).astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"
        await ctx.events.wait([FlowEventWaitSpec("demo:ping", {"data.key": str(ctx.config["key"])})], until=until, data={"key": ctx.config["key"]})
        return FlowStepWait(until=until, signal=True, note={"event": "demo:ping", "match": {"key": ctx.config["key"]}})

    def resolve(event: Any, wait: Any) -> Any:
        seen["resolved"] += 1
        if seen["boom"]:
            raise RuntimeError("the store is down")
        return {"port": "out", "output": {"done": True}}

    # A trigger on an event whose audience is a permission (flow:published needs flows:read)
    perm = FlowStepType(type="trigger.perm", title="Perm", group="trigger", ports=["out"], config_schema=schema,
                        event_trigger=FlowEventTriggerSpec(events=lambda c: ["flow:published"], matches=lambda e, c, f: True, accept=accept))
    return [trigger, loose, perm, FlowStepType(type="demo.hold", title="Hold", group="Demo", ports=["out"], parks_on_events=True, execute=hold, resolve_wait=resolve,
                                          config_schema={"type": "object", "properties": {"key": {"type": "string"}}, "required": ["key"]})]


@contextmanager
def start(settings: Optional[dict[str, Any]] = None, clock: Any = None, retry_delay_ms: Optional[int] = None) -> Iterator[World]:
    cli = create_qd_server(QdServerOptions(allow_anonymous_admin=True))
    if retry_delay_ms is not None:
        # The transport redelivers a failed event after 5 s, then 30 s: a test about the redelivery asks for a short wait instead of sitting through them
        from qodalis_server.events.memory_transport import MemoryEventTransport

        cli.event_bus.use_transport(MemoryEventTransport(retry_delay=lambda _attempt: retry_delay_ms))
    seen: dict[str, Any] = {"accepted": [], "resolved": 0, "boom": False}
    builder = QdFlowsBuilder().use_memory().set_console_dir(False)
    if settings:
        builder.set_settings(lambda: settings)
    if clock is not None:
        builder.set_clock(clock)
    from types import SimpleNamespace

    catalog = SimpleNamespace(find=lambda t: SimpleNamespace(type=t, source="flows", audience={"permission": "flows:read"}) if t == "flow:published" else None)
    builder.set_event_catalog(lambda: catalog)
    flows = builder.build()
    cli.mount_plugin(Plugin(demo_steps(seen)))
    cli.mount_plugin(flows)
    with TestClient(cli.app) as client:
        client.portal.call(flows.store.ready)
        yield World(client, cli, flows, seen)
        client.portal.call(flows.dispose)


def publish(w: World, name: str, trigger: dict[str, Any], limits: Optional[dict[str, Any]] = None) -> str:
    definition: dict[str, Any] = {"schema": 1, "nodes": [{"id": "trigger", **trigger}, {"id": "noop", "type": "control.set", "config": {"values": {}}}, {"id": "finish", "type": "control.end", "config": {}}],
                                  "edges": [{"id": "e1", "from": "trigger", "to": "noop", "port": "out"}, {"id": "e2", "from": "noop", "to": "finish", "port": "out"}]}
    if limits:
        definition["limits"] = limits
    flow = w.run(w.flows.service.create(SYSTEM_CALLER, {"name": name, "definition": definition}))
    assert [i for i in flow["issues"] if i["severity"] == "error"] == []
    w.run(w.flows.service.publish(SYSTEM_CALLER, flow["id"], {}))
    w.run(w.flows.service.set_enabled(SYSTEM_CALLER, flow["id"], True))
    return flow["id"]


def test_h3_a_trigger_whose_accept_raises_starts_nothing_is_shown_on_the_flow_and_never_fails_the_batch():
    with start() as w:
        bad = publish(w, "bad", {"type": "trigger.demo", "config": {"project": "P", "boom": True}})
        other = publish(w, "other", {"type": "trigger.event", "config": {"event": "demo:changed"}})
        w.until(lambda: len(w.flows.triggers.index.match("demo:changed")) == 2)
        w.publish_event("demo:changed", {"project": "P"})
        w.until(lambda: len(w.runs(other)) == 1)
        w.run(asyncio.sleep(0.6))
        assert len(w.runs(bad)) == 0 and len(w.runs(other)) == 1
        assert len([a for a in w.seen["accepted"] if a["flow"] == "bad"]) == 1
        view = w.run(w.flows.service.get(SYSTEM_CALLER, bad))
        assert "requires tasks:use" in view["lastTriggerError"]["message"] and isinstance(view["lastTriggerError"]["at"], str)
        assert "lastTriggerError" not in w.run(w.flows.service.get(SYSTEM_CALLER, other))


def test_m4_events_of_another_project_never_use_the_slots_of_an_overlap_skip_flow():
    with start() as w:
        filtered = publish(w, "filtered", {"type": "trigger.demo", "config": {"project": "P"}}, {"overlap": "skip", "maxConcurrentRuns": 1, "maxQueued": 1})
        w.until(lambda: len(w.flows.triggers.index.match("demo:changed")) == 1)
        before = w.flows.triggers.dropped
        for n in range(1, 6):
            w.publish_event("demo:changed", {"project": f"OTHER{n}"})
        w.publish_event("demo:changed", {"project": "P"})
        w.until(lambda: len(w.runs(filtered)) == 1)
        assert w.flows.triggers.dropped == before
        # the events of other projects were never offered to accept
        assert len([a for a in w.seen["accepted"] if a["flow"] == "filtered"]) == 1


def test_a_trigger_type_without_a_prefilter_counts_every_event():
    with start() as w:
        loose = publish(w, "loose", {"type": "trigger.loose", "config": {"project": "P"}}, {"overlap": "skip", "maxConcurrentRuns": 1, "maxQueued": 1})
        w.until(lambda: len(w.flows.triggers.index.match("demo:changed")) == 1)
        for n in range(1, 4):
            w.publish_event("demo:changed", {"project": f"OTHER{n}"})
        w.until(lambda: len(w.seen["accepted"]) >= 1)
        assert len(w.runs(loose)) >= 1


def test_events_subscribers_lists_the_flows_with_a_plugin_trigger_like_the_event_triggers():
    with start() as w:
        flow_id = publish(w, "watch", {"type": "trigger.demo", "config": {"project": "P"}})
        w.until(lambda: len(w.flows.triggers.index.plugin_triggers()) == 1)
        res = w.client.get("/api/v1/qd/events/subscribers")
        assert res.status_code == 200, res.text
        body = res.json()
        items = body["items"] if isinstance(body, dict) else body
        assert any(i["kind"] == "flow" and i["pattern"] == "demo:changed" and i.get("id") == flow_id and i.get("title") == "watch" for i in items), items


def _parked(w: World, name: str, key: str) -> tuple[str, str]:
    flow = w.run(w.flows.service.create(SYSTEM_CALLER, {"name": f"{name}-hold", "definition": {"schema": 1, "nodes": [
        {"id": "trigger", "type": "trigger.manual", "config": {}}, {"id": "hold", "type": "demo.hold", "config": {"key": key}}, {"id": "finish", "type": "control.end", "config": {}}],
        "edges": [{"id": "e1", "from": "trigger", "to": "hold", "port": "out"}, {"id": "e2", "from": "hold", "to": "finish", "port": "out"}]}}))
    w.run(w.flows.service.publish(SYSTEM_CALLER, flow["id"], {}))
    w.run(w.flows.service.set_enabled(SYSTEM_CALLER, flow["id"], True))
    run_id = w.run(w.flows.service.start_run(flow["id"], {}, SYSTEM_CALLER))["runId"]
    w.until(lambda: w.get(run_id)["status"] == "waiting")
    return flow["id"], run_id


def test_a_resolve_wait_that_raises_keeps_the_row_and_the_event_is_delivered_again():
    with start(retry_delay_ms=50) as w:
        _flow_id, run_id = _parked(w, "throws", "k1")
        w.seen["boom"] = True
        w.publish_event("demo:ping", {"key": "k1"})
        w.until(lambda: w.seen["resolved"] >= 2, seconds=30)
        assert w.get(run_id)["status"] == "waiting"
        assert len(w.run(w.flows.store.event_waits_of_types(["demo:ping"]))) == 1
        w.seen["boom"] = False
        w.until(lambda: w.get(run_id)["status"] == "completed", seconds=30)
        w.until(lambda: len(w.run(w.flows.store.event_waits_of_types(["demo:ping"]))) == 0)


def test_fail_event_waits_fails_the_parked_step_with_the_error_and_drops_its_rows_and_a_filter_keeps_the_others():
    with start() as w:
        a_flow, a_run = _parked(w, "a", "ka")
        b_flow, b_run = _parked(w, "b", "kb")
        ended = w.run(w.flows.service.fail_event_waits(a_flow, "demo.hold", {"code": "forbidden", "message": "lost it"}, lambda wait: True))
        assert ended == 1
        run = w.until(lambda: (lambda r: r if r["status"] == "failed" else None)(w.get(a_run)))
        assert run["error"]["code"] == "forbidden" and run["error"]["message"] == "lost it"
        assert w.get(b_run)["status"] == "waiting"
        assert len(w.run(w.flows.store.event_waits_of_types(["demo:ping"]))) == 1
        assert w.run(w.flows.service.fail_event_waits(b_flow, "demo.hold", {"code": "forbidden", "message": "x"}, lambda wait: False)) == 0


@pytest.mark.parametrize("shrinking", [True, False])
def test_fail_event_waits_ends_every_parked_wait_of_the_flow_in_pages_beyond_100(shrinking):
    """A flow runs at most 100 at once, so the 130 waiting runs are made by copying the stored rows of 100 real ones."""
    import copy
    import uuid

    from qodalis_server_flows.store import PageRequest

    with start({"maxParallelRuns": 20, "workerIntervalMs": 50}) as w:
        flow = w.run(w.flows.service.create(SYSTEM_CALLER, {"name": "many-hold", "definition": {"schema": 1, "limits": {"maxConcurrentRuns": 100, "overlap": "queue", "maxQueued": 1000}, "nodes": [
            {"id": "trigger", "type": "trigger.manual", "config": {}}, {"id": "hold", "type": "demo.hold", "config": {"key": "k"}}, {"id": "finish", "type": "control.end", "config": {}}],
            "edges": [{"id": "e1", "from": "trigger", "to": "hold", "port": "out"}, {"id": "e2", "from": "hold", "to": "finish", "port": "out"}]}}))
        w.run(w.flows.service.publish(SYSTEM_CALLER, flow["id"], {}))
        w.run(w.flows.service.set_enabled(SYSTEM_CALLER, flow["id"], True))
        for _ in range(100):
            w.run(w.flows.service.start_run(flow["id"], {}, SYSTEM_CALLER))

        def waiting() -> int:
            return w.run(w.flows.store.list_runs(flow_id=flow["id"], status="waiting", paging=PageRequest.of(1, 1)))["total"]

        w.until(lambda: waiting() == 100, seconds=60)
        original = w.run(w.flows.store.list_runs(flow_id=flow["id"], status="waiting", paging=PageRequest.of(1, 30)))["items"]
        for row in original:
            run = copy.deepcopy(w.run(w.flows.store.get_run(row["id"])))
            run["id"] = str(uuid.uuid4())
            run["dedupKey"] = None
            assert w.run(w.flows.store.insert_run(run))
        assert waiting() == 130
        # As in a live server, a signalled run leaves `waiting` as soon as a worker takes it up: the set the pages walk shrinks while they are read
        original_signal = w.flows.service.signal

        async def signal_and_wake(run_id: str, node_id: str, visit: int, result: dict) -> bool:
            done = await original_signal(run_id, node_id, visit, result)
            if shrinking:
                w.flows.store._runs[run_id]["status"] = "running"
            return done

        w.flows.service.signal = signal_and_wake
        ended = w.run(w.flows.service.fail_event_waits(flow["id"], "demo.hold", {"code": "forbidden", "message": "lost it"}, lambda wait: True))
        assert ended == 130


# -- lastTriggerError records refusals the flow owner must fix: { message, at, code? } --------------------------------------------------------------------

def read_error(w: World, flow_id: str) -> Any:
    return w.until(lambda: w.run(w.flows.service.get(SYSTEM_CALLER, flow_id)).get("lastTriggerError"))


def test_each_cause_sets_the_last_trigger_error_with_its_code():
    with start() as w:
        boom = publish(w, "boom", {"type": "trigger.demo", "config": {"project": "P", "boom": True}})
        forbidden = publish(w, "forbidden", {"type": "trigger.demo", "config": {"project": "P", "refuse": "forbidden"}})
        member = publish(w, "member", {"type": "trigger.demo", "config": {"project": "P", "refuse": "not_member"}})
        perm = publish(w, "perm", {"type": "trigger.perm", "config": {}})
        w.until(lambda: len(w.flows.triggers.index.match("demo:changed")) == 3)
        w.publish_event("demo:changed", {"project": "P"})
        w.publish_event("flow:published", {"flowId": "x", "name": "x"})
        got = read_error(w, boom)
        assert got["code"] == "error" and "requires tasks:use" in got["message"] and got["at"]
        assert {k: read_error(w, forbidden)[k] for k in ("code", "message")} == {"code": "forbidden", "message": "refused: forbidden"}
        assert {k: read_error(w, member)[k] for k in ("code", "message")} == {"code": "not_member", "message": "refused: not_member"}
        assert {k: read_error(w, perm)[k] for k in ("code", "message")} == {"code": "forbidden", "message": "the flow is not granted flows:read"}


def test_it_is_shown_by_get_flows_and_get_flows_id():
    with start() as w:
        flow_id = publish(w, "shown", {"type": "trigger.demo", "config": {"project": "P", "refuse": "forbidden"}})
        w.until(lambda: len(w.flows.triggers.index.match("demo:changed")) == 1)
        w.publish_event("demo:changed", {"project": "P"})
        read_error(w, flow_id)
        one = w.client.get(f"/api/v1/qd/flows/{flow_id}")
        assert one.status_code == 200 and one.json()["lastTriggerError"]["code"] == "forbidden"
        listed = w.client.get("/api/v1/qd/flows").json()["items"]
        assert next(f for f in listed if f["name"] == "shown")["lastTriggerError"]["code"] == "forbidden"


def test_a_busy_stream_writes_once_a_minute_and_an_older_one_is_written_again():
    from datetime import datetime, timedelta, timezone

    now = {"t": datetime(2026, 12, 28, 10, tzinfo=timezone.utc)}
    with start(clock=lambda: now["t"]) as w:
        flow_id = publish(w, "busy", {"type": "trigger.demo", "config": {"project": "P", "refuse": "forbidden"}})
        w.until(lambda: len(w.flows.triggers.index.match("demo:changed")) == 1)
        w.publish_event("demo:changed", {"project": "P"})
        first = read_error(w, flow_id)["at"]
        for _ in range(5):
            now["t"] += timedelta(seconds=5)
            w.publish_event("demo:changed", {"project": "P"})
        w.sleep(0.5)
        w.run(w.flows.triggers.flush())
        assert w.run(w.flows.service.get(SYSTEM_CALLER, flow_id))["lastTriggerError"]["at"] == first
        now["t"] += timedelta(seconds=61)
        w.publish_event("demo:changed", {"project": "P"})
        w.until(lambda: w.run(w.flows.service.get(SYSTEM_CALLER, flow_id))["lastTriggerError"]["at"] != first)


def test_a_start_by_the_trigger_clears_it_and_so_does_publishing_a_new_version():
    with start() as w:
        flow_id = publish(w, "clears", {"type": "trigger.demo", "config": {"project": "P", "refuse": "forbidden"}})
        w.until(lambda: len(w.flows.triggers.index.match("demo:changed")) == 1)
        w.publish_event("demo:changed", {"project": "P"})
        read_error(w, flow_id)
        draft = w.run(w.flows.service.get(SYSTEM_CALLER, flow_id))
        nodes = [{**n, "config": {"project": "P"}} if n["id"] == "trigger" else n for n in draft["definition"]["nodes"]]
        w.run(w.flows.service.save_draft(SYSTEM_CALLER, flow_id, {"definition": {**draft["definition"], "nodes": nodes}, "expectedRevision": draft["draftRevision"]}))
        w.run(w.flows.service.publish(SYSTEM_CALLER, flow_id, {}))
        assert "lastTriggerError" not in w.run(w.flows.service.get(SYSTEM_CALLER, flow_id))
        # the trigger itself starts a run: a stored error of that flow goes
        w.until(lambda: len(w.flows.triggers.index.match("demo:changed")) == 1)
        from datetime import datetime, timezone

        w.run(w.flows.store.record_trigger_error(flow_id, {"message": "old", "code": "error", "at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"}, 60_000))
        w.client.portal.call(w.flows.triggers.sync)
        assert "lastTriggerError" in w.run(w.flows.service.get(SYSTEM_CALLER, flow_id))
        w.publish_event("demo:changed", {"project": "P"})
        w.until(lambda: "lastTriggerError" not in w.run(w.flows.service.get(SYSTEM_CALLER, flow_id)))
        assert len(w.runs(flow_id)) >= 1


def test_an_overlap_refusal_is_no_error():
    with start() as w:
        hold = w.run(w.flows.service.create(SYSTEM_CALLER, {"name": "overlap", "definition": {"schema": 1, "limits": {"overlap": "skip", "maxConcurrentRuns": 1}, "nodes": [
            {"id": "trigger", "type": "trigger.demo", "config": {"project": "P"}}, {"id": "hold", "type": "demo.hold", "config": {"key": "o"}}, {"id": "finish", "type": "control.end", "config": {}}],
            "edges": [{"id": "e1", "from": "trigger", "to": "hold", "port": "out"}, {"id": "e2", "from": "hold", "to": "finish", "port": "out"}]}}))
        w.run(w.flows.service.publish(SYSTEM_CALLER, hold["id"], {}))
        w.run(w.flows.service.set_enabled(SYSTEM_CALLER, hold["id"], True))
        w.until(lambda: len(w.flows.triggers.index.match("demo:changed")) == 1)
        w.publish_event("demo:changed", {"project": "P"})
        w.until(lambda: len(w.runs(hold["id"])) == 1)
        w.publish_event("demo:changed", {"project": "P"})
        w.sleep(0.6)
        assert w.flows.triggers.dropped > 0
        assert "lastTriggerError" not in w.run(w.flows.service.get(SYSTEM_CALLER, hold["id"]))


def test_accept_is_never_called_for_a_flow_lacking_the_event_permission_the_permission_check_comes_first():
    with start() as w:
        flow_id = publish(w, "perm-first", {"type": "trigger.perm", "config": {}})
        w.until(lambda: len(w.flows.triggers.index.match("flow:published")) == 1)
        w.publish_event("flow:published", {"flowId": "x", "name": "x"})
        read_error(w, flow_id)
        assert [a for a in w.seen["accepted"] if a["flow"] == "perm-first"] == []
