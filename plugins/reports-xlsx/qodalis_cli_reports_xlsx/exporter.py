"""The ``xlsx`` exporter of the reports plugin: a "Summary" sheet (title, run time, parameters, stats) and one sheet per
dataset (in the definition's order) with typed cells, number formats, a bold frozen header, an autofilter and column widths.
Chart blocks are not drawn (a note on the Summary sheet lists them): use the HTML, PDF or PNG export for pictures.

Choices (contract section 15, decision 26):

- Dates and datetimes are Excel dates holding the wall-clock time of the run's time zone (a workbook has no zone), so the
  cell shows what the report shows.
- ``percent`` values are percentages already (25 = 25%): the number stays 25 and the cell format is ``#,##0.0"%"``, so a sum
  or a chart in Excel works on the same numbers as the report.  A stat's ``change`` is a fraction and uses ``0.0%``.
- ``duration`` (milliseconds) is a fraction of a day with ``[h]:mm:ss``; ``bytes`` a plain number.
- A string is always a string: a value starting with ``=`` is stored as text, never as a formula; an integer above 2^53 that
  came as text stays text.
"""

from __future__ import annotations

import asyncio
import io
import json
import math
import re
from datetime import date, datetime
from typing import Any, Dict, List, Optional, Set, Tuple

from openpyxl import Workbook
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter

from qodalis_cli_reports import IReportExporter, format_date_value, format_value, parse_instant
from qodalis_cli_reports.times import local_parts

XLSX_CONTENT_TYPE = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"

MS_PER_DAY = 86_400_000
MAX_WIDTH = 60
MIN_WIDTH = 8
WIDTH_SAMPLE = 1000
HEADER_FILL = "F3F4F6"
MAX_SAFE = 2**53 - 1

_DATE_ONLY = re.compile(r"(\d{4})-(\d{2})-(\d{2})", re.ASCII)
_HAS_ZONE = re.compile(r"[zZ]$|[+-]\d{2}:?\d{2}$", re.ASCII)
_NUMBER = re.compile(r"[+-]?(\d+\.?\d*|\.\d+)([eE][+-]?\d+)?", re.ASCII)
_CONTROL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f]")
_BAD_SHEET_CHARS = re.compile(r"[\[\]:*?/\\]")


def clean_text(s: str) -> str:
    """Without the control characters XML cannot hold."""
    return _CONTROL.sub("", s)


def _text(v: Any) -> str:
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, float) and v.is_integer() and abs(v) < 1e21:
        return str(int(v))
    if isinstance(v, (dict, list)):
        return json.dumps(v, separators=(",", ":"), ensure_ascii=False)
    return str(v)


def _wall_clock(ms: int, time_zone: str) -> datetime:
    """An instant as the naive datetime of the wall clock in ``time_zone`` (what Excel shows)."""
    p = local_parts(ms, time_zone)
    return datetime(p.year, p.month, p.day, p.hour, p.minute, p.second, (ms % 1000) * 1000)


def _parse_date(v: Any, time_zone: str, date_only: bool) -> Optional[datetime]:
    if isinstance(v, datetime):
        ms = parse_instant(v, "UTC")
        if ms is None:
            return None
        local = _wall_clock(ms, time_zone)
        return datetime(local.year, local.month, local.day) if date_only else local
    if isinstance(v, date):
        return datetime(v.year, v.month, v.day)
    if not isinstance(v, str):
        return None
    text = v.strip()
    m = _DATE_ONLY.fullmatch(text)
    if m:
        try:
            return datetime(int(m[1]), int(m[2]), int(m[3]))
        except ValueError:
            return None
    # A text without a zone is UTC (the wire format of the reports plugin)
    ms = parse_instant(text if _HAS_ZONE.search(text) else text.replace(" ", "T") + "Z", "UTC")
    if ms is None:
        return None
    local = _wall_clock(ms, time_zone)
    return datetime(local.year, local.month, local.day) if date_only else local


