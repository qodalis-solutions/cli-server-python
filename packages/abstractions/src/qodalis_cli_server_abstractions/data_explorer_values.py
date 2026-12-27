"""Turning a value a database driver returned into one JSON can carry."""

from __future__ import annotations

import base64
import datetime
import decimal
from typing import Any, NamedTuple

#: Longest binary value sent to a client: the first bytes are kept and ``size`` tells the total.
BINARY_PREVIEW_BYTES = 4096

#: Values nested deeper than this are returned as they are.
MAX_DEPTH = 32

#: Values visited at most: a value that shares parts of itself many times is cut here, the rest returned as it is.
MAX_VISITED = 100_000

_MAX_SAFE_INTEGER = 2**53 - 1


class NormalizedValue(NamedTuple):
    """The JSON-safe value and its type name (``(value, type)``; also ``.value`` and ``.type``)."""

    value: Any
    type: str


class _Walk:
    __slots__ = ("visited", "path")

    def __init__(self) -> None:
        self.visited = 0
        #: Ids of the lists and dicts being converted, from the top to the current one: meeting one again is a cycle.
        self.path: set[int] = set()


def normalize_value(value: Any) -> NormalizedValue:
    """Turn a value a database driver returned into one JSON can carry, and name its type.

    Integers beyond 2^53 and decimals travel as strings, dates as ISO 8601 (UTC, with milliseconds), bytes as
    ``{"$binary", "size"}`` (base64 of the first 4096 bytes), ``NaN`` and infinities as ``None``.  Lists, tuples
    and dicts are converted inside too (a new value; the input is not changed), down to 32 levels; deeper
    values are returned as they are.  A value that holds itself (a cycle) becomes ``None`` where it repeats.
    After 100,000 visited values (shared parts are visited each time they are met) the rest is returned as
    it is, so a value of many shared parts cannot take long.  A value of another type (a UUID, an address) becomes
    its text.  A float that holds a whole number within the safe range becomes an ``int``, as JavaScript has
    no difference between ``1`` and ``1.0``.  ``type`` names the top-level value only.

    Returns:
        The value and its type: ``string``, ``number``, ``boolean``, ``object``, ``array``, ``null``,
        ``bigint``, ``decimal``, ``date`` or ``binary``.
    """
    return _normalize_at(value, 0, _Walk())


def _plain_type(value: Any) -> str:
    if value is None:
        return "null"
    if isinstance(value, (list, tuple)):
        return "array"
    if isinstance(value, dict):
        return "object"
    if isinstance(value, bool):
        return "boolean"
    if isinstance(value, (int, float)):
        return "number"
    if isinstance(value, str):
        return "string"
    return "object"


def _iso(value: datetime.datetime) -> str:
    if value.tzinfo is not None:
        value = value.astimezone(datetime.timezone.utc).replace(tzinfo=None)
    return value.strftime("%Y-%m-%dT%H:%M:%S.") + f"{value.microsecond // 1000:03d}Z"


def _normalize_at(value: Any, depth: int, walk: _Walk) -> NormalizedValue:
    walk.visited += 1
    if walk.visited > MAX_VISITED:
        # Out of budget: as it is (the type is only a hint here)
        return NormalizedValue(value, _plain_type(value))
    if value is None:
        return NormalizedValue(None, "null")
    if isinstance(value, str):
        return NormalizedValue(value, "string")
    if isinstance(value, bool):
        return NormalizedValue(value, "boolean")
    if isinstance(value, int):
        if -_MAX_SAFE_INTEGER <= value <= _MAX_SAFE_INTEGER:
            return NormalizedValue(value, "number")
        return NormalizedValue(str(value), "bigint")
    if isinstance(value, float):
        if value != value or value in (float("inf"), float("-inf")):
            return NormalizedValue(None, "number")
        if value.is_integer():
            if abs(value) > _MAX_SAFE_INTEGER:
                return NormalizedValue(str(int(value)), "bigint")
            return NormalizedValue(int(value), "number")
        return NormalizedValue(value, "number")
    if isinstance(value, decimal.Decimal):
        return NormalizedValue(str(value), "decimal")
    if isinstance(value, datetime.datetime):
        return NormalizedValue(_iso(value), "date")
    if isinstance(value, (datetime.date, datetime.time)):
        return NormalizedValue(value.isoformat(), "date")
    if isinstance(value, (bytes, bytearray, memoryview)):
        raw = bytes(value)
        return NormalizedValue({"$binary": base64.b64encode(raw[:BINARY_PREVIEW_BYTES]).decode("ascii"), "size": len(raw)}, "binary")
    if isinstance(value, (list, tuple, dict)):
        if id(value) in walk.path:
            return NormalizedValue(None, "null")
        if depth >= MAX_DEPTH:
            return NormalizedValue(value, _plain_type(value))
        walk.path.add(id(value))
        try:
            if isinstance(value, dict):
                out_dict = {
                    (key if isinstance(key, str) else str(key)): _normalize_at(item, depth + 1, walk).value
                    for key, item in value.items()
                }
                return NormalizedValue(out_dict, "object")
            return NormalizedValue([_normalize_at(item, depth + 1, walk).value for item in value], "array")
        finally:
            walk.path.discard(id(value))
    return NormalizedValue(str(value), "string")
