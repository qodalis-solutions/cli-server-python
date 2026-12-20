"""Validation of report definitions (``validate_definition``) and of the parameter values of a run (``resolve_params``).
Both raise ``ReportError`` (``invalid_definition`` with a ``path``, ``invalid_parameter`` with the ``parameter``)."""

from __future__ import annotations

import json
import re
from datetime import date, datetime
from typing import Any, Dict, Optional, Set, Union

from .jsutil import is_integer, is_number, js_number, js_str, num
from .model import (
    BLOCK_ID_PATTERN,
    BUCKETS,
    COLUMN_FORMATS,
    COLUMN_TYPES,
    DATASET_ID_PATTERN,
    ID_PATTERN,
    PARAMETER_KEY_PATTERN,
    PARAMETER_TYPES,
    ReportError,
)
from .query_builder import check_query_model, output_name, referenced_params
from .template import TemplateSyntaxError, compile_template
from .times import DATE_RANGE_PRESETS, date_utc, is_date_only, is_valid_time_zone, iso, parse_instant, resolve_preset, start_of_local_day

#: Paths of the API that stand where a report id would.
RESERVED_IDS = ["categories", "preview", "compile", "sources", "providers", "import", "files", "definition-sources", "runs"]

_AGGREGATES = ["sum", "avg", "count", "min", "max"]
_STAT_AGGREGATES = [*_AGGREGATES, "first", "last"]
_CHART_KINDS = ["line", "area", "bar", "donut", "scatter", "combo"]
#: A data provider id (section 5a).
PROVIDER_ID_PATTERN = ID_PATTERN
_QUERY_PARAM_NAME = re.compile(r"[a-zA-Z_][a-zA-Z0-9_]*", re.ASCII)


def _bad(message: str, path: str) -> ReportError:
    return ReportError.of("invalid_definition", message, {"path": path})


def _is_object(v: Any) -> bool:
    return isinstance(v, dict)


def _str(v: Any, path: str, max_len: int = 500, required: bool = True) -> Optional[str]:
    if v is None:
        if required:
            raise _bad("is required", path)
        return None
    if not isinstance(v, str):
        raise _bad("must be a text", path)
    if required and v.strip() == "":
        raise _bad("is required", path)
    if len(v) > max_len:
        raise _bad(f"is longer than {max_len} characters", path)
    return v


def _known_columns(ds: Dict[str, Any]) -> Optional[Set[str]]:
    """The output column names of a dataset when the definition knows them (declared columns, or a builder model); else None."""
    cols = ds.get("columns")
    if cols:
        return {c["key"] for c in cols}
    model = ds["source"].get("model")
    if model is not None:
        return {output_name(c) for c in model["columns"]}
    return None


def _validate_parameter(p: Any, i: int) -> Dict[str, Any]:
    path = f"parameters[{i}]"
    if not _is_object(p):
        raise _bad("must be an object", path)
    key = _str(p.get("key"), f"{path}.key")
    assert key is not None
    if not PARAMETER_KEY_PATTERN.fullmatch(key):
        raise _bad("the key must match ^[a-zA-Z][a-zA-Z0-9_]{0,63}$", f"{path}.key")
    _str(p.get("label"), f"{path}.label", 200)
    _str(p.get("description"), f"{path}.description", 1000, False)
    if p.get("type") not in PARAMETER_TYPES:
        raise _bad(f'unknown type "{js_str(p.get("type")) if "type" in p else "undefined"}"', f"{path}.type")
    if "min" in p and not is_number(p["min"]):
        raise _bad("min must be a number", f"{path}.min")
    if "max" in p and not is_number(p["max"]):
        raise _bad("max must be a number", f"{path}.max")
    if is_number(p.get("min")) and is_number(p.get("max")) and p["min"] > p["max"]:
        raise _bad("min is above max", path)
    if p["type"] in ("enum", "multiEnum"):
        o = p.get("options")
        if isinstance(o, list):
            if len(o) == 0:
                raise _bad("options must not be empty", f"{path}.options")
            seen: Set[str] = set()
            for j, opt in enumerate(o):
                if not _is_object(opt) or not isinstance(opt.get("value"), str) or not isinstance(opt.get("label"), str):
                    raise _bad("an option needs value and label", f"{path}.options[{j}]")
                if opt["value"] in seen:
                    raise _bad(f'duplicate option "{opt["value"]}"', f"{path}.options[{j}]")
                seen.add(opt["value"])
        elif _is_object(o):
            for f in ("dataset", "value", "label"):
                if not isinstance(o.get(f), str) or not o[f]:
                    raise _bad(f"options.{f} is required", f"{path}.options.{f}")
        else:
            raise _bad("an enum parameter needs options", f"{path}.options")
    if p.get("default") is not None:
        try:
            coerce_parameter(p, p["default"], "UTC", date_utc(2026, 1, 1), True)
        except ReportError as e:
            raise _bad(f"the default is invalid: {e.message}", f"{path}.default") from e
    return p


