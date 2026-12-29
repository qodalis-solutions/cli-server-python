"""Validation and parsing of config values: the same rules on every server."""

from __future__ import annotations

import copy
import json
import math
import re
from typing import Any, Optional
from urllib.parse import urlsplit

from ..secrets import CLI_SECRET_REFERENCE_REFUSAL, is_valid_secret_name
from .config_choices import CLI_CONNECTION_NAME_PATTERN
from .config_types import CliConfigValidation, CliConfigValue

_DURATION = re.compile(r"^(\d+)(ms|s|m|h|d)$")
_DURATION_MS = {"ms": 1, "s": 1_000, "m": 60_000, "h": 3_600_000, "d": 86_400_000}
_URL_SCHEME = re.compile(r"^[a-z][a-z0-9+.-]*://", re.IGNORECASE)


def parse_cli_config_duration(value: Any) -> Optional[int]:
    """A ``duration`` setting's value in milliseconds: a whole number and one
    unit, ``ms``, ``s``, ``m``, ``h`` or ``d`` (``500ms``, ``30s``, ``15m``,
    ``12h``, ``7d``); ``0s`` is zero.  ``None`` when it is not one."""
    if not isinstance(value, str):
        return None
    match = _DURATION.match(value.strip())
    return int(match.group(1)) * _DURATION_MS[match.group(2)] if match else None


def format_cli_config_duration(ms: float) -> str:
    """Milliseconds as a duration in the largest unit that divides them (``90000`` -> ``90s``, ``3600000`` -> ``1h``)."""
    if isinstance(ms, bool) or not isinstance(ms, (int, float)) or not math.isfinite(ms) or ms < 0:
        raise ValueError(f"invalid duration: {ms}")
    whole = int(round(ms))
    if whole == 0:
        return "0s"
    for unit in ("d", "h", "m", "s"):
        if whole % _DURATION_MS[unit] == 0:
            return f"{whole // _DURATION_MS[unit]}{unit}"
    return f"{whole}ms"


def is_cli_config_secret_ref(value: Any) -> bool:
    """True for ``{"secretRef": "<name>"}``, the value that points a secret setting at a shared secret."""
    return isinstance(value, dict) and isinstance(value.get("secretRef"), str) and len(value) == 1


def _is_empty(value: Any) -> bool:
    return value is None or value == "" or (isinstance(value, list) and len(value) == 0)


def _is_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def _is_json(value: Any, depth: int = 0) -> bool:
    if depth > 32:
        return False
    if value is None or isinstance(value, (str, bool)):
        return True
    if isinstance(value, (int, float)):
        return math.isfinite(value)
    if isinstance(value, list):
        return all(_is_json(v, depth + 1) for v in value)
    if isinstance(value, dict):
        return all(isinstance(k, str) and _is_json(v, depth + 1) for k, v in value.items())
    return False


#: JavaScript's ``\s`` (WhiteSpace and LineTerminator): Python's differs (it has \x1c-\x1f, lacks U+FEFF).
_JS_SPACE = "\\t\\n\\x0b\\x0c\\r \\xa0\\u1680\\u2000-\\u200a\\u2028\\u2029\\u202f\\u205f\\u3000\\ufeff"
_JS_DIGIT = "0-9"
_JS_WORD = "A-Za-z0-9_"
_OUTSIDE_CLASS = {
    "d": f"[{_JS_DIGIT}]", "D": f"[^{_JS_DIGIT}]",
    "w": f"[{_JS_WORD}]", "W": f"[^{_JS_WORD}]",
    "s": f"[{_JS_SPACE}]", "S": f"[^{_JS_SPACE}]",
}
_INSIDE_CLASS = {"d": _JS_DIGIT, "w": _JS_WORD, "s": _JS_SPACE}


