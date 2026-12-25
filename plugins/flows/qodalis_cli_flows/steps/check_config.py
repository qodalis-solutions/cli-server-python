"""The JSON Schema subset of contract section 7, as the validator and the engine check a node's config."""

from __future__ import annotations

import math
import re
from typing import Any, Optional

from qodalis_cli_server_abstractions.js_compat import is_number, to_double

from qodalis_cli_server_abstractions.expressions import FlowExpressionError, check_expression, check_template, compact_json, to_text
from ..model import issue as make_issue, parse_duration

__all__ = ["check_config", "check_input", "check_rendered_config", "cron_problem", "is_time_zone"]

Schema = dict[str, Any]

_CRON_FIELD = re.compile(r"[0-9*/,-]+\Z", re.ASCII)
_CRON_ITEM = re.compile(r"(\*|([0-9]+)(?:-([0-9]+))?)(?:/([0-9]+))?\Z", re.ASCII)
_CRON_RANGES = [(0, 59), (0, 23), (1, 31), (1, 12), (0, 7)]
#: JavaScript's ``\s`` and ``String.prototype.trim`` white space.
_JS_SPACE = "\t\n\v\f\r                  　﻿"
_JS_SPACES = re.compile("[" + _JS_SPACE + "]+")
_TIME_ZONE = re.compile(r"[A-Za-z0-9_+\-/]+\Z", re.ASCII)


def _is_object(value: Any) -> bool:
    return isinstance(value, dict)


def _issue(code: str, field: str, message: str) -> dict[str, Any]:
    return make_issue(code, message, field=field)


def cron_problem(text: str) -> Optional[str]:
    """The problem of a 5-field cron expression (``*``, lists, ranges, steps; digits only), or ``None``."""
    fields = _JS_SPACES.split(text.strip(_JS_SPACE))
    if len(fields) != 5:
        return "a cron expression has 5 fields: minute hour day-of-month month day-of-week"
    for i in range(5):
        low, high = _CRON_RANGES[i]
        if not _CRON_FIELD.match(fields[i]):
            return f"field {i + 1} may only hold digits, *, /, , and -"
        for item in fields[i].split(","):
            m = _CRON_ITEM.match(item)
            if not m:
                return f'field {i + 1} has an invalid part "{item}"'
            base, lo, hi, step = m.groups()
            if step is not None and int(step) < 1:
                return f"field {i + 1} has a step of 0"
            if base == "*":
                continue
            a = int(lo)
            b = a if hi is None else int(hi)
            if a < low or a > high or b < low or b > high:
                return f"field {i + 1} must be from {low} to {high}"
            if hi is not None and a > b:
                return f"field {i + 1} has the range {a}-{b} backwards"
    return None


def is_time_zone(zone: str) -> bool:
    """True when ``zone`` is an IANA time zone this runtime knows."""
    if not isinstance(zone, str) or not _TIME_ZONE.match(zone):
        return False
    try:
        from zoneinfo import ZoneInfo

        ZoneInfo(zone)
        return True
    except Exception:  # noqa: BLE001 - unknown key, a directory, a bad name: not a time zone
        return False


def _expression_issue(path: str, err: FlowExpressionError) -> dict[str, Any]:
    return _issue("invalid_expression", path, f"{path}: {err.message} (position {err.position})")


def _same_value(a: Any, b: Any) -> bool:
    """JSON equality as ``JSON.stringify`` compares: a bool is not a number, ``1`` and ``1.0`` are the same."""
    return compact_json(a) == compact_json(b)


def _enum_text(values: list[Any]) -> str:
    return ", ".join(to_text(v) for v in values)


def _check_templates(value: Any, path: str, out: list[dict[str, Any]], rendered: bool) -> None:
    if rendered:
        return
    if isinstance(value, str):
        err = check_template(value)
        if err:
            out.append(_expression_issue(path, err))
    elif isinstance(value, list):
        for i, item in enumerate(value):
            _check_templates(item, f"{path}.{i}", out, rendered)
    elif isinstance(value, dict):
        for key in value:
            _check_templates(value[key], f"{path}.{key}", out, rendered)


