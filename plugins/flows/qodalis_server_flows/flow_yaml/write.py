"""The server's own YAML writer, so every server produces the same bytes (contract section 8, "Writing")."""

from __future__ import annotations

import functools
from typing import Any, Optional

from qodalis_server_abstractions.js_compat import is_number, js_number_to_string, ordered_keys, utf16_compare

from ..model import TRIGGER_NODE_ID
from qodalis_server_abstractions.definitions import actors_empty

from ..model import canonical_actors
from ..tasks.model import task_ports
from .names import camel_to_snake, is_built_in_type, port_keys_of, short_type_name
from qodalis_server_abstractions.definitions.definition_yaml import Ordered, emit_yaml_map as _emit_map, emit_yaml_seq as _emit_seq, yaml_scalar_text as _scalar_text
from qodalis_server_abstractions.definitions.definition_yaml import _entries


def _ordered_config(step_type: str, config: dict[str, Any], registry: Any, skip: tuple[str, ...] = ()) -> list[tuple[str, Any]]:
    """The config keys of a type in the order of its schema, then the others by UTF-16 code units."""
    step = registry.get(step_type) if registry is not None else None
    properties = (step.config_schema or {}).get("properties") if step is not None else None
    known = list(properties.keys()) if isinstance(properties, dict) else []
    keys = [k for k in config if k not in skip]
    first = [k for k in known if k in keys]
    rest = sorted((k for k in keys if k not in known), key=functools.cmp_to_key(utf16_compare))
    return [(k, _cache_for_yaml(config[k]) if k == "cache" else config[k]) for k in [*first, *rest]]


def _cache_for_yaml(value: Any) -> Any:
    """The ``cache`` option of a step as written: ``{ key, ttl_seconds }``."""
    if not isinstance(value, dict):
        return value
    out: dict[str, Any] = {}
    if "key" in value:
        out["key"] = value["key"]
    if "ttlSeconds" in value:
        out["ttl_seconds"] = value["ttlSeconds"]
    for k, v in value.items():
        if k not in ("key", "ttlSeconds"):
            out[k] = v
    return out


def _target(edges: list[dict[str, Any]], source: str, port: str) -> Optional[str]:
    for e in edges:
        if e["from"] == source and e["port"] == port:
            return e["to"]
    return None


def _outcome_map(outcome: dict[str, Any], nxt: str) -> Ordered:
    """An outcome as written: name, title, style, the others by code units, then ``next``."""
    m = Ordered()
    first = ["name", "title", "style"]
    for k in first:
        if outcome.get(k) is not None:
            m[k] = outcome[k]
    for k in sorted((k for k in outcome if k not in first and k != "next" and outcome[k] is not None), key=functools.cmp_to_key(utf16_compare)):
        m[k] = outcome[k]
    m["next"] = nxt
    return m


def _step_map(node: dict[str, Any], index: int, steps: list[dict[str, Any]], edges: list[dict[str, Any]], registry: Any) -> Ordered:
    m = Ordered()
    m["id"] = node["id"]
    if node.get("name") is not None:
        m["name"] = node["name"]
    if node.get("lane") is not None:
        m["lane"] = node["lane"]
    m["type"] = short_type_name(node["type"])
    config = node.get("config") or {}
    following = steps[index + 1]["id"] if index + 1 < len(steps) else None
    node_type = node["type"]
    if is_built_in_type(node_type):
        for k, v in _ordered_config(node_type, config, registry, ("cases",) if node_type == "control.switch" else ()):
            m[camel_to_snake(k)] = v
    else:
        entries = _ordered_config(node_type, config, registry)
        if entries:
            m["with"] = Ordered(entries)
    if node_type == "control.if":
        m["then"] = _target(edges, node["id"], "true") or "end"
        m["else"] = _target(edges, node["id"], "false") or "end"
    elif node_type == "control.switch":
        cases = [str(c) for c in config["cases"]] if isinstance(config.get("cases"), list) else []
        m["cases"] = Ordered((key, _target(edges, node["id"], f"case:{key}") or "end") for key in cases)
        m["default"] = _target(edges, node["id"], "default") or "end"
    elif port_keys_of(node_type, registry.ports(node_type) if registry is not None and registry.has(node_type) else None):
        keys = port_keys_of(node_type, registry.ports(node_type) if registry is not None and registry.has(node_type) else None)
        for o in keys["others"]:
            m[o["key"]] = _target(edges, node["id"], o["port"]) or "end"
        nxt = _target(edges, node["id"], keys["primary"]["port"])
        if nxt is not None:
            if nxt != following:
                m[keys["primary"]["key"]] = nxt
        elif following is not None:
            m[keys["primary"]["key"]] = "end"
    elif node_type == "human.task":
        written = isinstance(config.get("outcomes"), list) and len(config["outcomes"]) > 0
        if written:
            # The wiring is part of each outcome; the timeout port stays a step key
            m["outcomes"] = [_outcome_map(o, _target(edges, node["id"], str(o.get("name") if isinstance(o, dict) else None)) or "end") for o in config["outcomes"]]
            if "timeout" in task_ports(config):
                m["timeout"] = _target(edges, node["id"], "timeout") or "end"
        else:
            for port in task_ports(config):
                m[port] = _target(edges, node["id"], port) or "end"
    elif node_type not in ("control.end", "control.fail"):
        nxt = _target(edges, node["id"], "out")
        if nxt is not None:
            if nxt != following:
                m["next"] = nxt
        elif following is not None:
            m["next"] = "end"
    policy = node.get("policy")
    if policy:
        retry = Ordered()
        if "retries" in policy:
            retry["times"] = policy["retries"]
        if "retryDelay" in policy:
            retry["delay"] = policy["retryDelay"]
        if "retryStrategy" in policy:
            retry["strategy"] = policy["retryStrategy"]
        if retry:
            m["retry"] = retry
        if "timeout" in policy and node_type not in ("human.task", "control.waitForEvent"):
            m["timeout"] = policy["timeout"]
    if node_type not in ("control.end", "control.fail"):
        error_target = _target(edges, node["id"], "error")
        if policy and policy.get("onError") in ("continue", "fail"):
            m["on_error"] = policy["onError"]
        elif error_target is not None:
            m["on_error"] = error_target
    return m


