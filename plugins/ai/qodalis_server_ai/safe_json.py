"""JSON the way ``JSON.stringify`` writes it, never raising: NaN and the infinities are ``null``, a value JSON has no type for is a string."""

from __future__ import annotations

import json
import math
from typing import Any


def _default(value: Any) -> Any:
    """What ``JSON.stringify`` would make of a value JSON has no type for: a string (bytes decoded, sets as lists)."""
    if isinstance(value, (set, frozenset)):
        return list(value)
    if isinstance(value, (bytes, bytearray)):
        return bytes(value).decode("utf-8", "replace")
    return str(value)


def _no_nan(value: Any) -> Any:
    """``NaN`` and the infinities are ``null`` in JSON.stringify."""
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, dict):
        return {str(k): _no_nan(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_no_nan(v) for v in value]
    return value


def json_safe(value: Any) -> Any:
    """The value as JSON would carry it: never raises (NaN is null, a type JSON has no form for is a string)."""
    return value if value is None else json.loads(json.dumps(_no_nan(value), default=_default, allow_nan=False))


def dumps(value: Any) -> str:
    """Compact JSON of any value (UTF-8 kept as it is)."""
    return json.dumps(_no_nan(value), separators=(",", ":"), ensure_ascii=False, default=_default, allow_nan=False)


def dumps_pretty(value: Any) -> str:
    """JSON with two-space indentation, as ``JSON.stringify(value, null, 2)`` writes it."""
    return json.dumps(_no_nan(value), indent=2, ensure_ascii=False, default=_default, allow_nan=False)
