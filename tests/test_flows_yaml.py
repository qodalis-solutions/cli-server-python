"""The flows YAML format: reader, writer and schema against the shared vectors (contract section 8), the examples and properties
(ported from the Node reference ``flows-yaml.test.ts``)."""

from __future__ import annotations

import copy
import json
import os
from typing import Any

import pytest

from qodalis_server_flows.flow_yaml import flow_yaml_schema, read_flow_yaml, write_flow_yaml
from qodalis_server_flows.model import canonicalize
from qodalis_server_flows.steps.registry import FlowStepRegistry, register_built_in_steps
from qodalis_server_flows.validate import FlowValidationContext, validate_definition
from qodalis_server_abstractions import FlowStepType

FIXTURES = os.path.join(os.path.dirname(__file__), "fixtures", "flows")


def load(name: str) -> Any:
    with open(os.path.join(FIXTURES, name), encoding="utf-8") as f:
        return json.load(f)


VECTORS = load("2026-12-24-flows-yaml-vectors.json")


def step_type(raw: dict[str, Any]) -> FlowStepType:
    return FlowStepType(
        type=raw["type"], title=raw["title"], group=raw["group"], ports=raw["ports"], config_schema=raw.get("configSchema"),
        description=raw.get("description"), icon=raw.get("icon"), required_permissions=raw.get("requiredPermissions"),
    )


def registry_with(steps: list[dict[str, Any]], schedule: bool = True) -> FlowStepRegistry:
    registry = FlowStepRegistry()
    register_built_in_steps(registry, schedule_available=lambda: schedule)
    for raw in steps:
        registry.register(step_type(raw), raw["type"].split(".")[0])
    return registry


REGISTRY = registry_with(VECTORS["steps"])


def read(text: str, registry: FlowStepRegistry = REGISTRY) -> dict[str, Any]:
    return read_flow_yaml(text, registry, {"has_permission": lambda p: p in VECTORS["permissions"]})


def text_of(case: dict[str, Any]) -> str:
    r = case.get("yamlRepeat")
    return r["prefix"] + r["line"] * r["count"] if r else case["yaml"]


def norm(value: Any) -> Any:
    """Numbers by value, as JavaScript holds them (a double): a whole number beyond 2**53 is the double nearest to it."""
    if isinstance(value, bool) or value is None or isinstance(value, str):
        return value
    if isinstance(value, (int, float)):
        return float(value) if abs(value) > 2 ** 53 else value
    if isinstance(value, list):
        return [norm(v) for v in value]
    return {k: norm(v) for k, v in value.items()}


def strip(flow: dict[str, Any]) -> dict[str, Any]:
    return norm({k: v for k, v in flow.items() if k not in ("line", "issues")})


def key(e: dict[str, Any]) -> str:
    return e["code"] if e.get("line") is None else f"{e['line']}:{e['column']} {e['code']}"


@pytest.mark.parametrize("case", VECTORS["write"], ids=lambda c: c["name"])
def test_writer_vectors(case: dict[str, Any]) -> None:
    flows = case.get("flows") or [case["flow"]]
    assert write_flow_yaml(flows, REGISTRY) == case["yaml"]


@pytest.mark.parametrize("case", VECTORS["read"], ids=lambda c: c["name"])
def test_reader_vectors(case: dict[str, Any]) -> None:
    result = read(text_of(case))
    if case.get("errors") is not None:
        actual = [{"line": e["line"], "column": e["column"], "code": e["code"]} for e in result["errors"]]
        if case.get("firstOnly"):
            assert key(actual[0]) == key(case["errors"][0])
        else:
            expected = sorted(key(e) for e in case["errors"])
            got = sorted(e["code"] if any(x.get("line") is None and x["code"] == e["code"] for x in case["errors"]) else key(e) for e in actual)
            assert got == expected
        assert result["flows"] == []
    else:
        assert result["errors"] == []
        assert [strip(f) for f in result["flows"]] == norm(case["flows"])


@pytest.mark.parametrize("case", [c for c in VECTORS["write"] if not c.get("noReadBack")], ids=lambda c: c["name"])
def test_write_case_reads_back_to_the_same_flow(case: dict[str, Any]) -> None:
    flows = case.get("flows") or [case["flow"]]
    back = read(case["yaml"])
    assert back["errors"] == []
    expected = [{k: v for k, v in f.items() if not (k == "description" and v == "")} for f in flows]
    assert [strip(f) for f in back["flows"]] == norm(expected)


