"""Small helpers that give Python the number and text semantics of the Node reference (JavaScript), so the three
servers print the same numbers and CSV bytes: ``String(n)``, ``Number(text)``, ``Math.round``, ``Number.isInteger``."""

from __future__ import annotations

import math
import re
from decimal import Decimal
from typing import Any, Optional

MAX_SAFE_INTEGER = 9007199254740991

_DEC = re.compile(r"[+-]?(?:\d+\.?\d*|\.\d+)(?:[eE][+-]?\d+)?", re.ASCII)
_RADIX = re.compile(r"0[xX][0-9a-fA-F]+|0[oO][0-7]+|0[bB][01]+", re.ASCII)


def is_number(v: Any) -> bool:
    """``typeof v === 'number'``: an int or float, never a bool."""
    return isinstance(v, (int, float)) and not isinstance(v, bool)


def is_integer(v: Any) -> bool:
    """``Number.isInteger(v)``: a whole number (``3`` and ``3.0``), not a bool, text or infinity."""
    if isinstance(v, bool):
        return False
    if isinstance(v, int):
        return True
    return isinstance(v, float) and math.isfinite(v) and v.is_integer()


def num(v: float) -> Any:
    """A float with a whole value as an int (``3.0`` -> ``3``), so JSON prints it as JavaScript does."""
    if isinstance(v, float) and math.isfinite(v) and v.is_integer() and abs(v) <= MAX_SAFE_INTEGER:
        return int(v)
    return v


def js_number(text: str) -> float:
    """``Number(text)`` for a text (NaN when it is not a number; infinity for ``Infinity``)."""
    s = text.strip()
    if s == "":
        return 0.0
    if _RADIX.fullmatch(s):
        return float(int(s, 0))
    if _DEC.fullmatch(s):
        return float(s)
    if s in ("Infinity", "+Infinity"):
        return math.inf
    if s == "-Infinity":
        return -math.inf
    return math.nan


def js_round(x: float) -> float:
    """``Math.round``: halves go up (toward +infinity)."""
    return float(math.floor(x + 0.5))


def js_num_str(x: float) -> str:
    """``String(x)`` for a number: ``5`` not ``5.0``, plain digits up to 1e21, ``1e-7`` style exponents below 1e-6."""
    if isinstance(x, bool):
        return "true" if x else "false"
    if isinstance(x, int):
        return str(x)
    if math.isnan(x):
        return "NaN"
    if math.isinf(x):
        return "Infinity" if x > 0 else "-Infinity"
    if x == 0:
        return "0"
    d = Decimal(repr(x))
    sign, digits, exp = d.as_tuple()
    ds = "".join(map(str, digits)).rstrip("0") or "0"
    k = len(digits) + exp  # the decimal point sits after k digits of ds
    n = k
    out: str
    if len(ds) <= n <= 21:
        out = ds + "0" * (n - len(ds))
    elif 0 < n <= 21:
        out = ds[:n] + "." + ds[n:]
    elif -6 < n <= 0:
        out = "0." + "0" * (-n) + ds
    else:
        e = n - 1
        mant = ds[0] + ("." + ds[1:] if len(ds) > 1 else "")
        out = f"{mant}e{'+' if e >= 0 else '-'}{abs(e)}"
    return ("-" if sign else "") + out


def js_str(v: Any) -> str:
    """``String(v)`` for the values a cell can hold (null/undefined are not handled here: callers test them first)."""
    if isinstance(v, str):
        return v
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, (int, float)):
        return js_num_str(v)
    if v is None:
        return "null"
    return str(v)
