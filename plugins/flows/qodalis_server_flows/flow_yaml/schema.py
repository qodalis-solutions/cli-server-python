"""JSON Schema (draft 2020-12) of one flow document, built from the step registry as it is now (contract section 8, "Schema")."""

from __future__ import annotations

import weakref
from typing import Any, Optional

from .names import camel_to_snake, is_built_in_type, short_type_name, wiring_keys

Json = dict[str, Any]


def _target(description: str) -> Json:
    return {"type": "string", "description": description}


def _duration(description: str) -> Json:
    return {"type": "string", "description": description, "examples": ["30s", "5m", "1.5h"]}


def _settings_of(entry: Json, snake: bool, skip: tuple[str, ...] = ()) -> tuple[Json, list[str]]:
    schema = entry.get("configSchema") or {}
    properties: Json = {}
    for key, value in (schema.get("properties") or {}).items():
        if key not in skip:
            properties[camel_to_snake(key) if snake else key] = value
    required = [camel_to_snake(k) if snake else k for k in (schema.get("required") or []) if k not in skip]
    return properties, required


def _wiring_schema(step_type: str, ports: Optional[list[str]] = None) -> Json:
    out: Json = {}
    for key in wiring_keys(step_type, ports):
        if key == "next":
            out["next"] = _target("The step after this one: a step id or end (the following step in the list when left out)")
        elif key == "then":
            out["then"] = _target("The step when the condition is true: a step id or end")
        elif key == "else":
            out["else"] = _target("The step when the condition is false: a step id or end")
        elif key == "cases":
            out["cases"] = {"type": "object", "description": "case: step id or end, in order", "additionalProperties": {"type": "string"}}
        elif key == "default":
            out["default"] = _target("The step when no case matches: a step id or end")
        elif key == "each":
            out["each"] = _target("The first step of the loop body, which leads back to this step: a step id or end")
        elif key == "done":
            out["done"] = _target("The step after the last item: a step id or end (the following step in the list when left out)")
        elif key == "on_timeout":
            out["on_timeout"] = _target("The step when the timeout passes: a step id or end")
        elif key.startswith("on_") and key != "on_error":
            out[key] = _target(f"The step when the step leaves by its port {key[3:]}: a step id or end")
        elif key == "on_error":
            out["on_error"] = {"type": "string", "description": "A step id to go to on error, or continue, or fail"}
    return out


_RETRY: Json = {
    "type": "object", "additionalProperties": False,
    "properties": {
        "times": {"type": "integer", "minimum": 0, "maximum": 10, "description": "How many times a failed step is tried again"},
        "delay": _duration("The wait before a retry (1s to 1h)"),
        "strategy": {"type": "string", "enum": ["fixed", "linear", "exponential"]},
    },
}


def _step_schema(entry: Json) -> Json:
    step_type = entry["type"]
    built_in = is_built_in_type(step_type)
    name = short_type_name(step_type) if built_in else step_type
    properties_, required_ = _settings_of(entry, built_in, ("cases",) if step_type == "control.switch" else ())
    properties: Json = {
        "id": {"type": "string", "pattern": "^[a-z][a-z0-9_]{0,39}$", "description": "The step id (not end or trigger)"},
        "name": {"type": "string", "maxLength": 80, "description": "A display name"},
        "lane": {"type": "string", "maxLength": 40, "description": "The role that does the step (drawn on one band; no effect on a run)"},
        "type": {"const": name, "description": entry.get("description") or entry["title"]},
    }
    required = ["id", "type"]
    if built_in:
        properties.update(properties_)
        required.extend(required_)
    elif properties_:
        with_: Json = {"type": "object", "description": f"Settings of {step_type}", "properties": properties_}
        if required_:
            with_["required"] = required_
            required.append("with")
        properties["with"] = with_
    properties.update(_wiring_schema(step_type, entry.get("ports")))
    if step_type == "control.switch":
        properties["cases"] = {"type": "object", "description": "case: step id or end, in order", "additionalProperties": {"type": "string"}}
    if step_type == "human.task":
        # One key per outcome (default approve and reject) and ``timeout`` (the port taken when ``due`` passes): a step id or end
        for key in ("approve", "reject", "timeout"):
            properties[key] = _target("The step when the task is not completed in time (with due): a step id or end" if key == "timeout"
                                      else f"The step when the outcome is {key} (or the name of any outcome you define): a step id or end")
        return {"title": entry["title"], "type": "object", "additionalProperties": _target("The step for an outcome you define: a step id or end"), "required": required, "properties": properties}
    properties["retry"] = _RETRY
    properties["timeout"] = _duration("The time limit of one try (1s to 1h)")
    return {"title": entry["title"], "type": "object", "additionalProperties": False, "required": required, "properties": properties}