def _js_pattern(pattern: str) -> str:
    """``pattern`` translated to JavaScript semantics (no ``m`` flag, no ``u`` flag): every ``$`` outside a character
    class is ``\\Z`` (Python's ``$`` also matches before a trailing newline, so ``^a$`` would accept ``"a\\n"``), and
    ``\\d``, ``\\w`` and ``\\s`` (and their negations outside a class) match JavaScript's sets: ASCII digits and word
    characters, JavaScript's whitespace."""
    out: list[str] = []
    in_class = False
    i = 0
    while i < len(pattern):
        c = pattern[i]
        if c == "\\" and i + 1 < len(pattern):
            n = pattern[i + 1]
            table = _INSIDE_CLASS if in_class else _OUTSIDE_CLASS
            out.append(table.get(n, pattern[i:i + 2]))
            i += 2
            continue
        if c == "[":
            in_class = True
        elif c == "]":
            in_class = False
        out.append("\\Z" if c == "$" and not in_class else c)
        i += 1
    return "".join(out)


def _matches(pattern: str, value: str) -> bool:
    """Whether ``pattern`` is found in ``value`` (JavaScript's ``RegExp.test``: a search, ``$`` only at the end, ``\\d``,
    ``\\w`` and ``\\s`` as in JavaScript)."""
    try:
        return re.search(_js_pattern(pattern), value) is not None
    except re.error:
        return False


def _fmt(n: Any) -> str:
    return str(int(n)) if isinstance(n, float) and n.is_integer() else str(n)


