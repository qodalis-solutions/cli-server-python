"""Parameters: the one model for what a person can fill in to start something (a custom action's inputs, a flow's manual trigger, a runtime
job).  The list, its validation, the JSON Schema the Console builds its form from, and the check of values against it with defaults applied
(contract section 7b)."""

from __future__ import annotations

import math
import re
from typing import Any, Callable, Optional

from ..js_compat import utf16_length

__all__ = [
    "MAX_PARAMETERS", "PARAMETER_NAME_PATTERN", "PARAMETER_TYPES", "ParameterIssue", "ParameterValuesError", "canonicalize_parameters", "check_parameter_values",
    "parameters_to_schema", "validate_parameters",
]

PARAMETER_TYPES = ("string", "text", "number", "boolean", "select", "json")
PARAMETER_NAME_PATTERN = re.compile(r"[a-z][a-zA-Z0-9_]{0,39}\Z", re.ASCII)
#: The id of a choice provider (``choices`` of a ``select``: ``{"provider", "params"?, "paramsFrom"?, "allowCustom"?}``, a provider of the server).
_CHOICE_PROVIDER_ID = re.compile(r"[a-z0-9][a-z0-9_.-]{0,63}\Z")
MAX_PARAMETERS = 30

ParameterIssue = dict


class ParameterValuesError(Exception):
    """Values that do not fit the list: ``code`` is ``invalid_input``, ``field`` the parameter (``""`` when the values are not an object)."""

    code = "invalid_input"

    def __init__(self, field: str, message: str) -> None:
        super().__init__(message)
        self.field = field
        self.message = message


def _issue(code: str, field: str, message: str) -> ParameterIssue:
    return {"code": code, "field": field, "message": message, "severity": "error"}


def _is_object(value: Any) -> bool:
    return isinstance(value, dict)


def _text(value: Any, maximum: int) -> bool:
    return isinstance(value, str) and utf16_length(value) <= maximum


def _is_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def _fits(parameter: dict, value: Any) -> bool:
    """Does ``value`` fit the type of ``parameter``?  (``None`` always does: that is "no value".)"""
    if value is None:
        return True
    kind = parameter.get("type")
    if kind in ("string", "text"):
        return isinstance(value, str)
    if kind == "number":
        return _is_number(value)
    if kind == "boolean":
        return isinstance(value, bool)
    if kind == "select":
        if parameter.get("choices"):
            return isinstance(value, str) and value != ""
        return isinstance(value, str) and value in (parameter.get("options") or [])
    if kind == "json":
        return isinstance(value, (dict, list))
    return False


def validate_parameters(params: Any, field: str = "params", on_default: Optional[Callable[[str, str], list]] = None, *, absent: bool = False) -> list[ParameterIssue]:
    """The problems of a parameter list (empty when it is fine).  ``field`` of an issue is ``<field>.<index>.<key>``; ``field`` itself defaults to
    ``params`` (a custom action says ``inputs``).  ``on_default`` lets the caller check more of a text default (a template, for instance).
    ``absent=True`` (or ``params is None``... see below) means there is no list: no problem."""
    issues: list[ParameterIssue] = []
    if absent or params is None:
        return issues
    if not isinstance(params, list):
        return [_issue("invalid_field", field, f"{field} must be a list")]
    if len(params) > MAX_PARAMETERS:
        issues.append(_issue("invalid_field", field, f"at most {MAX_PARAMETERS} parameters"))
    seen: set[str] = set()
    for i, raw in enumerate(params):
        def at(key: str, i: int = i) -> str:
            return f"{field}.{i}.{key}"

        if not _is_object(raw):
            issues.append(_issue("invalid_field", f"{field}.{i}", "a parameter must be an object"))
            continue
        name = raw.get("name")
        if not isinstance(name, str) or not PARAMETER_NAME_PATTERN.match(name):
            issues.append(_issue("invalid_field", at("name"), "name must match ^[a-z][a-zA-Z0-9_]{0,39}$"))
        elif name in seen:
            issues.append(_issue("invalid_field", at("name"), f"the name {name} is used twice"))
        else:
            seen.add(name)
        if "title" in raw and not _text(raw["title"], 200):
            issues.append(_issue("invalid_field", at("title"), "title must be text of at most 200 characters"))
        if "description" in raw and not _text(raw["description"], 2000):
            issues.append(_issue("invalid_field", at("description"), "description must be text of at most 2000 characters"))
        kind = raw.get("type")
        if not isinstance(kind, str) or kind not in PARAMETER_TYPES:
            issues.append(_issue("invalid_field", at("type"), f"type must be one of {', '.join(PARAMETER_TYPES)}"))
            continue
        if "required" in raw and not isinstance(raw["required"], bool):
            issues.append(_issue("invalid_field", at("required"), "required must be true or false"))
        if kind == "select" and "choices" in raw:
            c = raw["choices"]
            if not _is_object(c) or not isinstance(c.get("provider"), str) or not _CHOICE_PROVIDER_ID.match(c["provider"]):
                issues.append(_issue("invalid_field", at("choices"), "choices needs a provider id"))
            elif "options" in raw:
                issues.append(_issue("invalid_field", at("options"), "a select has options or choices, not both"))
        elif kind == "select":
            options = raw.get("options")
            if not isinstance(options, list) or not options or any(not isinstance(o, str) or o == "" for o in options) or len(set(o for o in options if isinstance(o, str))) != len(options):
                issues.append(_issue("missing_field", at("options"), "a select needs options: a list of distinct, non-empty texts"))
        elif "options" in raw:
            issues.append(_issue("invalid_field", at("options"), "only a select has options"))
        if kind != "select" and "choices" in raw:
            issues.append(_issue("invalid_field", at("choices"), "only a select has choices"))
        default = raw.get("default")
        if not _fits(raw, default):
            issues.append(_issue("invalid_field", at("default"), f"the default does not match the type {kind}"))
        elif kind in ("string", "text") and isinstance(default, str) and on_default:
            issues.extend(on_default(default, at("default")))
    return issues


