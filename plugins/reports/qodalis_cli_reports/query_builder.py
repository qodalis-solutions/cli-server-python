"""The visual query builder's compiler (contract section 4): a ``ReportQueryModel`` (a dict) to SQL text and named
parameters (``@p0``, ``@p1``, ...) for postgres, mssql, mysql and sqlite. Identifiers are checked against the source's
schema and quoted per dialect; values are always bound parameters. The text is fixed by the shared vectors."""

from __future__ import annotations

import re
from typing import Any, Dict, List, Optional

from .jsutil import is_integer, js_str
from .model import BUCKETS, DIALECTS, QUERY_OPS, ReportError

_AGGREGATES = ("count", "countDistinct", "sum", "avg", "min", "max")
_OUTPUT_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_ ]{0,63}", re.ASCII)
_TIMESTAMPTZ = re.compile(r"timestamptz|with time zone", re.IGNORECASE)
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


def quote_identifier(dialect: str, name: str) -> str:
    if dialect == "mssql":
        return "[" + name.replace("]", "]]") + "]"
    if dialect == "mysql":
        return "`" + name.replace("`", "``") + "`"
    return '"' + name.replace('"', '""') + '"'


def is_timestamptz(column_type: Optional[str]) -> bool:
    """``timestamp with time zone`` / ``timestamptz`` (also with a precision, ``timestamp(3) with time zone``)."""
    return bool(column_type) and bool(_TIMESTAMPTZ.search(column_type))


def bucket_sql(dialect: str, bucket: str, col: str, column_type: Optional[str] = None) -> str:
    """The SQL that truncates ``col`` to the start of its bucket (UTC, weeks start on Monday)."""
    if dialect == "postgres":
        # timestamptz is truncated in UTC whatever the session time zone is (the three-argument form, Postgres 12+)
        return f"date_trunc('{bucket}', {col}, 'UTC')" if is_timestamptz(column_type) else f"date_trunc('{bucket}', {col})"
    if dialect == "mssql":
        if bucket == "week":
            return f"DATEADD(day, -((DATEDIFF(day, 0, {col})) % 7), CAST({col} AS date))"
        return f"DATEADD({bucket}, DATEDIFF({bucket}, 0, {col}), 0)"
    if dialect == "mysql":
        if bucket == "hour":
            return f"DATE_FORMAT({col}, '%Y-%m-%d %H:00:00')"
        if bucket == "day":
            return f"DATE({col})"
        if bucket == "week":
            return f"DATE_SUB(DATE({col}), INTERVAL WEEKDAY({col}) DAY)"
        if bucket == "month":
            return f"DATE_FORMAT({col}, '%Y-%m-01')"
        if bucket == "quarter":
            return f"DATE_ADD(MAKEDATE(YEAR({col}), 1), INTERVAL (QUARTER({col}) - 1) QUARTER)"
        return f"DATE_FORMAT({col}, '%Y-01-01')"
    if bucket == "hour":
        return f"strftime('%Y-%m-%d %H:00:00', {col})"
    if bucket == "day":
        return f"date({col})"
    if bucket == "week":
        return f"date({col}, '-6 days', 'weekday 1')"
    if bucket == "month":
        return f"strftime('%Y-%m-01', {col})"
    if bucket == "quarter":
        return f"strftime('%Y-', {col}) || substr('01040710', (CAST(strftime('%m', {col}) AS INTEGER) - 1) / 3 * 2 + 1, 2) || '-01'"
    return f"strftime('%Y-01-01', {col})"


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


def _param_value(ref: str, values: Dict[str, Any], lenient: bool) -> Any:
    parts = ref.split(".")[:2]
    name = parts[0]
    sub = parts[1] if len(parts) > 1 else None
    if name not in values:
        if lenient:
            return None
        raise ReportError.of("invalid_parameter", f'the parameter "{name}" has no value', {"parameter": name})
    v = values[name]
    if sub is None:
        return v
    if isinstance(v, dict) and sub in v:
        return v[sub]
    raise ReportError.of("invalid_parameter", f'the parameter "{ref}" has no value', {"parameter": name})


