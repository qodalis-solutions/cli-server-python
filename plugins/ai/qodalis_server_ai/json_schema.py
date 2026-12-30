"""A small JSON Schema check for the answers of ``AiService.complete`` (type, properties, required, items, enum, const, bounds, additionalProperties):
the reason an answer does not fit, or ``None``.  Same checks and same words as Node's ``json-schema.ts``."""

from __future__ import annotations

import json
from typing import Any, Optional


def _type_of(value: Any) -> str:
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "boolean"
    if isinstance(value, (int, float)):
        return "number"
    if isinstance(value, list):
        return "array"
    if isinstance(value, str):
        return "string"
    return "object" if isinstance(value, dict) else type(value).__name__


def _matches_type(value: Any, type_: str) -> bool:
    if type_ == "integer":
        return not isinstance(value, bool) and (isinstance(value, int) or (isinstance(value, float) and value.is_integer()))
    return _type_of(value) == type_


def _same(a: Any, b: Any) -> bool:
    return json.dumps(a, ensure_ascii=False) == json.dumps(b, ensure_ascii=False)


def _num(n: Any) -> str:
    return str(int(n)) if isinstance(n, float) and n.is_integer() else str(n)


def schema_problem(schema: Any, value: Any, path: str = "$") -> Optional[str]:
    """The reason ``value`` does not fit ``schema`` (a path and what is wrong), or ``None`` when it does."""
    if not isinstance(schema, dict):
        return None
    s = schema
    if s.get("type") is not None:
        types = s["type"] if isinstance(s["type"], list) else [s["type"]]
        if not any(_matches_type(value, t) for t in types):
            return f"{path}: expected {' or '.join(map(str, types))}, got {_type_of(value)}"
    if isinstance(s.get("enum"), list) and not any(_same(e, value) for e in s["enum"]):
        return f"{path}: not one of the allowed values"
    if "const" in s and not _same(s["const"], value):
        return f"{path}: not the allowed value"
    number = isinstance(value, (int, float)) and not isinstance(value, bool)
    if number:
        if _is_num(s.get("minimum")) and value < s["minimum"]:
            return f"{path}: below {_num(s['minimum'])}"
        if _is_num(s.get("maximum")) and value > s["maximum"]:
            return f"{path}: above {_num(s['maximum'])}"
    if isinstance(value, str):
        if _is_num(s.get("minLength")) and len(value) < s["minLength"]:
            return f"{path}: shorter than {_num(s['minLength'])}"
        if _is_num(s.get("maxLength")) and len(value) > s["maxLength"]:
            return f"{path}: longer than {_num(s['maxLength'])}"
    if isinstance(value, list):
        if _is_num(s.get("minItems")) and len(value) < s["minItems"]:
            return f"{path}: fewer than {_num(s['minItems'])} items"
        if _is_num(s.get("maxItems")) and len(value) > s["maxItems"]:
            return f"{path}: more than {_num(s['maxItems'])} items"
        if s.get("items"):
            for i, item in enumerate(value):
                problem = schema_problem(s["items"], item, f"{path}[{i}]")
                if problem:
                    return problem
    if isinstance(value, dict):
        for key in s["required"] if isinstance(s.get("required"), list) else []:
            if key not in value:
                return f"{path}: missing {key}"
        properties = s.get("properties") if isinstance(s.get("properties"), dict) else {}
        for key, item in value.items():
            if key in properties:
                problem = schema_problem(properties[key], item, f"{path}.{key}")
                if problem:
                    return problem
            elif s.get("additionalProperties") is False:
                return f"{path}: unexpected {key}"
    return None


def _is_num(v: Any) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool)