def validate_cli_config_value(entry: Any, value: Any) -> Optional[str]:
    """Checks a new value against an entry's type and validation rules; the
    error message, or ``None`` when valid.  ``None`` resets the setting:
    refused only for a ``required`` entry without a default.  ``entry`` is a
    :class:`CliConfigEntry` (or anything with ``type``, ``validation`` and
    ``default``).  The rules, the same on every server:

    - ``string``, ``secret``: a string; ``min``/``max`` its length, ``pattern``, ``options``.
    - ``url``: an absolute URL (``scheme://...``); ``min``/``max`` length, ``pattern``.
    - ``number``: a finite number; ``min``/``max`` its value.
    - ``boolean``: true or false.
    - ``enum``: one of ``options``.
    - ``string[]``: a list of strings; ``min``/``max`` the item count, ``pattern`` and ``options`` each item.
    - ``duration``: ``<integer><ms|s|m|h|d>``; ``min``/``max`` in milliseconds.
    - ``json``: any JSON value; with ``items``, rows (see :func:`validate_cli_config_items`).
    - ``connection``: ``''`` (the default connection), a connection name, or ``none`` when the setting is ``connection.optional``; whether the
      connection exists is the connections service's check.
    - ``required``: not ``''``, not ``[]``.
    """
    entry_type = getattr(entry, "type", None)
    rules = CliConfigValidation.of(getattr(entry, "validation", None)) or CliConfigValidation()
    if value is None:
        return "is required" if rules.required and _is_empty(getattr(entry, "default", None)) else None
    if rules.required and _is_empty(value):
        return "is required"

    def length_rules(text: str) -> Optional[str]:
        if rules.min is not None and len(text) < rules.min:
            return f"must be at least {_fmt(rules.min)} characters"
        if rules.max is not None and len(text) > rules.max:
            return f"must be at most {_fmt(rules.max)} characters"
        if rules.pattern is not None and not _matches(rules.pattern, text):
            return f"must match {rules.pattern}"
        return None

    if entry_type in ("string", "secret"):
        if entry_type == "secret" and isinstance(value, dict):
            if not is_cli_config_secret_ref(value):
                return 'must be a string or { "secretRef": "<name>" }'
            named = value["secretRef"].split("#")[0]
            # ``db@prod`` names an environment record: refused like a secret that is not there
            if "@" in named:
                return CLI_SECRET_REFERENCE_REFUSAL
            return None if is_valid_secret_name(named) else "secretRef must be the name of a secret"
        if not isinstance(value, str):
            return "must be a string"
        error = length_rules(value)
        if error:
            return error
        if rules.options and value != "" and value not in rules.options:
            return f"must be one of: {', '.join(rules.options)}"
        return None
    if entry_type == "url":
        if not isinstance(value, str):
            return "must be a string"
        if value == "":
            return None
        try:
            parts = urlsplit(value)
            valid = bool(parts.scheme) and bool(parts.netloc) and not any(c.isspace() for c in value)
            parts.port  # noqa: B018 (raises ValueError on an invalid port)
        except ValueError:
            valid = False
        if not valid or not _URL_SCHEME.match(value):
            return "must be an absolute URL"
        return length_rules(value)
    if entry_type == "number":
        if not _is_number(value):
            return "must be a number"
        if rules.min is not None and value < rules.min:
            return f"must be at least {_fmt(rules.min)}"
        if rules.max is not None and value > rules.max:
            return f"must be at most {_fmt(rules.max)}"
        return None
    if entry_type == "boolean":
        return None if isinstance(value, bool) else "must be true or false"
    if entry_type == "enum":
        if not isinstance(value, str):
            return "must be a string"
        options = rules.options or []
        return None if value in options else f"must be one of: {', '.join(options)}"
    if entry_type == "string[]":
        if not isinstance(value, list) or any(not isinstance(v, str) for v in value):
            return "must be a list of strings"
        if rules.min is not None and len(value) < rules.min:
            return f"must have at least {_fmt(rules.min)} items"
        if rules.max is not None and len(value) > rules.max:
            return f"must have at most {_fmt(rules.max)} items"
        for item in value:
            if rules.pattern is not None and not _matches(rules.pattern, item):
                return f"'{item}' must match {rules.pattern}"
            if rules.options and item not in rules.options:
                return f"'{item}' must be one of: {', '.join(rules.options)}"
        return None
    if entry_type == "duration":
        ms = parse_cli_config_duration(value)
        if ms is None:
            return "must be a duration such as 500ms, 30s, 15m, 12h or 7d"
        if rules.min is not None and ms < rules.min:
            return f"must be at least {format_cli_config_duration(rules.min)}"
        if rules.max is not None and ms > rules.max:
            return f"must be at most {format_cli_config_duration(rules.max)}"
        return None
    if entry_type == "json":
        if not _is_json(value):
            return "must be a JSON value"
        items = getattr(entry, "items", None)
        return validate_cli_config_items(items, value) if items is not None else None
    if entry_type == "connection":
        if not isinstance(value, str):
            return "must be a connection name"
        if value == "":
            return None
        if value == "none":
            # ``none`` is a value of every connection setting: no connection (what the plugin did before there were connections)
            return None
        if value == "default":
            return "must be a connection name, or empty for the default one"
        return None if CLI_CONNECTION_NAME_PATTERN.match(value) else "must be a connection name: letters, digits, _, . and - (at most 64 characters)"
    return f"unknown type {entry_type}"


