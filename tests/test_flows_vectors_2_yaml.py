"""The second set of YAML vectors (2026-12-24-flows-yaml-vectors-2.json): read, write byte for byte, round trips, error positions."""

from __future__ import annotations

import json
import os

import pytest

from qodalis_server_flows.flow_yaml.read import read_flow_yaml
from qodalis_server_flows.flow_yaml.write import write_flow_yaml
from qodalis_server_flows.steps.registry import FlowStepRegistry, register_built_in_steps
from qodalis_server_flows.tasks.step import create_task_step
from qodalis_server_abstractions import FlowStepType

_DIR = os.path.join(os.path.dirname(__file__), "fixtures", "flows")
_FIRST = json.load(open(os.path.join(_DIR, "2026-12-24-flows-yaml-vectors.json"), encoding="utf-8"))
_DOC = json.load(open(os.path.join(_DIR, "2026-12-24-flows-yaml-vectors-2.json"), encoding="utf-8"))
_PERMISSIONS = [*_FIRST["permissions"], *_DOC["permissions"]]


def _registry() -> FlowStepRegistry:
    registry = FlowStepRegistry()
    register_built_in_steps(registry)
    registry.register(create_task_step(None), "flows")
    for step in [*_FIRST["steps"], *_DOC["steps"]]:
        registry.register(FlowStepType(
            type=step["type"], title=step["title"], group=step["group"], ports=step["ports"], config_schema=step["configSchema"],
            required_permissions=step.get("requiredPermissions", []),
        ), step["type"].split(".")[0])
    return registry


REGISTRY = _registry()


def _read(text: str) -> dict:
    return read_flow_yaml(text, REGISTRY, {"has_permission": lambda p: p in _PERMISSIONS})


def _strip(flow: dict) -> dict:
    return {k: v for k, v in flow.items() if k not in ("line", "issues")}


def _key(e: dict) -> str:
    return e["code"] if e.get("line") is None else f"{e['line']}:{e['column']} {e['code']}"


@pytest.mark.parametrize("case", _DOC["read"], ids=[c["name"] for c in _DOC["read"]])
def test_read(case):
    result = _read(case["yaml"])
    if case.get("errors"):
        assert sorted(_key(e) for e in result["errors"]) == sorted(_key(e) for e in case["errors"])
        assert result["flows"] == []
    else:
        assert result["errors"] == []
        assert [_strip(f) for f in result["flows"]] == case["flows"]


@pytest.mark.parametrize("case", _DOC["write"], ids=[c["name"] for c in _DOC["write"]])
def test_write_byte_for_byte_and_reads_back(case):
    assert write_flow_yaml([case["flow"]], REGISTRY) == case["yaml"]
    back = _read(case["yaml"])
    assert back["errors"] == []
    assert [_strip(f) for f in back["flows"]] == [json.loads(json.dumps(case["flow"]))]
