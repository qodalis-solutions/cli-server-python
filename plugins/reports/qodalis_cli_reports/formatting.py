"""Display formatting of cell values (tables of the HTML export, axis labels). Locale-neutral: en-US digits."""

from __future__ import annotations

import json
import math
import re
from decimal import ROUND_HALF_UP, Decimal
from typing import Any, Dict, Optional

from .jsutil import is_number, js_number, js_round, js_str
from .times import iso, local_parts, parse_instant


def format_number(n: float, decimals: Optional[int] = None) -> str:
    """``Intl.NumberFormat('en-US', ...)``: grouped with commas; at most 2 decimals, or exactly ``decimals``. Rounds the
    shortest decimal text of the number, half away from zero (like ICU)."""
    if isinstance(n, float):
        if math.isnan(n):
            return "NaN"
        if math.isinf(n):
            return "∞" if n > 0 else "-∞"
    negative = n < 0 or (isinstance(n, float) and n == 0 and math.copysign(1, n) < 0)
    d = abs(Decimal(repr(n))) if isinstance(n, float) else abs(Decimal(n))
    places = 2 if decimals is None else decimals
    q = d.quantize(Decimal(1).scaleb(-places), rounding=ROUND_HALF_UP)
    text = format(q, "f")
    if decimals is None and "." in text:
        text = text.rstrip("0").rstrip(".")
    whole, _, frac = text.partition(".")
    grouped = f"{int(whole):,}"
    return ("-" if negative else "") + grouped + ("." + frac if frac else "")


def format_duration(ms: float) -> str:
    """``1h 2m 3s`` from milliseconds."""
    if not math.isfinite(ms):
        return ""
    if abs(ms) < 1000:
        return f"{int(js_round(ms))}ms"
    s = int(abs(ms) // 1000)
    days = s // 86400
    s -= days * 86400
    h = s // 3600
    s -= h * 3600
    m = s // 60
    s -= m * 60
    parts = []
    if days:
        parts.append(f"{days}d")
    if h:
        parts.append(f"{h}h")
    if m:
        parts.append(f"{m}m")
    if s or (not days and not h and not m):
        parts.append(f"{s}s")
    return ("-" if ms < 0 else "") + " ".join(parts)


def format_bytes(n: float) -> str:
    units = ["B", "KB", "MB", "GB", "TB", "PB"]
    v = abs(n)
    u = 0
    while v >= 1024 and u < len(units) - 1:
        v /= 1024
        u += 1
    shown = str(int(js_round(v))) if u == 0 else format_number(v, 1)
    return f"{'-' if n < 0 else ''}{shown} {units[u]}"


_DATE_ONLY = re.compile(r"\d{4}-\d{2}-\d{2}", re.ASCII)
_HAS_ZONE = re.compile(r"[zZ]|[+-]\d{2}:?\d{2}$", re.ASCII)


def format_date_value(v: Any, kind: str, time_zone: str) -> str:
    """A date or datetime (ISO text) as ``yyyy-MM-dd`` / ``yyyy-MM-dd HH:mm`` in the zone."""
    if isinstance(v, str) and _DATE_ONLY.fullmatch(v):
        return v
    ms = None
    if isinstance(v, str):
        ms = parse_instant(v if _HAS_ZONE.search(v) else v.replace(" ", "T") + "Z", "UTC")
    if ms is None:
        return js_str(v)
    p = local_parts(ms, time_zone)
    day = f"{p.year:04d}-{p.month:02d}-{p.day:02d}"
    return day if kind == "date" else f"{day} {p.hour:02d}:{p.minute:02d}"


def format_value(v: Any, format: Optional[str] = None, column: Optional[Dict[str, Any]] = None, time_zone: str = "UTC", currency_of: Optional[str] = None) -> str:
    """Formats a value for display by a format (or the column's type). ``percent`` values are percentages already (25 = 25%)."""
    if v is None:
        return ""
    col = column or {}
    f = format or col.get("format")
    if f is None:
        t = col.get("type")
        f = "date" if t == "date" else "datetime" if t == "datetime" else "duration" if t == "duration" else "number" if t in ("number", "integer") else None
    if is_number(v):
        n: Optional[float] = v
    elif isinstance(v, str) and v.strip() != "" and math.isfinite(js_number(v)):
        n = js_number(v)
    else:
        n = None
    if f == "number":
        if n is None:
            return js_str(v)
        d = col.get("decimals")
        return format_number(n, d if d is not None else (0 if col.get("type") == "integer" else None))
    if f == "percent":
        if n is None:
            return js_str(v)
        d = col.get("decimals")
        return f"{format_number(n, d if d is not None else 1)}%"
    if f == "currency":
        if n is None:
            return js_str(v)
        cur = currency_of or col.get("currency")
        d = col.get("decimals")
        d = d if d is not None else 2
        return f"{format_number(n, d)} {cur}" if cur else format_number(n, d)
    if f == "bytes":
        return js_str(v) if n is None else format_bytes(n)
    if f == "duration":
        return js_str(v) if n is None else format_duration(n)
    if f == "date":
        return format_date_value(v, "date", time_zone)
    if f == "datetime":
        return format_date_value(v, "datetime", time_zone)
    return json.dumps(v, separators=(",", ":"), ensure_ascii=False) if isinstance(v, (dict, list)) else js_str(v)


def stat_column(block: Dict[str, Any], run: Dict[str, Any], definition: Optional[Dict[str, Any]] = None) -> Optional[Dict[str, Any]]:
    """The column a stat block reads (the run's columns, else the definition's declared ones), with ``currency`` taken from the first
    row's ``currencyColumn`` when the column has one (decision 29)."""
    ds = (run.get("datasets") or {}).get(block["dataset"])
    cols = list((ds or {}).get("columns") or [])
    col = next((c for c in cols if c["key"] == block["value"]), None)
    if col is None and definition is not None:
        dd = next((d for d in definition.get("datasets") or [] if d["id"] == block["dataset"]), None)
        col = next((c for c in (dd or {}).get("columns") or [] if c["key"] == block["value"]), None)
    if col is not None and col.get("currencyColumn") and ds and ds.get("rows"):
        keys = [c["key"] for c in cols]
        i = keys.index(col["currencyColumn"]) if col["currencyColumn"] in keys else -1
        row = ds["rows"][0]
        cell = row[i] if 0 <= i < len(row) else None
        if cell:
            col = {**col, "currency": js_str(cell)}
    return col


def format_stat(value: Any, block: Dict[str, Any], run: Dict[str, Any], definition: Optional[Dict[str, Any]] = None, time_zone: Optional[str] = None) -> str:
    """One rule for a stat everywhere (decision 29): the block's ``format`` wins over the column's; decimals and currency come from the
    column (with ``currencyColumn``, the first row's value)."""
    col = stat_column(block, run, definition)
    return format_value(value, block.get("format"), col, time_zone or run.get("timeZone") or "UTC")


def compact_number(n: float) -> str:
    """A short axis label: 1.2k, 3.4M."""
    a = abs(n)

    def strip(x: float) -> str:
        t = format_number(x, 1)
        return t[:-2] if t.endswith(".0") else t

    if a >= 1e9:
        return f"{strip(n / 1e9)}B"
    if a >= 1e6:
        return f"{strip(n / 1e6)}M"
    if a >= 1e4:
        return f"{strip(n / 1e3)}k"
    return format_number(n)
