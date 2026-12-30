"""Rules for the rows of a collection: ``query_rows``, number and date formatting, ``encode_segment`` and ``pager_url``.

A port of the engine's ``data.ts`` and of the data half of ``template.ts`` (vectors: ``tests/fixtures/site/data``).
Pure: no I/O, no locale.  Rows are plain dicts; numbers are IEEE doubles (an ``int`` is converted to ``float`` when
read); a lone surrogate in a text becomes U+FFFD before anything else happens.
"""

from __future__ import annotations

import math
import re
from functools import cmp_to_key
from typing import Any

ENGLISH_MONTHS = ["January", "February", "March", "April", "May", "June", "July", "August", "September", "October",
                  "November", "December"]

_SURROGATES = re.compile("[\ud800-\udfff]")
_ESC = {"&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;", "{": "&#123;"}
_ESC_RE = re.compile("[&<>\"'{]")
_FOLD = {c: c + 32 for c in range(0x41, 0x5B)}
_OPS = frozenset(["eq", "ne", "contains", "gt", "lt", "empty", "notEmpty"])
_NUMBER = re.compile(r"-?[0-9]+(?:\.[0-9]+)?\Z")


def scrub(s: str) -> str:
    """Replaces every lone surrogate by U+FFFD (a Python string holds a valid pair as one character)."""
    return _SURROGATES.sub("\ufffd", s) if _SURROGATES.search(s) else s


def esc(s: str) -> str:
    """Escapes ``& < > " '`` and ``{`` (so a value can never hold a token even if the output were filled again)."""
    return _ESC_RE.sub(lambda m: _ESC[m.group(0)], s)


def _is_number(v: Any) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool)


def _to_double(v: Any) -> float | None:
    try:
        n = float(v)
    except OverflowError:
        return None
    return n if math.isfinite(n) else None


def row_value(row: Any, name: Any) -> Any:
    """The value of a field: a string, a finite number (as float), a boolean or a list of strings; else None."""
    if not isinstance(row, dict) or not isinstance(name, str) or name not in row:
        return None
    v = row[name]
    if isinstance(v, str):
        return scrub(v)
    if isinstance(v, bool):
        return v
    if _is_number(v):
        return _to_double(v)
    if isinstance(v, list):
        return [scrub(x) for x in v if isinstance(x, str)]
    return None


def format_number(n: Any) -> str:
    """The shortest decimal text that reads back as the same number, never with an exponent; ``-0`` is ``0``."""
    if not _is_number(n):
        return ""
    f = _to_double(n)
    if f is None:
        return ""
    if f == 0:
        return "0"
    s = repr(f)
    if "e" not in s:
        return s[:-2] if s.endswith(".0") else s
    mantissa, exp = s.split("e")
    sign = "-" if mantissa.startswith("-") else ""
    mantissa = mantissa.lstrip("-")
    whole, _, frac = mantissa.partition(".")
    digits = whole + frac
    point = len(whole) + int(exp)
    if point <= 0:
        return f"{sign}0.{'0' * -point}{digits}"
    if point >= len(digits):
        return sign + digits + "0" * (point - len(digits))
    return f"{sign}{digits[:point]}.{digits[point:]}"


def value_text(v: Any) -> str:
    """The text of a value: a number as ``format_number``, a boolean as ``true``/``false``, a list joined with ', '."""
    if v is None:
        return ""
    if isinstance(v, bool):
        return "true" if v else "false"
    if _is_number(v):
        return format_number(v)
    if isinstance(v, list):
        return ", ".join(v)
    return v


def compare_code_points(a: str, b: str) -> int:
    """Compares two strings by code point: negative, 0 or positive."""
    return -1 if a < b else (1 if a > b else 0)


def _fold(s: str) -> str:
    return s.translate(_FOLD)


def _parse_number(s: str) -> float | None:
    return _to_double(s) if _NUMBER.match(s) else None


def _is_empty(v: Any) -> bool:
    return v is None or v == "" and isinstance(v, str) or (isinstance(v, list) and len(v) == 0)


def _equals(v: Any, value: str) -> bool:
    if isinstance(v, list):
        return value in v
    if isinstance(v, str):
        return v == value
    if isinstance(v, bool):
        return value == ("true" if v else "false")
    if _is_number(v):
        n = _parse_number(value)
        return n is not None and n == v
    return False