def validate_cli_config_items(items: Any, value: Any) -> Optional[str]:
    """Checks the rows of a ``json`` setting declared with ``items``: a list of objects (with ``key_field``: an object of objects keyed by that
    field, a row's own ``key_field`` value, when present, equal to its key).  Every field is checked with its type and rules; a missing
    ``required`` field and a field the declaration does not know are errors.  The message names the row and the field: ``[2].name: is required``
    (the index counts from 0; with ``key_field`` the row's key stands in its place: ``[main].endpoint: ...``)."""
    key_field = getattr(items, "key_field", None)
    fields = items.fields
    rows: list[tuple[str, Any]] = []
    if key_field:
        if not isinstance(value, dict):
            return f"must be an object keyed by {key_field}"
        rows = [(k, row) for k, row in value.items()]
    else:
        if not isinstance(value, list):
            return "must be a list of rows"
        rows = [(str(i), row) for i, row in enumerate(value)]
    known = {f.key for f in fields}
    for row_id, row in rows:
        at = f"[{row_id}]"
        if not isinstance(row, dict):
            return f"{at}: must be an object"
        if key_field:
            if key_field in row and row[key_field] != row_id:
                return f"{at}.{key_field}: must equal the key '{row_id}'"
            key_definition = next((f for f in fields if f.key == key_field), None)
            if key_definition is not None:
                error = validate_cli_config_value(key_definition, row_id)
                if error:
                    return f"{at}.{key_field}: {error}"
        for key in row:
            if key not in known:
                return f"{at}.{key}: unknown field"
        for field in fields:
            if field.key == key_field and field.key not in row:
                continue
            present = row.get(field.key)
            validation = CliConfigValidation.of(getattr(field, "validation", None))
            required = bool(getattr(field, "required", False)) or bool(validation and validation.required)
            if (present is None or present == "") and required and _is_empty(getattr(field, "default", None)):
                return f"{at}.{field.key}: is required"
            if field.key not in row:
                continue
            error = validate_cli_config_value(field, present)
            if error:
                return f"{at}.{field.key}: {error}"
    return None


_TRUE = {"true", "yes", "on", "1"}
_FALSE = {"false", "no", "off", "0"}


def parse_cli_config_input(entry_type: str, text: str) -> CliConfigValue:
    """A value typed in the terminal (``config set cors.cors.allowedOrigins a,b``)
    as the entry's type: ``number`` parsed, ``boolean`` from
    true/false/yes/no/on/off/1/0, ``string[]`` from a JSON array or a
    comma-separated list, ``json`` parsed, anything else as typed.  Raises
    :class:`ValueError` with the reason when the text does not parse."""
    trimmed = text.strip()
    if entry_type == "number":
        try:
            n = float(trimmed)
        except ValueError:
            n = math.nan
        if trimmed == "" or not math.isfinite(n):
            raise ValueError("must be a number")
        return int(n) if n.is_integer() and re.fullmatch(r"[+-]?\d+", trimmed) else n
    if entry_type == "boolean":
        lower = trimmed.lower()
        if lower in _TRUE:
            return True
        if lower in _FALSE:
            return False
        raise ValueError("must be true or false")
    if entry_type == "string[]":
        if trimmed.startswith("["):
            try:
                parsed = json.loads(trimmed)
            except ValueError:
                raise ValueError("must be a JSON array or a comma-separated list") from None
            if not isinstance(parsed, list):
                raise ValueError("must be a JSON array or a comma-separated list")
            return parsed
        return [] if trimmed == "" else [s.strip() for s in trimmed.split(",") if s.strip()]
    if entry_type == "json":
        try:
            return json.loads(trimmed)
        except ValueError:
            raise ValueError("must be JSON") from None
    return text


def infer_cli_config_entry_type(value: Any) -> str:
    """The entry type of a value of a free key (a ``custom`` section): number, boolean, string[], json or string."""
    if isinstance(value, bool):
        return "boolean"
    if isinstance(value, (int, float)):
        return "number"
    if isinstance(value, list):
        return "string[]" if all(isinstance(v, str) for v in value) else "json"
    if isinstance(value, dict):
        return "json"
    return "string"


def clone_cli_config_value(value: Any) -> Any:
    """A copy of a JSON value (so callers never share lists or dicts with a store)."""
    if isinstance(value, (list, dict)):
        return copy.deepcopy(value)
    return value


def cli_config_values_equal(a: Any, b: Any) -> bool:
    """True when two JSON values are equal."""
    if a is b:
        return True
    if isinstance(a, bool) != isinstance(b, bool):
        return False
    return bool(a == b)


__all__ = [
    "parse_cli_config_duration",
    "format_cli_config_duration",
    "validate_cli_config_value",
    "validate_cli_config_items",
    "parse_cli_config_input",
    "infer_cli_config_entry_type",
    "clone_cli_config_value",
    "cli_config_values_equal",
]