def _to_number(v: Any) -> Optional[float]:
    if isinstance(v, bool):
        return None
    if isinstance(v, int):
        # Above 2^53 digits would be lost: it stays text
        return v if abs(v) <= MAX_SAFE else None
    if isinstance(v, float):
        return v if math.isfinite(v) else None
    if isinstance(v, str) and v.strip() != "" and _NUMBER.fullmatch(v.strip()):
        text = v.strip()
        n = float(text)
        if math.isfinite(n) and (not n.is_integer() or abs(n) <= MAX_SAFE):
            return int(n) if n.is_integer() and re.fullmatch(r"[+-]?\d+", text) else n
    return None


def _decimals_format(decimals: Optional[int], whole: bool) -> str:
    d = decimals if decimals is not None else (0 if whole else None)
    if d is None:
        return "General"
    return "#,##0" if d <= 0 else "#,##0." + "0" * min(d, 15)


def _currency_code(code: Optional[str]) -> Optional[str]:
    c = re.sub(r"[^A-Za-z]", "", code or "").upper()
    return c or None


def _effective_format(column: Dict[str, Any]) -> Optional[str]:
    f = column.get("format")
    if f:
        return f
    return {"date": "date", "datetime": "datetime", "duration": "duration", "number": "number", "integer": "number"}.get(column.get("type"))


def number_format(column: Dict[str, Any], currency: Optional[str] = None) -> Optional[str]:
    """The Excel number format of a cell (``currency``: the code of the row, else the column's)."""
    f = _effective_format(column)
    decimals = column.get("decimals")
    if f == "number":
        return _decimals_format(decimals, column.get("type") == "integer")
    if f == "percent":
        return _decimals_format(decimals if decimals is not None else 1, False) + '"%"'
    if f == "currency":
        code = _currency_code(currency or column.get("currency"))
        base = _decimals_format(decimals if decimals is not None else 2, False)
        return f'{base} "{code}"' if code else base
    if f == "bytes":
        return "#,##0"
    if f == "duration":
        return "[h]:mm:ss"
    if f == "date":
        return "yyyy-mm-dd"
    if f == "datetime":
        return "yyyy-mm-dd hh:mm"
    return None


def _typed_cell(v: Any, column: Dict[str, Any], row: List[Any], columns: List[Dict[str, Any]], time_zone: str) -> Tuple[Any, Optional[str]]:
    """A report value as ``(value, number format)``; a ``None`` value is an empty cell."""
    if v is None:
        return None, None
    f = _effective_format(column)
    currency = None
    if column.get("currencyColumn"):
        keys = [c["key"] for c in columns]
        i = keys.index(column["currencyColumn"]) if column["currencyColumn"] in keys else -1
        cell = row[i] if 0 <= i < len(row) else None
        currency = (_text(cell) if cell is not None else "") or None
    fmt = number_format(column, currency)
    t = column.get("type")
    if t == "boolean":
        if isinstance(v, bool):
            return v, None
        if v == "true" or v == "false":
            return v == "true", None
        if not isinstance(v, str) and v in (1, 0):
            return v == 1, None
    elif t in ("date", "datetime") or f in ("date", "datetime"):
        d = _parse_date(v, time_zone, t == "date" or f == "date")
        if d is not None:
            return d, fmt or ("yyyy-mm-dd" if t == "date" else "yyyy-mm-dd hh:mm")
    elif t == "duration":
        n = _to_number(v)
        if n is not None:
            return n / MS_PER_DAY, "[h]:mm:ss"
    elif t in ("number", "integer"):
        n = _to_number(v)
        if n is not None:
            return n, fmt
    if isinstance(v, bool):
        return v, None
    if isinstance(v, int) and abs(v) <= MAX_SAFE:
        return v, fmt
    if isinstance(v, float) and math.isfinite(v):
        return v, fmt
    if isinstance(v, datetime):
        return v.isoformat(), None
    return clean_text(_text(v)), None


