"""The server's own YAML writer, so every server produces the same bytes (contract section 8, "Writing")."""

from __future__ import annotations

import functools
from typing import Any, Optional

from qodalis_cli_server_abstractions.js_compat import is_number, js_number_to_string, ordered_keys, utf16_compare

from ..model import TRIGGER_NODE_ID
from .names import camel_to_snake, is_built_in_type, short_type_name
from .scalars import double_quoted, is_control, needs_quotes


class Ordered(dict):
    """A map written in the order it was built (the writer's own structure); a plain ``dict`` is data and is written in the key order
    JavaScript gives an object (whole-number keys first, ascending)."""


def _entries(value: dict) -> list[tuple[str, Any]]:
    keys = list(value.keys()) if isinstance(value, Ordered) else ordered_keys(value)
    return [(k, value[k]) for k in keys]


def _is_scalar(value: Any) -> bool:
    return not isinstance(value, (dict, list))


def _scalar_text(value: Any, in_flow: bool = False) -> str:
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "true" if value else "false"
    if is_number(value):
        return js_number_to_string(value) if value == value and abs(value) != float("inf") else "null"
    s = str(value)
    return double_quoted(s) if needs_quotes(s, in_flow) else s


def _key_text(key: str) -> str:
    return double_quoted(key) if needs_quotes(key) else key


def _literal_lines(s: str) -> Optional[tuple[str, list[str]]]:
    """A string with newlines as a literal block's lines, or ``None`` when it has to be double-quoted (rule 6)."""
    if "\n" not in s or s.startswith("\n") or s.endswith("\n\n"):
        return None
    if any(c != "\n" and is_control(c) for c in s):
        return None
    keeps = s.endswith("\n")
    lines = (s[:-1] if keeps else s).split("\n")
    if any(line.startswith(" ") or (line != line.rstrip()) for line in lines):
        return None
    return ("|" if keeps else "|-", lines)


def _emit_map(entries: list[tuple[str, Any]], indent: int, out: list[str]) -> None:
    pad = " " * indent
    for key, value in entries:
        k = _key_text(key)
        if isinstance(value, dict):
            children = _entries(value)
            if not children:
                out.append(f"{pad}{k}: {{}}")
            else:
                out.append(f"{pad}{k}:")
                _emit_map(children, indent + 2, out)
        elif isinstance(value, list):
            if not value:
                out.append(f"{pad}{k}: []")
            elif all(_is_scalar(v) for v in value):
                out.append(f"{pad}{k}: [{', '.join(_scalar_text(v, True) for v in value)}]")
            else:
                out.append(f"{pad}{k}:")
                _emit_seq(value, indent + 2, out)
        elif isinstance(value, str) and _literal_lines(value):
            header, lines = _literal_lines(value)  # type: ignore[misc]
            out.append(f"{pad}{k}: {header}")
            for line in lines:
                out.append("" if line == "" else f"{pad}  {line}")
        else:
            out.append(f"{pad}{k}: {_scalar_text(value)}")


def _emit_seq(items: list[Any], indent: int, out: list[str]) -> None:
    pad = " " * indent
    for item in items:
        if isinstance(item, dict):
            children = _entries(item)
            if not children:
                out.append(f"{pad}- {{}}")
                continue
            lines: list[str] = []
            _emit_map(children, indent + 2, lines)
            lines[0] = f"{pad}- {lines[0][indent + 2:]}"
            out.extend(lines)
        elif isinstance(item, list):
            if not item:
                out.append(f"{pad}- []")
            elif all(_is_scalar(v) for v in item):
                out.append(f"{pad}- [{', '.join(_scalar_text(v, True) for v in item)}]")
            else:
                lines = []
                _emit_seq(item, indent + 2, lines)
                lines[0] = f"{pad}- {lines[0][indent + 2:]}"
                out.extend(lines)
        else:
            out.append(f"{pad}- {_scalar_text(item)}")


def _ordered_config(step_type: str, config: dict[str, Any], registry: Any, skip: tuple[str, ...] = ()) -> list[tuple[str, Any]]:
    """The config keys of a type in the order of its schema, then the others by UTF-16 code units."""
    step = registry.get(step_type) if registry is not None else None
    properties = (step.config_schema or {}).get("properties") if step is not None else None
    known = list(properties.keys()) if isinstance(properties, dict) else []
    keys = [k for k in config if k not in skip]
    first = [k for k in known if k in keys]
    rest = sorted((k for k in keys if k not in known), key=functools.cmp_to_key(utf16_compare))
    return [(k, config[k]) for k in [*first, *rest]]


def _target(edges: list[dict[str, Any]], source: str, port: str) -> Optional[str]:
    for e in edges:
        if e["from"] == source and e["port"] == port:
            return e["to"]
    return None


def _step_map(node: dict[str, Any], index: int, steps: list[dict[str, Any]], edges: list[dict[str, Any]], registry: Any) -> Ordered:
    m = Ordered()
    m["id"] = node["id"]
    if node.get("name") is not None:
        m["name"] = node["name"]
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
        if "timeout" in policy:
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