def _is_integer(value: Any) -> bool:
    return is_number(value) and math.isfinite(to_double(value)) and (isinstance(value, int) or float(value).is_integer())


def _check_value(schema: Schema, value: Any, path: str, out: list[dict[str, Any]], rendered: bool, in_list: bool = False) -> None:
    kind = schema.get("type")

    def bad(what: str) -> None:
        out.append(_issue("invalid_field", path, f"{path} must be {what}"))

    # An expression field of a rendered config holds the expression's value, of any type
    if rendered and schema.get("format") == "expression":
        return
    enum = schema.get("enum") if isinstance(schema.get("enum"), list) else None
    if kind == "string":
        # In a list of strings a number is accepted and stays as written (contract section 7: ``expectStatus: [200]``)
        if is_number(value) and math.isfinite(to_double(value)) and in_list:
            return
        if not isinstance(value, str):
            return bad("a string")
        if enum is not None and not any(isinstance(e, str) and e == value for e in enum):
            return bad(f"one of {_enum_text(enum)}")
        fmt = schema.get("format")
        # A verbatim field is text, never a template (the step's own rule says what it may hold)
        if schema.get("verbatim") is True:
            return
        if fmt == "expression":
            err = check_expression(value)
            if err:
                out.append(_expression_issue(path, err))
            return
        if not rendered:
            template_error = check_template(value)
            if template_error:
                out.append(_expression_issue(path, template_error))
                return
            if "{{" in value:
                return  # a placeholder: the rendered value is checked when the step runs
        if fmt == "cron":
            problem = cron_problem(value)
            if problem:
                bad(f"a valid cron expression ({problem})")
        elif fmt == "time-zone":
            if not is_time_zone(value):
                bad("an IANA time zone")
        elif fmt == "duration":
            if parse_duration(value) is None:
                bad("a duration such as 30s, 5m or 1.5h")
        return
    if kind in ("number", "integer"):
        if not is_number(value) or not math.isfinite(to_double(value)):
            return bad("an integer" if kind == "integer" else "a number")
        if kind == "integer" and not _is_integer(value):
            return bad("an integer")
        minimum, maximum = schema.get("minimum"), schema.get("maximum")
        if is_number(minimum) and to_double(value) < to_double(minimum):
            return bad(f"at least {to_text(minimum)}")
        if is_number(maximum) and to_double(value) > to_double(maximum):
            return bad(f"at most {to_text(maximum)}")
        if enum is not None and not any(is_number(e) and to_double(e) == to_double(value) for e in enum):
            return bad(f"one of {_enum_text(enum)}")
        return
    if kind == "boolean":
        if not isinstance(value, bool):
            bad("true or false")
        return
    if kind == "array":
        if not isinstance(value, list):
            return bad("a list")
        items = schema.get("items") if _is_object(schema.get("items")) else None
        for i, item in enumerate(value):
            if items is not None:
                _check_value(items, item, f"{path}.{i}", out, rendered, True)
            else:
                _check_templates(item, f"{path}.{i}", out, rendered)
        return
    if kind == "object":
        if not _is_object(value):
            return bad("an object")
        if _is_object(schema.get("properties")):
            _check_object(schema, value, path, out, rendered)
        else:
            _check_templates(value, path, out, rendered)
        return
    # No type: any JSON value (``action.http`` body, ``control.end`` output)
    if enum is not None and not any(_same_value(e, value) for e in enum):
        return bad(f"one of {_enum_text(enum)}")
    _check_templates(value, path, out, rendered)


def _check_object(schema: Schema, config: dict[str, Any], prefix: str, out: list[dict[str, Any]], rendered: bool) -> None:
    properties = schema["properties"] if _is_object(schema.get("properties")) else {}
    required = schema["required"] if isinstance(schema.get("required"), list) else []

    def at(key: str) -> str:
        return f"{prefix}.{key}" if prefix else key

    for key in required:
        value = config.get(key)
        prop = properties.get(key)
        if rendered and key in config and _is_object(prop) and prop.get("format") == "expression":
            continue
        if value is None or value == "":
            out.append(_issue("missing_field", at(key), f"{at(key)} is required"))
    for key in config:
        value = config[key]
        prop = properties.get(key)
        if not _is_object(prop):
            if schema.get("additionalProperties") is not True:
                out.append(_issue("invalid_field", at(key), f"{at(key)} is not a setting of this step"))
            else:
                _check_templates(value, at(key), out, rendered)
            continue
        if value is None or (value == "" and key in required):
            continue
        _check_value(prop, value, at(key), out, rendered)