def _validate_chart(chart: Any, ds: Dict[str, Any], cols: Optional[Set[str]], path: str) -> None:
    if not _is_object(chart):
        raise _bad("must be an object", path)
    c = chart
    if c.get("kind") not in _CHART_KINDS:
        raise _bad(f'unknown chart kind "{js_str(c.get("kind")) if "kind" in c else "undefined"}"', f"{path}.kind")
    _str(c.get("x"), f"{path}.x", 200)

    def has(col: Any, p: str) -> None:
        if cols is not None and col not in cols:
            raise _bad(f'the column "{js_str(col) if col is not None else "undefined"}" is not in the dataset "{ds["id"]}"', p)

    has(c["x"], f"{path}.x")
    series = c.get("series")
    if not isinstance(series, list) or len(series) == 0:
        raise _bad("at least one series is required", f"{path}.series")
    for i, s in enumerate(series):
        p = f"{path}.series[{i}]"
        if not _is_object(s):
            raise _bad("must be an object", p)
        _str(s.get("column"), f"{p}.column", 200)
        has(s["column"], f"{p}.column")
        if "aggregate" in s and s["aggregate"] not in _AGGREGATES:
            raise _bad(f'unknown aggregate "{js_str(s["aggregate"])}"', f"{p}.aggregate")
        if "kind" in s and s["kind"] not in ("bar", "line"):
            raise _bad("kind is bar or line", f"{p}.kind")
        if "axis" in s and s["axis"] not in ("left", "right"):
            raise _bad("axis is left or right", f"{p}.axis")
        if c["kind"] != "combo" and ("kind" in s or "axis" in s):
            raise _bad("kind and axis are only for combo charts", p)
    if c["kind"] == "donut" and len(series) != 1:
        raise _bad("a donut has exactly one series", f"{path}.series")
    if c["kind"] == "combo" and any("kind" not in s for s in series):
        raise _bad("every series of a combo chart needs a kind", f"{path}.series")
    if "splitBy" in c:
        _str(c["splitBy"], f"{path}.splitBy", 200)
        has(c["splitBy"], f"{path}.splitBy")
        if c["kind"] == "donut":
            raise _bad("a donut cannot be split", f"{path}.splitBy")
    if "bucket" in c and c["bucket"] not in BUCKETS:
        raise _bad(f'unknown bucket "{js_str(c["bucket"])}"', f"{path}.bucket")
    if "bucket" in c and c["kind"] == "scatter":
        raise _bad("a scatter chart has no bucket", f"{path}.bucket")
    if c.get("stacked") and c["kind"] not in ("bar", "area", "combo"):
        raise _bad("only bar, area and combo charts stack", f"{path}.stacked")
    if c.get("horizontal") and c["kind"] != "bar":
        raise _bad("only bar charts are horizontal", f"{path}.horizontal")
    if c.get("percent") and c["kind"] not in ("bar", "area", "donut"):
        raise _bad("only bar, area and donut charts show percent", f"{path}.percent")
    for f in ("yFormat", "y2Format"):
        if f in c and c[f] not in COLUMN_FORMATS:
            raise _bad(f'unknown format "{js_str(c[f])}"', f"{path}.{f}")
    if "limit" in c and (not is_integer(c["limit"]) or c["limit"] < 1 or c["limit"] > 1000):
        raise _bad("limit must be an integer from 1 to 1000", f"{path}.limit")


