"""Memberships of kind ``flow`` whose flow was deleted while the tasks plugin was not listening are pruned (spec 19.2): once after start-up, as soon as the
flows plugin is ready, and by the daily cleanup.  A membership is removed only when flows answered successfully and did not return its id."""

from __future__ import annotations

import asyncio
import logging
from typing import Any, Optional

import pytest

from qodalis_server_tasks import QdTasksBuilder

from .tasks_helpers import seed

PERMS = {"can": lambda _p: True}


class FakeFlows:
    """The part of the shared service ``flows`` the prune uses."""

    def __init__(self, existing: dict[str, str], *, fail: bool = False, ready: Optional[asyncio.Event] = None, ready_error: Optional[Exception] = None, partial: bool = False) -> None:
        self.existing, self.fail, self._ready, self.ready_error, self.partial = existing, fail, ready, ready_error, partial
        self.calls: list[list[str]] = []
        self.ended: list[str] = []

    async def when_ready(self) -> None:
        if self.ready_error:
            raise self.ready_error
        if self._ready is not None:
            await self._ready.wait()

    async def flow_names(self, ids: list[str]) -> dict[str, str]:
        self.calls.append(list(ids))
        if self.fail or (self.partial and len(self.calls) == 2):
            raise RuntimeError("the lookup failed")
        return {i: self.existing[i] for i in ids if i in self.existing}

    async def fail_event_waits(self, flow_id: str, step_type: str, error: dict, filter: Any = None) -> int:
        self.ended.append(flow_id)
        return 0


class Logs(logging.Handler):
    def __init__(self) -> None:
        super().__init__()
        self.lines: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.lines.append(record.getMessage())


async def plugin_with(members: list[tuple[str, str]], flows: Any, keys: tuple[str, ...] = ("AA",)) -> tuple[Any, Logs, list[str]]:
    """A tasks plugin on a memory store, one project per key with the given flow members; ``flows`` is what the service reads as the flows plugin."""
    logger = logging.getLogger(f"stale-{id(members)}")
    logger.setLevel(logging.DEBUG)
    logs = Logs()
    logger.addHandler(logs)
    builder = QdTasksBuilder().use_memory().background(False).set_console_dir(False)
    plugin = builder.build()
    plugin.service.logger = logger
    plugin._impl.flows = lambda: flows
    await plugin.ready()
    project_ids = []
    for key in keys:
        s = await seed(plugin.service.store, {"key": key}, [{"kind": "user", "subjectId": "u1", "role": "admin"}, *[{"kind": "flow", "subjectId": f, "role": r} for f, r in members]])
        project_ids.append(s.project["id"])
    return plugin, logs, project_ids


async def flow_members(plugin: Any) -> list[str]:
    return await plugin.service.store.flow_member_ids()


async def test_a_membership_of_a_missing_flow_is_pruned_by_the_cleanup_one_that_exists_stays_and_one_line_per_project_is_logged():
    flows = FakeFlows({"f-live": "live"})
    plugin, logs, _ = await plugin_with([("f-live", "member"), ("f-gone", "member"), ("f-gone2", "viewer")], flows, ("AA", "BB"))
    await plugin.cleanup()
    assert await flow_members(plugin) == ["f-live"]
    mine = [line for line in logs.lines if "stale flow" in line]
    assert len(mine) == 2 and all("2" in line for line in mine) and any("AA" in line for line in mine) and any("BB" in line for line in mine)
    # idempotent: a second cleanup (another copy) finds nothing
    await plugin.cleanup()
    assert await flow_members(plugin) == ["f-live"]


async def test_the_lookup_is_asked_in_pages_of_200_ids():
    ids = [f"f-{n:04d}" for n in range(450)]
    flows = FakeFlows({i: i for i in ids})
    plugin, _logs, _ = await plugin_with([(i, "member") for i in ids], flows)
    await plugin.cleanup()
    assert [len(c) for c in flows.calls] == [200, 200, 50]
    assert len(await flow_members(plugin)) == 450


async def test_a_membership_is_pruned_at_start_as_soon_as_flows_is_ready():
    ready = asyncio.Event()
    flows = FakeFlows({"f-live": "live"}, ready=ready)
    plugin, _logs, _ = await plugin_with([("f-live", "member"), ("f-gone", "member")], flows)
    await plugin.start()
    await asyncio.sleep(0.05)
    assert flows.calls == [] and await flow_members(plugin) == ["f-gone", "f-live"], "nothing is asked before flows is ready"
    ready.set()
    for _ in range(100):
        if await flow_members(plugin) == ["f-live"]:
            break
        await asyncio.sleep(0.02)
    assert await flow_members(plugin) == ["f-live"]
    assert flows.ended == ["f-gone"]
    await plugin.dispose()


async def test_nothing_is_pruned_when_flows_is_absent():
    plugin, logs, _ = await plugin_with([("f-gone", "member")], None)
    await plugin.cleanup()
    assert await flow_members(plugin) == ["f-gone"]
    assert any("flows" in line for line in logs.lines)


async def test_nothing_is_pruned_when_readiness_times_out():
    flows = FakeFlows({}, ready=asyncio.Event())
    plugin, logs, _ = await plugin_with([("f-gone", "member")], flows)
    plugin.service.prune_ready_seconds = 0.05
    await plugin.cleanup()
    assert flows.calls == [] and await flow_members(plugin) == ["f-gone"]
    assert any("not ready" in line for line in logs.lines)


@pytest.mark.parametrize("kind", ["lookup", "partial", "store-failed"])
async def test_nothing_is_pruned_when_the_lookup_throws_or_is_partial_or_the_flows_store_failed_to_open(kind):
    flows = FakeFlows({}, fail=kind == "lookup", partial=kind == "partial", ready_error=RuntimeError("the flows store did not open") if kind == "store-failed" else None)
    members = [(f"f-{n:04d}", "member") for n in range(450)] if kind == "partial" else [("f-gone", "member")]
    plugin, logs, _ = await plugin_with(members, flows)
    before = await flow_members(plugin)
    await plugin.cleanup()
    assert await flow_members(plugin) == before
    assert logs.lines, "the failure is logged; the next cleanup tries again"


async def test_two_copies_pruning_at_once_remove_the_membership_once():
    flows = FakeFlows({})
    plugin, _logs, _ = await plugin_with([("f-gone", "member")], flows)
    await asyncio.gather(plugin.cleanup(), plugin.cleanup(), plugin.cleanup())
    assert await flow_members(plugin) == []


async def test_a_flows_store_that_is_ready_and_has_no_such_flow_loses_the_membership():
    plugin, _logs, _ = await plugin_with([("f-gone", "member")], FakeFlows({}))
    await plugin.cleanup()
    assert await flow_members(plugin) == []
