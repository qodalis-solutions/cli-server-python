"""The definition model: canonical form (contract section 4) and durations."""

from __future__ import annotations

import copy
import json

from qodalis_server_flows.model import canonicalize, parse_duration
from qodalis_server_flows.steps.registry import FlowStepRegistry, register_built_in_steps

registry = FlowStepRegistry()
register_built_in_steps(registry)


def test_parse_duration_reads_a_number_and_a_unit_ms_s_m_h_d_fractions_allowed():
    assert parse_duration("250ms") == 250
    assert parse_duration("90s") == 90_000
    assert parse_duration("5m") == 300_000
    assert parse_duration("1.5h") == 5_400_000
    assert parse_duration("2d") == 172_800_000
    assert parse_duration("0.5s") == 500


def test_parse_duration_refuses_anything_else():
    for text in ["90", "5 m", "s", "-5s", "1e3s", ".5s", "5x", "", "1h30m", " 5m", "5m\n", "٥m"]:
        assert parse_duration(text) is None, text
    assert parse_duration(90) is None
    assert parse_duration(None) is None
    assert parse_duration(True) is None


def messy():
    return {
        "schema": 1,
        "nodes": [
            {"id": "a", "type": "control.set", "config": {"values": {"n": 1}}, "policy": {"retries": 0, "retryDelay": "30s", "retryStrategy": "fixed", "timeout": "5m", "onError": "fail"}},
            {"id": "sw", "type": "control.switch", "config": {"value": "vars.n", "cases": ["x", "y"]}, "name": "Pick", "position": {"x": 1, "y": 2}},
            {"id": "trigger", "type": "trigger.manual", "config": {}},
            {"id": "h", "type": "action.http", "config": {"url": "https://example.com"}, "policy": {"timeout": "30s", "retries": 2}},
            {"id": "end", "type": "control.end", "config": {}},
        ],
        "edges": [
            {"id": "z9", "from": "sw", "port": "default", "to": "end"},
            {"id": "z8", "from": "sw", "port": "case:y", "to": "h"},
            {"id": "q", "from": "trigger", "port": "out", "to": "a"},
            {"id": "z7", "from": "h", "port": "error", "to": "end"},
            {"id": "r", "from": "a", "port": "out", "to": "sw"},
            {"id": "z6", "from": "sw", "port": "case:x", "to": "end"},
            {"id": "s", "from": "h", "port": "out", "to": "end"},
        ],
        "variables": {},
        "permissions": [],
        "limits": {"maxConcurrentRuns": 10, "overlap": "queue", "maxQueued": 1000},
    }


def test_canonicalize_puts_the_trigger_node_first_and_keeps_the_other_nodes_in_the_order_given():
    assert [n["id"] for n in canonicalize(messy(), registry)["nodes"]] == ["trigger", "a", "sw", "h", "end"]


def test_canonicalize_orders_edges_by_their_from_node_then_by_port_order_and_numbers_them():
    edges = canonicalize(messy(), registry)["edges"]
    assert [f"{e['id']} {e['from']}.{e['port']}" for e in edges] == [
        "e1 trigger.out", "e2 a.out", "e3 sw.case:x", "e4 sw.case:y", "e5 sw.default", "e6 h.out", "e7 h.error",
    ]


def test_canonicalize_does_not_write_defaults():
    out = canonicalize(messy(), registry)
    assert "variables" not in out and "permissions" not in out and "limits" not in out
    assert out["nodes"][1] == {"id": "a", "type": "control.set", "config": {"values": {"n": 1}}}
    # action.http: 30s is its default timeout, retries 2 is not
    assert out["nodes"][3] == {"id": "h", "type": "action.http", "config": {"url": "https://example.com"}, "policy": {"retries": 2}}


def test_canonicalize_writes_only_what_differs_from_the_defaults_and_keeps_a_name_and_a_position():
    given = messy()
    given["variables"] = {"region": "eu"}
    given["permissions"] = ["http:request"]
    given["limits"] = {"maxConcurrentRuns": 3, "overlap": "queue", "maxQueued": 1000}
    given["nodes"][3]["policy"] = {"timeout": "5m", "onError": "branch"}
    out = canonicalize(given, registry)
    assert out["variables"] == {"region": "eu"} and out["permissions"] == ["http:request"]
    assert out["limits"] == {"maxConcurrentRuns": 3}
    # 5m is not the http default (30s); onError branch is the default when an error edge exists
    assert out["nodes"][3]["policy"] == {"timeout": "5m"}
    assert out["nodes"][2]["name"] == "Pick" and out["nodes"][2]["position"] == {"x": 1, "y": 2}


def test_on_error_fail_is_the_default_without_an_error_edge_and_is_written_with_one():
    given = messy()
    given["nodes"][0]["policy"] = {"onError": "branch"}
    assert canonicalize(given, registry)["nodes"][1]["policy"] == {"onError": "branch"}
    given["nodes"][3]["policy"] = {"onError": "fail"}
    assert canonicalize(given, registry)["nodes"][3]["policy"] == {"onError": "fail"}


def test_a_default_given_as_a_float_is_still_a_default():
    given = messy()
    given["nodes"][0]["policy"] = {"retries": 0.0}
    given["limits"] = {"maxConcurrentRuns": 10.0}
    out = canonicalize(given, registry)
    assert "policy" not in out["nodes"][1] and "limits" not in out


def test_config_and_edges_are_always_there_empty_when_empty():
    out = canonicalize({"schema": 1, "nodes": [{"id": "trigger", "type": "trigger.manual"}], "edges": None}, registry)
    assert out == {"schema": 1, "nodes": [{"id": "trigger", "type": "trigger.manual", "config": {}}], "edges": []}


def test_keeps_a_configs_own_values_as_written_defaults_included():
    out = canonicalize({"schema": 1, "nodes": [{"id": "trigger", "type": "trigger.manual", "config": {}}, {"id": "n", "type": "action.notify", "config": {"severity": "info", "title": "T", "message": "M"}}], "edges": []}, registry)
    assert out["nodes"][1]["config"] == {"severity": "info", "title": "T", "message": "M"}


def test_is_idempotent_and_does_not_change_its_input():
    given = messy()
    snapshot = copy.deepcopy(given)
    once = canonicalize(given, registry)
    assert given == snapshot
    assert canonicalize(once, registry) == once
    assert json.dumps(canonicalize(once, registry)) == json.dumps(once)
