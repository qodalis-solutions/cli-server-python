"""The step ``cache`` option and ``cache.invalidate`` in YAML: read, write, round trip, catalog, validation messages."""

from __future__ import annotations

from qodalis_server_flows.flow_yaml import read_flow_yaml, write_flow_yaml
from qodalis_server_flows.steps.registry import FlowStepRegistry, register_built_in_steps

REGISTRY = FlowStepRegistry()
register_built_in_steps(REGISTRY)

DOC = """name: rates
title: Rates
permissions: [http:request, flows:cache]
trigger:
  type: manual
steps:
  - id: rate
    type: http
    url: https://example.com/rate
    cache:
      key: "{{ trigger.input.code }}"
      ttl_seconds: 300
  - id: drop
    type: invalidate_cache
    namespace: flows.steps
    tags: [flow:other]
  - id: done
    type: end
"""


def read(text: str, **options):
    return read_flow_yaml(text, REGISTRY, options)


def test_reads_cache_ttl_seconds_and_the_short_name_invalidate_cache_writes_them_back_the_same():
    got = read(DOC, cache_namespaces=lambda: [])
    assert got["errors"] == []
    nodes = got["flows"][0]["definition"]["nodes"]
    assert next(n for n in nodes if n["id"] == "rate")["config"]["cache"] == {"key": "{{ trigger.input.code }}", "ttlSeconds": 300}
    drop = next(n for n in nodes if n["id"] == "drop")
    assert drop["type"] == "cache.invalidate" and drop["config"] == {"namespace": "flows.steps", "tags": ["flow:other"]}
    written = write_flow_yaml([{"name": "rates", "title": "Rates", "definition": got["flows"][0]["definition"]}], REGISTRY)
    assert "ttl_seconds: 300" in written and "type: invalidate_cache" in written
    again = read(written, cache_namespaces=lambda: [])
    assert again["errors"] == []
    assert again["flows"][0]["definition"] == got["flows"][0]["definition"]


def test_a_cache_on_a_post_names_the_problem():
    bad = DOC.replace("type: http\n", "type: http\n    method: POST\n")
    errors = read(bad)["errors"]
    assert any("only for method GET" in e["message"] for e in errors), errors


def test_a_namespace_of_another_plugin_is_refused_unless_the_option_lists_it():
    other = DOC.replace("namespace: flows.steps", "namespace: content")
    assert "namespace" in [e.get("field") for e in read(other)["errors"]]
    assert read(other, cache_namespaces=lambda: ["content"])["errors"] == []


def test_the_catalog_shows_the_cache_option_of_the_http_and_command_steps_and_the_new_step():
    catalog = REGISTRY.catalog()
    for type_ in ("action.http", "action.command"):
        entry = next(e for e in catalog if e["type"] == type_)
        cache = entry["configSchema"]["properties"]["cache"]
        assert cache["type"] == "object" and cache["required"] == ["key", "ttlSeconds"]
        assert cache["properties"]["ttlSeconds"] == {"type": "integer", "title": "Lifetime (seconds)", "minimum": 1, "maximum": 86400}
        assert entry["outputSchema"]["properties"]["cached"]["type"] == "boolean"
    invalidate = next(e for e in catalog if e["type"] == "cache.invalidate")
    assert invalidate["group"] == "action" and invalidate["requiredPermissions"] == ["flows:cache"] and invalidate["ports"] == ["out"]
    assert list(invalidate["configSchema"]["properties"]) == ["namespace", "tags", "keys"]
