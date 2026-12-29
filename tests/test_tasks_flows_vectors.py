"""The shared vectors of the pure rules of flows and tasks together (``fixtures/2026-12-27-tasks-flows-vectors.json``, a copy of the Node file); every
section runs.  Port of Node's tasks-flows-vectors test."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from qodalis_server_tasks import flow_rules as r

V = json.loads((Path(__file__).parent / "fixtures" / "2026-12-27-tasks-flows-vectors.json").read_text(encoding="utf-8"))
SECTIONS = {"version", "about", "maxDepth", "triggerFilter", "triggerConfigProblems", "waitResolution", "waitConfigProblems", "triggerConfigRead", "waitTargetRead", "waitTimeout",
            "nullVersusMissing", "precedence", "waitResolutionMoved", "prefilter", "runDataDecision", "publishDecision", "flowLimit", "sourceRef", "runNeedsPublishGuard", "triggerRefusal"}


def names(cases):
    return [str(c.get("name", c.get("value", i))) for i, c in enumerate(cases)]


def test_the_file_has_the_sections_this_port_runs() -> None:
    assert set(V) == SECTIONS and V["version"] == 4


def test_the_depth_limit_is_the_files() -> None:
    assert r.FLOW_TRIGGER_MAX_DEPTH == V["maxDepth"]


@pytest.mark.parametrize("c", V["triggerFilter"], ids=names(V["triggerFilter"]))
def test_trigger(c) -> None:
    assert r.trigger_config_problems(c["config"]) == []
    assert r.decide_task_trigger(r.read_trigger_config(c["config"]), c["flowId"], c["event"], c["statuses"]) == c["expect"]


@pytest.mark.parametrize("c", V["triggerConfigProblems"], ids=names(V["triggerConfigProblems"]))
def test_trigger_config_problems(c) -> None:
    assert [p["field"] for p in r.trigger_config_problems(c["config"])] == c["expect"]


@pytest.mark.parametrize("c", V["waitResolution"], ids=names(V["waitResolution"]))
def test_wait_resolution(c) -> None:
    assert r.wait_config_problems(c["config"]) == []
    assert r.wait_resolution(r.wait_target(c["config"]), c["event"], c["task"]) == c["expect"]


@pytest.mark.parametrize("c", V["waitConfigProblems"], ids=names(V["waitConfigProblems"]))
def test_wait_config_problems(c) -> None:
    assert [p["field"] for p in r.wait_config_problems(c["config"])] == c["expect"]


@pytest.mark.parametrize("c", V["triggerConfigRead"], ids=names(V["triggerConfigRead"]))
def test_read_trigger_config(c) -> None:
    if "problems" in c:
        assert r.trigger_config_problems(c["config"]) == c["problems"]
    assert r.read_trigger_config(c["config"]) == c["expect"]


@pytest.mark.parametrize("c", V["waitTargetRead"], ids=names(V["waitTargetRead"]))
def test_read_wait_target(c) -> None:
    assert r.wait_target(c["config"]) == c["expect"]


@pytest.mark.parametrize("c", V["waitTimeout"], ids=names(V["waitTimeout"]))
def test_wait_timeout(c) -> None:
    assert r.parse_wait_timeout(None if c.get("missing") else c.get("value")) == c["expect"]


@pytest.mark.parametrize("c", [*V["nullVersusMissing"], *V["precedence"]], ids=names([*V["nullVersusMissing"], *V["precedence"]]))
def test_trigger_null_versus_missing_and_precedence(c) -> None:
    assert r.decide_task_trigger(r.read_trigger_config(c["config"]), c["flowId"], c["event"], c["statuses"]) == c["expect"]


@pytest.mark.parametrize("c", V["waitResolutionMoved"], ids=names(V["waitResolutionMoved"]))
def test_wait_resolution_moved(c) -> None:
    assert r.wait_resolution(r.wait_target(c["config"]), c["event"], c["task"], c.get("moved") or None) == c["expect"]


@pytest.mark.parametrize("c", V["prefilter"], ids=names(V["prefilter"]))
def test_prefilter(c) -> None:
    assert r.task_trigger_prefilter(r.read_trigger_config(c["config"]), c["flowId"], c["event"]) is c["expect"]


@pytest.mark.parametrize("c", V["runDataDecision"], ids=names(V["runDataDecision"]))
def test_run_data_decision(c) -> None:
    assert r.run_data_decision(c["callerAdmin"], c["projects"]) is c["expect"]


@pytest.mark.parametrize("c", V["publishDecision"], ids=names(V["publishDecision"]))
def test_publish_decision(c) -> None:
    decided = r.publish_decision(c["callerAdmin"], c["flowGrantsAdmin"], c["projects"])
    assert decided == c["expect"]
    if c["text"]:
        assert r.publish_refusal_text(decided) == c["text"]


@pytest.mark.parametrize("c", V["flowLimit"], ids=[f"{c['perRun']}-{c['perHour']}-{c['inRun']}-{c['inHour']}" for c in V["flowLimit"]])
def test_flow_limit(c) -> None:
    assert r.flow_limit_decision(c["perRun"], c["perHour"], c["inRun"], c["inHour"]) == c["expect"]


@pytest.mark.parametrize("c", V["sourceRef"], ids=[str(c.get("ref", c.get("parse"))) for c in V["sourceRef"]])
def test_source_reference(c) -> None:
    if "make" in c:
        assert r.flow_source_ref(*c["make"]) == c["ref"]
    else:
        assert r.parse_source_ref(c["parse"]) == c["expect"]


@pytest.mark.parametrize("c", V["runNeedsPublishGuard"], ids=names(V["runNeedsPublishGuard"]))
def test_run_needs_publish_guard(c) -> None:
    from qodalis_server_flows.guards import run_needs_publish_guard

    assert run_needs_publish_guard(c["version"], c["publishedVersion"], c["debug"]) is c["expect"]


@pytest.mark.parametrize("c", V["triggerRefusal"], ids=names(V["triggerRefusal"]))
def test_trigger_refusal(c) -> None:
    from qodalis_server_flows.guards import event_permission_refusal

    if c["kind"] == "task":
        assert r.task_trigger_refusal(c["grantsUse"], c["member"], c["project"]) == c["expect"]
    else:
        assert event_permission_refusal(c["permission"]) == c["expect"]