def _matches(v: Any, op: str, value: str) -> bool:
    if op == "empty":
        return _is_empty(v)
    if op == "notEmpty":
        return not _is_empty(v)
    if op == "eq":
        return _equals(v, value)
    if op == "ne":
        return not _equals(v, value)
    if op == "contains":
        if v is None:
            return False
        needle = _fold(value)
        return any(needle in _fold(t) for t in (v if isinstance(v, list) else [value_text(v)]))
    if op in ("gt", "lt"):
        if isinstance(v, str):
            c = compare_code_points(v, value)
        elif _is_number(v) and not isinstance(v, bool):
            n = _parse_number(value)
            if n is None:
                return False
            c = -1 if v < n else (1 if v > n else 0)
        else:
            return False
        return c > 0 if op == "gt" else c < 0
    return False


def _rank(v: Any) -> int:
    return 1 if isinstance(v, bool) else (2 if isinstance(v, str) else 0)


def _sort_key(v: Any) -> Any:
    if isinstance(v, list):
        return v[0] if v else None
    return v


def _compare_keys(a: Any, b: Any) -> int:
    ra, rb = _rank(a), _rank(b)
    if ra != rb:
        return -1 if ra < rb else 1
    if isinstance(a, str):
        return compare_code_points(a, b)
    x = (1 if a else 0) if isinstance(a, bool) else a
    y = (1 if b else 0) if isinstance(b, bool) else b
    return -1 if x < y else (1 if x > y else 0)


def _count(n: Any, fallback: int) -> int:
    if _is_number(n) and math.isfinite(n):
        return max(0, math.floor(n))
    return fallback


def query_rows(rows: Any, options: dict | None = None) -> dict:
    """Filters, sorts and pages rows in memory: ``{"items": [...], "total": n}``.

    ``options`` keys: ``filters`` (list of ``{field, op, value}``, ANDed), ``sort`` (``{field, dir}``), ``skip``,
    ``take``, ``fields`` (the only fields that may be read; the rows returned hold exactly these).  See the README of
    the engine ("Dynamic data") for the rules; the input is never changed.
    """
    options = options if isinstance(options, dict) else {}
    fields = options.get("fields")
    allowed = {x for x in fields if isinstance(x, str)} if isinstance(fields, list) else None
    filters = options.get("filters")
    filters = filters if isinstance(filters, list) else []
    items = rows if isinstance(rows, list) else []

    def keep(row: Any) -> bool:
        for f in filters:
            if not isinstance(f, dict) or not isinstance(f.get("field"), str) \
                    or not isinstance(f.get("op"), str) or f["op"] not in _OPS or (allowed is not None and f["field"] not in allowed):
                return False
            fv = f.get("value")
            if not _matches(row_value(row, f["field"]), f["op"], scrub(fv) if isinstance(fv, str) else ""):
                return False
        return True

    result = [r for r in items if keep(r)]
    total = len(result)
    sort = options.get("sort")
    if isinstance(sort, dict) and isinstance(sort.get("field"), str) and (allowed is None or sort["field"] in allowed):
        desc = sort.get("dir") == "desc"
        keyed = [(i, r, _sort_key(row_value(r, sort["field"]))) for i, r in enumerate(result)]

        def cmp(a: tuple, b: tuple) -> int:
            if a[2] is None or b[2] is None:
                return a[0] - b[0] if a[2] is b[2] else (1 if a[2] is None else -1)
            c = _compare_keys(a[2], b[2])
            return (-c if desc else c) if c != 0 else a[0] - b[0]

        result = [x[1] for x in sorted(keyed, key=cmp_to_key(cmp))]
    skip = _count(options.get("skip"), 0)
    take_opt = options.get("take")
    take = len(result) if take_opt is None else _count(take_opt, 0)
    result = result[skip:skip + take]
    if allowed is not None:
        names = [x for x in fields if isinstance(x, str)]
        result = [{n: row_value(r, n) for n in names} for r in result]
    return {"items": result, "total": total}


# -- dates ---------------------------------------------------------------------------------------------------------

def _days_from_civil(y: int, m: int, d: int) -> int:
    yy = y - 1 if m <= 2 else y
    era = yy // 400
    yoe = yy - era * 400
    doy = (153 * (m + (-3 if m > 2 else 9)) + 2) // 5 + d - 1
    doe = yoe * 365 + yoe // 4 - yoe // 100 + doy
    return era * 146097 + doe - 719468


