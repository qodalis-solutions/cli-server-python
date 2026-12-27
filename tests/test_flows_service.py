"""The flows service (contract sections 9, 10 and 11): definitions, publishing, code flows, runs, permissions, events and audit."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from .flows_helpers import ALL, RecordingBus, admin, command, simple, user
from qodalis_cli_flows.errors import FlowsError
from qodalis_cli_flows.memory_store import MemoryFlowsStore
from qodalis_cli_flows.service import SYSTEM_CALLER, FlowsService
from qodalis_cli_flows.steps.registry import FlowStepRegistry, register_built_in_steps
from qodalis_cli_server_abstractions import FlowStepType
from qodalis_cli_server_abstractions.events import CliEventAudience


class Permissions:
    def has(self, name: str) -> bool:
        return name in ("commands:execute", "http:request", "events:publish", "users:read")


class T:
    """One service on a memory store with a recording bus, audit list and a clock that ticks a second per read."""

    def __init__(self) -> None:
        self.store = MemoryFlowsStore()
        self.registry = FlowStepRegistry()
        register_built_in_steps(self.registry)
        self.bus = RecordingBus()
        self.audits: list[dict] = []
        self.tick = 0
        self.queued_count = 0

        async def audit(entry: dict) -> None:
            self.audits.append(entry)

        def clock() -> datetime:
            self.tick += 1
            return datetime(2026, 12, 24, 10, 0, 0, tzinfo=timezone.utc) + timedelta(seconds=self.tick)

        def queued() -> None:
            self.queued_count += 1

        self.service = FlowsService(self.store, self.registry, self.bus, Permissions(), audit=audit, clock=clock, on_run_queued=queued)
        self.flow: dict = {}

    @property
    def events(self) -> list[dict]:
        return self.bus.events


async def made(t: T | None = None, name: str = "orders", definition: dict | None = None) -> T:
    t = t or T()
    t.flow = await t.service.create(admin, {"name": name, "definition": definition or simple()})
    return t


async def published(t: T | None = None, name: str = "orders", definition: dict | None = None) -> T:
    t = await made(t, name, definition)
    await t.service.publish(admin, name)
    return t


async def fails(awaitable, status: int, code: str, field: str | None = None) -> FlowsError:
    with pytest.raises(FlowsError) as info:
        await awaitable
    err = info.value
    assert (err.status, err.code) == (status, code), f"expected {code}, got {err.code}"
    if field:
        assert err.field == field
    return err


# -- definitions ---------------------------------------------------------------------------------------------------------

async def test_create_refuses_a_taken_name_with_name_taken():
    t = await made()
    await fails(t.service.create(admin, {"name": "orders"}), 409, "name_taken", "name")


async def test_create_checks_the_name_title_and_definition():
    service = T().service
    await fails(service.create(admin, {"name": "Bad Name"}), 400, "invalid_field", "name")
    await fails(service.create(admin, {}), 400, "invalid_field", "name")
    await fails(service.create(admin, {"name": "steps"}), 400, "invalid_field", "name")
    await fails(service.create(admin, {"name": "ok", "title": 5}), 400, "invalid_field", "title")
    await fails(service.create(admin, {"name": "ok", "definition": {"nodes": []}}), 400, "invalid_field", "definition")


async def test_create_without_a_definition_makes_a_manual_trigger_alone_unpublished_and_disabled():
    flow = await T().service.create(admin, {"name": "plain"})
    assert {k: flow[k] for k in ("name", "title", "enabled", "publishedVersion", "hasDraftChanges", "origin", "draftRevision", "trigger")} == {
        "name": "plain", "title": "plain", "enabled": False, "publishedVersion": None, "hasDraftChanges": True, "origin": "ui", "draftRevision": 1, "trigger": {"type": "trigger.manual"}}
    assert [n["id"] for n in flow["definition"]["nodes"]] == ["trigger"]
    assert flow["definition"]["edges"] == []


async def test_get_finds_a_flow_by_id_and_by_name_and_carries_the_draft_its_revision_and_its_issues():
    t = T()
    flow = await t.service.create(admin, {"name": "broken", "definition": {"schema": 1, "nodes": [{"id": "trigger", "type": "trigger.manual", "config": {}}, {"id": "x", "type": "nope.nothing", "config": {}}], "edges": []}})
    by_id = await t.service.get(admin, flow["id"])
    by_name = await t.service.get(admin, "broken")
    assert by_name["id"] == by_id["id"]
    assert by_name["draftRevision"] == 1
    assert any(i["severity"] == "error" for i in by_name["issues"])
    await fails(t.service.get(admin, "missing"), 404, "not_found")


async def test_list_pages_filters_and_checks_its_parameters():
    t = T()
    await made(t, "alpha")
    await made(t, "beta")
    await t.service.create(admin, {"name": "gamma", "title": "Alpha report"})
    assert [f["name"] for f in (await t.service.list(admin, {"q": "alpha"}))["items"]] == ["alpha", "gamma"]
    assert [f["name"] for f in (await t.service.list(admin, {"page": "2", "size": "2"}))["items"]] == ["gamma"]
    assert (await t.service.list(admin, {"enabled": "true"}))["total"] == 0
    await fails(t.service.list(admin, {"size": "500"}), 400, "invalid_field", "size")
    await fails(t.service.list(admin, {"enabled": "maybe"}), 400, "invalid_field", "enabled")


async def test_save_draft_with_a_stale_expected_revision_answers_conflict_with_the_current_revision_and_keeps_the_newer_draft():
    t = await made()
    service, flow = t.service, t.flow
    saved = await service.save_draft(admin, flow["id"], {"title": "Newer", "expectedRevision": 1})
    assert saved["draftRevision"] == 2
    err = await fails(service.save_draft(admin, flow["id"], {"title": "Older", "definition": simple(variables={"x": 1}), "expectedRevision": 1}), 409, "conflict")
    assert err.details == {"draftRevision": 2}
    assert err.to_body()["draftRevision"] == 2 and err.to_body()["error"] == "conflict"
    read = await service.get(admin, flow["id"])
    assert (read["title"], read["draftRevision"]) == ("Newer", 2)
    assert "variables" not in read["definition"]
    await fails(service.save_draft(admin, flow["id"], {"title": "x"}), 400, "invalid_field", "expectedRevision")


async def test_save_draft_canonicalizes_the_definition_and_may_save_one_with_issues():
    t = await made()
    service, flow = t.service, t.flow
    messy = {"schema": 1, "nodes": [{"id": "set", "type": "control.set", "config": {"values": {}}, "policy": {"retries": 0}}, {"id": "trigger", "type": "trigger.manual", "config": {}}],
             "edges": [{"id": "zz", "from": "trigger", "to": "set", "port": "out"}]}
    saved = await service.save_draft(admin, flow["id"], {"definition": messy, "expectedRevision": 1})
    assert [n["id"] for n in saved["definition"]["nodes"]] == ["trigger", "set"]
    assert saved["definition"]["edges"][0]["id"] == "e1"
    assert "policy" not in saved["definition"]["nodes"][1]
    broken = await service.save_draft(admin, flow["id"], {"definition": {"schema": 1, "nodes": [{"id": "trigger", "type": "trigger.event", "config": {}}], "edges": []}, "expectedRevision": 2})
    assert any(i["severity"] == "error" for i in broken["issues"])
    assert broken["trigger"] == {"type": "trigger.event"}


async def test_has_draft_changes_follows_save_publish_and_save():
    t = await made()
    service, flow = t.service, t.flow
    assert flow["hasDraftChanges"] is True
    await service.publish(admin, flow["id"])
    assert (await service.get(admin, flow["id"]))["hasDraftChanges"] is False
    changed = await service.save_draft(admin, flow["id"], {"definition": simple(variables={"v": 1}), "expectedRevision": 1})
    assert changed["hasDraftChanges"] is True
    back = await service.save_draft(admin, flow["id"], {"definition": simple(), "expectedRevision": 2})
    assert back["hasDraftChanges"] is False
    # A title change alone is not a change of the definition; 1 and 1.0 are the same value
    assert (await service.save_draft(admin, flow["id"], {"title": "T", "expectedRevision": 3}))["hasDraftChanges"] is False
    same = simple()
    same["nodes"][1]["config"]["values"]["a"] = 1.0
    assert (await service.save_draft(admin, flow["id"], {"definition": same, "expectedRevision": 4}))["hasDraftChanges"] is False


async def test_the_trigger_columns_follow_the_published_version_else_the_draft():
    t = await made()
    service, flow = t.service, t.flow

    def event_flow(event: str) -> dict:
        return {"schema": 1, "nodes": [{"id": "trigger", "type": "trigger.event", "config": {"event": event}}, {"id": "done", "type": "control.end", "config": {}}],
                "edges": [{"id": "e1", "from": "trigger", "to": "done", "port": "out"}]}

    a = await service.save_draft(admin, flow["id"], {"definition": event_flow("a:b"), "expectedRevision": 1})
    assert a["trigger"] == {"type": "trigger.event", "event": "a:b"}
    await service.publish(admin, flow["id"])
    b = await service.save_draft(admin, flow["id"], {"definition": event_flow("c:d"), "expectedRevision": 2})
    assert b["trigger"] == {"type": "trigger.event", "event": "a:b"}
    await service.publish(admin, flow["id"])
    assert (await service.get(admin, flow["id"]))["trigger"] == {"type": "trigger.event", "event": "c:d"}
    schedule = await service.create(admin, {"name": "nightly", "definition": {"schema": 1, "nodes": [{"id": "trigger", "type": "trigger.schedule", "config": {"cron": "0 3 * * *", "timeZone": "Europe/Berlin"}}], "edges": []}})
    assert schedule["trigger"] == {"type": "trigger.schedule", "cron": "0 3 * * *", "timeZone": "Europe/Berlin"}


async def test_duplicate_makes_an_unpublished_disabled_ui_flow_with_the_same_draft_also_of_a_code_flow():
    t = await published()
    await t.store.set_flow_state(t.flow["id"], {"origin": "code", "originSource": "files", "originDetail": "a.flow.yaml", "enabled": True}, "2026-12-24T11:00:00.000Z")
    copy = await t.service.duplicate(admin, "orders", {"name": "orders-copy", "title": "Copy"})
    assert {k: copy[k] for k in ("name", "title", "origin", "originSource", "enabled", "publishedVersion", "hasDraftChanges", "draftRevision")} == {
        "name": "orders-copy", "title": "Copy", "origin": "ui", "originSource": None, "enabled": False, "publishedVersion": None, "hasDraftChanges": True, "draftRevision": 1}
    assert copy["definition"] == t.flow["definition"]
    assert copy["id"] != t.flow["id"]
    await fails(t.service.duplicate(admin, "orders", {"name": "orders-copy"}), 409, "name_taken", "name")
    await fails(t.service.duplicate(admin, "orders", {"name": "BAD"}), 400, "invalid_field", "name")
    await fails(t.service.duplicate(admin, "nope", {"name": "x"}), 404, "not_found")


async def test_validate_checks_the_draft_or_a_given_definition_and_writes_nothing():
    t = await made()
    assert await t.service.validate(admin, t.flow["id"]) == {"valid": True, "issues": []}
    result = await t.service.validate(admin, "orders", {"definition": {"schema": 1, "nodes": [{"id": "trigger", "type": "trigger.manual", "config": {}}, {"id": "x", "type": "nope.nothing", "config": {}}], "edges": []}})
    assert result["valid"] is False and result["issues"]
    assert (await t.store.get_flow(t.flow["id"]))["draftRevision"] == 1
    await fails(t.service.validate(admin, "orders", {"definition": 5}), 400, "invalid_field", "definition")


# -- publishing ----------------------------------------------------------------------------------------------------------

async def test_publish_refuses_an_invalid_definition_with_its_issues():
    t = T()
    await t.service.create(admin, {"name": "bad", "definition": {"schema": 1, "nodes": [{"id": "trigger", "type": "trigger.manual", "config": {}}, {"id": "x", "type": "nope.nothing", "config": {}}], "edges": []}})
    err = await fails(t.service.publish(admin, "bad"), 400, "invalid_definition")
    assert len(err.details["issues"]) > 0
    assert "issues" in err.to_body()


async def test_publish_answers_permission_escalation_when_the_publisher_lacks_a_granted_permission():
    t = await made(T(), "cmd", command())
    err = await fails(t.service.publish(user("flows:publish"), "cmd"), 403, "permission_escalation")
    assert err.details == {"permissions": ["commands:execute"]}
    assert "commands:execute" in err.message
    assert (await t.store.get_flow(t.flow["id"]))["publishedVersion"] is None
    assert await t.service.publish(user("flows:publish", "commands:execute"), "cmd") == {"version": 1, "issues": []}
    # The system (sources, jobs) may do everything
    await t.service.save_draft(admin, "cmd", {"definition": {**command(), "variables": {"v": 1}}, "expectedRevision": 1})
    assert await t.service.publish(SYSTEM_CALLER, "cmd") == {"version": 2, "issues": []}


async def test_publish_increments_the_version_and_keeps_older_versions_readable():
    t = await made()
    assert await t.service.publish(admin, "orders", {"note": "first"}) == {"version": 1, "issues": []}
    await t.service.save_draft(admin, "orders", {"definition": simple(variables={"v": 2}), "expectedRevision": 1})
    assert await t.service.publish(admin, "orders") == {"version": 2, "issues": []}
    listing = await t.service.versions(admin, "orders")
    assert [(v["version"], v["note"], v["publishedBy"]) for v in listing["items"]] == [(2, None, "alice"), (1, "first", "alice")]
    assert "variables" not in (await t.service.version(admin, "orders", 1))["definition"]
    assert (await t.service.version(admin, "orders", 2))["definition"]["variables"] == {"v": 2}
    got = await t.service.get(admin, "orders")
    assert (got["publishedVersion"], got["hasDraftChanges"]) == (2, False)
    await fails(t.service.version(admin, "orders", 9), 404, "not_found")
    await fails(t.service.version(admin, "orders", 1.5), 404, "not_found")


async def test_publishing_an_unchanged_draft_answers_nothing_to_publish():
    t = await published()
    await fails(t.service.publish(admin, "orders"), 400, "nothing_to_publish")
    await t.service.save_draft(admin, "orders", {"title": "only a title", "expectedRevision": 1})
    await fails(t.service.publish(admin, "orders"), 400, "nothing_to_publish")


async def test_restore_copies_a_version_into_the_draft_as_a_new_revision_keeping_the_published_version():
    t = await made()
    await t.service.publish(admin, "orders")
    await t.service.save_draft(admin, "orders", {"definition": simple(variables={"v": 2}), "expectedRevision": 1})
    await t.service.publish(admin, "orders")
    restored = await t.service.restore(admin, "orders", 1)
    assert "variables" not in restored["definition"]
    assert (restored["draftRevision"], restored["hasDraftChanges"], restored["publishedVersion"]) == (3, True, 2)
    await fails(t.service.restore(admin, "orders", 7), 404, "not_found")


async def test_enable_needs_a_published_version_disable_always_works():
    t = await made()
    await fails(t.service.set_enabled(admin, "orders", True), 400, "not_published")
    await t.service.publish(admin, "orders")
    assert (await t.service.set_enabled(admin, "orders", True))["enabled"] is True
    assert (await t.store.get_flow(t.flow["id"]))["enabled"] is True
    assert (await t.service.set_enabled(admin, "orders", False))["enabled"] is False
    assert (await t.store.get_flow(t.flow["id"]))["enabled"] is False


async def test_delete_answers_has_active_runs_and_with_force_cancels_them_and_deletes():
    t = await published()
    run = await t.service.start_run("orders", {}, admin)
    err = await fails(t.service.remove(admin, "orders"), 409, "has_active_runs")
    assert err.details == {"runs": 1}
    assert await t.store.get_flow(t.flow["id"]) is not None
    await t.service.remove(admin, "orders", force=True)
    assert await t.store.get_flow(t.flow["id"]) is None
    assert await t.store.get_run(run["runId"]) is None
    await fails(t.service.get(admin, "orders"), 404, "not_found")
    other = await made(t, "other")
    await t.service.remove(admin, other.flow["id"])
    assert await t.store.get_flow(other.flow["id"]) is None


# -- code flows ----------------------------------------------------------------------------------------------------------

async def code_flow(enabled_by_source: bool) -> T:
    t = await published()
    await t.store.set_flow_state(t.flow["id"], {"origin": "code", "originSource": "files", "originDetail": "orders.flow.yaml", "enabledBySource": enabled_by_source}, "2026-12-24T11:00:00.000Z")
    return t


async def test_code_flows_refuse_edit_publish_restore_and_delete_with_code_flow():
    t = await code_flow(False)
    await fails(t.service.save_draft(admin, "orders", {"title": "x", "expectedRevision": 1}), 409, "code_flow")
    await fails(t.service.publish(admin, "orders"), 409, "code_flow")
    await fails(t.service.restore(admin, "orders", 1), 409, "code_flow")
    await fails(t.service.remove(admin, "orders"), 409, "code_flow")
    await fails(t.service.remove(admin, "orders", force=True), 409, "code_flow")
    assert (await t.store.get_flow(t.flow["id"]))["draftRevision"] == 1


async def test_code_flows_allow_enable_and_disable_unless_a_file_sets_enabled():
    free = await code_flow(False)
    assert (await free.service.set_enabled(admin, "orders", True))["enabled"] is True
    assert (await free.service.set_enabled(admin, "orders", False))["enabled"] is False
    fixed = await code_flow(True)
    await fails(fixed.service.set_enabled(admin, "orders", True), 409, "code_flow")
    await fails(fixed.service.set_enabled(admin, "orders", False), 409, "code_flow")


async def test_code_flows_can_still_be_read_validated_and_run():
    t = await code_flow(False)
    assert (await t.service.get(admin, "orders"))["origin"] == "code"
    assert (await t.service.validate(admin, "orders"))["valid"] is True
    await t.service.start_run("orders", {}, admin)


# -- runs ----------------------------------------------------------------------------------------------------------------

async def test_start_run_queues_a_run_of_the_published_version_with_the_trigger_payload_and_wakes_the_worker():
    t = await published(T(), "orders", simple(variables={"region": "eu"}))
    run_id = (await t.service.start_run("orders", {"input": {"id": 7}}, user("flows:run")))["runId"]
    run = await t.store.get_run(run_id)
    by = {"userId": "u1", "userName": "alice"}
    assert {k: run[k] for k in ("flowId", "flowName", "flowVersion", "status", "hops", "input", "trigger", "startedBy", "dedupKey", "draftDefinition", "cancelRequested")} == {
        "flowId": t.flow["id"], "flowName": "orders", "flowVersion": 1, "status": "queued", "hops": 0, "input": {"id": 7},
        "trigger": {"kind": "manual", "input": {"id": 7}, "data": {"id": 7}, "by": by}, "startedBy": by, "dedupKey": None, "draftDefinition": None, "cancelRequested": False}
    assert len(run["correlationId"]) == 36
    assert run["state"]["vars"] == {"region": "eu"} and run["state"]["steps"] == {} and run["state"]["visits"] == {} and run["state"]["stepCount"] == 0
    assert len(run["state"]["tokens"]) == 1
    assert t.queued_count == 1
    second = await t.service.start_run("orders", {}, admin)
    got = await t.store.get_run(second["runId"])
    assert got["correlationId"] != run["correlationId"] and got["input"] == {}


async def test_start_run_needs_a_published_version_except_for_a_draft_run():
    t = await made()
    await fails(t.service.start_run("orders", {}, admin), 400, "not_published")
    run_id = (await t.service.start_run("orders", {"version": "draft"}, admin))["runId"]
    got = await t.store.get_run(run_id)
    assert (got["flowVersion"], got["status"]) == (0, "queued")


async def test_a_draft_run_keeps_a_copy_of_the_draft_and_needs_flows_edit():
    t = await published()
    await t.service.save_draft(admin, "orders", {"definition": simple(variables={"draft": True}), "expectedRevision": 1})
    await fails(t.service.start_run("orders", {"version": "draft"}, user("flows:run")), 403, "forbidden")
    run_id = (await t.service.start_run("orders", {"version": "draft"}, user("flows:run", "flows:edit")))["runId"]
    await t.service.save_draft(admin, "orders", {"definition": simple(variables={"draft": "changed"}), "expectedRevision": 2})
    run = await t.store.get_run(run_id)
    assert run["draftDefinition"]["variables"] == {"draft": True}
    assert run["state"]["vars"] == {"draft": True}
    assert (await t.service.run(admin, run_id))["definition"]["variables"] == {"draft": True}


async def test_start_run_can_pin_an_older_version_and_answers_not_found_for_one_that_does_not_exist():
    t = await published()
    await t.service.save_draft(admin, "orders", {"definition": simple(variables={"v": 2}), "expectedRevision": 1})
    await t.service.publish(admin, "orders")
    run_id = (await t.service.start_run("orders", {"version": 1}, admin))["runId"]
    assert (await t.store.get_run(run_id))["flowVersion"] == 1
    assert "variables" not in (await t.service.run(admin, run_id))["definition"]
    await fails(t.service.start_run("orders", {"version": 9}, admin), 404, "not_found")
    # The run of version 1 is not changed by publishing version 3
    await t.service.save_draft(admin, "orders", {"definition": simple(variables={"v": 3}), "expectedRevision": 2})
    await t.service.publish(admin, "orders")
    assert "variables" not in (await t.service.run(admin, run_id))["definition"]


async def test_start_run_checks_the_input_against_the_manual_trigger_input_schema_naming_the_field():
    schema = {"type": "object", "required": ["id"], "properties": {"id": {"type": "integer", "minimum": 1}, "mode": {"type": "string", "enum": ["a", "b"]}}}
    definition = simple()
    definition["nodes"][0]["config"] = {"inputSchema": schema}
    t = await published(T(), "orders", definition)
    await fails(t.service.start_run("orders", {}, admin), 400, "invalid_input", "id")
    await fails(t.service.start_run("orders", {"input": {"id": "x"}}, admin), 400, "invalid_input", "id")
    await fails(t.service.start_run("orders", {"input": {"id": 0}}, admin), 400, "invalid_input", "id")
    await fails(t.service.start_run("orders", {"input": {"id": 1, "mode": "z"}}, admin), 400, "invalid_input", "mode")
    await t.service.start_run("orders", {"input": {"id": 1, "mode": "a", "extra": True}}, admin)


async def test_overlap_skip_answers_flow_busy_while_max_concurrent_runs_runs_are_unfinished():
    t = await published(T(), "orders", simple(limits={"maxConcurrentRuns": 2, "overlap": "skip"}))
    await t.service.start_run("orders", {}, admin)
    await t.service.start_run("orders", {}, admin)
    await fails(t.service.start_run("orders", {}, admin), 409, "flow_busy")
    assert await t.store.unfinished_run_count(t.flow["id"]) == 2


async def test_overlap_queue_queues_runs_up_to_max_queued_then_answers_flow_busy():
    t = await published(T(), "orders", simple(limits={"maxConcurrentRuns": 1, "maxQueued": 3}))
    for _ in range(3):
        await t.service.start_run("orders", {}, admin)
    assert await t.store.queued_run_count(t.flow["id"]) == 3
    await fails(t.service.start_run("orders", {}, admin), 409, "flow_busy")


async def test_runs_lists_newest_first_filtered_by_flow_id_or_name_status_and_dates_and_checks_its_parameters():
    t = await published()
    orders_id = t.flow["id"]
    await published(t, "other")
    a = await t.service.start_run("orders", {}, admin)
    b = await t.service.start_run("other", {}, admin)
    c = await t.service.start_run("orders", {}, admin)
    assert [r["id"] for r in (await t.service.runs(admin, {}))["items"]] == [c["runId"], b["runId"], a["runId"]]
    assert [r["id"] for r in (await t.service.runs(admin, {"flow": "orders"}))["items"]] == [c["runId"], a["runId"]]
    assert (await t.service.runs(admin, {"flow": orders_id}))["total"] == 2
    assert (await t.service.runs(admin, {"status": "completed"}))["total"] == 0
    assert (await t.service.runs(admin, {"status": "queued,running"}))["total"] == 3
    assert (await t.service.runs(admin, {"from": "2999-01-01T00:00:00Z"}))["total"] == 0
    await fails(t.service.runs(admin, {"status": "bogus"}), 400, "invalid_field", "status")
    await fails(t.service.runs(admin, {"from": "yesterday"}), 400, "invalid_field", "from")
    assert (await t.service.runs(admin, {"flow": "nope"}))["total"] == 0  # a value that names no flow is a flow id


async def test_run_answers_the_run_without_its_claim_and_the_definition_it_runs_steps_are_paged_by_seq():
    t = await published()
    run_id = (await t.service.start_run("orders", {}, admin))["runId"]
    view = await t.service.run(admin, run_id)
    assert view["definition"] == (await t.service.version(admin, "orders", 1))["definition"]
    assert "claimToken" not in view and "leaseUntil" not in view and "draftDefinition" not in view
    assert await t.service.steps(admin, run_id) == {"items": [], "total": 0}
    await fails(t.service.run(admin, "nope"), 404, "not_found")
    await fails(t.service.steps(admin, "nope"), 404, "not_found")


async def finished_run(t: T, status: str, **over) -> dict:
    run_id = (await t.service.start_run("orders", {}, admin))["runId"]
    claimed = [r for r in await t.store.claim_runs("2999-01-01T00:00:00.000Z", 10, "tk", "2999-01-01T00:01:00.000Z", lambda _f: 100) if r["id"] == run_id][0]
    run = {**claimed, "status": status, "completedAt": "2026-12-24T12:00:00.000Z", "claimToken": None, "leaseUntil": None, **over}
    await t.store.save_run(run, "tk")
    return run


async def test_cancel_sets_cancel_requested_and_answers_not_cancellable_for_a_finished_run():
    t = await published()
    run_id = (await t.service.start_run("orders", {}, admin))["runId"]
    assert await t.service.cancel(admin, run_id) == {"runId": run_id, "cancelRequested": True}
    assert (await t.store.get_run(run_id))["cancelRequested"] is True
    done = await finished_run(t, "completed")
    await fails(t.service.cancel(admin, done["id"]), 400, "not_cancellable")
    await fails(t.service.cancel(admin, "nope"), 404, "not_found")


async def test_retry_puts_a_failed_run_back_to_queued_with_its_token_on_the_failed_node_attempt_1_and_a_new_visit():
    t = await published()
    failed = await finished_run(t, "failed", error={"code": "step_error", "message": "boom", "nodeId": "set"},
                                state={"tokens": [], "vars": {"x": 1}, "steps": {"set": {"error": {"code": "step_error", "message": "boom"}}, "other": {"output": 5}}, "visits": {"set": 2, "other": 1}, "stepCount": 3})
    before = t.queued_count
    assert await t.service.retry(admin, failed["id"]) == {"runId": failed["id"]}
    run = await t.store.get_run(failed["id"])
    assert (run["status"], run["error"], run["completedAt"], run["claimToken"]) == ("queued", None, None, None)
    assert len(run["state"]["tokens"]) == 1
    assert {k: run["state"]["tokens"][0][k] for k in ("nodeId", "visit", "attempt")} == {"nodeId": "set", "visit": 3, "attempt": 1}
    assert run["state"]["steps"] == {"other": {"output": 5}}
    assert run["state"]["vars"] == {"x": 1} and run["state"]["stepCount"] == 3
    assert t.queued_count == before + 1


async def test_retry_also_takes_a_timed_out_run_and_answers_not_retryable_for_completed_cancelled_and_running_ones():
    t = await published()
    timed_out = await finished_run(t, "timed_out", error={"code": "run_timeout", "message": "too long"},
                                   state={"tokens": [{"id": "t", "nodeId": "set", "visit": 1, "attempt": 1}], "vars": {}, "steps": {}, "visits": {"set": 1}, "stepCount": 1})
    assert await t.service.retry(admin, timed_out["id"]) == {"runId": timed_out["id"]}
    token = (await t.store.get_run(timed_out["id"]))["state"]["tokens"][0]
    assert (token["nodeId"], token["visit"], token["attempt"]) == ("set", 2, 1)
    for status in ("completed", "cancelled"):
        await fails(t.service.retry(admin, (await finished_run(t, status))["id"]), 400, "not_retryable")
    run_id = (await t.service.start_run("orders", {}, admin))["runId"]
    await fails(t.service.retry(admin, run_id), 400, "not_retryable")
    await fails(t.service.retry(admin, "nope"), 404, "not_found")


async def test_a_retried_run_keeps_created_at_and_clears_started_at_and_completed_at():
    t = await published()
    failed = await finished_run(t, "failed", startedAt="2026-12-24T11:00:00.000Z", error={"code": "x", "message": "y", "nodeId": "set"})
    created = (await t.store.get_run(failed["id"]))["createdAt"]
    await t.service.retry(admin, failed["id"])
    run = await t.store.get_run(failed["id"])
    assert (run["createdAt"], run["startedAt"], run["completedAt"]) == (created, None, None)


async def test_prune_runs_deletes_old_finished_runs_and_needs_flows_admin():
    t = await published()
    old = await finished_run(t, "completed", completedAt="2020-01-01T00:00:00.000Z")
    recent = await finished_run(t, "completed")
    await fails(t.service.prune_runs(admin, 1000), 400, "invalid_field", "older")
    await fails(t.service.prune_runs(user("flows:read"), 86_400_000), 403, "forbidden")
    assert await t.service.prune_runs(admin, 86_400_000) == {"removed": 1}
    assert await t.store.get_run(old["id"]) is None and await t.store.get_run(recent["id"]) is not None


# -- permissions ---------------------------------------------------------------------------------------------------------

async def test_every_method_names_the_permission_it_needs_with_403_forbidden():
    t = await published()
    run_id = (await t.service.start_run("orders", {}, admin))["runId"]
    nobody = user()
    s = t.service
    calls = [
        ("flows:read", lambda: s.list(nobody)), ("flows:read", lambda: s.get(nobody, "orders")), ("flows:read", lambda: s.validate(nobody, "orders")),
        ("flows:read", lambda: s.versions(nobody, "orders")), ("flows:read", lambda: s.version(nobody, "orders", 1)), ("flows:read", lambda: s.runs(nobody)),
        ("flows:read", lambda: s.run(nobody, run_id)), ("flows:read", lambda: s.steps(nobody, run_id)), ("flows:edit", lambda: s.create(nobody, {"name": "x"})),
        ("flows:edit", lambda: s.save_draft(nobody, "orders", {"expectedRevision": 1})), ("flows:edit", lambda: s.remove(nobody, "orders")),
        ("flows:edit", lambda: s.duplicate(nobody, "orders", {"name": "x"})), ("flows:edit", lambda: s.restore(nobody, "orders", 1)),
        ("flows:publish", lambda: s.publish(nobody, "orders")), ("flows:publish", lambda: s.set_enabled(nobody, "orders", True)),
        ("flows:run", lambda: s.start_run("orders", {}, nobody)), ("flows:run", lambda: s.cancel(nobody, run_id)), ("flows:run", lambda: s.retry(nobody, run_id)),
        ("flows:admin", lambda: s.prune_runs(nobody, 86_400_000)),
    ]
    for permission, call in calls:
        with pytest.raises(FlowsError) as info:
            await call()
        err = info.value
        assert (err.status, err.code, err.message, err.details) == (403, "forbidden", f"requires {permission}", {"permission": permission}), permission
    with pytest.raises(FlowsError):
        s.step_catalog(nobody)
    assert [a for a in t.audits if a["event"] not in ("flows.create", "flows.publish", "flows.run")] == []


async def test_a_caller_with_only_the_one_permission_can_do_exactly_that():
    t = await published()
    assert (await t.service.list(user("flows:read")))["total"] == 1
    await t.service.start_run("orders", {}, user("flows:run"))
    await t.service.create(user("flows:edit"), {"name": "mine"})
    await t.service.set_enabled(user("flows:publish"), "orders", True)


# -- events and audit ----------------------------------------------------------------------------------------------------

async def test_every_change_publishes_its_flow_event_source_flows_audience_flows_read_and_writes_its_audit_entry():
    t = T()
    s = t.service
    created = await s.create(admin, {"name": "orders", "definition": simple()})
    await s.save_draft(admin, "orders", {"title": "T", "expectedRevision": 1})
    await s.publish(admin, "orders", {"note": "n"})
    await s.set_enabled(admin, "orders", True)
    await s.set_enabled(admin, "orders", False)
    await s.restore(admin, "orders", 1)
    await s.duplicate(admin, "orders", {"name": "copy"})
    run_id = (await s.start_run("orders", {}, admin))["runId"]
    await s.cancel(admin, run_id)
    await s.remove(admin, "orders", force=True)
    assert t.bus.types == ["flow:created", "flow:updated", "flow:published", "flow:enabled", "flow:disabled", "flow:updated", "flow:created", "flow:deleted"]
    for event in t.events:
        assert event["audience"] == CliEventAudience(permission="flows:read")
        assert event["options"].source == "flows"
    assert t.events[0]["data"] == {"flowId": created["id"], "name": "orders"}
    assert t.events[2]["data"] == {"flowId": created["id"], "name": "orders", "version": 1}
    assert t.events[7]["data"] == {"flowId": created["id"], "name": "orders"}
    assert [a["event"] for a in t.audits] == ["flows.create", "flows.update", "flows.publish", "flows.enable", "flows.disable", "flows.restore", "flows.create",
                                              "flows.run", "flows.run.cancel", "flows.delete"]
    for a in t.audits:
        assert (a["username"], a["actor"]) == ("alice", "alice")
    assert t.audits[0]["target"] == "flow:orders"
    assert t.audits[2]["properties"]["version"] == 1


async def test_the_source_of_the_events_is_flows_on_the_real_bus():
    from qodalis_cli.services.cli_event_bus import CliEventBus

    from qodalis_cli.events import CliEventCatalog
    from qodalis_cli_server_abstractions import CliEventDeclaration

    seen = []
    catalog = CliEventCatalog()
    catalog.add("flows", [CliEventDeclaration("flow:created", "A flow was created", "Flows", audience={"permission": "flows:read"})])
    bus = CliEventBus(catalog=lambda: catalog)
    bus.subscribe("*", lambda e: seen.append(e))
    registry = FlowStepRegistry()
    register_built_in_steps(registry)
    service = FlowsService(MemoryFlowsStore(), registry, bus, Permissions())
    await service.create(admin, {"name": "x"})
    assert len(seen) == 1
    assert (seen[0].type, seen[0].source, seen[0].audience.permission) == ("flow:created", "flows", "flows:read")


async def test_reads_refused_changes_and_failed_validations_publish_and_audit_nothing():
    t = await made()
    t.events.clear()
    t.audits.clear()
    await t.service.get(admin, "orders")
    await t.service.list(admin)
    await t.service.validate(admin, "orders")
    await fails(t.service.save_draft(admin, "orders", {"expectedRevision": 9}), 409, "conflict")
    await fails(t.service.create(admin, {"name": "orders"}), 409, "name_taken")
    await fails(t.service.set_enabled(admin, "orders", True), 400, "not_published")
    assert t.events == [] and t.audits == []


async def test_a_failing_audit_does_not_fail_the_change():
    t = T()

    async def down(entry: dict) -> None:
        raise RuntimeError("down")

    service = FlowsService(t.store, t.registry, RecordingBus(), Permissions(), audit=down)
    assert (await service.create(admin, {"name": "ok"}))["name"] == "ok"


# -- step catalog and plugin steps ---------------------------------------------------------------------------------------

async def test_step_catalog_lists_the_types_and_register_step_adds_a_plugin_step():
    t = T()
    assert any(s["type"] == "control.set" and s["plugin"] == "flows" for s in t.service.step_catalog(admin))
    t.service.register_step(FlowStepType(type="demo.hello", title="Hello", group="demo", ports=["out"], config_schema={"type": "object"}), "demo")
    entry = next(s for s in t.service.step_catalog(admin) if s["type"] == "demo.hello")
    assert (entry["plugin"], entry["title"]) == ("demo", "Hello")


def test_errors_to_body_is_error_message_field_plus_the_details_of_the_code():
    assert FlowsError.invalid_field("name", "bad").to_body() == {"error": "invalid_field", "message": "bad", "field": "name"}
    assert FlowsError.has_active_runs(3).to_body()["runs"] == 3
    assert FlowsError.conflict(4).to_body()["draftRevision"] == 4
    err = FlowsError.not_found("flow")
    assert (err.status, err.code, err.message) == (404, "not_found", "flow not found")
    assert (FlowsError.code_flow().status, FlowsError.code_flow().code) == (409, "code_flow")
    assert FlowsError.permission_escalation(["a", "b"]).to_body()["permissions"] == ["a", "b"]
    assert FlowsError.invalid_definition([]).to_body()["issues"] == []
    assert (FlowsError.name_taken("x").status, FlowsError.name_taken("x").field) == (409, "name")


async def test_the_service_checks_a_step_as_a_job_does():
    t = T()
    kind = t.service.step_kind("action.http")
    assert kind["title"] == "HTTP request" and kind["requiredPermissions"] == ["http:request"]
    assert t.service.step_kind("nope.x") is None
    assert t.service.check_step_config("action.http", {})[0]["field"] == "url"
    assert t.service.check_expression("a +") is not None and t.service.check_expression("a + 1") is None


async def test_a_draft_run_needs_every_permission_the_draft_asks_for_as_publishing_does():
    t = await made(T(), "orders", command())
    editor = user("flows:run", "flows:edit")
    err = await fails(t.service.start_run("orders", {"version": "draft"}, editor), 403, "permission_escalation")
    assert "commands:execute" in str(err.to_body())
    assert await t.store.queued_run_count(t.flow["id"]) == 0
    await t.service.start_run("orders", {"version": "draft"}, user("flows:run", "flows:edit", "commands:execute"))
    assert await t.store.queued_run_count(t.flow["id"]) == 1


async def test_the_runners_are_those_of_the_latest_published_version_whatever_version_is_run_and_retry_checks_them_too():
    t = await published()
    bob = user("flows:run", "flows:edit")
    await t.service.start_run("orders", {"version": 1}, bob)
    await t.service.save_draft(admin, "orders", {"definition": simple(runners={"users": ["carol"]}), "expectedRevision": 1})
    await t.service.publish(admin, "orders")
    await fails(t.service.start_run("orders", {"version": 1}, bob), 403, "not_runner")
    await fails(t.service.start_run("orders", {"version": "draft"}, bob), 403, "not_runner")
    await fails(t.service.start_run("orders", {}, bob), 403, "not_runner")


async def test_retry_checks_the_runners_of_the_flow_as_a_manual_start_does():
    t = await published(T(), "orders", simple(runners={"users": ["carol"]}))
    failed = await finished_run(t, "failed", error={"code": "step_error", "message": "boom", "nodeId": "set"})
    await fails(t.service.retry(user("flows:run"), failed["id"]), 403, "not_runner")
    assert await t.service.retry(admin, failed["id"]) == {"runId": failed["id"]}


async def test_a_subflow_is_started_once_per_parent_step_visit_the_child_has_the_key_parent_step_visit():
    t = await published(T(), "child")
    origin = {"kind": "flow", "parent": {"runId": "parent-1", "nodeId": "call", "visit": 2}, "wait": True, "hops": 1, "correlationId": "c1"}
    first = await t.service.start_run("child", {}, admin, origin)
    again = await t.service.start_run("child", {}, admin, origin)
    assert again == first
    run = await t.store.get_run(first["runId"])
    assert run["dedupKey"] == "parent-1:call:2"
    other = await t.service.start_run("child", {}, admin, {**origin, "parent": {**origin["parent"], "visit": 3}})
    assert other["runId"] != first["runId"]
    assert await t.store.queued_run_count(t.flow["id"]) == 2


async def test_delete_with_force_closes_the_open_tasks_of_every_active_run_past_the_first_hundred_before_the_runs_are_deleted():
    closed: list[str] = []

    async def close_run_tasks(run_id: str) -> None:
        closed.append(run_id)

    t = T()
    t.service.close_run_tasks = close_run_tasks
    await published(t, "orders", simple(limits={"maxConcurrentRuns": 10, "maxQueued": 500}))
    ids = [(await t.service.start_run("orders", {}, admin))["runId"] for _ in range(130)]
    await t.service.remove(admin, "orders", force=True)
    assert sorted(closed) == sorted(ids)
    assert await t.store.get_run(ids[0]) is None


async def test_the_run_list_and_one_run_carry_waiting_for_and_the_list_filters_by_kind_age_and_debug():
    t = await published()
    r1 = (await t.service.start_run("orders", {}, admin))["runId"]
    r2 = (await t.service.start_run("orders", {}, admin))["runId"]
    # r1 parks on a timer (as the engine writes it), r2 stays queued
    [claimed] = await t.store.claim_runs("2026-12-24T11:00:00.000Z", 1, "c", "2026-12-24T11:01:00.000Z", lambda _f: 10)
    await t.store.save_run({**claimed, "status": "waiting", "wakeAt": "2026-12-24T12:00:00.000Z", "claimToken": None, "leaseUntil": None, "waitKind": "timer", "waitNodeId": "set",
                            "waitSince": "2026-12-24T09:30:00.000Z", "waitDetail": "until 2026-12-24T12:00:00.000Z"}, "c")
    waiting_id = claimed["id"]
    queued_id = r2 if waiting_id == r1 else r1
    one = await t.service.run(admin, waiting_id)
    assert one["waitingFor"] == {"kind": "timer", "nodeId": "set", "since": "2026-12-24T09:30:00.000Z", "until": "2026-12-24T12:00:00.000Z", "detail": "until 2026-12-24T12:00:00.000Z"}
    assert "waitingFor" not in await t.service.run(admin, queued_id)
    listed = {r["id"]: r for r in (await t.service.runs(admin, {}))["items"]}
    assert listed[waiting_id]["waitingFor"]["kind"] == "timer" and "waitingFor" not in listed[queued_id] and listed[waiting_id]["debug"] is False
    assert [r["id"] for r in (await t.service.runs(admin, {"waitingFor": "timer,task"}))["items"]] == [waiting_id]
    assert (await t.service.runs(admin, {"waitingOver": "1h"}))["total"] == 0
    assert [r["id"] for r in (await t.service.runs(admin, {"waitingOver": "1m"}))["items"]] == [waiting_id]
    assert (await t.service.runs(admin, {"debug": "true"}))["total"] == 0 and (await t.service.runs(admin, {"debug": "false"}))["total"] == 2
    await fails(t.service.runs(admin, {"waitingFor": "nap"}), 400, "invalid_field", "waitingFor")
    await fails(t.service.runs(admin, {"waitingOver": "soon"}), 400, "invalid_field", "waitingOver")
    await fails(t.service.runs(admin, {"sort": "size"}), 400, "invalid_field", "sort")
    assert [r["id"] for r in (await t.service.runs(admin, {"sort": "waiting", "waitingFor": "timer"}))["items"]] == [waiting_id]
