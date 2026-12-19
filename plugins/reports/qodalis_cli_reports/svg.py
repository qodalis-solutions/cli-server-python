"""Server-side chart drawing: ``ReportChartData`` to an SVG string (line, area, bar incl. stacked and horizontal, donut,
scatter, combo) with axes on nice ticks, a legend and the light palette of the Console. Text is escaped and the image has
no external reference (the ``xmlns`` of a standalone file is the only URL; the HTML export strips it)."""

from __future__ import annotations

import math
import re
from typing import Any, Dict, List, Optional, Tuple

from .formatting import compact_number, format_value
from .jsutil import is_integer, js_num_str, js_round, js_str
from .markdown import esc as escape_xml
from .scale import nice_range, spread_ticks
from .times import local_parts, parse_instant

#: The Console's light palette (the solid tones of its tag colors: indigo, sky, emerald, amber, violet, pink, cyan, orange, lime).
PALETTE = ["#4338ca", "#0369a1", "#047857", "#b45309", "#6d28d9", "#be185d", "#0e7490", "#c2410c", "#4d7c0f"]
OTHER_COLOR = "#9ca3af"
GRID = "#e5e7eb"
TEXT = "#374151"
MUTED = "#6b7280"


def _n2(n: float) -> str:
    return js_num_str(js_round(n * 100) / 100)


def _color(data: Dict[str, Any], i: int) -> str:
    s = data["series"][i]
    return "" if data["kind"] == "donut" else OTHER_COLOR if s["label"] == "Other" else PALETTE[i % len(PALETTE)]


def _category_labels(data: Dict[str, Any], time_zone: str) -> List[str]:
    cats = data["categories"]
    if data["xType"] != "date":
        return [compact_number(c) if isinstance(c, (int, float)) and not isinstance(c, bool) else c for c in cats]
    parts = [local_parts(parse_instant(str(c), "UTC"), time_zone) for c in cats]
    midnight = all(p.hour == 0 and p.minute == 0 for p in parts)
    gaps = [parse_instant(str(c), "UTC") - parse_instant(str(cats[i]), "UTC") for i, c in enumerate(cats[1:])]
    monthly = midnight and len(cats) >= 2 and all(p.day == 1 for p in parts) and all(g >= 27 * 86_400_000 for g in gaps)
    out = []
    for p in parts:
        if monthly:
            out.append(f"{p.year}-{p.month:02d}")
        elif midnight:
            out.append(f"{p.year}-{p.month:02d}-{p.day:02d}")
        else:
            out.append(f"{p.month:02d}-{p.day:02d} {p.hour:02d}:{p.minute:02d}")
    return out


class _Canvas:
    def __init__(self) -> None:
        self.parts: List[str] = []

    def add(self, s: str) -> None:
        self.parts.append(s)

    def text(self, x: float, y: float, s: str, anchor: str = "start", size: float = 11, fill: str = MUTED, weight: Optional[str] = None) -> None:
        w = f' font-weight="{weight}"' if weight else ""
        self.add(f'<text x="{_n2(x)}" y="{_n2(y)}" font-size="{js_num_str(size)}" fill="{fill}" text-anchor="{anchor}"{w}>{escape_xml(s)}</text>')


def render_chart_svg(
    data: Dict[str, Any],
    *,
    width: int,
    height: int,
    title: Optional[str] = None,
    format: Optional[str] = None,
    format2: Optional[str] = None,
    stacked: Optional[bool] = None,
    horizontal: Optional[bool] = None,
    percent: Optional[bool] = None,
    time_zone: str = "UTC",
) -> str:
    """Renders the chart; a chart without data draws "No data". ``stacked``, ``horizontal`` and ``percent`` come from the
    chart definition (``ReportChartData`` does not carry them); ``format``/``format2``: the formats of the left and right axes."""
    o = {"width": width, "height": height, "title": title, "format": format, "format2": format2, "stacked": stacked, "horizontal": horizontal, "percent": percent}
    c = _Canvas()
    empty = len(data["categories"]) == 0 or len(data["series"]) == 0
    top: float = 12
    if title:
        c.text(12, 20, title, size=14, fill=TEXT, weight="600")
        top = 32
    # Legend (wrapped rows) under the title
    show_legend = not empty and (len(data["series"]) > 1 or data["kind"] == "donut")
    if show_legend:
        if data["kind"] == "donut":
            entries = [{"label": js_str(cat), "color": OTHER_COLOR if js_str(cat) == "Other" else PALETTE[i % len(PALETTE)]} for i, cat in enumerate(data["categories"])]
        else:
            entries = [{"label": s["label"], "color": _color(data, i)} for i, s in enumerate(data["series"])]
        x: float = 12
        y = top + 8
        for e in entries:
            w = 22 + len(e["label"]) * 6.2
            if x + w > width - 8 and x > 12:
                x = 12
                y += 16
            c.add(f'<rect x="{_n2(x)}" y="{_n2(y - 8)}" width="10" height="10" rx="2" fill="{e["color"]}"/>')
            c.text(x + 15, y + 1, e["label"], fill=TEXT)
            x += w
        top = y + 12
    if empty:
        c.text(width / 2, (height + top) / 2, "No data", anchor="middle", size=13)
    elif data["kind"] == "donut":
        _draw_donut(c, data, o, top)
    else:
        _draw_xy(c, data, o, top, time_zone)
    label = f' aria-label="{escape_xml(title)}"' if title else ""
    return (
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {width} {height}" width="{width}" height="{height}" '
        f'font-family="system-ui, -apple-system, Segoe UI, Roboto, sans-serif" role="img"{label}>'
        f'<rect width="{width}" height="{height}" fill="#ffffff"/>{"".join(c.parts)}</svg>'
    )


