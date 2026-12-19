from __future__ import annotations

import functools
import json
from typing import Any, Dict, List, Optional

from ..chart_data import to_number
from ..formatting import format_stat, format_date_value, format_value
from ..jsutil import js_num_str, js_round, js_str
from ..markdown import esc, render_markdown
from ..model import IReportExporter
from ..svg import render_chart_svg
from .common import visible_columns

CSS = """
*{box-sizing:border-box}body{margin:0;padding:24px;font:14px/1.5 system-ui,-apple-system,"Segoe UI",Roboto,sans-serif;color:#111827;background:#fff}
h1{font-size:24px;margin:0 0 4px}h2{font-size:16px;margin:0 0 8px}.muted{color:#6b7280;font-size:12px}
.meta{margin:8px 0 20px;padding:10px 12px;background:#f9fafb;border:1px solid #e5e7eb;border-radius:8px;font-size:12px}
.meta span{display:inline-block;margin-right:16px}.grid{display:grid;grid-template-columns:repeat(12,minmax(0,1fr));gap:16px}
.block{border:1px solid #e5e7eb;border-radius:8px;padding:12px;min-width:0;break-inside:avoid;overflow:auto}
.stat .value{font-size:28px;font-weight:600}.stat .change{font-size:12px}.up{color:#047857}.down{color:#b91c1c}
table{border-collapse:collapse;width:100%;font-size:12px}th,td{padding:4px 8px;border-bottom:1px solid #e5e7eb;text-align:left;white-space:nowrap}
th{background:#f9fafb;font-weight:600}td.n,th.n{text-align:right}tfoot td{font-weight:600;border-top:2px solid #d1d5db}
.err{color:#b91c1c}.badge{display:inline-block;padding:0 6px;border-radius:9999px;background:#e0e7ff;color:#3730a3}
svg{max-width:100%;height:auto}pre{background:#f3f4f6;padding:8px;border-radius:6px;overflow:auto}
@media (max-width:700px){.grid{grid-template-columns:1fr}.grid>.block{grid-column:auto!important}}
@media print{body{padding:0}.block{border-color:#d1d5db}table{font-size:10px}.grid{gap:10px}}
@page{margin:14mm}"""


def _param_text(v: Any, tz: str) -> str:
    if v is None:
        return ""
    if isinstance(v, list):
        return ", ".join(js_str(x) for x in v)
    if isinstance(v, dict):
        if v.get("from") and v.get("to"):
            return f"{format_date_value(v['from'], 'datetime', tz)} → {format_date_value(v['to'], 'datetime', tz)}"
        return json.dumps(v, separators=(",", ":"), ensure_ascii=False)
    return js_str(v)


def _cell(v: Any, col: Dict[str, Any], row: List[Any], columns: List[Dict[str, Any]], tz: str) -> str:
    if v is None:
        return ""
    currency = None
    if col.get("currencyColumn"):
        keys = [c["key"] for c in columns]
        i = keys.index(col["currencyColumn"]) if col["currencyColumn"] in keys else -1
        cell = row[i] if i >= 0 and i < len(row) else None
        currency = (js_str(cell) if cell is not None else "") or None
    text = esc(format_value(v, None, col, tz, currency))
    return f'<span class="badge">{text}</span>' if col.get("format") == "badge" else text


def _numeric(c: Dict[str, Any]) -> bool:
    return c["type"] in ("number", "integer", "duration")


def _table(ds: Dict[str, Any], block: Dict[str, Any], tz: str) -> str:
    if ds.get("error"):
        return f'<p class="err">{esc(ds["error"]["message"])}</p>'
    shown = visible_columns(ds["columns"], block.get("columns"))
    rows = ds["rows"]
    sort = block.get("sort")
    if sort:
        keys = [c["key"] for c in ds["columns"]]
        if sort["column"] in keys:
            i = keys.index(sort["column"])
            direction = -1 if sort.get("desc") else 1

            def cmp(a: List[Any], b: List[Any]) -> int:
                x, y = a[i], b[i]
                if x == y:
                    return 0
                if x is None:
                    return 1
                if y is None:
                    return -1
                nx, ny = to_number(x), to_number(y)
                if nx is not None and ny is not None:
                    return direction * (-1 if nx < ny else 1 if nx > ny else 0)
                return direction * (-1 if js_str(x) < js_str(y) else 1)

            rows = sorted(rows, key=functools.cmp_to_key(cmp))
    def num_attr(c: Dict[str, Any]) -> str:
        return ' class="n"' if _numeric(c) else ""

    head = "".join(f"<th{num_attr(c)}>{esc(c['label'] if c.get('label') is not None else c['key'])}</th>" for c, _ in shown)
    body = "".join(
        "<tr>" + "".join(f"<td{num_attr(c)}>{_cell(r[i] if i < len(r) else None, c, r, ds['columns'], tz)}</td>" for c, i in shown) + "</tr>"
        for r in rows
    )
    foot = ""
    totals = block.get("totals")
    if totals:
        cells = []
        for n, (c, i) in enumerate(shown):
            if c["key"] not in totals:
                cells.append(f"<td>{'Total' if n == 0 else ''}</td>")
                continue
            s: Any = 0
            for r in rows:
                v = to_number(r[i] if i < len(r) else None)
                s += v if v is not None else 0
            cells.append(f'<td class="n">{esc(format_value(s, None, c, tz))}</td>')
        foot = "<tfoot><tr>" + "".join(cells) + "</tr></tfoot>"
    note = f'<p class="muted">Showing the first {ds["rowCount"]} rows.</p>' if ds.get("truncated") else ""
    return f"<table><thead><tr>{head}</tr></thead><tbody>{body}</tbody>{foot}</table>{note}"