def check_config(schema: Schema, config: Any, rendered: bool = False) -> list[dict[str, Any]]:
    """Checks a node's config against its type's schema: ``missing_field`` (a required field absent, null or empty),
    ``invalid_field`` (wrong type, outside an enum or range, a bad duration, cron or time zone, an unknown key unless the schema
    says ``additionalProperties: true``) and ``invalid_expression`` (a ``format: expression`` field, or a ``{{ }}`` in any string,
    that does not parse).  ``field`` is the dotted path below the top level.  ``rendered``: see :func:`check_rendered_config`."""
    out: list[dict[str, Any]] = []
    _check_object(schema, config if _is_object(config) else {}, "", out, rendered)
    return out


def check_rendered_config(schema: Schema, config: Any) -> list[dict[str, Any]]:
    """Checks a config after its templates were rendered, with the rules of :func:`check_config` for values: what a template
    produced is data (``{{`` in it is text), an ``expression`` field holds any value, and formats (cron, duration, time zone) are
    checked on the rendered text.  A required field that rendered to null or an empty string is ``missing_field``."""
    return check_config(schema, config, rendered=True)


def check_input(schema: Schema, value: Any) -> Optional[dict[str, str]]:
    """Checks a run's input against a manual trigger's ``inputSchema`` (the same subset): types, ``required``, ``enum``, ranges and
    nested objects and arrays.  Unlike a config, an input is data: a ``{{`` in it is plain text, and keys the schema does not list
    are allowed unless it says ``additionalProperties: false``.  The first problem, with its dotted field."""
    problems: list[dict[str, str]] = []

    def visit(s: Schema, v: Any, path: str) -> None:
        def bad(what: str) -> None:
            problems.append({**({"field": path} if path else {}), "message": f"{path or 'the input'} must be {what}"})

        kind = s.get("type")
        enum = s.get("enum")
        if isinstance(enum, list) and not any(_same_value(e, v) for e in enum):
            return bad(f"one of {_enum_text(enum)}")
        if kind == "string" and not isinstance(v, str):
            return bad("a string")
        if kind in ("number", "integer") and (not is_number(v) or not math.isfinite(to_double(v)) or (kind == "integer" and not _is_integer(v))):
            return bad("an integer" if kind == "integer" else "a number")
        if kind in ("number", "integer") and is_number(v):
            if is_number(s.get("minimum")) and to_double(v) < to_double(s["minimum"]):
                return bad(f"at least {to_text(s['minimum'])}")
            if is_number(s.get("maximum")) and to_double(v) > to_double(s["maximum"]):
                return bad(f"at most {to_text(s['maximum'])}")
        if kind == "boolean" and not isinstance(v, bool):
            return bad("true or false")
        if kind == "array":
            if not isinstance(v, list):
                return bad("a list")
            if _is_object(s.get("items")):
                for i, item in enumerate(v):
                    visit(s["items"], item, f"{path + '.' if path else ''}{i}")
            return
        if kind == "object":
            if not _is_object(v):
                return bad("an object")
            properties = s["properties"] if _is_object(s.get("properties")) else {}
            for key in s["required"] if isinstance(s.get("required"), list) else []:
                item = v.get(key)
                if item is None or item == "":
                    full = f"{path + '.' if path else ''}{key}"
                    problems.append({"field": full, "message": f"{full} is required"})
            for key in v:
                if _is_object(properties.get(key)):
                    if v[key] is not None:
                        visit(properties[key], v[key], f"{path}.{key}" if path else key)
                elif s.get("additionalProperties") is False:
                    full = f"{path}.{key}" if path else key
                    problems.append({"field": full, "message": f"{full} is not an input of this flow"})

    visit(schema, value, "")
    return problems[0] if problems else None
