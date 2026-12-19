"""Runs a report: resolves the parameters, runs the datasets (at most 4 at once) through an injected executor, infers
column types, and computes stats, chart data and texts. It knows nothing about the data explorer, storage or HTTP."""

from __future__ import annotations

import asyncio
import base64
import inspect
import math
import re
import time
import uuid
from dataclasses import dataclass, field
from datetime import date, datetime, time as dtime, timezone
from decimal import Decimal
from typing import Any, Awaitable, Callable, Dict, List, Optional, Union

from .chart_data import aggregate, compute_chart_data, to_number
from .jsutil import MAX_SAFE_INTEGER, is_integer, is_number, js_round, num
from .model import AbortSignal, ReportError
from .template import render_template
from .times import iso, local_parts, parse_instant
from .validation import resolve_params

MAX_PARALLEL_DATASETS = 4
INFER_SAMPLE = 100


@dataclass
class ExecuteContext:
    """What a dataset executor also gets: the resolved report parameters (dateRange as ``{ from, to }``), for handlers."""

    resolved: Dict[str, Any]
    time_zone: str
    max_rows: int
    user: Optional[str] = None


#: ``(dataset, bound_params, signal, context) -> { columns?, rows, truncated? }`` (sync or async). ``bound_params``: report
#: parameters by name (dateRange ``p`` as ``p_from``, ``p_to``) plus the dataset's ``params`` mappings. ``rows`` are lists
#: (with ``columns``) or dicts; ``columns`` are names or dicts with a ``key``.
ExecuteDataset = Callable[[Dict[str, Any], Dict[str, Any], AbortSignal, ExecuteContext], Union[Dict[str, Any], Awaitable[Dict[str, Any]]]]


def _is_range(v: Any) -> bool:
    return isinstance(v, dict) and isinstance(v.get("from"), str) and isinstance(v.get("to"), str)


def bind_params(definition: Dict[str, Any], dataset: Dict[str, Any], resolved: Dict[str, Any]) -> Dict[str, Any]:
    """Binds the report parameters for a dataset: by name (``p_from``/``p_to`` for dateRange), then the dataset's ``params`` mappings."""
    bound: Dict[str, Any] = {}
    for p in definition.get("parameters") or []:
        v = resolved.get(p["key"])
        if p["type"] == "dateRange":
            bound[f"{p['key']}_from"] = v["from"] if _is_range(v) else None
            bound[f"{p['key']}_to"] = v["to"] if _is_range(v) else None
        else:
            bound[p["key"]] = v
    for name, ref in (dataset.get("params") or {}).items():
        parts = ref.split(".")[:2]
        key = parts[0]
        sub = parts[1] if len(parts) > 1 else None
        v = resolved.get(key)
        bound[name] = v.get(sub) if sub and isinstance(v, dict) else v
    return bound


def previous_range(rng: Dict[str, str]) -> Dict[str, str]:
    """The range shifted back by its own length."""
    frm = parse_instant(rng["from"], "UTC")
    to = parse_instant(rng["to"], "UTC")
    return {"from": iso(frm - (to - frm)), "to": iso(frm)}


def wire_value(v: Any) -> Any:
    """Cell values as they go on the wire: ISO dates (``2026-01-01T00:00:00.000Z``), numbers (integers above 2^53 as
    text, decimals as numbers), bytes as base64, None for non-finite numbers."""
    if v is None:
        return None
    if isinstance(v, bool):
        return v
    if isinstance(v, int):
        return v if -MAX_SAFE_INTEGER <= v <= MAX_SAFE_INTEGER else str(v)
    if isinstance(v, float):
        return num(v) if math.isfinite(v) else None
    if isinstance(v, Decimal):
        if not v.is_finite():
            return None
        n = int(v) if v == v.to_integral_value() else float(v)
        return wire_value(n)
    if isinstance(v, datetime):
        ms = parse_instant(v, "UTC")
        return iso(ms) if ms is not None else None
    if isinstance(v, date):
        return v.isoformat()
    if isinstance(v, dtime):
        return v.isoformat()
    if isinstance(v, (bytes, bytearray, memoryview)):
        return base64.b64encode(bytes(v)).decode("ascii")
    if isinstance(v, uuid.UUID):
        return str(v)
    return v


