"""Compiling a definition, rendering its config, the rendered-config check and the control steps (flows-compile.test.ts)."""

from __future__ import annotations

from datetime import datetime, timezone

import pytest

from qodalis_server_flows.compile import CompiledCache, CompiledPolicy, compile_definition
from qodalis_server_flows.steps.check_config import check_rendered_config
from qodalis_server_flows.steps.control import CONTROL_EXECUTORS
from qodalis_server_flows.steps.registry import FlowStepRegistry, register_built_in_steps
from qodalis_server_abstractions import FlowStepEnd, FlowStepError, FlowStepPort, FlowStepWait

from .flows_helpers import chain


def registry() -> FlowStepRegistry:
    r = FlowStepRegistry()
    register_built_in_steps(r)
    return r


NOW = datetime(2026, 12, 24, 10, 0, 0, tzinfo=timezone.utc)


class Ctx:
    def __init__(self, config):
        self.config = config
        self.now = lambda: NOW


def now():
    return NOW


def test_the_compiled_cache_keeps_the_200_most_recently_used_graphs():
    cache = CompiledCache(registry(), 200)
    definition = chain([("s", "control.set", {"values": {}})])
    for i in range(250):
        cache.compile(f"f{i}:1", f"f{i}", definition)
    assert cache.size == 200
    assert cache.peek("f0:1") is None
    assert cache.peek("f249:1") is not None
    assert cache.peek("f50:1") is not None
    cache.compile("f250:1", "f250", definition)
    assert cache.peek("f50:1") is not None
    assert cache.peek("f51:1") is None
    assert cache.max_concurrent_runs("f250") == 10


def test_resolves_ports_policy_defaults_and_the_error_branch():
    definition = {
        "schema": 1,
        "nodes": [
            {"id": "trigger", "type": "trigger.manual", "config": {}},
            {"id": "a", "type": "action.http", "config": {"url": "https://x"}},
            {"id": "b", "type": "action.command", "config": {"command": "x"}, "policy": {"retries": 2, "retryDelay": "10s", "retryStrategy": "linear", "timeout": "1m"}},
            {"id": "h", "type": "control.set", "config": {"values": {}}},
        ],
        "edges": [{"id": "e1", "from": "trigger", "to": "a", "port": "out"}, {"id": "e2", "from": "a", "to": "b", "port": "out"}, {"id": "e3", "from": "a", "to": "h", "port": "error"}],
        "limits": {"maxConcurrentRuns": 3},
    }
    graph = compile_definition(definition, registry())
    assert graph.next("a", "out") == "b"
    assert graph.next("a", "error") == "h"
    assert graph.next("b", "out") is None
    assert graph.nodes["a"].policy == CompiledPolicy(0, 30_000, "fixed", 30_000, "branch")
    assert graph.nodes["b"].policy == CompiledPolicy(2, 10_000, "linear", 60_000, "fail")
    assert graph.nodes["h"].inline is True and graph.nodes["a"].inline is False
    assert graph.limits == {"maxConcurrentRuns": 3, "overlap": "queue", "maxQueued": 1000}


def test_renders_a_config_placeholders_keep_their_type_text_joins_expression_fields_evaluate_text_fields_take_the_text_of_a_number():
    graph = compile_definition(
        chain([("a", "action.http", {"url": "https://x/{{ vars.id }}", "body": "{{ vars.obj }}", "method": "{{ vars.n }}", "headers": {"A": "{{ vars.n }}"}}), ("c", "control.if", {"condition": "vars.n > 1"})]),
        registry())
    context = {"vars": {"id": 7, "n": 2, "obj": {"k": "v"}}}
    assert graph.nodes["a"].render(context, now) == {"url": "https://x/7", "body": {"k": "v"}, "method": "2", "headers": {"A": 2}}
    assert graph.nodes["c"].render(context, now) == {"condition": True}


def test_a_template_that_does_not_parse_renders_as_an_error_instead_of_failing_the_compile():
    graph = compile_definition(chain([("a", "action.command", {"command": "{{ 1 + }}"})]), registry())
    with pytest.raises(Exception):
        graph.nodes["a"].render({}, now)