def _civil_from_days(z0: int) -> tuple[int, int, int]:
    z = z0 + 719468
    era = z // 146097
    doe = z - era * 146097
    yoe = (doe - doe // 1460 + doe // 36524 - doe // 146096) // 365
    doy = doe - (365 * yoe + yoe // 4 - yoe // 100)
    mp = (5 * doy + 2) // 153
    d = doy - (153 * mp + 2) // 5 + 1
    m = mp + 3 if mp < 10 else mp - 9
    return yoe + era * 400 + (1 if m <= 2 else 0), m, d


_DATE = re.compile(r"([0-9]{4})-([0-9]{2})-([0-9]{2})(?:[T ]([0-9]{2}):([0-9]{2})(?::([0-9]{2})(?:\.[0-9]+)?)?"
                   r"(Z|[+-][0-9]{2}:?[0-9]{2})?)?\Z")


def _leap(y: int) -> bool:
    return (y % 4 == 0 and y % 100 != 0) or y % 400 == 0


def _month_days(y: int, m: int) -> int:
    return (29 if _leap(y) else 28) if m == 2 else (30 if m in (4, 6, 9, 11) else 31)


def read_months(v: Any) -> list[str]:
    """The twelve month names of a file, or the English ones when ``v`` is not a list of twelve strings."""
    return v if isinstance(v, list) and len(v) == 12 and all(isinstance(x, str) for x in v) else ENGLISH_MONTHS


def format_date(value: Any, months: Any = None) -> str | None:
    """``D Month YYYY`` (UTC) of an ISO date or date and time, or None.  See the engine's ``formatDate``."""
    if not isinstance(value, str):
        return None
    m = _DATE.match(value)
    if not m:
        return None
    y, mo, d = int(m.group(1)), int(m.group(2)), int(m.group(3))
    if y < 1 or mo < 1 or mo > 12 or d < 1 or d > _month_days(y, mo):
        return None
    if m.group(4) is not None:
        h, mi = int(m.group(4)), int(m.group(5))
        s = 0 if m.group(6) is None else int(m.group(6))
        if h > 23 or mi > 59 or s > 59:
            return None
        offset = 0
        zone = m.group(7)
        if zone is not None and zone != "Z":
            digits = zone.replace(":", "")
            oh, om = int(digits[1:3]), int(digits[3:5])
            if oh > 23 or om > 59:
                return None
            offset = (-1 if digits[0] == "-" else 1) * (oh * 60 + om)
        minutes = h * 60 + mi - offset
        y, mo, d = _civil_from_days(_days_from_civil(y, mo, d) + minutes // 1440)
        if y < 1 or y > 9999:
            return None
    names = read_months(months)
    return f"{d} {esc(names[mo - 1])} {y:04d}"


def encode_segment(s: str) -> str:
    """Percent-encodes the UTF-8 bytes of a string except ``A-Z a-z 0-9 - . _ ~`` (capital hex digits)."""
    out = []
    for b in scrub(s if isinstance(s, str) else "").encode("utf-8"):
        if 0x30 <= b <= 0x39 or 0x41 <= b <= 0x5A or 0x61 <= b <= 0x7A or b in (0x2D, 0x2E, 0x5F, 0x7E):
            out.append(chr(b))
        else:
            out.append("%%%02X" % b)
    return "".join(out)


_PARAM = re.compile(r"[A-Za-z0-9._~%+,;:@/=!$'()*-]*\Z")


def pager_url(url: Any, page: int) -> str:
    """The request's address with the page parameter ``p`` set (page 1 has none); see the engine's ``pagerUrl``."""
    target = url if isinstance(url, str) else "/"
    h = target.find("#")
    if h != -1:
        target = target[:h]
    q = target.find("?")
    path = target if q == -1 else target[:q]
    query = "" if q == -1 else target[q + 1:]
    ok = path[:1] == "/" and path[1:2] != "/"
    if ok:
        for ch in path:
            c = ord(ch)
            if c <= 0x20 or c == 0x7F or c == 0x5C:
                ok = False
                break
    if not ok:
        path = "/"
    params = [p for p in query.split("&") if p != "" and p.split("=")[0] != "p" and _PARAM.match(p)]
    if page > 1:
        params.append(f"p={page}")
    return path + ("?" + "&".join(params) if params else "")
