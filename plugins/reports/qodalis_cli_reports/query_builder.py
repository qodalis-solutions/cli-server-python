"""The visual query builder (contract section 4): the checks of a ``ReportQueryModel`` (a dict) that need no schema, used by
the definition validator."""

from __future__ import annotations

import re
from typing import Any, Dict, List, Optional

from .jsutil import is_integer, js_str
from .model import BUCKETS, QUERY_OPS, ReportError

_AGGREGATES = ("count", "countDistinct", "sum", "avg", "min", "max")
_OUTPUT_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_ ]{0,63}", re.ASCII)
_UNSET = object()


def output_name(col: Dict[str, Any]) -> str:
    """The output name of a builder column: ``as``, the column name, or ``<aggregate>_<column>`` (``count`` for ``count(*)``)."""
    if col.get("as"):
        return col["as"]
    column = col["column"]
    name = column[column.rindex(".") + 1:] if "." in column else column
    agg = col.get("aggregate")
    if not agg:
        return name
    return agg if name == "*" else f"{agg}_{name}"


def _invalid(message: str, path: str) -> ReportError:
    return ReportError.of("invalid_definition", message, {"path": path})


def _is_param_ref(v: Any) -> bool:
    return isinstance(v, dict) and isinstance(v.get("param"), str)


def check_query_model(model: Any, path: str, max_rows: Optional[int] = None) -> None:
    """Syntactic checks of a builder model that need no schema (also used by the definition validator)."""
    m = model
    if not isinstance(m, dict):
        raise _invalid("the model must be an object", path)
    frm = m.get("from")
    if not isinstance(frm, dict) or not isinstance(frm.get("table"), str) or not frm["table"]:
        raise _invalid("from.table is required", f"{path}.from")
    for i, j in enumerate(m.get("joins") or []):
        p = f"{path}.joins[{i}]"
        if not isinstance(j, dict) or not isinstance(j.get("table"), str) or not j["table"]:
            raise _invalid("a join needs a table", p)
        if not isinstance(j.get("alias"), str) or not j["alias"]:
            raise _invalid("a join needs an alias", p)
        if j.get("type") not in ("inner", "left"):
            raise _invalid("a join is inner or left", p)
        on = j.get("on")
        if not isinstance(on, list) or len(on) == 0:
            raise _invalid("a join needs at least one on condition", p)
        for o in on:
            if not isinstance(o, dict) or not isinstance(o.get("left"), str) or not isinstance(o.get("right"), str):
                raise _invalid("on needs left and right columns", p)
    columns = m.get("columns")
    if not isinstance(columns, list) or len(columns) == 0:
        raise _invalid("at least one column is required", f"{path}.columns")
    names = set()
    for i, c in enumerate(columns):
        p = f"{path}.columns[{i}]"
        if not isinstance(c, dict) or not isinstance(c.get("column"), str) or not c["column"]:
            raise _invalid("column is required", p)
        if c.get("aggregate") and c["aggregate"] not in _AGGREGATES:
            raise _invalid(f'unknown aggregate "{c["aggregate"]}"', p)
        if c.get("bucket") and c["bucket"] not in BUCKETS:
            raise _invalid(f'unknown bucket "{c["bucket"]}"', p)
        if c.get("bucket") and c.get("aggregate"):
            raise _invalid("a column is bucketed or aggregated, not both", p)
        if c["column"] == "*" and c.get("aggregate") != "count":
            raise _invalid('"*" is only allowed with the count aggregate', p)
        if "as" in c and (not isinstance(c["as"], str) or not _OUTPUT_NAME.fullmatch(c["as"])):
            raise _invalid("invalid output name", p)
        name = output_name(c)
        if name in names:
            raise _invalid(f'duplicate output name "{name}"', p)
        names.add(name)
    for i, w in enumerate(m.get("where") or []):
        p = f"{path}.where[{i}]"
        if not isinstance(w, dict) or not isinstance(w.get("column"), str) or not w["column"]:
            raise _invalid("column is required", p)
        if w.get("op") not in QUERY_OPS:
            raise _invalid(f'unknown operator "{js_str(w.get("op")) if "op" in w else "undefined"}"', p)
        _check_condition_value(w, p)
    for i, o in enumerate(m.get("orderBy") or []):
        if not isinstance(o, dict) or not isinstance(o.get("column"), str) or not o["column"]:
            raise _invalid("column is required", f"{path}.orderBy[{i}]")
    if "limit" in m:
        lim = m["limit"]
        if not is_integer(lim) or lim < 1:
            raise _invalid("limit must be a positive integer", f"{path}.limit")
        if max_rows is not None and lim > max_rows:
            raise _invalid(f"limit is above the maximum of {max_rows} rows", f"{path}.limit")


def _check_condition_value(w: Dict[str, Any], p: str) -> None:
    v = w.get("value", _UNSET)
    op = w["op"]
    if op in ("isNull", "isNotNull"):
        return
    if op == "between":
        if not isinstance(v, list) or len(v) != 2:
            raise _invalid("between needs [low, high]", p)
        return
    if op == "inRange":
        if not _is_param_ref(v):
            raise _invalid("inRange needs { param } of a dateRange parameter", p)
        return
    if op in ("in", "notIn"):
        if not isinstance(v, list) and not _is_param_ref(v):
            raise _invalid(f"{op} needs an array or {{ param }}", p)
        return
    if v is _UNSET:
        raise _invalid("a value is required", p)
    if isinstance(v, list):
        raise _invalid(f"{op} takes one value", p)
    if not _is_param_ref(v) and v is not None and isinstance(v, dict):
        raise _invalid("the value must be a literal or { param }", p)
    if op in ("contains", "startsWith", "endsWith") and not _is_param_ref(v) and not isinstance(v, str):
        raise _invalid(f"{op} needs a text value", p)


def referenced_params(model: Dict[str, Any]) -> List[str]:
    """The report parameter names a builder model refers to (``range.from`` -> ``range``)."""
    out: Dict[str, None] = {}

    def add(v: Any) -> None:
        if _is_param_ref(v):
            out[v["param"].split(".")[0]] = None

    for w in model.get("where") or []:
        value = w.get("value")
        if isinstance(value, list):
            for x in value:
                add(x)
        else:
            add(value)
    return list(out)