def _set(cell: Any, value: Any, fmt: Optional[str] = None) -> None:
    """Sets a cell; a string stays a string even when it starts with ``=``."""
    cell.value = value
    if isinstance(value, str):
        cell.data_type = "s"
    if fmt and fmt != "General":
        cell.number_format = fmt


def sheet_name(id_: str, used: Set[str]) -> str:
    """A sheet name: no ``[]:*?/\\``, no apostrophe at the ends, at most 31 characters, unique (case-insensitive) among ``used``."""
    clean = _BAD_SHEET_CHARS.sub("_", id_).strip("'").strip() or "Sheet"
    name = clean[:31]
    n = 2
    while name.lower() in used:
        suffix = f"_{n}"
        name = clean[: 31 - len(suffix)] + suffix
        n += 1
    used.add(name.lower())
    return name


def _label(c: Dict[str, Any]) -> str:
    return clean_text(c.get("label") or c["key"])


def _add_dataset_sheet(wb: Workbook, name: str, ds: Dict[str, Any], tz: str) -> None:
    ws = wb.create_sheet(name)
    if ds.get("error"):
        _set(ws["A1"], "This dataset failed")
        ws["A1"].font = Font(bold=True)
        _set(ws["A2"], clean_text(ds["error"]["message"]))
        _set(ws["B2"], clean_text(ds["error"]["code"]))
        ws.column_dimensions["A"].width = MAX_WIDTH
        return
    columns = ds["columns"]
    shown = [(c, i) for i, c in enumerate(columns) if not c.get("hidden")]
    widths = [len(_label(c)) + 2 for c, _ in shown]
    for c, (column, _) in enumerate(shown, start=1):
        cell = ws.cell(row=1, column=c)
        _set(cell, _label(column))
        cell.font = Font(bold=True)
        cell.fill = PatternFill("solid", fgColor=HEADER_FILL)
    for row_index, r in enumerate(ds["rows"]):
        excel_row = row_index + 2
        for c, (column, index) in enumerate(shown, start=1):
            raw = r[index] if index < len(r) else None
            value, fmt = _typed_cell(raw, column, r, columns, tz)
            if value is None:
                continue
            _set(ws.cell(row=excel_row, column=c), value, fmt)
            if row_index < WIDTH_SAMPLE:
                numeric = isinstance(value, (datetime, int, float)) and not isinstance(value, bool)
                text = format_value(raw, None, column, tz) if numeric else str(value)
                widths[c - 1] = max(widths[c - 1], min(len(text) + 2, MAX_WIDTH))
    for i, w in enumerate(widths, start=1):
        ws.column_dimensions[get_column_letter(i)].width = max(MIN_WIDTH, min(MAX_WIDTH, w))
    if shown:
        ws.freeze_panes = "A2"
        ws.auto_filter.ref = f"A1:{get_column_letter(len(shown))}1"


def _param_text(v: Any, tz: str) -> str:
    if v is None:
        return ""
    if isinstance(v, list):
        return ", ".join(_text(x) for x in v)
    if isinstance(v, dict):
        if v.get("from") and v.get("to"):
            return f"{format_date_value(v['from'], 'datetime', tz)} → {format_date_value(v['to'], 'datetime', tz)}"
        return json.dumps(v, separators=(",", ":"), ensure_ascii=False)
    return _text(v)


