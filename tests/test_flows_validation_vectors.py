"""The shared validation vectors (contract section 4): every case must pass, none skipped."""

from __future__ import annotations

import copy
import json
import os

import pytest

from qodalis_server_abstractions import FlowStepType
from qodalis_server_flows.steps.registry import FlowStepRegistry, register_built_in_steps
from qodalis_server_flows.validate import FlowValidationContext, is_valid, validate_definition

_DOC = json.load(open(os.path.join(os.path.dirname(__file__), "fixtures", "flows", "2026-12-24-flows-validation-vectors.json"), encoding="utf-8"))


def make_registry() -> FlowStepRegistry:
    registry = FlowStepRegistry()
    register_built_in_steps(registry)
    for step in _DOC["steps"]:
        available = step.get("available", True)
        registry.register(FlowStepType(
            type=step["type"], title=step["title"], group=step["group"], ports=step["ports"], config_schema=step["configSchema"],
            required_permissions=step.get("requiredPermissions", []), available=(lambda a=available: a),
        ), "demo")
    return registry


def make_context() -> FlowValidationContext:
    permissions = set(_DOC["permissions"])
    by_command = _DOC["commandPermissions"]
    return FlowValidationContext(
        has_permission=lambda name: name in permissions,
        command_permissions=lambda command: ["commands:execute", *by_command.get(command.split()[0] if command.split() else "", [])],
    )


_MEMBERS = ("code", "nodeId", "edgeId", "field", "severity")


def _matches(actual: dict, expected: dict) -> bool:
    return all(m not in expected or actual.get(m, "error" if m == "severity" else None) == expected[m] for m in _MEMBERS)


@pytest.mark.parametrize("case", _DOC["cases"], ids=[c["name"] for c in _DOC["cases"]])
def test_vector(case):
    actual = validate_definition(copy.deepcopy(case["definition"]), make_registry(), make_context())
    # A set: each expected issue matches one distinct actual issue and nothing else is reported
    rest = list(actual)
    unmatched = []
    for expected in case["issues"]:
        at = next((i for i, a in enumerate(rest) if _matches(a, expected)), -1)
        if at >= 0:
            rest.pop(at)
        else:
            unmatched.append(expected)
    assert {"unmatched": unmatched, "extra": [{k: v for k, v in i.items() if k != "message"} for i in rest]} == {"unmatched": [], "extra": []}
    assert is_valid(actual) == (not any(i.get("severity", "error") == "error" for i in case["issues"]))