def _draw_donut(c: _Canvas, data: Dict[str, Any], o: Dict[str, Any], top: float) -> None:
    values = [v if (v is not None and v > 0) else 0 for v in (data["series"][0]["values"] if data["series"] else [])]
    total_sum = 0.0
    for v in values:
        total_sum += v
    cx = o["width"] / 2
    cy = top + (o["height"] - top) / 2
    r = max(10, min(o["width"], o["height"] - top) / 2 - 14)
    inner = r * 0.62
    if total_sum <= 0:
        c.text(cx, cy, "No data", anchor="middle", size=13)
        return
    angle = -math.pi / 2
    for i, v in enumerate(values):
        if v <= 0:
            continue
        fill = OTHER_COLOR if js_str(data["categories"][i]) == "Other" else PALETTE[i % len(PALETTE)]
        sweep = (v / total_sum) * math.pi * 2
        tip_text = js_str(data["categories"][i]) + ": " + format_value(data["series"][0]["values"][i], o["format"])
        title = f"<title>{escape_xml(tip_text)}</title>"
        if sweep >= math.pi * 2 - 1e-6:
            c.add(
                f'<path d="M{_n2(cx - r)},{_n2(cy)}A{_n2(r)},{_n2(r)} 0 1 1 {_n2(cx + r)},{_n2(cy)}A{_n2(r)},{_n2(r)} 0 1 1 {_n2(cx - r)},{_n2(cy)}'
                f'ZM{_n2(cx - inner)},{_n2(cy)}A{_n2(inner)},{_n2(inner)} 0 1 0 {_n2(cx + inner)},{_n2(cy)}A{_n2(inner)},{_n2(inner)} 0 1 0 {_n2(cx - inner)},{_n2(cy)}Z" '
                f'fill="{fill}" fill-rule="evenodd">{title}</path>'
            )
        else:
            a2 = angle + sweep
            large = 1 if sweep > math.pi else 0

            def p(rad: float, a: float) -> str:
                return f"{_n2(cx + rad * math.cos(a))},{_n2(cy + rad * math.sin(a))}"

            c.add(
                f'<path d="M{p(r, angle)}A{_n2(r)},{_n2(r)} 0 {large} 1 {p(r, a2)}L{p(inner, a2)}A{_n2(inner)},{_n2(inner)} 0 {large} 0 {p(inner, angle)}Z" '
                f'fill="{fill}" stroke="#ffffff" stroke-width="1">{title}</path>'
            )
        angle += sweep
    total = data["total"] if data.get("total") is not None else total_sum
    c.text(cx, cy + 5, "100%" if o["percent"] else format_value(total, o["format"]), anchor="middle", size=16, fill=TEXT, weight="600")


def _axis_for(values: List[List[Optional[float]]], include_zero: bool = True) -> Dict[str, Any]:
    flat = [v for vs in values for v in vs if v is not None and math.isfinite(v)]
    mn = min([0, *flat]) if include_zero else (min(flat) if flat else math.inf)
    mx = max([0, *flat])
    return nice_range(mn if flat else 0, mx if flat else 1, False)


