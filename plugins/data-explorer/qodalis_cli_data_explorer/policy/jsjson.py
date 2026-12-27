"""JSON read and written the way JavaScript does, so the policy decides on the same values as the Node reference.

``JSON.parse`` refuses ``NaN`` and ``Infinity``, reads every number as a double and orders integer-like keys first;
``JSON.stringify`` prints a double the shortest way.  The policy compares and prints parsed bodies, so it reads
them through here.
"""

from __future__ import annotations

import json
from typing import Any

from qodalis_cli_server_abstractions.data_explorer_js import js_number_to_string


class JsonError(ValueError):
    """The text is not JSON."""


def _constant(name: str) -> Any:
    raise JsonError(f"Unexpected token {name}")


def _number(text: str) -> int | float:
    value = float(text)
    # JavaScript has no difference between 1 and 1.0: a whole number is an int (up to what it prints in full)
    if value.is_integer() and abs(value) < 1e21:
        return int(value)
    return value


def parse_json(text: str) -> Any:
    """``JSON.parse`` of JavaScript.  Raises :class:`JsonError` for text that is not JSON (also text nested so deeply that
    Python cannot read it)."""
    try:
        return json.loads(text, parse_constant=_constant, parse_int=_number, parse_float=_number)
    except (ValueError, RecursionError) as error:
        raise JsonError(str(error)) from error


def _is_index(key: str) -> bool:
    return key.isascii() and key.isdigit() and (key == "0" or key[0] != "0") and int(key) < 4294967295


def js_keys(value: dict[str, Any]) -> list[str]:
    """The keys of an object in the order JavaScript lists them: integer-like keys ascending first, then the rest as inserted."""
    keys = list(value)
    if not any(_is_index(k) for k in keys):
        return keys
    return sorted((k for k in keys if _is_index(k)), key=int) + [k for k in keys if not _is_index(k)]


def stringify(value: Any) -> str:
    """``JSON.stringify`` of JavaScript, for what :func:`parse_json` and the query reader return."""
    out: list[str] = []
    _write(value, out)
    return "".join(out)


def _write(value: Any, out: list[str]) -> None:
    if value is None:
        out.append("null")
    elif value is True:
        out.append("true")
    elif value is False:
        out.append("false")
    elif isinstance(value, str):
        out.append(json.dumps(value, ensure_ascii=False))
    elif isinstance(value, (int, float)):
        out.append(js_number_to_string(value) if value == value and value not in (float("inf"), float("-inf")) else "null")
    elif isinstance(value, (list, tuple)):
        out.append("[")
        for index, item in enumerate(value):
            if index:
                out.append(",")
            _write(item, out)
        out.append("]")
    elif isinstance(value, dict):
        out.append("{")
        first = True
        for key in js_keys(value):
            if not first:
                out.append(",")
            first = False
            out.append(json.dumps(key, ensure_ascii=False))
            out.append(":")
            _write(value[key], out)
        out.append("}")
    else:
        out.append("null")