def validate_definition(input: Any) -> Dict[str, Any]:
    """Validates a definition (shape, ids, references between parameters, datasets and blocks, chart options, builder
    models) and returns it with ``origin`` (``'ui'``) and ``version`` (1) defaulted. Raises ``invalid_definition`` with the ``path`` of the fault."""
    if not _is_object(input):
        raise _bad("the definition must be an object", "")
    d = input
    id_ = _str(d.get("id"), "id", 64)
    assert id_ is not None
    if not ID_PATTERN.fullmatch(id_):
        raise _bad("the id must match ^[a-z0-9][a-z0-9._-]{0,63}$", "id")
    if id_ in RESERVED_IDS:
        raise _bad(f'"{id_}" is reserved (it is a path of the reports API)', "id")
    _str(d.get("title"), "title", 200)
    _str(d.get("description"), "description", 4000, False)
    _str(d.get("category"), "category", 100, False)
    _str(d.get("icon"), "icon", 40, False)
    _str(d.get("requiredPermission"), "requiredPermission", 100, False)
    if "origin" in d and d["origin"] not in ("code", "ui"):
        raise _bad("origin is code or ui", "origin")
    if "version" in d and (not is_integer(d["version"]) or d["version"] < 0):
        raise _bad("version must be a whole number", "version")
    parameters = d["parameters"] if d.get("parameters") is not None else []
    datasets = d["datasets"] if d.get("datasets") is not None else []
    blocks = d["blocks"] if d.get("blocks") is not None else []
    if not isinstance(parameters, list):
        raise _bad("must be a list", "parameters")
    if not isinstance(datasets, list):
        raise _bad("must be a list", "datasets")
    if not isinstance(blocks, list):
        raise _bad("must be a list", "blocks")

    params: Dict[str, Dict[str, Any]] = {}
    for i, raw in enumerate(parameters):
        p = _validate_parameter(raw, i)
        if p["key"] in params:
            raise _bad(f'duplicate parameter "{p["key"]}"', f"parameters[{i}].key")
        params[p["key"]] = p

    def check_param_ref(ref: Any, path: str) -> None:
        """``range.from`` / ``range.to`` / ``key``"""
        if not isinstance(ref, str) or not ref:
            raise _bad("must name a report parameter", path)
        parts = ref.split(".")
        name = parts[0]
        sub = parts[1] if len(parts) > 1 else None
        p = params.get(name)
        if p is None or len(parts) > 2:
            raise _bad(f'the parameter "{ref}" does not exist', path)
        if sub is not None and not (p["type"] == "dateRange" and sub in ("from", "to")):
            raise _bad(f'"{ref}" is not a dateRange part', path)

    by_id: Dict[str, Dict[str, Any]] = {}
    for i, ds in enumerate(datasets):
        path = f"datasets[{i}]"
        if not _is_object(ds):
            raise _bad("must be an object", path)
        did = _str(ds.get("id"), f"{path}.id", 64)
        assert did is not None
        if not DATASET_ID_PATTERN.fullmatch(did):
            raise _bad("the id must match ^[a-zA-Z][a-zA-Z0-9_]{0,63}$", f"{path}.id")
        if did in by_id:
            raise _bad(f'duplicate dataset "{did}"', f"{path}.id")
        src = ds.get("source")
        if not _is_object(src):
            raise _bad("source is required", f"{path}.source")
        provider = _str(src.get("provider"), f"{path}.source.provider", 64)
        assert provider is not None
        if not PROVIDER_ID_PATTERN.fullmatch(provider):
            raise _bad("the provider must match ^[a-z0-9][a-z0-9._-]{0,63}$", f"{path}.source.provider")
        _str(src.get("source"), f"{path}.source.source", 200)
        if src.get("query") is not None and src.get("model") is not None:
            raise _bad("a source has a query or a model, not both", f"{path}.source")
        if src.get("query") is not None:
            _str(src["query"], f"{path}.source.query", 100_000)
        if src.get("model") is not None:
            check_query_model(src["model"], f"{path}.source.model")
            for name in referenced_params(src["model"]):
                if name not in params:
                    raise _bad(f'the parameter "{name}" does not exist', f"{path}.source.model")
            for j, w in enumerate(src["model"].get("where") or []):
                if w["op"] == "inRange":
                    p = params.get(w["value"]["param"])
                    if p is not None and p["type"] != "dateRange":
                        raise _bad("inRange needs a dateRange parameter", f"{path}.source.model.where[{j}]")
        if src.get("options") is not None and not _is_object(src["options"]):
            raise _bad("options must be an object", f"{path}.source.options")
        if "params" in ds:
            if not _is_object(ds["params"]):
                raise _bad("params must be an object", f"{path}.params")
            for k, v in ds["params"].items():
                if not _QUERY_PARAM_NAME.fullmatch(k):
                    raise _bad(f'"{k}" is not a valid query parameter name', f"{path}.params.{k}")
                check_param_ref(v, f"{path}.params.{k}")
        if "columns" in ds:
            if not isinstance(ds["columns"], list):
                raise _bad("columns must be a list", f"{path}.columns")
            seen: Set[str] = set()
            for j, c in enumerate(ds["columns"]):
                cp = f"{path}.columns[{j}]"
                if not _is_object(c):
                    raise _bad("must be an object", cp)
                key = _str(c.get("key"), f"{cp}.key", 200)
                assert key is not None
                if key in seen:
                    raise _bad(f'duplicate column "{key}"', f"{cp}.key")
                seen.add(key)
                if c.get("type") not in COLUMN_TYPES:
                    raise _bad(f'unknown column type "{js_str(c.get("type")) if "type" in c else "undefined"}"', f"{cp}.type")
                if "format" in c and c["format"] not in COLUMN_FORMATS:
                    raise _bad(f'unknown format "{js_str(c["format"])}"', f"{cp}.format")
                if "decimals" in c and (not is_integer(c["decimals"]) or c["decimals"] < 0 or c["decimals"] > 20):
                    raise _bad("decimals is 0-20", f"{cp}.decimals")
        by_id[did] = ds

    # Enum options from a dataset
    for key, p in params.items():
        o = p.get("options")
        if o is not None and not isinstance(o, list):
            ds = by_id.get(o["dataset"])
            if ds is None:
                raise _bad(f'the dataset "{o["dataset"]}" does not exist', f"parameters.{key}.options.dataset")
            cols = _known_columns(ds)
            for f in ("value", "label"):
                if cols is not None and o[f] not in cols:
                    raise _bad(f'the column "{o[f]}" is not in the dataset "{ds["id"]}"', f"parameters.{key}.options.{f}")

    date_ranges = [p for p in params.values() if p["type"] == "dateRange"]
    block_ids: Set[str] = set()
    for i, b in enumerate(blocks):
        path = f"blocks[{i}]"
        if not _is_object(b):
            raise _bad("must be an object", path)
        bid = _str(b.get("id"), f"{path}.id", 64)
        assert bid is not None
        if not BLOCK_ID_PATTERN.fullmatch(bid):
            raise _bad("the id must match ^[a-zA-Z][a-zA-Z0-9_-]{0,63}$", f"{path}.id")
        if bid in block_ids:
            raise _bad(f'duplicate block "{bid}"', f"{path}.id")
        block_ids.add(bid)
        if "width" in b and (not is_integer(b["width"]) or b["width"] < 1 or b["width"] > 12):
            raise _bad("width is a whole number from 1 to 12", f"{path}.width")
        _str(b.get("title"), f"{path}.title", 200, False)
        btype = b.get("type")
        if btype == "text":
            md = _str(b.get("markdown"), f"{path}.markdown", 100_000, False) or ""
            try:
                compile_template(md)
            except TemplateSyntaxError as e:
                raise _bad(f"the text does not compile: {e}", f"{path}.markdown") from e
            continue
        if btype not in ("stat", "table", "chart"):
            raise _bad(f'unknown block type "{js_str(btype) if "type" in b else "undefined"}"', f"{path}.type")
        dsid = _str(b.get("dataset"), f"{path}.dataset", 64)
        ds = by_id.get(dsid)  # type: ignore[arg-type]
        if ds is None:
            raise _bad(f'the dataset "{js_str(b.get("dataset"))}" does not exist', f"{path}.dataset")
        cols = _known_columns(ds)

        def has(col: Any, p: str, ds: Dict[str, Any] = ds, cols: Optional[Set[str]] = _known_columns(ds)) -> None:
            if not isinstance(col, str) or not col:
                raise _bad("must name a column", p)
            if cols is not None and col not in cols:
                raise _bad(f'the column "{col}" is not in the dataset "{ds["id"]}"', p)

        if btype == "stat":
            has(b.get("value"), f"{path}.value")
            if "aggregate" in b and b["aggregate"] not in _STAT_AGGREGATES:
                raise _bad(f'unknown aggregate "{js_str(b["aggregate"])}"', f"{path}.aggregate")
            if "format" in b and b["format"] not in COLUMN_FORMATS:
                raise _bad(f'unknown format "{js_str(b["format"])}"', f"{path}.format")
            if "compare" in b:
                if b["compare"] != "previous-period":
                    raise _bad("compare is previous-period", f"{path}.compare")
                if len(date_ranges) != 1:
                    raise _bad("compare needs exactly one dateRange parameter in the report", f"{path}.compare")
            if "sparkline" in b:
                sp = b["sparkline"]
                if not _is_object(sp):
                    raise _bad("sparkline must be an object", f"{path}.sparkline")
                has(sp.get("x"), f"{path}.sparkline.x")
                if "bucket" in sp and sp["bucket"] not in BUCKETS:
                    raise _bad(f'unknown bucket "{js_str(sp["bucket"])}"', f"{path}.sparkline.bucket")
        elif btype == "table":
            for j, c in enumerate(b.get("columns") or []):
                has(c, f"{path}.columns[{j}]")
            if b.get("sort"):
                has(b["sort"].get("column"), f"{path}.sort.column")
            for j, c in enumerate(b.get("totals") or []):
                has(c, f"{path}.totals[{j}]")
            if "pageSize" in b and (not is_integer(b["pageSize"]) or b["pageSize"] < 1 or b["pageSize"] > 1000):
                raise _bad("pageSize is 1-1000", f"{path}.pageSize")
        else:
            _validate_chart(b.get("chart"), ds, cols, f"{path}.chart")
    return {**d, "parameters": parameters, "datasets": datasets, "blocks": blocks, "origin": d.get("origin", "ui"), "version": d.get("version", 1)}