def canonicalize_parameters(params: list[dict]) -> list[dict]:
    """A parameter list in the canonical form: empty members dropped, ``required`` only when true (order: name, title, description, type,
    required, default, options, choices)."""
    out = []
    for p in params:
        item: dict[str, Any] = {"name": p["name"]}
        if p.get("title"):
            item["title"] = p["title"]
        if p.get("description"):
            item["description"] = p["description"]
        item["type"] = p["type"]
        if p.get("required"):
            item["required"] = True
        if p.get("default") is not None:
            item["default"] = p["default"]
        if p["type"] == "select" and isinstance(p.get("options"), list):
            item["options"] = p["options"]
        if p["type"] == "select" and p.get("choices"):
            item["choices"] = p["choices"]
        out.append(item)
    return out


def parameters_to_schema(params: Optional[list[dict]]) -> dict[str, Any]:
    """The JSON Schema of a list: titles, descriptions, defaults, ``enum`` for a select, ``format: multiline`` for text, ``required`` for what has no default."""
    properties: dict[str, dict] = {}
    required: list[str] = []
    for p in params or []:
        base: dict[str, Any] = {"title": p.get("title") or p["name"]}
        if p.get("description"):
            base["description"] = p["description"]
        if p.get("default") is not None:
            base["default"] = p["default"]
        kind = p["type"]
        if kind == "string":
            properties[p["name"]] = {"type": "string", **base}
        elif kind == "text":
            properties[p["name"]] = {"type": "string", "format": "multiline", **base}
        elif kind == "number":
            properties[p["name"]] = {"type": "number", **base}
        elif kind == "boolean":
            properties[p["name"]] = {"type": "boolean", **base}
        elif kind == "select":
            properties[p["name"]] = {"type": "string", "choices": p["choices"], **base} if p.get("choices") else {"type": "string", "enum": p.get("options") or [], **base}
        elif kind == "json":
            properties[p["name"]] = base
        if p.get("required") and p.get("default") is None:
            required.append(p["name"])
    schema: dict[str, Any] = {"type": "object", "properties": properties}
    if required:
        schema["required"] = required
    return schema


def check_parameter_values(params: Optional[list[dict]], values: Any) -> dict[str, Any]:
    """Checks ``values`` against the list and returns them with the defaults applied (parameters without a value or default stay absent).
    Raises :class:`ParameterValuesError` (``invalid_input``, ``field``) for an unknown name, a wrong type, a select outside its options, or a
    required parameter without a value."""
    if values is not None and not _is_object(values):
        raise ParameterValuesError("", "the values must be an object")
    given: dict = values or {}
    plist = params or []
    known = {p["name"] for p in plist}
    for key in given:
        if key not in known:
            raise ParameterValuesError(key, f"{key} is not a parameter")
    out: dict[str, Any] = {}
    for p in plist:
        value = given.get(p["name"])
        if value is None or value == "":
            value = p.get("default")
        if value is None:
            if p.get("required"):
                raise ParameterValuesError(p["name"], f"{p['name']} is required")
            continue
        if not _fits(p, value):
            raise ParameterValuesError(p["name"], f"{p['name']} must be one of {', '.join(p.get('options') or [])}" if p["type"] == "select" and not p.get("choices") else f"{p['name']} must be of type {p['type']}")
        out[p["name"]] = value
    return out