def codes(issues):
    return [i["code"] for i in issues]


def test_a_required_field_that_rendered_to_null_or_an_empty_string_is_missing_field_template_like_text_is_data():
    schema = registry().get("action.command").config_schema
    assert codes(check_rendered_config(schema, {"command": None})) == ["missing_field"]
    assert codes(check_rendered_config(schema, {"command": ""})) == ["missing_field"]
    assert check_rendered_config(schema, {"command": "echo {{ not a template"}) == []
    assert codes(check_rendered_config(schema, {"command": 5})) == ["invalid_field"]


def test_an_expression_field_holds_a_value_of_any_type_also_null():
    schema = registry().get("control.if").config_schema
    assert check_rendered_config(schema, {"condition": False}) == []
    assert check_rendered_config(schema, {"condition": None}) == []
    assert codes(check_rendered_config(schema, {})) == ["missing_field"]


def test_formats_are_checked_on_the_rendered_text():
    schema = registry().get("control.wait").config_schema
    assert codes(check_rendered_config(schema, {"duration": "soon"})) == ["invalid_field"]
    assert check_rendered_config(schema, {"duration": "5m"}) == []


async def test_control_set_merges_the_values_into_vars_and_outputs_them():
    assert await CONTROL_EXECUTORS["control.set"](Ctx({"values": {"a": 1}})) == FlowStepPort(port="out", output={"a": 1}, vars={"a": 1})


async def test_control_if_follows_true_or_false_by_truthiness():
    run = CONTROL_EXECUTORS["control.if"]
    assert await run(Ctx({"condition": "x"})) == FlowStepPort(port="true", output={"result": True})
    assert await run(Ctx({"condition": 0})) == FlowStepPort(port="false", output={"result": False})
    assert await run(Ctx({"condition": None})) == FlowStepPort(port="false", output={"result": False})


async def test_control_switch_compares_the_text_of_the_value_and_falls_to_default():
    run = CONTROL_EXECUTORS["control.switch"]
    assert await run(Ctx({"value": 2, "cases": ["1", "2"]})) == FlowStepPort(port="case:2", output={"matched": "2"})
    assert await run(Ctx({"value": "z", "cases": ["a"]})) == FlowStepPort(port="default", output={"matched": "default"})


async def test_control_wait_answers_a_due_time_for_a_duration_resumed_at_for_a_past_time_and_refuses_bad_configs():
    run = CONTROL_EXECUTORS["control.wait"]
    assert await run(Ctx({"duration": "5m"})) == FlowStepWait(until="2026-12-24T10:05:00.000Z")
    assert await run(Ctx({"until": "2020-01-01T00:00:00Z"})) == FlowStepPort(port="out", output={"resumedAt": "2026-12-24T10:00:00.000Z"})
    for config in [{}, {"duration": "1s", "until": "2030-01-01T00:00:00Z"}, {"duration": "31d"}, {"until": "x"}, {"duration": "x"}]:
        with pytest.raises(FlowStepError) as info:
            await run(Ctx(config))
        assert info.value.code == "config_error"


async def test_end_completes_with_its_output_none_when_absent_fail_fails_with_code_failed():
    assert await CONTROL_EXECUTORS["control.end"](Ctx({"output": {"a": 1}})) == FlowStepEnd(end="completed", output={"a": 1})
    assert await CONTROL_EXECUTORS["control.end"](Ctx({})) == FlowStepEnd(end="completed", output=None)
    assert await CONTROL_EXECUTORS["control.fail"](Ctx({"message": "no"})) == FlowStepEnd(end="failed", error={"code": "failed", "message": "no"})


def test_the_registry_carries_the_control_steps_with_their_executors_and_marks_the_pure_ones_inline():
    r = registry()
    for step_type in ["control.set", "control.if", "control.switch", "control.wait", "control.end", "control.fail"]:
        assert callable(r.get(step_type).execute), step_type
    assert all(r.get(t).inline is True for t in ["control.set", "control.if", "control.switch", "control.end", "control.fail"])
    assert not r.get("control.wait").inline
    assert r.get("action.command").execute is None