def test_read_of_write_is_the_definition_and_write_of_read_is_the_text_for_engine_and_valid_validation_vectors() -> None:
    engine = load("2026-12-24-flows-engine-vectors.json")
    validation = load("2026-12-24-flows-validation-vectors.json")
    engine_registry = FlowStepRegistry()
    register_built_in_steps(engine_registry)
    validation_registry = registry_with(validation["steps"], schedule=True)
    sets = [("engine", engine_registry, [c["definition"] for c in engine["cases"]]),
            ("validation", validation_registry, [c["definition"] for c in validation["cases"] if not any((i.get("severity") or "error") == "error" for i in c["issues"])])]
    checked = 0
    for label, registry, definitions in sets:
        for raw in definitions:
            definition = canonicalize(copy.deepcopy(raw), registry)
            if any(i["severity"] == "error" for i in validate_definition(definition, registry, FlowValidationContext(has_permission=lambda _p: True))):
                continue
            text = write_flow_yaml([{"name": "rt", "title": "rt", "definition": definition}], registry)
            back = read_flow_yaml(text, registry)
            assert (label, back["errors"]) == (label, [])
            assert back["flows"][0]["definition"] == definition
            assert write_flow_yaml(back["flows"], registry) == text
            checked += 1
    assert checked > 40


@pytest.mark.parametrize("file", ["hello", "weather-check", "welcome-user", "failed-job-alert", "roll-dice"])
def test_example_flows_read_without_errors_and_write_back_to_what_they_read(file: str) -> None:
    registry = FlowStepRegistry()
    register_built_in_steps(registry, schedule_available=lambda: True)
    registry.register(FlowStepType(type="demo.roll_dice", title="Roll dice", group="demo", ports=["out"],
                                   config_schema={"type": "object", "properties": {"sides": {"type": "integer", "default": 6}}},
                                   output_schema={"type": "object", "properties": {"value": {"type": "integer"}}}), "demo")
    with open(os.path.join(FIXTURES, "flows-examples", f"{file}.flow.yaml"), encoding="utf-8") as f:
        text = f.read()
    result = read_flow_yaml(text, registry)
    assert result["errors"] == []
    assert len(result["flows"]) == 1
    again = read_flow_yaml(write_flow_yaml(result["flows"], registry), registry)
    assert again["errors"] == []
    assert again["flows"][0]["definition"] == result["flows"][0]["definition"]


def test_the_schema_lists_the_available_step_types_with_their_settings_with_for_plugin_steps_and_changes_with_the_registry() -> None:
    registry = FlowStepRegistry()
    register_built_in_steps(registry, schedule_available=lambda: False)
    first = flow_yaml_schema(registry)
    assert first["$schema"] == "https://json-schema.org/draft/2020-12/schema"
    step_types = [s["properties"]["type"]["const"] for s in first["properties"]["steps"]["items"]["oneOf"]]
    assert {"set", "if", "switch", "wait", "command", "http", "publish_event", "notify", "end", "fail"} <= set(step_types)
    http = next(s for s in first["properties"]["steps"]["items"]["oneOf"] if s["properties"]["type"]["const"] == "http")
    assert {"url", "method", "expect_status", "next", "on_error", "retry", "timeout"} <= set(http["properties"])
    assert {"id", "type", "url"} <= set(http["required"])
    # trigger.schedule is not available without the jobs plugin
    assert [t["properties"]["type"]["const"] for t in first["properties"]["trigger"]["oneOf"]] == ["event", "manual", "webhook"]
    assert flow_yaml_schema(registry) is first
    before = registry.signature()
    registry.register(FlowStepType(type="demo.shout", title="Shout", group="demo", ports=["out"],
                                   config_schema={"type": "object", "properties": {"text": {"type": "string", "title": "Text", "description": "What to shout"}}, "required": ["text"]}), "demo")
    assert registry.signature() != before
    second = flow_yaml_schema(registry)
    assert second is not first
    shout = next(s for s in second["properties"]["steps"]["items"]["oneOf"] if s["properties"]["type"]["const"] == "demo.shout")
    assert shout["properties"]["with"]["properties"]["text"] == {"type": "string", "title": "Text", "description": "What to shout"}
    assert {"id", "type", "with"} <= set(shout["required"])


