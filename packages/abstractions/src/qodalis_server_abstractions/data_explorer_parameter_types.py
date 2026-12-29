"""Exact numeric parameters.

A JSON number is a double, so a client sends an integer beyond 2^53 or a decimal with more than 15 significant digits
as a JSON string.  Without a type the server cannot tell such a string from text, and the database would compare it as
text or as a floating point number.  The request therefore names the type of a parameter (``parameterTypes``), and the
value of a numeric one is bound as an exact number of the driver: a Python ``int`` or ``decimal.Decimal`` (the Python
drivers bind both exactly, so no cast is written into the SQL, unlike the Node server).
"""

from __future__ import annotations

import re
from decimal import Decimal
from typing import Any, Mapping

#: The types a parameter can name.  Only ``integer``, ``decimal`` and ``number`` change how a string value is bound.
DATA_EXPLORER_PARAMETER_TYPES = ("text", "integer", "decimal", "number", "boolean", "date", "datetime", "null", "json")

_INTEGER_LITERAL = re.compile(r"[+-]?[0-9]+\Z")
_DECIMAL_LITERAL = re.compile(r"[+-]?([0-9]+(\.[0-9]*)?|\.[0-9]+)\Z")
_NUMERIC = frozenset({"integer", "decimal", "number"})

#: Most digits an exact number of each database holds (``mysql`` is checked on its own, see :func:`_check_range`).
_PRECISION = {"mssql": 38}
_INT64_MIN = -(2**63)
_INT64_MAX = 2**63 - 1
#: Python refuses to convert more than 4,300 digits to an integer; no database numeric holds more than a few hundred, so
#: a literal of more digits is refused for every dialect with the same message (never an unexpected error).
_MAX_DIGITS = 4000


class InvalidParameterError(ValueError):
    """A parameter whose type and value do not agree (``code == "invalid_parameter"``)."""

    code = "invalid_parameter"

    def __init__(self, parameter: str, reason: str) -> None:
        super().__init__(f"Invalid parameter @{parameter}: {reason}")
        self.parameter = parameter


def is_parameter_type(value: Any) -> bool:
    """Whether a name is one of the parameter types."""
    return isinstance(value, str) and value in DATA_EXPLORER_PARAMETER_TYPES


def _digits_of(text: str) -> tuple[int, int]:
    """The digits before and after the decimal point of a literal (leading zeros of the whole part are not counted)."""
    body = text.lstrip("+-")
    whole, _, fraction = body.partition(".")
    return len(whole.lstrip("0")), len(fraction)


def _check_range(name: str, text: str, integer: bool, dialect: str | None) -> None:
    whole, scale = _digits_of(text)
    if whole + scale > _MAX_DIGITS or len(text) > _MAX_DIGITS + 2:
        raise InvalidParameterError(name, f"{max(whole + scale, len(text) - 1)} digits are more than the {_MAX_DIGITS} digits a number may have")
    if dialect == "mysql":
        # DECIMAL(65, s) with s the digits after the point, at most 30
        if scale > 30:
            raise InvalidParameterError(name, f"{scale} decimal places do not fit the 30 places of a MySQL DECIMAL")
        capped = scale
        if whole > 65 - capped:
            raise InvalidParameterError(name, f"{whole} integer digits do not fit the 65 digits of a MySQL DECIMAL")
    elif dialect in _PRECISION and whole + scale > _PRECISION[dialect]:
        raise InvalidParameterError(name, f"{whole + scale} digits do not fit the {_PRECISION[dialect]} digits of a SQL Server decimal")
    if dialect == "sqlite" and scale == 0 and not _INT64_MIN <= int(text) <= _INT64_MAX:
        raise InvalidParameterError(name, "the integer does not fit 64 bits (SQLite integers are signed 64-bit)")


def _convert(name: str, kind: str, value: Any, dialect: str | None) -> Any:
    if isinstance(value, (list, tuple)):
        return [_convert(name, kind, item, dialect) for item in value]
    # A JSON number is already what the client could write: it is bound as it is
    if not isinstance(value, str):
        return value
    text = value.strip()
    pattern = _INTEGER_LITERAL if kind == "integer" else _DECIMAL_LITERAL
    if not pattern.match(text):
        shown = value if len(value) <= 40 else value[:40] + "..."
        what = "integer" if kind == "integer" else "number"
        extra = "" if kind == "integer" else " and decimal point"
        raise InvalidParameterError(name, f'"{shown}" is not a valid {what} (digits with an optional sign{extra}, no exponent)')
    _check_range(name, text, kind == "integer", dialect)
    if "." not in text:
        return int(text)
    if dialect == "sqlite":
        # SQLite has no exact decimal: the text is bound (a column with numeric affinity converts it to a double)
        return text
    return Decimal(text)


def exact_numeric_parameters(
    parameters: Mapping[str, Any] | None, types: Mapping[str, str] | None, dialect: str | None,
) -> dict[str, Any]:
    """The request's parameters with every numeric-typed string made exact: an ``int`` for a whole number, a ``Decimal``
    for a number with a fraction (SQLite: the text, a documented limit).  Values that are not strings, and parameters of
    any other type, are returned as they are.

    Raises:
        InvalidParameterError: A numeric type whose value is not a valid literal, or does not fit the database's numeric.
    """
    params = dict(parameters or {})
    if not types:
        return params
    for name, kind in types.items():
        if kind in _NUMERIC and name in params:
            params[name] = _convert(name, kind, params[name], dialect)
    return params


__all__ = [
    "DATA_EXPLORER_PARAMETER_TYPES",
    "InvalidParameterError",
    "exact_numeric_parameters",
    "is_parameter_type",
]
