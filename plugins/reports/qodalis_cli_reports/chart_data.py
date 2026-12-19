"""Chart data computed on the server (contract section 7): bucketing in the run's time zone, aggregation, split, top-N
and "Other", percent. Everything that draws a chart (Console, terminal, exporters) uses these numbers."""

from __future__ import annotations

import math
from typing import Any, Callable, Dict, List, Optional, Tuple, Union

from .jsutil import MAX_SAFE_INTEGER, is_number, js_number, js_str, num
from .times import bucket_start, iso, next_bucket, parse_instant

OTHER_LABEL = "Other"
EMPTY_LABEL = "(empty)"
#: At most this many buckets on a filled time axis.
MAX_BUCKETS = 10_000
SPLIT_LIMIT = 8


def to_number(v: Any) -> Optional[float]:
    """A number from a cell (numbers and numeric text), else None."""
    if isinstance(v, bool):
        return 1 if v else 0
    if isinstance(v, (int, float)):
        return v if math.isfinite(v) else None
    if isinstance(v, str) and v.strip() != "":
        n = js_number(v)
        return num(n) if math.isfinite(n) else None
    return None


def aggregate(values: List[float], kind: str) -> Optional[float]:
    """Aggregates numbers; ``count`` counts the non-null values; no values: None. Sums add left to right (no compensated sum), like the Node reference."""
    if not values:
        return None
    if kind == "count":
        return len(values)
    if kind == "avg":
        total = 0
        for x in values:
            total += x
        return num(total / len(values))
    if kind == "min":
        r = values[0]
        for x in values:
            if x < r:
                r = x
        return r
    if kind == "max":
        r = values[0]
        for x in values:
            if x > r:
                r = x
        return r
    if kind == "first":
        return values[0]
    if kind == "last":
        return values[-1]
    total = 0
    for x in values:
        total += x
    return num(total) if isinstance(total, float) else total


def _is_date_type(t: Optional[str]) -> bool:
    return t in ("date", "datetime")


def _split_label(v: Any) -> str:
    return EMPTY_LABEL if v is None or v == "" else js_str(v)


def _xkey(x: Union[str, int, float]) -> Tuple[bool, Any]:
    return (isinstance(x, str), x)


def _rank(items: List[Any], total: Callable[[Any], float]) -> List[Any]:
    """Unique items by descending total (ties: first appearance)."""
    order = list(dict.fromkeys(items))
    ranked = sorted(((total(s), n, s) for n, s in enumerate(order)), key=lambda r: (-r[0], r[1]))
    return [r[2] for r in ranked]