# -- property: read(write(d)) equals d and write(read(write(d))) equals write(d) for random canonical definitions ---------------------

def prng(seed: int):
    state = {"a": seed & 0xFFFFFFFF}

    def imul(a: int, b: int) -> int:
        return (a * b) & 0xFFFFFFFF

    def rnd() -> float:
        state["a"] = (state["a"] + 0x6D2B79F5) & 0xFFFFFFFF
        t = state["a"]
        t = imul(t ^ (t >> 15), t | 1)
        t ^= (t + imul(t ^ (t >> 7), t | 61)) & 0xFFFFFFFF
        return ((t ^ (t >> 14)) & 0xFFFFFFFF) / 4294967296

    return rnd


WORDS = ["plain", "yes", "No", "null", "~", "true", "007", "0x1F", "1e3", ".inf", "a: b", "x #y", "- dash", "[x]", "{y}", "", "  pad ", "line1\nline2",
         "tab\there", 'quote"d', "back\\slash", "ünï", "2026-12-24", "12:30:45", "a,b", "end:", "ends\n", "@at", "50%"]
KEYS = ["a", "b c", "x:y", "1", "true", "k-1", "2", "Name", "ü"]


def generate(seed: int) -> dict[str, Any]:
    rnd = prng(seed)

    def pick(items: list[Any]) -> Any:
        return items[int(rnd() * len(items))]

    def integer(lo: int, hi: int) -> int:
        return lo + int(rnd() * (hi - lo + 1))

    def value(depth: int = 0) -> Any:
        kind = integer(0, 4 if depth > 1 else 6)
        if kind == 0:
            return pick(WORDS)
        if kind == 1:
            return integer(-5, 100)
        if kind == 2:
            return rnd() < 0.5
        if kind == 3:
            return None
        if kind == 4:
            return pick([1.5, 0.25, 1000000, 12345.678])
        if kind == 5:
            return [value(depth + 1) for _ in range(integer(0, 3))]
        o: dict[str, Any] = {}
        for _ in range(integer(0, 3)):
            o[pick(KEYS)] = value(depth + 1)
        return o

    def free() -> dict[str, Any]:
        o: dict[str, Any] = {}
        for _ in range(integer(1, 3)):
            o[pick(KEYS)] = value(1)
        return o

    triggers = [
        lambda: {"id": "trigger", "type": "trigger.manual", "config": {} if rnd() < 0.5 else {"inputSchema": {"type": "object", "properties": {"n": {"type": "number"}, "label": {"type": "string", "enum": ["a", "b"]}}}}},
        lambda: {"id": "trigger", "type": "trigger.event", "config": {"event": "store:order.created"} if rnd() < 0.5 else {"event": "store:*", "filter": "data.total > 1"}},
        lambda: {"id": "trigger", "type": "trigger.schedule", "config": {"cron": "0 * * * *"} if rnd() < 0.5 else {"cron": "*/5 1,2 * * *", "timeZone": "Europe/Bucharest"}},
    ]
    permissions: list[str] = []

    def add_permission(p: str) -> None:
        if p not in permissions:
            permissions.append(p)

    count = integer(1, 6)
    ids = [f"s{i + 1}" for i in range(count)]
    nodes: list[dict[str, Any]] = [pick(triggers)()]
    if rnd() < 0.4:
        nodes[0]["name"] = pick([w for w in WORDS if 0 < len(w) < 40 and "\n" not in w])

    def kind_command() -> dict[str, Any]:
        add_permission("commands:execute")
        return {"type": "action.command", "config": {"command": pick(["echo hi", "echo {{ vars.x }}"])}}

    def kind_http() -> dict[str, Any]:
        add_permission("http:request")
        extra = {"method": "POST", "headers": {"X-A": "b"}, "body": pick(WORDS), "expectStatus": [200, "2xx"]} if rnd() < 0.5 else {}
        return {"type": "action.http", "config": {"url": "https://example.com/x", **extra}}

    def kind_publish() -> dict[str, Any]:
        add_permission("events:publish")
        return {"type": "action.publishEvent", "config": {"event": "app:thing", **({"data": free()} if rnd() < 0.5 else {})}}

    kinds = [
        lambda: {"type": "control.set", "config": {"values": free()}},
        lambda: {"type": "control.if", "config": {"condition": "vars.n > 1"}},
        lambda: {"type": "control.switch", "config": {"value": "trigger.data.kind", "cases": ["a", "b", "c"][: integer(1, 3)]}},
        lambda: {"type": "control.wait", "config": {"duration": pick(["5s", "1m", "1.5h"])}},
        kind_command, kind_http, kind_publish,
        lambda: {"type": "action.notify", "config": {"title": pick(WORDS) or "t", "message": "m", **({"severity": "warning", "link": "/x"} if rnd() < 0.5 else {})}},
        lambda: {"type": "control.end", "config": {} if rnd() < 0.5 else {"output": free()}},
        lambda: {"type": "control.fail", "config": {"message": pick(WORDS) or "m"}},
    ]
    edges: list[dict[str, Any]] = []
    first = ids[0]
    if rnd() < 0.85:
        edges.append({"from": "trigger", "to": first, "port": "out"})
    for i, step_id in enumerate(ids):
        node: dict[str, Any] = {"id": step_id, **pick(kinds)()}
        if rnd() < 0.2:
            node["name"] = pick(["Step", "ü step", "a: b"])
        later = ids[i + 1:]

        def target() -> Any:
            return pick(later) if rnd() < 0.8 and later else None

        if node["type"] == "control.if":
            ports = ["true", "false"]
        elif node["type"] == "control.switch":
            ports = [*(f"case:{c}" for c in node["config"]["cases"]), "default"]
        elif node["type"] in ("control.end", "control.fail"):
            ports = []
        else:
            ports = ["out"]
        for port in ports:
            to = target()
            if to:
                edges.append({"from": step_id, "to": to, "port": port})
        if node["type"] not in ("control.end", "control.fail"):
            roll = rnd()
            if roll < 0.2 and later:
                edges.append({"from": step_id, "to": pick(later), "port": "error"})
                node["policy"] = {"onError": "branch"}
            elif roll < 0.3:
                node["policy"] = {"onError": pick(["continue", "fail"])}
            if rnd() < 0.3:
                node["policy"] = {**node.get("policy", {}), "retries": integer(1, 3), "retryDelay": pick(["10s", "1m"]), "retryStrategy": pick(["linear", "exponential"])}
            if rnd() < 0.2:
                node["policy"] = {**node.get("policy", {}), "timeout": pick(["2m", "10s"])}
        if rnd() < 0.3:
            node["position"] = {"x": integer(0, 500), "y": integer(0, 500)}
        nodes.append(node)
    if rnd() < 0.3:
        nodes[0]["position"] = {"x": 0, "y": 0}
    definition: dict[str, Any] = {"schema": 1, "nodes": nodes, "edges": [{"id": f"x{i}", **e} for i, e in enumerate(edges)]}
    if permissions:
        definition["permissions"] = permissions
    if rnd() < 0.3:
        definition["variables"] = free()
    if rnd() < 0.3:
        limits: dict[str, Any] = {"maxConcurrentRuns": integer(1, 5)}
        if rnd() < 0.5:
            limits["overlap"] = "skip"
        if rnd() < 0.5:
            limits["maxQueued"] = integer(1, 50)
        definition["limits"] = limits
    return definition


def test_200_random_canonical_definitions_round_trip() -> None:
    registry = FlowStepRegistry()
    register_built_in_steps(registry, schedule_available=lambda: True)
    for seed in range(1, 201):
        definition = canonicalize(generate(seed), registry)
        errors = [i for i in validate_definition(definition, registry, FlowValidationContext(has_permission=lambda _p: True)) if i["severity"] == "error"]
        assert not errors, f"seed {seed} generated an invalid definition: {errors}"
        text = write_flow_yaml([{"name": "gen", "title": f"Generated {seed}", "definition": definition}], registry)
        back = read_flow_yaml(text, registry)
        assert back["errors"] == [], f"seed {seed}: {back['errors']}\n{text}"
        assert back["flows"][0]["definition"] == definition, f"seed {seed}\n{text}"
        assert write_flow_yaml(back["flows"], registry) == text, f"seed {seed}"