def _percent(n: float) -> str:
    return f"{'+' if n >= 0 else ''}{js_num_str(js_round(n * 1000) / 10)}%"


def _block(b: Dict[str, Any], run: Dict[str, Any], definition: Dict[str, Any]) -> str:
    tz = run["timeZone"]
    title = f"<h2>{esc(b['title'])}</h2>" if b.get("title") else ""
    span = f'style="grid-column:span {b.get("width") or 12}"'
    t = b["type"]
    if t == "text":
        md = run["texts"].get(b["id"])
        return f'<section class="block" {span}>{title}{render_markdown(md if md is not None else b.get("markdown") or "")}</section>'
    if t == "stat":
        s = run["stats"].get(b["id"])
        ds = next((d for d in definition["datasets"] if d["id"] == b["dataset"]), None)
        rds = run["datasets"].get(b["dataset"])
        col = next((c for c in (rds["columns"] if rds else []) if c["key"] == b["value"]), None) or next((c for c in ((ds or {}).get("columns") or []) if c["key"] == b["value"]), None)
        value = format_stat(s["value"], b, run, definition, tz) if s and s["value"] is not None else "–"
        change = ""
        if s and s.get("change") is not None:
            change = f'<div class="change {"up" if s["change"] >= 0 else "down"}">{esc(_percent(s["change"]))} vs previous period</div>'
        err = f'<div class="err">{esc(rds["error"]["message"])}</div>' if rds and rds.get("error") else ""
        label = b["label"] if b.get("label") is not None else b["value"]
        return f'<section class="block stat" {span}>{title}<div class="muted">{esc(label)}</div><div class="value">{esc(value)}</div>{change}{err}</section>'
    if t == "table":
        ds = run["datasets"].get(b["dataset"]) or {"columns": [], "rows": [], "rowCount": 0, "truncated": False}
        return f'<section class="block" {span}>{title}{_table(ds, b, tz)}</section>'
    data = run["charts"].get(b["id"])
    rds = run["datasets"].get(b["dataset"])
    err = rds.get("error") if rds else None
    c = b["chart"]
    svg = ""
    if data:
        svg = render_chart_svg(
            data, width=760, height=340, format=c.get("yFormat"), format2=c.get("y2Format"), stacked=c.get("stacked"),
            horizontal=c.get("horizontal"), percent=c.get("percent"), time_zone=tz,
        ).replace(' xmlns="http://www.w3.org/2000/svg"', "", 1)
    inner = f'<p class="err">{esc(err["message"])}</p>' if err else svg
    return f'<section class="block" {span}>{title}{inner}</section>'


class HtmlExporter(IReportExporter):
    """One self-contained page: title, parameters, run time, blocks in a 12-column grid (stats, tables, inline SVG charts, text), print CSS."""

    format = "html"
    title = "HTML"
    content_type = "text/html; charset=utf-8"
    extension = "html"

    def export(self, run: Dict[str, Any], definition: Dict[str, Any], options: Dict[str, Any]) -> bytes:
        tz = run["timeZone"]
        params = "".join(
            f"<span><b>{esc(p.get('label') or p['key'])}:</b> {esc(_param_text(run['params'].get(p['key']), tz))}</span>" for p in definition.get("parameters") or []
        )
        failed = [(i, d) for i, d in run["datasets"].items() if d.get("error")]
        description = f'<div class="muted">{esc(definition["description"])}</div>' if definition.get("description") else ""
        failures = ""
        if failed:
            lines = "<br>".join(esc(i) + ": " + esc(d["error"]["message"]) for i, d in failed)
            failures = f'<p class="err">{lines}</p>'
        blocks = "\n".join(_block(b, run, definition) for b in definition.get("blocks") or [])
        html = f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>{esc(run['reportTitle'])}</title>
<style>{CSS}</style></head>
<body>
<h1>{esc(run['reportTitle'])}</h1>
{description}
<div class="meta"><span><b>Run:</b> {esc(format_date_value(run['startedAt'], 'datetime', tz))} ({esc(tz)})</span><span><b>Status:</b> {esc(run['status'])}</span>{params}</div>
{failures}
<main class="grid">
{blocks}
</main>
</body></html>
"""
        return html.encode("utf-8")


html_exporter = HtmlExporter()
