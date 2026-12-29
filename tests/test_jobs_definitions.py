"""Runtime job definitions: the shared vectors of ``2026-12-24-jobs-definition-vectors.json`` (validate, read, write, the example files)."""

from __future__ import annotations

import json
import os
from typing import Any, Optional

import pytest

from qodalis_server_jobs.definitions.job_yaml import read_job_yaml, write_job_yaml
from qodalis_server_jobs.definitions.model import canonicalize_job, validate_job

FIXTURES = os.path.join(os.path.dirname(__file__), "fixtures", "flows")
with open(os.path.join(FIXTURES, "2026-12-24-jobs-definition-vectors.json"), encoding="utf-8") as f:
    V = json.load(f)


class FakeFlows:
    """The flows plugin as the vectors describe it: the step kinds it knows; an expression containing ``((`` is an error."""

    def __init__(self, steps: list[dict]) -> None:
        self.steps = {s["type"]: s for s in steps}

    def check_expression(self, expression: str) -> Optional[str]:
        return "unexpected (" if "((" in expression else None

    def step_kind(self, step_type: str) -> Optional[dict]:
        return self.steps.get(step_type)

    def check_step_config(self, step_type: str, config: dict) -> list[dict]:
        return []


def context(name: str) -> tuple[Any, bool]:
    """``(flows, defer_flows)`` for a vector's ``context``: ``flows``, ``none`` (no flows plugin) or ``deferred``."""
    if name == "flows":
        return FakeFlows(V["flows"]["steps"]), False
    return None, name == "deferred"


def p(group: str) -> list[Any]:
    return [pytest.param(v, id=v["name"][:70]) for v in V[group]]


@pytest.mark.parametrize("v", p("validate"))
def test_validate(v: dict) -> None:
    flows, defer = context(v["context"])
    issues = validate_job(canonicalize_job(v["definition"]), flows, defer)
    assert {(i["code"], i["field"], i.get("severity", "error")) for i in issues} == {(i["code"], i["field"], i.get("severity", "error")) for i in v["issues"]}


@pytest.mark.parametrize("v", p("read"))
def test_read(v: dict) -> None:
    flows, defer = context(v["context"])
    result = read_job_yaml(v["yaml"], flows, defer)
    if "errors" in v:
        assert {(e["line"], e["column"], e["code"]) for e in result["errors"]} == {(e["line"], e["column"], e["code"]) for e in v["errors"]}
    else:
        assert result["errors"] == []
        assert [j["definition"] for j in result["jobs"]] == v["definitions"]


@pytest.mark.parametrize("v", p("write"))
def test_write(v: dict) -> None:
    assert write_job_yaml(v["definitions"]) == v["yaml"]
    flows, defer = context(v.get("context", "flows"))
    back = read_job_yaml(v["yaml"], flows, defer)
    assert back["errors"] == [] and [j["definition"] for j in back["jobs"]] == v["definitions"]


@pytest.mark.parametrize("v", [pytest.param(v, id=v["file"]) for v in V["examples"]])
def test_example_files(v: dict) -> None:
    flows, defer = context(v["context"])
    assert read_job_yaml(v["yaml"], flows, defer)["jobs"][0]["definition"] == v["definition"]
    written = write_job_yaml([v["definition"]])
    assert written == v["writes"]
    assert read_job_yaml(written, flows, defer)["jobs"][0]["definition"] == v["definition"]
    on_disk = open(os.path.join(FIXTURES, "flows-examples", v["file"]), encoding="utf-8").read()
    assert on_disk == v["yaml"]