def compute_chart_data(chart: Dict[str, Any], dataset: Dict[str, Any], time_zone: str, date_range: Optional[Dict[str, str]] = None) -> Dict[str, Any]:
    """Computes the data of one chart block from a dataset (``{ columns, rows, truncated? }``). ``date_range`` (ISO instants, ``to``
    exclusive) is the report's date range: with a bucket, empty buckets of the range are filled (null for lines, 0 for bars)."""
    columns = dataset["columns"]
    keys = [c["key"] for c in columns]

    def idx(key: str) -> int:
        return keys.index(key) if key in keys else -1

    kind = chart["kind"]
    xi = idx(chart["x"])
    split_idx = idx(chart["splitBy"]) if chart.get("splitBy") else -1
    series_defs = chart["series"]
    series_idx = [idx(s["column"]) for s in series_defs]
    x_col_type = columns[xi].get("type") if xi >= 0 else None
    x_type = "number" if kind == "scatter" else "date" if (chart.get("bucket") or _is_date_type(x_col_type)) else "category"
    bucket = None if kind == "scatter" else chart.get("bucket")

    def eff_kind(i: int) -> str:
        if kind == "combo":
            return series_defs[i].get("kind") or "bar"
        return "bar" if kind == "bar" else "line"

    def agg_of(i: int) -> str:
        return series_defs[i].get("aggregate") or "sum"

    base_keys = [
        f"{s['column']}.{agg_of(i)}" if any(j != i and o["column"] == s["column"] for j, o in enumerate(series_defs)) else s["column"]
        for i, s in enumerate(series_defs)
    ]

    def label_of(i: int) -> str:
        if series_defs[i].get("label") is not None:
            return series_defs[i]["label"]
        if series_idx[i] >= 0 and columns[series_idx[i]].get("label") is not None:
            return columns[series_idx[i]]["label"]
        return series_defs[i]["column"]

    truncated = bool(dataset.get("truncated"))

    def out(categories: List[Any], series: List[Dict[str, Any]], extra: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        r: Dict[str, Any] = {"kind": kind, "categories": categories, "xType": x_type, "series": series}
        if extra:
            r.update(extra)
        if truncated:
            r["truncated"] = True
        return r

    def combo_extra(i: int) -> Dict[str, Any]:
        return {"kind": eff_kind(i), "axis": series_defs[i].get("axis") or "left"} if kind == "combo" else {}

    if xi < 0 or any(i < 0 for i in series_idx):
        return out([], [{"key": base_keys[i], "label": label_of(i), "values": [], **combo_extra(i)} for i in range(len(series_defs))])

    rows = dataset["rows"]
    split_of = (lambda row: _split_label(row[split_idx])) if split_idx >= 0 else (lambda row: "")

    # --- Scatter: one point per row, no aggregation ---
    if kind == "scatter":
        pts: List[Dict[str, Any]] = []
        for row in rows:
            x = to_number(row[xi])
            if x is None:
                continue
            pts.append({"x": x, "split": split_of(row), "ys": [to_number(row[i]) for i in series_idx]})
        categories: List[Any] = [p["x"] for p in pts]
        splits = [""]
        map_split: Callable[[str], str] = lambda s: s
        if split_idx >= 0:
            def split_total(v: str) -> float:
                t = 0
                for p in pts:
                    if p["split"] == v:
                        t += p["ys"][0] if p["ys"][0] is not None else 0
                return t

            all_splits = [p["split"] for p in pts]
            ranked = _rank(all_splits, split_total)
            splits = ranked[:SPLIT_LIMIT] + ([OTHER_LABEL] if len(ranked) > SPLIT_LIMIT else [])
            if OTHER_LABEL in splits and len(set(all_splits)) > len(splits) - 1:
                keep = set(splits)
                map_split = lambda s: s if s in keep else OTHER_LABEL
        series: List[Dict[str, Any]] = []
        for sp in splits:
            for i, s in enumerate(series_defs):
                key = f"{base_keys[i]}:{sp}" if split_idx >= 0 else base_keys[i]
                label = (f"{sp} · {label_of(i)}" if len(series_defs) > 1 else sp) if split_idx >= 0 else label_of(i)
                series.append({"key": key, "label": label, "values": [p["ys"][i] if map_split(p["split"]) == sp and p["ys"][i] is not None else None for p in pts]})
        return out(categories, series)

    # --- Group the rows into points (x bucket or category) per split ---
    def x_of(row: List[Any]) -> Optional[Tuple[Union[str, int, float], float]]:
        v = row[xi]
        if x_type == "date":
            ms = parse_instant(v, time_zone)
            if ms is None:
                return None
            start = bucket_start(ms, bucket, time_zone) if bucket else ms
            return iso(start), start
        if v is None or v == "":
            return EMPTY_LABEL, math.nan
        return (v if is_number(v) else js_str(v)), math.nan

    class Cell:
        __slots__ = ("x", "xs", "split", "values")

        def __init__(self, x: Any, xs: float, split: str) -> None:
            self.x = x
            self.xs = xs
            self.split = split
            self.values: List[List[float]] = [[] for _ in series_defs]

    def build(x_map: Callable[[Any], Any], split_map: Callable[[str], str]) -> List[Cell]:
        cells: Dict[Any, Cell] = {}
        for row in rows:
            xv = x_of(row)
            if xv is None:
                continue
            x = xv[0] if x_type == "date" else x_map(xv[0])
            split = split_map(split_of(row))
            k = (_xkey(x), split)
            c = cells.get(k)
            if c is None:
                c = Cell(x, xv[1] if x_type == "date" else math.nan, split)
                cells[k] = c
            for i, si in enumerate(series_idx):
                raw = row[si]
                if agg_of(i) == "count":
                    if raw is not None:
                        c.values[i].append(1)
                else:
                    n = to_number(raw)
                    if n is not None:
                        c.values[i].append(n)
        return list(cells.values())

    def value(c: Optional[Cell], i: int) -> Optional[float]:
        return aggregate(c.values[i], agg_of(i)) if c is not None else None

    def z(v: Optional[float]) -> float:
        return v if v is not None else 0

    # Top N categories (bar, donut) by the first series, the rest as Other
    x_map: Callable[[Any], Any] = lambda x: x
    ordered_by_value: Optional[List[Any]] = None
    if chart.get("limit") is not None and x_type != "date" and kind in ("bar", "donut", "combo"):
        per: Dict[Any, float] = {}
        order: List[Any] = []
        for c in build(lambda x: x, lambda s: s):
            k = _xkey(c.x)
            if k not in per:
                per[k] = 0
                order.append(c.x)
            per[k] = per[k] + z(value(c, 0))
        ranked_x = sorted(((per[_xkey(x)], n, x) for n, x in enumerate(order)), key=lambda r: (-r[0], r[1]))
        if len(ranked_x) > chart["limit"]:
            keep_x = {_xkey(r[2]) for r in ranked_x[: chart["limit"]]}
            x_map = lambda x: x if _xkey(x) in keep_x else OTHER_LABEL
            ordered_by_value = [r[2] for r in ranked_x[: chart["limit"]]] + [OTHER_LABEL]
        else:
            ordered_by_value = [r[2] for r in ranked_x]

    # Split: top 8 by total, the rest as Other
    split_map: Callable[[str], str] = lambda s: s
    splits = [""]
    if split_idx >= 0:
        first = build(x_map, lambda s: s)
        totals: Dict[str, float] = {}
        order_s: List[str] = []
        for c in first:
            if c.split not in totals:
                totals[c.split] = 0
                order_s.append(c.split)
            row_total = 0
            for i in range(len(series_defs)):
                row_total += z(value(c, i))
            totals[c.split] = totals[c.split] + row_total
        ranked_s = sorted(((totals[s], n, s) for n, s in enumerate(order_s)), key=lambda r: (-r[0], r[1]))
        keep = [r[2] for r in ranked_s[:SPLIT_LIMIT]]
        splits = keep
        if len(ranked_s) > SPLIT_LIMIT:
            keep_set = set(keep)
            split_map = lambda s: s if s in keep_set else OTHER_LABEL
            splits = [*keep, OTHER_LABEL]

    cells_list = build(x_map, split_map)
    lookup: Dict[Any, Cell] = {(_xkey(c.x), c.split): c for c in cells_list}

    # Categories
    categories2: List[Any]
    if x_type == "date":
        starts = sorted({c.xs for c in cells_list})
        if bucket:
            lo = starts[0] if starts else None
            hi = starts[-1] if starts else None
            if date_range:
                frm = parse_instant(date_range["from"], time_zone)
                to = parse_instant(date_range["to"], time_zone)
                if frm is not None and to is not None and to > frm:
                    lo = bucket_start(frm, bucket, time_zone) if lo is None else min(lo, bucket_start(frm, bucket, time_zone))
                    last = bucket_start(to - 1, bucket, time_zone)
                    hi = last if hi is None else max(hi, last)
            categories2 = []
            if lo is not None and hi is not None:
                t = lo
                while t <= hi:
                    if len(categories2) >= MAX_BUCKETS:
                        truncated = True
                        break
                    categories2.append(iso(int(t)))
                    t = next_bucket(int(t), bucket, time_zone)
        else:
            categories2 = [iso(int(t)) for t in starts]
    elif ordered_by_value is not None:
        categories2 = [x for x in ordered_by_value if len(lookup) == 0 or any(_xkey(c.x) == _xkey(x) for c in cells_list)]
    else:
        categories2 = []
        seen = set()
        for c in cells_list:
            k = _xkey(c.x)
            if k not in seen:
                seen.add(k)
                categories2.append(c.x)

    # Series
    series2: List[Dict[str, Any]] = []

    def empty(i: int) -> Optional[int]:
        return 0 if (eff_kind(i) == "bar" or kind == "donut") else None

    for i, s in enumerate(series_defs):
        for sp in splits:
            values = []
            for cat in categories2:
                v = value(lookup.get((_xkey(cat), sp)), i)
                values.append(v if v is not None else empty(i))
            key = f"{base_keys[i]}:{sp}" if split_idx >= 0 else base_keys[i]
            label = (f"{sp} · {label_of(i)}" if len(series_defs) > 1 else sp) if split_idx >= 0 else label_of(i)
            series2.append({"key": key, "label": label, "values": values, **combo_extra(i)})

    if kind == "donut":
        raw = series2[0]["values"] if series2 else []
        total: Any = 0
        for v in raw:
            total += v if v is not None else 0
        if chart.get("percent") and total != 0:
            series2[0]["values"] = [None if v is None else num((v * 100) / total) for v in raw]
        return out(categories2, series2, {"total": num(total) if isinstance(total, float) else total})
    if chart.get("percent") and kind in ("bar", "area"):
        sums = []
        for n in range(len(categories2)):
            t: Any = 0
            for s in series2:
                t += s["values"][n] if s["values"][n] is not None else 0
            sums.append(t)
        for s in series2:
            s["values"] = [v if (v is None or sums[n] == 0) else num((v * 100) / sums[n]) for n, v in enumerate(s["values"])]
    return out(categories2, series2)