_ISO_DATE = re.compile(r"\d{4}-\d{2}-\d{2}", re.ASCII)
_ISO_DATETIME = re.compile(r"\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}(:\d{2}(\.\d+)?)?(Z|[+-]\d{2}:?\d{2})?", re.ASCII)


def infer_column_type(values: List[Any]) -> str:
    """The type of a column from its first non-null values (section 5)."""
    sample = [v for v in values if v is not None][:INFER_SAMPLE]
    if not sample:
        return "string"
    if all(isinstance(v, bool) for v in sample):
        return "boolean"
    if all(is_number(v) for v in sample):
        return "integer" if all(is_integer(v) for v in sample) else "number"
    if all(isinstance(v, str) and _ISO_DATE.fullmatch(v) and parse_instant(v, "UTC") is not None for v in sample):
        return "date"
    if all(isinstance(v, str) and _ISO_DATETIME.fullmatch(v) and parse_instant(v, "UTC") is not None for v in sample):
        return "datetime"
    return "string"


def normalize_dataset(ds: Dict[str, Any], executed: Dict[str, Any], max_rows: int) -> Dict[str, Any]:
    """Rows as arrays plus the final columns (the definition's types, labels and formats win; missing ones are inferred)."""
    rows_in = executed.get("rows") or []
    partial: Dict[str, Dict[str, Any]] = {}
    exec_cols = executed.get("columns")
    if exec_cols:
        keys = [c if isinstance(c, str) else c["key"] for c in exec_cols]
        for c in exec_cols:
            if not isinstance(c, str):
                partial[c["key"]] = c
    elif rows_in and not isinstance(rows_in[0], (list, tuple)):
        keys = list(rows_in[0].keys())
    elif ds.get("columns"):
        keys = [c["key"] for c in ds["columns"]]
    else:
        keys = []
    arrays = [[wire_value(x) for x in (r if isinstance(r, (list, tuple)) else [r.get(k) for k in keys])] for r in rows_in]
    truncated = bool(executed.get("truncated")) or len(arrays) > max_rows
    rows = arrays[:max_rows] if len(arrays) > max_rows else arrays
    declared = {c["key"]: c for c in ds.get("columns") or []}
    columns = []
    for i, key in enumerate(keys):
        d = declared.get(key)
        s = partial.get(key)
        type_ = (d or {}).get("type") or (s or {}).get("type") or infer_column_type([r[i] if i < len(r) else None for r in rows])
        columns.append({**(s or {}), **(d or {}), "key": key, "type": type_})
    return {"columns": columns, "rows": rows, "rowCount": len(rows), "truncated": truncated}


def _error_of(e: BaseException) -> Dict[str, str]:
    if isinstance(e, ReportError):
        return {"code": e.code, "message": e.message}
    code = getattr(e, "code", None)
    return {"code": code if isinstance(code, str) else "dataset_failed", "message": str(e) or type(e).__name__}


def _stat_value(result: Dict[str, Any], column: str, kind: str) -> Optional[float]:
    """Runs one aggregate over a column of a dataset result."""
    keys = [c["key"] for c in result["columns"]]
    if column not in keys:
        return None
    i = keys.index(column)
    nums: List[float] = []
    for r in result["rows"]:
        v = r[i]
        if kind == "count":
            if v is not None:
                nums.append(1)
        else:
            n = to_number(v)
            if n is not None:
                nums.append(n)
    return aggregate(nums, kind)


async def _gather_limited(tasks: List[Callable[[], Awaitable[None]]], limit: int) -> None:
    sem = asyncio.Semaphore(limit)

    async def one(t: Callable[[], Awaitable[None]]) -> None:
        async with sem:
            await t()

    await asyncio.gather(*(one(t) for t in tasks))


