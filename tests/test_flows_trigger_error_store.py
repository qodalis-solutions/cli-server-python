"""The last trigger error is kept with the flow (a nullable JSON column ``LastTriggerErrorJson``), not in memory: it survives a restart, every copy sees it, and a
write never counts as an edit (no ``updatedAt``, no draft revision, the published version untouched, no audit entry) (Node: flows-trigger-error-store.test.ts)."""

from __future__ import annotations

import asyncio
import sqlite3
from contextlib import contextmanager
from typing import Any, Iterator

import pytest
from fastapi.testclient import TestClient

from qodalis_server import QdServerOptions, create_qd_server
from qodalis_server_flows import SYSTEM_CALLER, QdFlowsBuilder
from qodalis_server_flows.memory_store import MemoryFlowsStore
from qodalis_server_flows.sql_store import SqlFlowsStore
from qodalis_server_flows.store import PageRequest
from qodalis_server_abstractions import FlowEventTriggerSpec, FlowStepType

from .tasks_api_helpers import _memoize_distributions
from .tasks_helpers import close_db, sqlite_adapter
from .test_flows_plugin_extension import Plugin, World

_memoize_distributions()


def trigger_step() -> FlowStepType:
    def accept(event: Any, config: dict[str, Any], flow: dict[str, Any]) -> Any:
        return {"refused": {"code": "forbidden", "message": "the flow is not granted demo:use"}} if config.get("refuse") is True else {"input": {}}

    return FlowStepType(type="trigger.demo", title="Demo", group="trigger", ports=["out"], config_schema={"type": "object", "properties": {"refuse": {"type": "boolean"}}},
                        event_trigger=FlowEventTriggerSpec(events=lambda c: ["demo:changed"], accept=accept))


class Rig:
    def __init__(self, world: World, audit: list[str]) -> None:
        self.w, self.audit = world, audit

    def get(self, flow_id: str) -> dict[str, Any]:
        return self.w.run(self.w.flows.service.get(SYSTEM_CALLER, flow_id))


@contextmanager
def started(store: Any) -> Iterator[Rig]:
    """A server with the flows plugin on ``store``; a second one on the same store is "another copy" or "after a restart"."""
    cli = create_qd_server(QdServerOptions(allow_anonymous_admin=True))
    audit: list[str] = []

    async def record(entry: dict[str, Any]) -> None:
        audit.append(str(entry.get("event") or entry.get("action") or entry))

    flows = QdFlowsBuilder().use_store(store).set_console_dir(False).set_audit(record).build()
    cli.mount_plugin(Plugin([trigger_step()]))
    cli.mount_plugin(flows)
    with TestClient(cli.app) as client:
        client.portal.call(flows.store.ready)
        yield Rig(World(client, cli, flows, {}), audit)
        client.portal.call(flows.dispose)


@contextmanager
def store_of(kind: str) -> Iterator[Any]:
    if kind == "memory":
        yield MemoryFlowsStore()
        return
    db = sqlite3.connect(":memory:", check_same_thread=False)
    try:
        yield SqlFlowsStore(sqlite_adapter(db))
    finally:
        asyncio.run(close_db(db))


def publish_refusing(r: Rig, name: str = "refuser") -> str:
    flow = r.w.run(r.w.flows.service.create(SYSTEM_CALLER, {"name": name, "definition": {"schema": 1, "nodes": [
        {"id": "trigger", "type": "trigger.demo", "config": {"refuse": True}}, {"id": "finish", "type": "control.end", "config": {}}],
        "edges": [{"id": "e1", "from": "trigger", "to": "finish", "port": "out"}]}}))
    r.w.run(r.w.flows.service.publish(SYSTEM_CALLER, flow["id"], {}))
    r.w.run(r.w.flows.service.set_enabled(SYSTEM_CALLER, flow["id"], True))
    return flow["id"]


