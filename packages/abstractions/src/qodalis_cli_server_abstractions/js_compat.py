"""JavaScript's number, key-order and string semantics for Python, so the three servers print and compare the same values
(the flows expression language pins them): ``String(number)``, ECMAScript object key order, UTF-16 lengths and comparisons.

Numbers are IEEE doubles: an ``int`` and a ``float`` are the same kind of value (``1 == 1.0``), and a ``bool`` is never a
number (``is_number(True)`` is false)."""

from __future__ import annotations

import math
import re
from typing import Any, Iterable, Mapping

__all__ = [
    "is_number",
    "js_number_to_string",
    "ordered_keys",
    "to_double",
    "utf16_compare",
    "utf16_length",
    "utf16_offset",
]

_INDEX_KEY = re.compile(r"(?:0|[1-9][0-9]*)\Z", re.ASCII)
#: The largest canonical array index (2^32 - 2): ``"4294967295"`` is an ordinary key.
_MAX_INDEX = 4294967294


def is_number(value: Any) -> bool:
    """``typeof value === 'number'``: an ``int`` or ``float``, never a ``bool``."""
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def to_double(value: Any) -> float:
    """A number as the double JavaScript holds (an ``int`` too large for a double is infinity)."""
    try:
        return float(value)
    except OverflowError:
        return math.inf if value > 0 else -math.inf


def js_number_to_string(value: Any) -> str:
    """``String(number)``: ``1`` not ``1.0``, plain decimals from 1e-6 up to 1e21 (exclusive), then ``1e+21`` / ``1e-7``
    exponent forms with the shortest digits that round-trip, ``-0`` as ``0``, ``NaN``, ``Infinity`` and ``-Infinity``."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise TypeError("a number is needed")
    x = to_double(value)
    if math.isnan(x):
        return "NaN"
    if math.isinf(x):
        return "Infinity" if x > 0 else "-Infinity"
    if x == 0:
        return "0"
    sign = "-" if x < 0 else ""
    # repr() is the shortest text that round-trips (as JavaScript's): take its digits and decimal exponent
    mantissa, _, exp_text = repr(abs(x)).partition("e")
    whole, _, fraction = mantissa.partition(".")
    digits = (whole + fraction).lstrip("0")
    # n: where the decimal point sits relative to the first digit (value = 0.DIGITS * 10^n)
    n = len(whole.lstrip("0")) if whole.strip("0") else -(len(fraction) - len(fraction.lstrip("0")))
    n += int(exp_text) if exp_text else 0
    digits = digits.rstrip("0")
    k = len(digits)
    if k <= n <= 21:
        text = digits + "0" * (n - k)
    elif 0 < n <= 21:
        text = digits[:n] + "." + digits[n:]
    elif -6 < n <= 0:
        text = "0." + "0" * (-n) + digits
    else:
        e = n - 1
        text = digits[0] + ("." + digits[1:] if k > 1 else "") + "e" + ("+" if e >= 0 else "-") + str(abs(e))
    return sign + text


def ordered_keys(obj: Mapping[str, Any]) -> list[str]:
    """The keys of an object in ECMAScript's order: canonical array indexes (``"0"``, ``"7"``, ``"200"``; not ``"07"``, not
    ``"-1"``) first, ascending numerically, then the other keys in the order they were added."""
    indexes: list[str] = []
    others: list[str] = []
    for key in obj:
        if isinstance(key, str) and _INDEX_KEY.match(key) and int(key) <= _MAX_INDEX:
            indexes.append(key)
        else:
            others.append(key)
    if not indexes:
        return others
    indexes.sort(key=int)
    return indexes + others


def utf16_length(text: str) -> int:
    """``text.length`` in JavaScript: the UTF-16 code units (an astral character is two)."""
    return len(text) + sum(1 for ch in text if ch > "￿")


def utf16_offset(text: str, index: int) -> int:
    """The UTF-16 offset of the character at code point ``index``."""
    return index + sum(1 for ch in text[:index] if ch > "￿")


def _units(text: str) -> bytes:
    return text.encode("utf-16-be", "surrogatepass")


def utf16_compare(a: str, b: str) -> int:
    """-1, 0 or 1: ``a`` against ``b`` by UTF-16 code units (JavaScript's ``<``), not by code points."""
    if a == b:
        return 0
    ua, ub = _units(a), _units(b)
    return -1 if ua < ub else 1