# --- Parameter values -------------------------------------------------------------------------------------------------

def _invalid_param(p: Dict[str, Any], message: str) -> ReportError:
    return ReportError.of("invalid_parameter", f"{p.get('label') or p['key']}: {message}", {"parameter": p["key"]})


def _parse_json_maybe(v: Any) -> Any:
    if not isinstance(v, str):
        return v
    t = v.strip()
    if t.startswith("{") or t.startswith("["):
        try:
            return json.loads(t)
        except ValueError:
            return v
    return v


def _to_number(p: Dict[str, Any], v: Any) -> float:
    n = float(v) if is_number(v) else js_number(v) if isinstance(v, str) and v.strip() != "" else float("nan")
    if n != n or n in (float("inf"), float("-inf")):
        raise _invalid_param(p, "must be a number")
    return n


def _to_range_bound(p: Dict[str, Any], v: Any, time_zone: str, which: str) -> str:
    ms = parse_instant(v, time_zone, "zone")
    if ms is None:
        raise _invalid_param(p, f"{which} is not a date")
    return iso(ms)


def coerce_parameter(p: Dict[str, Any], raw: Any, time_zone: str, now: int, skip_option_check: bool = False) -> Any:
    """Converts one value to the parameter's type (and checks min/max, enum membership); raises ``invalid_parameter``."""
    t = p["type"]
    if t == "string":
        if isinstance(raw, (dict, list)):
            raise _invalid_param(p, "must be a text")
        s = js_str(raw)
        if "min" in p and len(s) < p["min"]:
            raise _invalid_param(p, f"must have at least {js_str(p['min'])} characters")
        if "max" in p and len(s) > p["max"]:
            raise _invalid_param(p, f"must have at most {js_str(p['max'])} characters")
        return s
    if t in ("number", "integer"):
        n = _to_number(p, raw)
        if t == "integer" and not n.is_integer():
            raise _invalid_param(p, "must be a whole number")
        if "min" in p and n < p["min"]:
            raise _invalid_param(p, f"must be at least {js_str(p['min'])}")
        if "max" in p and n > p["max"]:
            raise _invalid_param(p, f"must be at most {js_str(p['max'])}")
        return num(n)
    if t == "boolean":
        if isinstance(raw, bool):
            return raw
        s = js_str(raw).strip().lower()
        if s in ("true", "1", "yes", "on"):
            return True
        if s in ("false", "0", "no", "off"):
            return False
        raise _invalid_param(p, "must be true or false")
    if t == "date":
        s = raw.strip() if isinstance(raw, str) else raw.isoformat() if isinstance(raw, (date, datetime)) else ""
        day = s[:10]
        if not is_date_only(day) or (len(s) > 10 and parse_instant(s, time_zone) is None):
            raise _invalid_param(p, "must be a date (yyyy-MM-dd)")
        return day
    if t == "datetime":
        ms = parse_instant(raw, time_zone, "zone")
        if ms is None:
            raise _invalid_param(p, "must be a date and time (ISO 8601)")
        return iso(ms)
    if t == "dateRange":
        v = _parse_json_maybe(raw)
        if isinstance(v, str):
            text = v.strip()
            if text in DATE_RANGE_PRESETS:
                return resolve_preset(text, now, time_zone)
            parts = text.split("..")
            if len(parts) == 2:
                # The text form is what people type: a date-only `to` is the last day INCLUDED (the range ends at the start of the next day)
                end = parts[1].strip()
                return _range_of(p, parts[0], _next_day_start(end, time_zone) if is_date_only(end) else end, time_zone)
            raise _invalid_param(p, 'must be a preset, a { from, to } range or "from..to"')
        if _is_object(v) and "from" in v and "to" in v:
            return _range_of(p, v["from"], v["to"], time_zone)
        if _is_object(v) and isinstance(v.get("preset"), str) and v["preset"] in DATE_RANGE_PRESETS:
            return resolve_preset(v["preset"], now, time_zone)
        raise _invalid_param(p, "must be a preset or a { from, to } range")
    if t == "enum":
        s = js_str(raw)
        if not skip_option_check and isinstance(p.get("options"), list) and not any(o["value"] == s for o in p["options"]):
            raise _invalid_param(p, f'"{s}" is not one of the options')
        return s
    # multiEnum
    v = _parse_json_maybe(raw)
    if isinstance(v, list):
        lst = [js_str(x) for x in v]
    elif isinstance(v, str):
        lst = [x for x in (y.strip() for y in v.split(",")) if x != ""]
    else:
        lst = [js_str(v)]
    if not skip_option_check and isinstance(p.get("options"), list):
        allowed = {o["value"] for o in p["options"]}
        wrong = next((x for x in lst if x not in allowed), None)
        if wrong is not None:
            raise _invalid_param(p, f'"{wrong}" is not one of the options')
    return lst