def _add_summary_sheet(ws: Any, run: Dict[str, Any], definition: Dict[str, Any]) -> None:
    tz = run["timeZone"]
    ws.column_dimensions["A"].width = 28
    ws.column_dimensions["B"].width = 36
    ws.column_dimensions["C"].width = 16
    next_row = [1]

    def add(*values: Any) -> int:
        r = next_row[0]
        next_row[0] += 1
        for c, v in enumerate(values, start=1):
            if v is not None:
                _set(ws.cell(row=r, column=c), v)
        return r

    def heading(text: str) -> None:
        next_row[0] += 1
        ws.cell(row=add(text), column=1).font = Font(bold=True, size=12)

    r = add(clean_text(run["reportTitle"]))
    ws.cell(row=r, column=1).font = Font(bold=True, size=16)
    if definition.get("description"):
        r = add(clean_text(definition["description"]))
        ws.cell(row=r, column=1).font = Font(color="6B7280")
    next_row[0] += 1
    started = _parse_date(run["startedAt"], tz, False)
    r = add("Run time", None if started else run["startedAt"])
    if started:
        _set(ws.cell(row=r, column=2), started, "yyyy-mm-dd hh:mm:ss")
    ws.cell(row=r, column=2).alignment = Alignment(horizontal="left")
    add("Time zone", tz)
    add("Status", run["status"])

    parameters = definition.get("parameters") or []
    if parameters:
        heading("Parameters")
        for p in parameters:
            add(clean_text(p.get("label") or p["key"]), clean_text(_param_text((run.get("params") or {}).get(p["key"]), tz)))

    stats = [b for b in definition["blocks"] if b["type"] == "stat"]
    if stats:
        heading("Stats")
        r = add("Stat", "Value", "Change")
        for c in (1, 2, 3):
            ws.cell(row=r, column=c).font = Font(bold=True)
        for b in stats:
            s = (run.get("stats") or {}).get(b["id"])
            col = None
            ds = run["datasets"].get(b["dataset"])
            if ds:
                col = next((c for c in ds["columns"] if c["key"] == b["value"]), None)
            if col is None:
                dd = next((d for d in definition["datasets"] if d["id"] == b["dataset"]), None)
                col = next((c for c in (dd or {}).get("columns") or [] if c["key"] == b["value"]), None)
            r = add(clean_text(b.get("label") or b.get("title") or b["value"]))
            if s and s.get("value") is not None:
                cell = ws.cell(row=r, column=2)
                fmt = number_format({**(col or {"type": "number"}), **({"format": b["format"]} if b.get("format") else {})})
                _set(cell, s["value"], fmt)
                cell.alignment = Alignment(horizontal="left")
            if s and s.get("change") is not None:
                _set(ws.cell(row=r, column=3), s["change"], "0.0%")

    charts = [b for b in definition["blocks"] if b["type"] == "chart"]
    if charts:
        heading("Charts")
        names = ", ".join(clean_text(b.get("title") or b["id"]) for b in charts)
        add(f"{'The chart is' if len(charts) == 1 else 'The charts are'} not drawn in the workbook (use the HTML, PDF or PNG export): {names}")


def build_workbook(run: Dict[str, Any], definition: Dict[str, Any]) -> Workbook:
    """Builds the workbook of a run: the Summary sheet, then a sheet per dataset in the definition's order."""
    wb = Workbook()
    wb.remove(wb.active)
    wb.properties.creator = "Qodalis CLI reports"
    wb.properties.title = clean_text(run["reportTitle"])
    ms = parse_instant(run["startedAt"], "UTC")
    if ms is not None:
        wb.properties.created = _wall_clock(ms, "UTC")
    used: Set[str] = set()
    _add_summary_sheet(wb.create_sheet(sheet_name("Summary", used)), run, definition)
    datasets = run["datasets"]
    order = [d["id"] for d in definition.get("datasets", []) if d["id"] in datasets]
    order += [i for i in datasets if i not in order]
    for id_ in order:
        _add_dataset_sheet(wb, sheet_name(id_, used), datasets[id_], run["timeZone"])
    return wb


def _render(run: Dict[str, Any], definition: Dict[str, Any]) -> bytes:
    buf = io.BytesIO()
    build_workbook(run, definition).save(buf)
    return buf.getvalue()


class XlsxExporter(IReportExporter):
    """``xlsx``: the run as a workbook."""

    format = "xlsx"
    title = "Excel"
    content_type = XLSX_CONTENT_TYPE
    extension = "xlsx"

    async def export(self, run: Dict[str, Any], definition: Dict[str, Any], options: Dict[str, Any]) -> bytes:
        return await asyncio.to_thread(_render, run, definition)


xlsx_exporter = XlsxExporter()
