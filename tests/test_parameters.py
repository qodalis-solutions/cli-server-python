"""The shared parameter model (contract 7b) against ``2026-12-24-parameters-vectors.json``, and the run-kind and actors checks."""

from __future__ import annotations

import json
import os
from typing import Any

import pytest

from qodalis_cli_server_abstractions import (
    ParameterValuesError,
    actors_match,
    canonicalize_parameters,
    check_parameter_values,
    parameters_to_schema,
    validate_actors,
    validate_parameters,
    validate_run_kind,
)

with open(os.path.join(os.path.dirname(__file__), "fixtures", "flows", "2026-12-24-parameters-vectors.json"), encoding="utf-8") as f:
    VECTORS = json.load(f)


def ids(group: str) -> list[Any]:
    return [pytest.param(v, id=v["name"][:60]) for v in VECTORS[group]]


@pytest.mark.parametrize("v", ids("validate"))
def test_validate(v: dict) -> None:
    kwargs = {"field": v["field"]} if "field" in v else {}
    issues = validate_parameters(v.get("params"), absent="params" not in v, **kwargs)
    assert {(i["code"], i["field"]) for i in issues} == {(i["code"], i["field"]) for i in v["issues"]}
    assert all(i["severity"] == "error" for i in issues)


@pytest.mark.parametrize("v", ids("canonical"))
def test_canonical(v: dict) -> None:
    result = canonicalize_parameters(v["params"])
    assert result == v["result"]
    assert [list(p.keys()) for p in result] == [list(p.keys()) for p in v["result"]]


@pytest.mark.parametrize("v", ids("schema"))
def test_schema(v: dict) -> None:
    assert parameters_to_schema(v.get("params")) == v["schema"]


@pytest.mark.parametrize("v", ids("check"))
def test_check(v: dict) -> None:
    if "error" in v:
        with pytest.raises(ParameterValuesError) as err:
            check_parameter_values(v.get("params"), v.get("values"))
        assert (err.value.code, err.value.field) == (v["error"]["code"], v["error"]["field"])
    else:
        assert check_parameter_values(v.get("params"), v.get("values")) == v["result"]


def test_the_run_kinds_are_checked_once() -> None:
    assert validate_run_kind({"type": "command", "commands": ["echo hi"]}) == []
    assert [i["field"] for i in validate_run_kind({"type": "command", "commands": []}, "run")] == ["run.commands"]
    assert validate_run_kind({"type": "http", "url": "https://example.com/x", "method": "post", "expectStatus": [200, "2xx"]}) == []
    assert [i["field"] for i in validate_run_kind({"type": "http", "url": "ftp://x", "method": "NOPE", "expectStatus": ["7xx"]})] == ["run.url", "run.method", "run.expectStatus"]
    assert validate_run_kind({"type": "http", "url": "https://{{ host }}/x", "method": "{{ m }}"}) == []
    assert [i["field"] for i in validate_run_kind({"type": "flow", "input": 1, "wait": "x"})] == ["run.flow", "run.input", "run.wait"]


def test_actors_match_users_groups_and_permissions_without_case() -> None:
    actors = {"users": ["Ann"], "groups": ["Finance"], "permission": "flows:run"}
    assert actors_match(actors, {"userName": "ann"}) and actors_match(actors, {"groups": ["finance"]}) and actors_match(actors, {"permissions": ["flows:*"]})
    assert not actors_match(actors, {"userName": "bob"}) and not actors_match({}, {"userName": "ann"})
    assert [i["field"] for i in validate_actors({"users": "x", "nope": 1, "permission": "a b"})] == ["actors.nope", "actors.users", "actors.permission"]