def _next_day_start(day: str, time_zone: str) -> str:
    """The start of the day after the date ``yyyy-MM-dd`` in ``time_zone``, as an ISO instant."""
    y, m, d = (int(x) for x in day.split("-"))
    return iso(start_of_local_day(y, m, d + 1, time_zone))


def _range_of(p: Dict[str, Any], from_: Any, to: Any, time_zone: str) -> Dict[str, str]:
    a = _to_range_bound(p, from_, time_zone, "from")
    b = _to_range_bound(p, to, time_zone, "to")
    if a > b:
        raise _invalid_param(p, "from is after to")
    return {"from": a, "to": b}


def resolve_params(definition: Dict[str, Any], input: Optional[Dict[str, Any]], time_zone: str, now: Union[int, float, datetime]) -> Dict[str, Any]:
    """Resolves the values of a run: the input (typed or text from a query string or ``--param``), else the default;
    presets of dateRange parameters become ``{ from, to }`` (ISO instants, ``to`` exclusive) in ``time_zone``.
    In the text form ``from..to`` a date-only ``to`` is the last day included (resolved to the start of the next day);
    ``{ from, to }`` objects keep ``to`` exclusive. A missing optional parameter resolves to None. Input keys that are not
    parameters are ignored. ``now``: epoch milliseconds or a datetime."""
    if not is_valid_time_zone(time_zone):
        raise ReportError.of("invalid_parameter", f'unknown time zone "{js_str(time_zone)}"', {"parameter": "timeZone"})
    now_ms = parse_instant(now, "UTC") if isinstance(now, datetime) else int(now)
    out: Dict[str, Any] = {}
    given = input or {}
    for p in definition.get("parameters") or []:
        raw = given.get(p["key"])

        def missing(v: Any, p: Dict[str, Any] = p) -> bool:
            return v is None or (isinstance(v, str) and v.strip() == "" and p["type"] != "string")

        if missing(raw):
            raw = p.get("default")
        if missing(raw):
            if p.get("required"):
                raise _invalid_param(p, "is required")
            out[p["key"]] = None
            continue
        out[p["key"]] = coerce_parameter(p, raw, time_zone, now_ms)
    return out