def _trigger_schema(entry: Json) -> Json:
    properties, required = _settings_of(entry, True)
    return {
        "title": entry["title"], "type": "object", "additionalProperties": False, "required": ["type", *required],
        "properties": {"type": {"const": short_type_name(entry["type"]), "description": entry.get("description") or entry["title"]},
                       "name": {"type": "string", "maxLength": 80}, **properties,
                       "next": _target("The first step: a step id or end (the first step in the list when left out)")},
    }


def build_flow_yaml_schema(registry: Any) -> Json:
    catalog = [e for e in registry.catalog() if e["available"]]
    triggers = [e for e in catalog if e["group"] == "trigger"]
    steps = [e for e in catalog if e["group"] != "trigger"]
    return {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "$id": "https://qodalis.com/schemas/flow.schema.json",
        "title": "Flow", "type": "object", "additionalProperties": False, "required": ["name", "trigger"],
        "properties": {
            "name": {"type": "string", "pattern": "^[a-z][a-z0-9-]{0,59}$", "description": "The flow name"},
            "title": {"type": "string", "maxLength": 200},
            "description": {"type": "string", "maxLength": 2000},
            "enabled": {"type": "boolean", "description": "Read by file sources and import"},
            "permissions": {"type": "array", "items": {"type": "string"}, "description": "The permissions the flow runs with"},
            "runners": {"type": "object", "additionalProperties": False, "description": "Who may start the flow by hand (empty: anyone with flows:run); triggers are not checked",
                        "properties": {"users": {"type": "array", "items": {"type": "string"}}, "groups": {"type": "array", "items": {"type": "string"}}, "permission": {"type": "string"}}},
            "scope": {"type": "object", "additionalProperties": False, "description": "What the flow belongs to (a plugin and its id, e.g. a site)", "required": ["plugin", "id"],
                      "properties": {"plugin": {"type": "string", "pattern": "^[a-z][a-z0-9-]{0,39}$"}, "id": {"type": "string", "minLength": 1, "maxLength": 100}}},
            "variables": {"type": "object", "description": "The initial vars"},
            "limits": {
                "type": "object", "additionalProperties": False,
                "properties": {
                    "max_concurrent_runs": {"type": "integer", "minimum": 1, "maximum": 100},
                    "overlap": {"type": "string", "enum": ["queue", "skip"]},
                    "max_queued": {"type": "integer", "minimum": 1, "maximum": 100000},
                },
            },
            "trigger": {"oneOf": [_trigger_schema(e) for e in triggers]},
            "steps": {"type": "array", "items": {"oneOf": [_step_schema(e) for e in steps]}},
            "layout": {"type": "object", "additionalProperties": {"type": "array", "items": {"type": "number"}, "minItems": 2, "maxItems": 2}, "description": "Node id: [x, y]"},
        },
    }


_cache: "weakref.WeakKeyDictionary[Any, tuple[str, Json]]" = weakref.WeakKeyDictionary()


def flow_yaml_schema(registry: Any) -> Json:
    """The schema, kept until the registry changes (``registry.signature()``)."""
    signature = registry.signature()
    hit: Optional[tuple[str, Json]] = _cache.get(registry)
    if hit and hit[0] == signature:
        return hit[1]
    schema = build_flow_yaml_schema(registry)
    _cache[registry] = (signature, schema)
    return schema