@pytest.mark.parametrize("kind", ["memory", "sql"])
def test_store_contract_written_once_a_minute_judged_against_the_stored_at_cleared_and_a_write_is_no_edit(kind):
    with store_of(kind) as store, started(store) as r:
        run = r.w.run
        flow_id = publish_refusing(r)
        before = run(store.get_flow(flow_id))
        assert not before.get("lastTriggerError")
        t0 = "2026-12-28T10:00:00.000Z"
        assert run(store.record_trigger_error(flow_id, {"message": "one", "code": "forbidden", "at": t0}, 60_000)) is True
        # within the minute: nothing is written, whatever the message
        assert run(store.record_trigger_error(flow_id, {"message": "two", "code": "not_member", "at": "2026-12-28T10:00:30.000Z"}, 60_000)) is False
        assert run(store.get_flow(flow_id))["lastTriggerError"] == {"message": "one", "code": "forbidden", "at": t0}
        # a minute later: written again
        assert run(store.record_trigger_error(flow_id, {"message": "two", "at": "2026-12-28T10:01:00.000Z"}, 60_000)) is True
        after = run(store.get_flow(flow_id))
        assert after["lastTriggerError"] == {"message": "two", "at": "2026-12-28T10:01:00.000Z"}
        # no edit: the stamp, the revision, the published version and the draft are as they were
        for key in ("updatedAt", "updatedBy", "draftRevision", "publishedVersion", "hasDraftChanges", "draft"):
            assert after[key] == before[key], key
        assert run(store.record_trigger_error("nope", {"message": "x", "at": t0}, 60_000)) is False
        # lists carry it
        assert run(store.list_flows(paging=PageRequest.of(1, 20)))["items"][0]["lastTriggerError"]["message"] == "two"
        assert run(store.list_trigger_flows())[0]["hasTriggerError"] is True
        # a draft save keeps it
        view = r.get(flow_id)
        run(r.w.flows.service.save_draft(SYSTEM_CALLER, flow_id, {"title": "Renamed", "expectedRevision": view["draftRevision"]}))
        assert run(store.get_flow(flow_id))["lastTriggerError"]["message"] == "two"
        # clear: one once, none when there was none
        assert run(store.clear_trigger_error([flow_id])) == 1
        assert run(store.clear_trigger_error([flow_id])) == 0
        assert run(store.clear_trigger_error([])) == 0
        assert not run(store.get_flow(flow_id)).get("lastTriggerError")
        assert run(store.list_trigger_flows())[0]["hasTriggerError"] is False
        assert [e for e in r.audit if "trigger" in e] == []


@pytest.mark.parametrize("kind", ["memory", "sql"])
def test_it_survives_a_restart_of_the_service_on_the_same_store_and_a_second_service_does_not_write_within_the_minute(kind):
    with store_of(kind) as store:
        writes = {"n": 0}
        real = store.record_trigger_error

        async def counted(*args: Any, **kwargs: Any) -> bool:
            written = await real(*args, **kwargs)
            if written:
                writes["n"] += 1
            return written

        store.record_trigger_error = counted
        with started(store) as a:
            flow_id = publish_refusing(a)
            a.w.until(lambda: len(a.w.flows.triggers.index.match("demo:changed")) == 1)
            a.w.publish_event("demo:changed", {})
            first = a.w.until(lambda: a.get(flow_id).get("lastTriggerError"))
            assert first["code"] == "forbidden" and first["message"] == "the flow is not granted demo:use"
        with started(store) as b:
            assert b.get(flow_id)["lastTriggerError"] == first
            row = next(f for f in b.w.run(b.w.flows.service.list(SYSTEM_CALLER, {}))["items"] if f["name"] == "refuser")
            assert row["lastTriggerError"] == first
            b.w.until(lambda: len(b.w.flows.triggers.index.match("demo:changed")) == 1)
            written = writes["n"]
            b.w.publish_event("demo:changed", {})
            b.w.sleep(0.5)
            b.w.run(b.w.flows.triggers.flush())
            assert writes["n"] == written
            assert b.get(flow_id)["lastTriggerError"] == first


@pytest.mark.parametrize("kind", ["memory", "sql"])
def test_publish_clears_it_and_so_does_a_run_the_trigger_starts(kind):
    from datetime import datetime, timezone

    with store_of(kind) as store, started(store) as a:
        flow_id = publish_refusing(a)
        a.w.client.portal.call(a.w.flows.triggers.sync)
        a.w.publish_event("demo:changed", {})
        a.w.until(lambda: a.get(flow_id).get("lastTriggerError"))
        # the draft changes to accept; publishing clears it
        view = a.get(flow_id)
        nodes = [{**n, "config": {}} if n["id"] == "trigger" else n for n in view["definition"]["nodes"]]
        a.w.run(a.w.flows.service.save_draft(SYSTEM_CALLER, flow_id, {"definition": {**view["definition"], "nodes": nodes}, "expectedRevision": view["draftRevision"]}))
        a.w.run(a.w.flows.service.publish(SYSTEM_CALLER, flow_id, {}))
        assert "lastTriggerError" not in a.get(flow_id)
        # an error stored (by another copy) is cleared by this copy's started run
        a.w.run(store.record_trigger_error(flow_id, {"message": "stale", "code": "error", "at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"}, 60_000))
        a.w.client.portal.call(a.w.flows.triggers.sync)
        a.w.publish_event("demo:changed", {})
        a.w.until(lambda: "lastTriggerError" not in a.get(flow_id))
        assert not a.w.run(store.list_flows(paging=PageRequest.of(1, 20)))["items"][0].get("lastTriggerError")