async def run_report(
    *,
    definition: Dict[str, Any],
    execute_dataset: ExecuteDataset,
    max_rows: int,
    timeout_ms: float,
    params: Optional[Dict[str, Any]] = None,
    time_zone: str = "UTC",
    user: Optional[str] = None,
    trigger: str = "manual",
    now: Union[None, int, float, datetime] = None,
    run_id: Optional[str] = None,
) -> Dict[str, Any]:
    """Runs a report and answers the run (``ReportRun``). ``execute_dataset`` is injected (see :data:`ExecuteDataset`);
    ``now`` (epoch ms or a datetime, default: the current time) is the start of the run and presets resolve against it;
    the datasets share ``timeout_ms``; a failing dataset is an ``error`` of its own, the run is then ``partial``."""
    d = definition
    started = int(time.time() * 1000)
    if now is None:
        now_ms = started
    elif isinstance(now, datetime):
        now_ms = parse_instant(now, "UTC")
    else:
        now_ms = int(now)
    resolved = resolve_params(d, params, time_zone, now_ms)

    signal = AbortSignal()
    timed_out = False
    loop = asyncio.get_running_loop()

    def on_timeout() -> None:
        nonlocal timed_out
        timed_out = True
        signal.abort()

    timer = loop.call_later(timeout_ms / 1000, on_timeout)
    context = ExecuteContext(resolved=resolved, time_zone=time_zone, max_rows=max_rows, user=user)

    async def run_executor(ds: Dict[str, Any], bound: Dict[str, Any]) -> Any:
        r = execute_dataset(ds, bound, signal, context)
        if inspect.isawaitable(r):
            return await r
        return r

    async def execute(ds: Dict[str, Any], bound: Dict[str, Any]) -> Dict[str, Any]:
        if signal.aborted:
            raise ReportError.of("timeout", "the run timed out before this dataset started")
        task = asyncio.ensure_future(run_executor(ds, bound))
        waiter = asyncio.ensure_future(signal.wait())
        try:
            done, _ = await asyncio.wait({task, waiter}, return_when=asyncio.FIRST_COMPLETED)
        except asyncio.CancelledError:
            task.cancel()
            waiter.cancel()
            raise
        if task in done and waiter not in done:
            waiter.cancel()
            return normalize_dataset(ds, task.result(), max_rows)
        waiter.cancel()
        if task.done():
            if not task.cancelled():
                task.exception()  # a result that came with the abort is dropped (and its error marked as seen)
        else:
            task.cancel()
        raise ReportError.of("timeout", f"the run took longer than {int(js_round(timeout_ms / 1000))} seconds")

    datasets: Dict[str, Dict[str, Any]] = {}

    try:
        async def run_one(ds: Dict[str, Any]) -> None:
            try:
                datasets[ds["id"]] = await execute(ds, bind_params(d, ds, resolved))
            except Exception as e:  # a dataset's failure is its own error
                datasets[ds["id"]] = {"columns": [], "rows": [], "rowCount": 0, "truncated": False, "error": _error_of(e)}

        await _gather_limited([(lambda ds=ds: run_one(ds)) for ds in d["datasets"]], MAX_PARALLEL_DATASETS)
        # `datasets` in the definition's order
        datasets = {ds["id"]: datasets[ds["id"]] for ds in d["datasets"] if ds["id"] in datasets}

        ranges = [p for p in d.get("parameters") or [] if p["type"] == "dateRange"]
        rng = resolved[ranges[0]["key"]] if len(ranges) == 1 and _is_range(resolved.get(ranges[0]["key"])) else None
        stats: Dict[str, Dict[str, Any]] = {}
        charts: Dict[str, Dict[str, Any]] = {}
        previous: Dict[str, Optional[Dict[str, Any]]] = {}

        # Previous-period datasets run again with the shifted range
        compare_datasets: List[str] = []
        for b in d.get("blocks") or []:
            if b["type"] == "stat" and b.get("compare") and rng and not (datasets.get(b["dataset"]) or {}).get("error") and b["dataset"] not in compare_datasets:
                compare_datasets.append(b["dataset"])

        async def run_previous(ds_id: str) -> None:
            ds = next(x for x in d["datasets"] if x["id"] == ds_id)
            shifted = {**resolved, ranges[0]["key"]: previous_range(rng)}  # type: ignore[arg-type]
            try:
                previous[ds_id] = await execute(ds, bind_params(d, ds, shifted))
            except Exception:
                previous[ds_id] = None

        await _gather_limited([(lambda i=i: run_previous(i)) for i in compare_datasets], MAX_PARALLEL_DATASETS)

        for b in d.get("blocks") or []:
            if b["type"] == "stat":
                result = datasets.get(b["dataset"])
                if not result or result.get("error"):
                    stats[b["id"]] = {"value": None}
                    continue
                kind = b.get("aggregate") or "first"
                stat: Dict[str, Any] = {"value": _stat_value(result, b["value"], kind)}
                if b.get("compare"):
                    prev = previous.get(b["dataset"])
                    pv = _stat_value(prev, b["value"], kind) if prev else None
                    stat["previous"] = pv
                    stat["change"] = None if pv is None or stat["value"] is None or pv == 0 else num((stat["value"] - pv) / abs(pv))
                if b.get("sparkline"):
                    sp = b["sparkline"]
                    spark = compute_chart_data(
                        {"kind": "line", "x": sp["x"], "bucket": sp.get("bucket") or "day", "series": [{"column": b["value"], "aggregate": "sum" if kind in ("first", "last") else kind}]},
                        result,
                        time_zone,
                        rng,
                    )
                    stat["sparkline"] = [v if v is not None else 0 for v in (spark["series"][0]["values"] if spark["series"] else [])]
                stats[b["id"]] = stat
            elif b["type"] == "chart":
                result = datasets.get(b["dataset"])
                if result and not result.get("error"):
                    charts[b["id"]] = compute_chart_data(b["chart"], result, time_zone, rng)

        failed = sum(1 for x in datasets.values() if x.get("error"))
        status = "completed" if failed == 0 else "failed" if failed == len(d["datasets"]) else "partial"
        started_at = iso(now_ms)
        id_ = run_id or str(uuid.uuid4())
        p = local_parts(now_ms, time_zone)
        text_data = {
            "params": resolved,
            "report": {"id": d["id"], "title": d["title"]},
            "run": {"id": id_, "startedAt": started_at, "date": f"{p.year:04d}-{p.month:02d}-{p.day:02d}", "timeZone": time_zone, "user": user or "", "trigger": trigger},
            "datasets": {k: {"rowCount": x["rowCount"], "truncated": x["truncated"], **({"error": x["error"]["message"]} if x.get("error") else {})} for k, x in datasets.items()},
        }
        texts: Dict[str, str] = {}
        for b in d.get("blocks") or []:
            if b["type"] != "text":
                continue
            try:
                texts[b["id"]] = render_template(b.get("markdown") or "", text_data, False, time_zone)
            except Exception as e:
                texts[b["id"]] = f"[template error: {e}]"

        run: Dict[str, Any] = {
            "id": id_,
            "reportId": d["id"],
            "reportVersion": d.get("version", 1),
            "reportTitle": d["title"],
            "params": resolved,
            "timeZone": time_zone,
            "status": status,
            "startedAt": started_at,
            "duration": int(time.time() * 1000) - started,
        }
        if user is not None:
            run["user"] = user
        run.update({"trigger": trigger, "datasets": datasets, "charts": charts, "stats": stats, "texts": texts, "files": []})
        return run
    finally:
        timer.cancel()
        if not timed_out:
            signal.abort()