def _trigger_map(node: dict[str, Any], first_step: Optional[str], edges: list[dict[str, Any]], registry: Any) -> Ordered:
    m = Ordered()
    m["type"] = short_type_name(node["type"])
    if node.get("name") is not None:
        m["name"] = node["name"]
    if node.get("lane") is not None:
        m["lane"] = node["lane"]
    for k, v in _ordered_config(node["type"], node.get("config") or {}, registry):
        m[camel_to_snake(k)] = v
    nxt = _target(edges, node["id"], "out")
    if nxt is not None:
        if nxt != first_step:
            m["next"] = nxt
    elif first_step is not None:
        m["next"] = "end"
    return m


def _document_map(flow: dict[str, Any], registry: Any) -> Ordered:
    definition = flow["definition"]
    doc = Ordered()
    doc["name"] = flow["name"]
    doc["title"] = flow["title"]
    if flow.get("description"):
        doc["description"] = flow["description"]
    if flow.get("enabled") is not None:
        doc["enabled"] = flow["enabled"]
    if definition.get("permissions"):
        doc["permissions"] = definition["permissions"]
    if definition.get("runners") and not actors_empty(definition["runners"]):
        doc["runners"] = canonical_actors(definition["runners"])
    if isinstance(definition.get("scope"), dict):
        scope = Ordered()
        scope["plugin"] = definition["scope"].get("plugin")
        scope["id"] = definition["scope"].get("id")
        doc["scope"] = scope
    if definition.get("variables"):
        doc["variables"] = definition["variables"]
    limits = definition.get("limits")
    if limits:
        m = Ordered()
        if "maxConcurrentRuns" in limits:
            m["max_concurrent_runs"] = limits["maxConcurrentRuns"]
        if "overlap" in limits:
            m["overlap"] = limits["overlap"]
        if "maxQueued" in limits:
            m["max_queued"] = limits["maxQueued"]
        if m:
            doc["limits"] = m
    nodes = definition.get("nodes") or []
    edges = definition.get("edges") or []
    trigger = next((n for n in nodes if n["id"] == TRIGGER_NODE_ID), None)
    steps = [n for n in nodes if n is not trigger]
    if trigger is not None:
        doc["trigger"] = _trigger_map(trigger, steps[0]["id"] if steps else None, edges, registry)
    doc["steps"] = [_step_map(n, i, steps, edges, registry) for i, n in enumerate(steps)]
    positioned = [n for n in nodes if n.get("position") is not None]
    if positioned:
        doc["layout"] = Ordered((n["id"], [n["position"]["x"], n["position"]["y"]]) for n in positioned)
    return doc


def write_flow_yaml(flows: list[dict[str, Any]], registry: Any = None) -> str:
    """Flows as YAML text: the server's own writer.  Several flows are several documents separated by ``---``.  The registry gives
    the order of a type's settings (its schema's); without it they are written by UTF-16 code units."""
    documents = []
    for flow in flows:
        lines: list[str] = []
        _emit_map(_entries(_document_map(flow, registry)), 0, lines)
        documents.append("\n".join(lines) + "\n")
    return "---\n".join(documents)