def compile_query(
    model: Dict[str, Any],
    dialect: str,
    schema: Dict[str, Any],
    param_values: Optional[Dict[str, Any]] = None,
    *,
    max_rows: Optional[int] = None,
    lenient: bool = False,
) -> Dict[str, Any]:
    """Compiles ``model`` for ``dialect``; identifiers must exist in ``schema`` (``{ tables: [{ schema?, name, columns: [{ name, type? }] }] }``);
    ``param_values`` are the resolved report parameters. ``max_rows``: a ``limit`` above it is ``invalid_definition``;
    ``lenient``: a ``{ param }`` without a value binds null instead of failing (the Console's "Show SQL").
    Returns ``{ "sql": ..., "parameters": { "p0": ... } }``."""
    values = param_values or {}
    if dialect not in DIALECTS:
        raise _invalid(f'unknown dialect "{js_str(dialect)}"', "dialect")
    check_query_model(model, "model", max_rows)

    def q(name: str) -> str:
        return quote_identifier(dialect, name)

    parameters: Dict[str, Any] = {}

    def bind(value: Any) -> str:
        name = f"p{len(parameters)}"
        parameters[name] = value
        return f"@{name}"

    tables: Dict[str, Dict[str, Optional[str]]] = {}

    def table_sql(t: Dict[str, Any], path: str) -> str:
        found = next((s for s in schema["tables"] if s["name"] == t["table"] and (t.get("schema") is None or s.get("schema") == t.get("schema"))), None)
        if found is None:
            qualified_name = (t["schema"] + "." if t.get("schema") else "") + t["table"]
            raise ReportError.of("unknown_column", f'unknown table "{qualified_name}"', {"column": t["table"], "path": path})
        alias = t.get("alias") or t["table"]
        if alias in tables:
            raise _invalid(f'duplicate table alias "{alias}"', path)
        tables[alias] = {c["name"]: c.get("type") for c in found["columns"]}
        qualified = f"{q(t['schema'])}.{q(t['table'])}" if t.get("schema") else q(t["table"])
        return f"{qualified} AS {q(t['alias'])}" if t.get("alias") and t["alias"] != t["table"] else qualified

    from_sql = table_sql(model["from"], "model.from")
    from_alias = model["from"].get("alias") or model["from"]["table"]
    join_sql = [(j, table_sql(j, f"model.joins[{i}]")) for i, j in enumerate(model.get("joins") or [])]

    def split(column: str):
        dot = column.find(".")
        return (from_alias, column) if dot < 0 else (column[:dot], column[dot + 1:])

    def ref(column: str) -> str:
        alias, name = split(column)
        t = tables.get(alias)
        if t is None or name not in t:
            raise ReportError.of("unknown_column", f'unknown column "{column}"', {"column": column})
        return f"{q(alias)}.{q(name)}"

    def type_of(column: str) -> Optional[str]:
        alias, name = split(column)
        t = tables.get(alias)
        return t.get(name) if t is not None else None

    joins = [
        f"{'INNER' if j['type'] == 'inner' else 'LEFT'} JOIN {sql} ON " + " AND ".join(f"{ref(o['left'])} = {ref(o['right'])}" for o in j["on"])
        for j, sql in join_sql
    ]

    select: List[str] = []
    group: List[str] = []
    outputs = set()
    aggregated = False
    for c in model["columns"]:
        out = output_name(c)
        outputs.add(out)
        if c.get("aggregate"):
            aggregated = True
            target = "*" if c["column"] == "*" else ref(c["column"])
            expr = f"COUNT(DISTINCT {target})" if c["aggregate"] == "countDistinct" else f"{c['aggregate'].upper()}({target})"
        else:
            expr = bucket_sql(dialect, c["bucket"], ref(c["column"]), type_of(c["column"])) if c.get("bucket") else ref(c["column"])
            group.append(expr)
        select.append(f"{expr} AS {q(out)}")

    where: List[str] = []

    def operand(v: Any) -> str:
        return bind(_param_value(v["param"], values, lenient)) if _is_param_ref(v) else bind(v)

    def escape_like(s: str) -> str:
        out = s.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        if dialect == "mssql":
            out = out.replace("[", "\\[")
        return out

    like_escape = "ESCAPE '\\\\'" if dialect == "mysql" else "ESCAPE '\\'"
    for w in model.get("where") or []:
        col = ref(w["column"])
        v = w.get("value")
        op = w["op"]
        if op == "isNull":
            where.append(f"{col} IS NULL")
        elif op == "isNotNull":
            where.append(f"{col} IS NOT NULL")
        elif op in ("=", "!="):
            if "value" in w and v is None:
                where.append(f"{col} IS {'' if op == '=' else 'NOT '}NULL")
            else:
                where.append(f"{col} {'=' if op == '=' else '<>'} {operand(v)}")
        elif op in ("<", "<=", ">", ">="):
            where.append(f"{col} {op} {operand(v)}")
        elif op in ("in", "notIn"):
            lst = _param_value(v["param"], values, lenient) if _is_param_ref(v) else v
            items = lst if isinstance(lst, list) else ([] if lst is None else [lst])
            if not items:
                where.append("1 = 0" if op == "in" else "1 = 1")
            else:
                where.append(f"{col} {'IN' if op == 'in' else 'NOT IN'} ({', '.join(bind(i) for i in items)})")
        elif op in ("contains", "startsWith", "endsWith"):
            raw = _param_value(v["param"], values, lenient) if _is_param_ref(v) else v
            text = escape_like("" if raw is None else js_str(raw))
            pattern = f"%{text}%" if op == "contains" else f"{text}%" if op == "startsWith" else f"%{text}"
            p = bind(pattern)
            where.append(f"{col} ILIKE {p} {like_escape}" if dialect == "postgres" else f"LOWER({col}) LIKE LOWER({p}) {like_escape}")
        elif op == "between":
            a = operand(v[0])
            b = operand(v[1])
            where.append(f"{col} BETWEEN {a} AND {b}")
        else:  # inRange
            rng = _param_value(v["param"], values, lenient)
            r = rng if isinstance(rng, dict) else {}
            a = bind(r.get("from"))
            b = bind(r.get("to"))
            where.append(f"{col} >= {a} AND {col} < {b}")

    order: List[str] = []
    for o in model.get("orderBy") or []:
        target = q(o["column"]) if o["column"] in outputs else ref(o["column"])
        order.append(f"{target}{' DESC' if o.get('desc') else ''}")

    limit = model.get("limit")
    top = f"TOP ({js_str(limit)}) " if dialect == "mssql" and limit is not None else ""
    sql = f"SELECT {top}{', '.join(select)} FROM {from_sql}"
    if joins:
        sql += " " + " ".join(joins)
    if where:
        sql += " WHERE " + " AND ".join(where)
    if aggregated and group:
        sql += " GROUP BY " + ", ".join(group)
    if order:
        sql += " ORDER BY " + ", ".join(order)
    if dialect != "mssql" and limit is not None:
        sql += f" LIMIT {js_str(limit)}"
    return {"sql": sql, "parameters": parameters}