def _draw_xy(c: _Canvas, data: Dict[str, Any], o: Dict[str, Any], top: float, tz: str) -> None:
    kind = data["kind"]
    horizontal = bool(o["horizontal"]) and kind == "bar"
    scatter = kind == "scatter"
    labels = [] if scatter else _category_labels(data, tz)
    series = data["series"]
    n = len(data["categories"])

    def is_bar_kind(i: int) -> bool:
        return kind == "bar" or (kind == "combo" and series[i].get("kind") != "line")

    stacked = bool(o["stacked"]) and kind in ("bar", "area", "combo")
    right_idx = [i for i, s in enumerate(series) if kind == "combo" and s.get("axis") == "right"]
    left_idx = [i for i in range(len(series)) if i not in right_idx]

    def stacked_sums(idx: List[int]) -> List[Tuple[float, float]]:
        out = []
        for k in range(n):
            pos: float = 0
            neg: float = 0
            for i in idx:
                v = series[i]["values"][k]
                v = v if v is not None else 0
                if v >= 0:
                    pos += v
                else:
                    neg += v
            out.append((pos, neg))
        return out

    def axis_of(idx: List[int]) -> Dict[str, Any]:
        if not idx:
            return {"min": 0, "max": 1, "ticks": [0, 1]}
        if stacked:
            sums = stacked_sums(idx)
            return _axis_for([[s[0] for s in sums], [s[1] for s in sums]])
        return _axis_for([series[i]["values"] for i in idx])

    left = axis_of(left_idx)
    right = axis_of(right_idx)

    def fmt_left(v: float) -> str:
        return format_value(v, o["format"]) if o["format"] else compact_number(v)

    def fmt_right(v: float) -> str:
        return format_value(v, o["format2"]) if o["format2"] else compact_number(v)

    def widest(a: Dict[str, Any], f) -> float:
        return max(len(f(t)) for t in a["ticks"]) * 6.4 + 10

    # Scatter x axis (numeric)
    xs = list(data["categories"]) if scatter else []
    x_axis = nice_range(min([*xs, 0]), max([*xs, 1]), False) if scatter else {"min": 0, "max": 1, "ticks": []}

    bottom = 28
    left_pad = max(len(lbl) for lbl in labels) * 6 + 12 if horizontal else widest(left, fmt_left)
    right_pad = widest(right, fmt_right) if right_idx else 14
    x0 = min(left_pad, o["width"] * 0.4)
    x1 = o["width"] - right_pad
    y0 = top + 6
    y1 = o["height"] - bottom
    plot_w = max(10, x1 - x0)
    plot_h = max(10, y1 - y0)

    def vy(a: Dict[str, Any], v: float) -> float:
        return y1 - ((v - a["min"]) / ((a["max"] - a["min"]) or 1)) * plot_h

    def vx(a: Dict[str, Any], v: float) -> float:
        return x0 + ((v - a["min"]) / ((a["max"] - a["min"]) or 1)) * plot_w

    def band(k: float) -> float:
        return (plot_h / n if horizontal else plot_w / n) * k

    # Grid and value axis ticks
    if horizontal:
        for t in left["ticks"]:
            x = vx(left, t)
            c.add(f'<line x1="{_n2(x)}" y1="{_n2(y0)}" x2="{_n2(x)}" y2="{_n2(y1)}" stroke="{GRID}" stroke-width="1"/>')
            c.text(x, y1 + 14, fmt_left(t), anchor="middle")
        for k in spread_ticks(n, max(2, math.floor(plot_h / 16))):
            c.text(x0 - 6, y0 + band(k) + band(1) / 2 + 4, labels[k], anchor="end")
        c.add(f'<line x1="{_n2(x0)}" y1="{_n2(y0)}" x2="{_n2(x0)}" y2="{_n2(y1)}" stroke="{MUTED}" stroke-width="1"/>')
    else:
        for t in left["ticks"]:
            y = vy(left, t)
            c.add(f'<line x1="{_n2(x0)}" y1="{_n2(y)}" x2="{_n2(x1)}" y2="{_n2(y)}" stroke="{MUTED if t == 0 else GRID}" stroke-width="1"/>')
            c.text(x0 - 6, y + 4, fmt_left(t), anchor="end")
        if right_idx:
            for t in right["ticks"]:
                c.text(x1 + 6, vy(right, t) + 4, fmt_right(t), anchor="start")
        if scatter:
            for t in x_axis["ticks"]:
                c.text(vx(x_axis, t), y1 + 14, compact_number(t), anchor="middle")
        else:
            bar_like0 = any(is_bar_kind(i) for i in range(len(series)))

            def x_pos0(k: int) -> float:
                return x0 + band(k) + band(1) / 2 if bar_like0 else x0 + plot_w / 2 if n == 1 else x0 + (plot_w * k) / (n - 1)

            for k in spread_ticks(n, max(2, math.floor(plot_w / 64))):
                c.text(x_pos0(k), y1 + 14, labels[k], anchor="middle")

    # Marks
    bar_like = any(is_bar_kind(i) for i in range(len(series)))

    def x_pos(k: int) -> float:
        if scatter:
            return 0
        return x0 + band(k) + band(1) / 2 if bar_like else x0 + plot_w / 2 if n == 1 else x0 + (plot_w * k) / (n - 1)

    bar_series = [i for i in range(len(series)) if is_bar_kind(i)]
    group_w = (plot_h if horizontal else plot_w) / max(n, 1)
    slot = group_w * 0.7 if stacked else (group_w * 0.7) / max(len(bar_series), 1)
    stack_pos = [0.0] * n
    stack_neg = [0.0] * n
    area_base = [0.0] * n
    cats = data["categories"]

    for i, s in enumerate(series):
        col = _color(data, i)
        axis = right if i in right_idx else left
        label = f"{s['label']}"
        fmt = o["format2"] if i in right_idx else o["format"]
        if is_bar_kind(i):
            order = bar_series.index(i)
            for k, v in enumerate(s["values"]):
                if v is None or v == 0:
                    continue
                if stacked:
                    base = stack_pos if v >= 0 else stack_neg
                    a = base[k]
                    b = a + v
                    base[k] = b
                else:
                    a = 0
                    b = v
                lo = min(a, b)
                hi = max(a, b)
                tip = "<title>" + escape_xml(f"{js_str(cats[k])} · {label}: {format_value(v, fmt)}") + "</title>"
                offset = (group_w - slot * (1 if stacked else len(bar_series))) / 2 + (0 if stacked else order * slot)
                if horizontal:
                    y = y0 + band(k) + offset
                    c.add(f'<rect x="{_n2(vx(axis, lo))}" y="{_n2(y)}" width="{_n2(max(0.5, vx(axis, hi) - vx(axis, lo)))}" height="{_n2(slot)}" fill="{col}">{tip}</rect>')
                else:
                    x = x0 + band(k) + offset
                    c.add(f'<rect x="{_n2(x)}" y="{_n2(vy(axis, hi))}" width="{_n2(slot)}" height="{_n2(max(0.5, vy(axis, lo) - vy(axis, hi)))}" fill="{col}">{tip}</rect>')
        elif scatter:
            for k, v in enumerate(s["values"]):
                if v is None:
                    continue
                tip_text = label + ": " + format_value(xs[k], None) + ", " + format_value(v, o["format"])
                c.add(f'<circle cx="{_n2(vx(x_axis, xs[k]))}" cy="{_n2(vy(axis, v))}" r="3.5" fill="{col}" fill-opacity="0.75"><title>{escape_xml(tip_text)}</title></circle>')
        else:
            # line / area (and combo lines): segments split at nulls
            stack_line = stacked and kind == "area"
            ys = [None if v is None else (area_base[k] + v if stack_line else v) for k, v in enumerate(s["values"])]
            seg: List[str] = []

            def flush() -> None:
                nonlocal seg
                if not seg:
                    return
                c.add(f'<polyline points="{" ".join(seg)}" fill="none" stroke="{col}" stroke-width="2" stroke-linejoin="round"/>')
                if len(seg) == 1:
                    px, py = seg[0].split(",")
                    c.add(f'<circle cx="{px}" cy="{py}" r="2.5" fill="{col}"/>')
                seg = []

            if kind == "area":
                pts = [None if v is None else (x_pos(k), vy(axis, v), vy(axis, area_base[k] if stack_line else 0)) for k, v in enumerate(ys)]
                run: List[Tuple[float, float, float]] = []

                def close() -> None:
                    nonlocal run
                    if len(run) > 1:
                        top_path = "L".join(f"{_n2(p[0])},{_n2(p[1])}" for p in run)
                        bottom_path = "L".join(f"{_n2(p[0])},{_n2(p[2])}" for p in reversed(run))
                        c.add(f'<path d="M{top_path}L{bottom_path}Z" fill="{col}" fill-opacity="0.18"/>')
                    run = []

                for p in pts:
                    if p is not None:
                        run.append(p)
                    else:
                        close()
                close()
            for k, v in enumerate(ys):
                if v is None:
                    flush()
                else:
                    seg.append(f"{_n2(x_pos(k))},{_n2(vy(axis, v))}")
            flush()
            if stack_line:
                for k, v in enumerate(s["values"]):
                    area_base[k] += v if v is not None else 0
            if n <= 40:
                for k, v in enumerate(ys):
                    if v is not None:
                        tip_text = f"{js_str(cats[k])} · {label}: {format_value(s['values'][k], fmt)}"
                        c.add(f'<circle cx="{_n2(x_pos(k))}" cy="{_n2(vy(axis, v))}" r="2.5" fill="{col}"><title>{escape_xml(tip_text)}</title></circle>')
    if not horizontal:
        c.add(f'<line x1="{_n2(x0)}" y1="{_n2(y1)}" x2="{_n2(x1)}" y2="{_n2(y1)}" stroke="{MUTED}" stroke-width="1"/>')
