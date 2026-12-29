"""Ranks: fractional indexes that order the tasks of a status column.  A rank is a non-empty text of base-62 digits (``0-9A-Za-z``, in
ASCII order, so plain text comparison orders them) read as the fraction ``0.d1d2d3...``; it never ends in ``0``.  ``rank_between`` makes a
rank strictly between two others, so a move writes one row.  Everything here is deterministic, so the ports match byte for byte."""

from __future__ import annotations

from typing import Any, Optional

__all__ = [
    "MAX_RANK_LENGTH",
    "RANK_DIGITS",
    "RankError",
    "compare_by_rank_then_id",
    "compare_ranks",
    "is_rank",
    "needs_renumbering",
    "rank_after",
    "rank_before",
    "rank_between",
    "spread_ranks",
]

RANK_DIGITS = "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz"
_BASE = len(RANK_DIGITS)
_MIDDLE = RANK_DIGITS[_BASE // 2]
#: A rank longer than this makes the column renumber.
MAX_RANK_LENGTH = 64


class RankError(Exception):
    pass


def _digit(c: str) -> int:
    return RANK_DIGITS.find(c)


def is_rank(value: Any) -> bool:
    """True for a well-formed rank: base-62 digits, not empty, not ending in ``0``."""
    if not isinstance(value, str) or not value or value.endswith("0"):
        return False
    return all(_digit(c) >= 0 for c in value)


def compare_ranks(a: str, b: str) -> int:
    """Text comparison by code unit, the order of the ranks (and of a binary collation in a database)."""
    return -1 if a < b else (1 if a > b else 0)


def compare_by_rank_then_id(a: dict[str, Any], b: dict[str, Any]) -> int:
    """The order of a column: by rank, ties by id."""
    return compare_ranks(a["rank"], b["rank"]) or compare_ranks(a["id"], b["id"])


def rank_between(a: Optional[str], b: Optional[str]) -> str:
    """A rank strictly between ``a`` and ``b`` (``a`` < ``b``); ``a`` None: before everything, ``b`` None: after everything."""
    if a is not None and not is_rank(a):
        raise RankError(f"not a rank: {a}")
    if b is not None and not is_rank(b):
        raise RankError(f"not a rank: {b}")
    if a is not None and b is not None and a >= b:
        raise RankError(f"{a} is not below {b}")
    if a is None and b is None:
        return _MIDDLE
    if a is None:
        return rank_before(b)  # type: ignore[arg-type]
    if b is None:
        return rank_after(a)
    return _midpoint(a, b)


def rank_after(a: Optional[str]) -> str:
    """The next rank after the last one: the first digit goes up, or ``z`` and the next place."""
    if a is None:
        return _MIDDLE
    if not is_rank(a):
        raise RankError(f"not a rank: {a}")
    return _after(a)


def _after(a: str) -> str:
    if a == "":
        return _MIDDLE
    d = _digit(a[0])
    if d < _BASE - 1:
        return RANK_DIGITS[d + 1]
    return RANK_DIGITS[_BASE - 1] + _after(a[1:])


def rank_before(b: str) -> str:
    """A rank below ``b`` (the first of a column)."""
    if not is_rank(b):
        raise RankError(f"not a rank: {b}")
    return _before(b)


def _before(b: str) -> str:
    d = _digit(b[0])
    if d > 1:
        return RANK_DIGITS[d - 1]
    if d == 1:
        return RANK_DIGITS[0] + _MIDDLE
    return RANK_DIGITS[0] + _before(b[1:])


def _midpoint(a: str, b: Optional[str]) -> str:
    """The midpoint of ``a`` and ``b`` as fractions (``a`` may be empty: zero; ``b`` None: one).  Integer arithmetic only, rounds up."""
    if b is not None:
        n = 0
        while (a[n] if n < len(a) else RANK_DIGITS[0]) == (b[n] if n < len(b) else None):
            n += 1
        if n > 0:
            return b[:n] + _midpoint(a[n:], b[n:])
    da = _digit(a[0]) if a else 0
    db = _digit(b[0]) if b is not None else _BASE
    if db - da > 1:
        return RANK_DIGITS[(da + db + 1) // 2]
    if b is not None and len(b) > 1:
        return b[:1]
    return RANK_DIGITS[da] + _midpoint(a[1:], None)


def needs_renumbering(rank: str) -> bool:
    """True when a rank must trigger the renumbering of its column."""
    return len(rank) > MAX_RANK_LENGTH


def spread_ranks(count: int) -> list[str]:
    """``count`` ranks in order, evenly spread over the range, as many places as it takes to leave room for inserts (about three times the count)."""
    if isinstance(count, bool) or not isinstance(count, int) or count < 0:
        raise RankError("count must be a whole number")
    if count == 0:
        return []
    places = 1
    rng = _BASE
    wanted = (count + 1) * 3
    while rng < wanted:
        places += 1
        rng *= _BASE
    step = rng // (count + 1)
    out: list[str] = []
    for i in range(1, count + 1):
        v = step * i
        text = ""
        for _ in range(places):
            text = RANK_DIGITS[v % _BASE] + text
            v //= _BASE
        out.append(text.rstrip("0"))
    return out
