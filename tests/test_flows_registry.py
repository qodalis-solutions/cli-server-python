"""The step registry: the built-in metadata against the contract's table (section 7) and ports."""

from __future__ import annotations

import pytest

from qodalis_cli_server_abstractions import FlowStepType
from qodalis_cli_flows.steps.registry import FlowStepRegistry, register_built_in_steps

registry = FlowStepRegistry()
register_built_in_steps(registry)

TABLE = {
    "trigger.manual": ("trigger", ["out"], [], []),
    "trigger.event": ("trigger", ["out"], ["event"], []),
    "trigger.schedule": ("trigger", ["out"], ["cron"], []),
    "trigger.webhook": ("trigger", ["out"], [], []),
    "control.set": ("control", ["out"], ["values"], []),
    "control.if": ("control", ["true", "false"], ["condition"], []),
    "control.switch": ("control", ["default"], ["value", "cases"], []),
    "control.wait": ("control", ["out"], [], []),
    "control.end": ("control", [], [], []),
    "control.fail": ("control", [], ["message"], []),
    "action.command": ("action", ["out"], ["command"], ["commands:execute"]),
    "action.http": ("action", ["out"], ["url"], ["http:request"]),
    "cache.invalidate": ("action", ["out"], ["namespace"], ["flows:cache"]),
    "action.publishEvent": ("action", ["out"], ["event"], ["events:publish"]),
    "action.notify": ("action", ["out"], ["title", "message"], []),
    "action.log": ("action", ["out"], ["message"], []),
    "control.assert": ("control", ["out"], ["condition"], []),
    "control.subflow": ("control", ["out"], ["flow"], ["flows:run"]),
    "control.loop": ("control", ["each", "done"], ["items"], []),
    "control.waitForEvent": ("control", ["out", "timeout"], ["event", "timeout"], []),
}


def test_registers_exactly_the_types_of_the_contract():
    assert sorted(e["type"] for e in registry.catalog()) == sorted(TABLE)


@pytest.mark.parametrize("step_type", list(TABLE))
def test_group_ports_required_fields_and_required_permissions(step_type):
    group, ports, required, permissions = TABLE[step_type]
    entry = next(e for e in registry.catalog() if e["type"] == step_type)
    assert entry["group"] == group
    assert entry["ports"] == ports
    assert entry["configSchema"].get("required", []) == required
    assert entry["requiredPermissions"] == permissions
    assert entry["available"] is True
    assert entry["plugin"] == "flows"
    assert len(entry["title"]) > 0
    assert entry["configSchema"]["type"] == "object"


def test_control_steps_are_inline_pure_and_actions_are_not():
    for step_type in ["control.set", "control.if", "control.switch", "control.end", "control.fail", "action.log", "control.assert", "control.loop"]:
        assert registry.get(step_type).inline is True, step_type
    for step_type in ["control.wait", "control.subflow", "control.waitForEvent", "action.command", "action.http", "action.publishEvent", "action.notify"]:
        assert registry.get(step_type).inline is None, step_type


def test_the_control_steps_carry_their_executor_triggers_and_actions_only_metadata_until_the_action_steps_are_built():
    for entry in registry.catalog():
        execute = registry.get(entry["type"]).execute
        # the subflow and the event wait get their executor from the plugin (they need its services); ``action.log`` is pure
        if entry["type"] in ("control.subflow", "control.waitForEvent"):
            assert execute is None, entry["type"]
        elif entry["group"] == "control" or entry["type"] == "action.log":
            assert callable(execute), entry["type"]
        else:
            assert execute is None, entry["type"]


def test_trigger_schedule_is_available_only_when_the_jobs_plugin_says_so():
    without = FlowStepRegistry()
    register_built_in_steps(without, schedule_available=lambda: False)
    assert next(e for e in without.catalog() if e["type"] == "trigger.schedule")["available"] is False
    assert without.is_available("trigger.schedule") is False
    assert without.is_available("trigger.manual") is True


def test_signature_changes_with_a_registration_and_with_availability():
    mine = FlowStepRegistry()
    flag = {"on": True}
    register_built_in_steps(mine, schedule_available=lambda: flag["on"])
    before = mine.signature()
    assert mine.signature() == before
    flag["on"] = False
    assert mine.signature() != before
    flag["on"] = True
    mine.register(FlowStepType(type="demo.a", title="A", group="demo", ports=["out"], config_schema={}))
    assert mine.signature() != before


def test_control_switch_has_a_case_port_per_case_in_order_then_default():
    assert registry.ports("control.switch", {"cases": ["a", "b"]}) == ["case:a", "case:b", "default"]
    assert registry.ports("control.switch", {}) == ["default"]
    assert registry.ports("control.switch", {"cases": ["a", "a", 5]}) == ["case:a", "default"]


def test_a_node_also_has_the_port_error_except_triggers_control_end_and_control_fail():
    assert registry.node_ports("action.http") == ["out", "error"]
    assert registry.node_ports("control.if") == ["true", "false", "error"]
    assert registry.node_ports("control.switch", {"cases": ["x"]}) == ["case:x", "default", "error"]
    assert registry.node_ports("trigger.event") == ["out"]
    assert registry.node_ports("control.end") == []
    assert registry.node_ports("control.fail") == []
    assert registry.node_ports("nope") == []


def test_the_catalog_answers_the_plugin_that_added_a_type_and_sorts_by_group_then_type():
    mine = FlowStepRegistry()
    register_built_in_steps(mine)
    mine.register(FlowStepType(type="demo.echo", title="Echo", group="demo", ports=["out"], config_schema={"type": "object", "properties": {}}), "demo")
    catalog = mine.catalog()
    assert next(e for e in catalog if e["type"] == "demo.echo")["plugin"] == "demo"
    keys = [f"{e['group']}/{e['type']}" for e in catalog]
    assert keys == sorted(keys)
    assert mine.unregister("demo.echo") is True
    assert mine.has("demo.echo") is False


def test_register_replaces_a_type_of_the_same_name():
    mine = FlowStepRegistry()
    mine.register(FlowStepType(type="demo.a", title="A", group="demo", ports=["out"], config_schema={}))
    mine.register(FlowStepType(type="demo.a", title="A2", group="demo", ports=["out"], config_schema={}), "demo")
    assert mine.get("demo.a").title == "A2"
    assert mine.plugin_of("demo.a") == "demo"


def test_this_slice_only_stores_the_type_names_it_is_given():
    mine = FlowStepRegistry()
    mine.register(FlowStepType(type="messaging.send", title="Send", group="messaging", ports=["out"], config_schema={}), "messaging")
    assert mine.has("messaging.send") is True
