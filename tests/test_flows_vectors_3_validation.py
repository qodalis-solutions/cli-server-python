"""The third set of validation vectors (2026-12-25-flows-validation-vectors-3.json): the rules of the code review of 2026-12-25 (contract section 22)."""

from __future__ import annotations

import copy
import json
import os

import pytest

from qodalis_server_flows.steps.registry import FlowStepRegistry, register_built_in_steps
from qodalis_server_flows.tasks.step import create_task_step
from qodalis_server_flows.validate import FlowValidationContext, is_valid, validate_definition
from qodalis_server_abstractions import FlowStepType

_DIR = os.path.join(os.path.dirname(__file__), "fixtures", "flows")
_FIRST = json.load(open(os.path.join(_DIR, "2026-12-24-flows-validation-vectors.json"), encoding="utf-8"))
_DOC = json.load(open(os.path.join(_DIR, "2026-12-25-flows-validation-vectors-3.json"), encoding="utf-8"))


def make_registry() -> FlowStepRegistry:
    registry = FlowStepRegistry()
    register_built_in_steps(registry)
    registry.register(create_task_step(None), "flows")
    for step in [*_FIRST["steps"], *_DOC["steps"]]:
        available = step.get("available", True)
        registry.register(FlowStepType(
            type=step["type"], title=step["title"], group=step["group"], ports=step["ports"], config_schema=step["configSchema"],
            required_permissions=step.get("requiredPermissions", []), available=(lambda a=available: a),
            **({"secrets": step["secrets"]} if "secrets" in step else {}),
        ), "x")
    return registry


def make_context() -> FlowValidationContext:
    permissions = {*_FIRST["permissions"], *_DOC["extraPermissions"]}
    by_command = _FIRST["commandPermissions"]
    return FlowValidationContext(
        has_permission=lambda name: name in permissions,
        command_permissions=lambda command: list(by_command.get(command.split()[0] if command.split() else "", [])),
        max_run_days=_DOC["maxRunDays"],
        reserved_event_type=lambda type_: type_ in _DOC["reservedEvents"],
    )


_MEMBERS = ("code", "nodeId", "edgeId", "field", "severity")


def _matches(actual: dict, expected: dict) -> bool:
    return all(m not in expected or actual.get(m, "error" if m == "severity" else None) == expected[m] for m in _MEMBERS)


@pytest.mark.parametrize("case", _DOC["cases"], ids=[f"{i}: {c['name']}" for i, c in enumerate(_DOC["cases"])])
def test_vector(case):
    actual = validate_definition(copy.deepcopy(case["definition"]), make_registry(), make_context())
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
