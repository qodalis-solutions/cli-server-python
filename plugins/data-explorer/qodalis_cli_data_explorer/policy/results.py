"""Results: allowed objects, masking and dropping columns, listings, schemas and the name case of a failed query."""

from __future__ import annotations

import datetime
import re
from dataclasses import replace
from typing import Any, Callable, Sequence

from qodalis_cli_server_abstractions.data_explorer_js import JS_WS_CLASS, js_trim, js_trim_start

from .jsjson import JsonError, js_keys, parse_json, stringify
from .limits import language_of
from .patterns import PatternSet, column_patterns, compile_patterns, is_object_allowed, rule_columns
from .sql_lexer import SQL_READINGS, tokenize_sql


def object_allowed(obj: Any, options: Any) -> bool:
    """Whether an object of the source may be shown: no ``allowed_objects`` allows all; otherwise the name the database
    opens it by must be allowed by :func:`is_object_allowed`, the rule queries are checked by.  A bare name (no dot) with a
    namespace is also allowed when ``<namespace>.<label>`` is: it is reachable as that.  Give the object from the
    provider's own listing, never one built from what a client sent.  ``options`` is a source's options or a dict with
    ``allowed_objects`` and ``language``."""
    if isinstance(options, dict):
        patterns = options.get("allowed_objects")
        language = options.get("language")
    else:
        patterns = getattr(options, "allowed_objects", None)
        language = getattr(options, "language", None)
    if not patterns:
        return True
    name = obj.name if hasattr(obj, "name") else obj["name"]
    namespace = getattr(obj, "namespace", None) if hasattr(obj, "name") else obj.get("namespace")
    label = getattr(obj, "label", None) if hasattr(obj, "name") else obj.get("label")
    if is_object_allowed(name, patterns, language):
        return True
    return bool(namespace) and "." not in name and is_object_allowed(f"{namespace}.{label}", patterns, language)


# ── Results ──────────────────────────────────────────────────────────

MASK = "***"

#: How many enclosing keys a key's dotted path is matched against (the whole path is matched as well).
_MAX_PATH_SUFFIX_PARTS = 16


def path_hit(patterns: PatternSet, path: Sequence[str]) -> bool:
    """Whether a key at ``path`` (the keys from the root to it, the key last) is covered by the patterns: by the key alone
    (``email``), by a dotted path that ends with it (``contact.email``, ``*.email``, ``contact.*``) or by the last part of
    a key that is itself a dotted name (a flattened ``contact.email`` of Elasticsearch's ``fields``).  The whole path
    counts too, so a pattern spelled from the root works."""
    if not patterns.size:
        return False
    key = path[-1]
    if patterns.matches(key):
        return True
    dot = key.rfind(".")
    if dot >= 0 and patterns.matches(key[dot + 1:]):
        return True
    suffix = key
    n = 0
    for k in range(len(path) - 2, -1, -1):
        suffix = f"{path[k]}.{suffix}"
        if n < _MAX_PATH_SUFFIX_PARTS and patterns.matches(suffix):
            return True
        n += 1
    return len(path) - 1 > _MAX_PATH_SUFFIX_PARTS and patterns.matches(suffix)


def _mask_value(value: Any, mask: PatternSet, drop: PatternSet, path: list[str]) -> Any:
    if isinstance(value, str):
        return _mask_json_set(value, mask, drop, path)
    if isinstance(value, list):
        return [_mask_value(v, mask, drop, path) for v in value]
    if not isinstance(value, dict):
        return value
    out: dict[str, Any] = {}
    for key, v in value.items():
        path.append(key)
        try:
            if not path_hit(drop, path):
                out[key] = (v if v is None else MASK) if path_hit(mask, path) else _mask_value(v, mask, drop, path)
        finally:
            path.pop()
    return out


def mask_object(value: Any, mask: Sequence[str], drop: Sequence[str], path: Sequence[str] = ()) -> Any:
    """The value with the keys that match ``mask`` replaced by :data:`MASK` and the ones that match ``drop`` removed, at any
    depth.  A key matches by its own name, by a dotted path from any ancestor (``contact.email``, ``*.email``,
    ``contact.*``, see :func:`path_hit`) or by its whole path.  ``path`` is the keys above ``value`` (none for a row)."""
    return _mask_value(value, compile_patterns(mask), compile_patterns(drop), list(path))


def _mask_json_set(text: str, mask: PatternSet, drop: PatternSet, path: list[str]) -> str:
    start = js_trim_start(text)[:1]
    if start != "{" and start != "[":
        return text
    try:
        parsed = parse_json(text)
    except JsonError:
        return text
    if not isinstance(parsed, (dict, list)):
        return text
    masked = stringify(_mask_value(parsed, mask, drop, path))
    return text if masked == stringify(parsed) else masked


def mask_json_text(text: str, mask: Sequence[str], drop: Sequence[str]) -> str:
    """A string holding a JSON object or array (a JSON column, an Elasticsearch answer) masked like a document and written
    back compact; kept as written when nothing changed or it is not JSON."""
    return _mask_json_set(text, compile_patterns(mask), compile_patterns(drop), [])


def _document_path_hit(patterns: PatternSet, name: str) -> bool:
    """Documents (Mongo, Elasticsearch, JSON): the field ``name`` (a dotted path such as ``address.city.zip``) is meant by a rule when the
    rule matches the path or any parent of it: for each prefix of the path (``address``, ``address.city``, ``address.city.zip``)
    :func:`path_hit` says whether the rule hits it (the last key, or the path suffix of any length: ``b.c`` hits ``a.b.c`` and
    ``x.a.b.c``).  So masking or dropping a parent field covers every sub-field, as the rows do (the whole value of the parent is masked)."""
    if not patterns.size:
        return False
    if "." not in name:
        return path_hit(patterns, [name])
    path = name.split(".")
    return any(path_hit(patterns, path[:k]) for k in range(1, len(path) + 1))


def column_hit(options: Any, patterns: PatternSet, name: str) -> bool:
    """Whether a column or field called ``name`` is covered by ``patterns``: the one rule rows are masked and dropped by,
    and describe, browse (``fields``, sort), relations and ``column_types`` decide by.  SQL: by the name or the last part of a
    dotted pattern (``salary``, ``emp.salary``, ``*.salary``); documents: a dotted name is a path, hit when the rule hits it or
    any parent of it (:func:`_document_path_hit`)."""
    if language_of(options) == "sql":
        return patterns.matches_column_name(name)
    return _document_path_hit(patterns, name)


def apply_column_policy(result: Any, options: Any) -> Any:
    """Mask and drop columns (``mask_columns``, ``drop_columns``) in a result, in place; returns it.  A SQL result says which
    column a value is in, not which table it came from, so a dotted pattern works by its last part there (``users.ssn``
    and ``*.ssn`` match a column called ``ssn``); in documents (Mongo, Elasticsearch, JSON columns) a dotted pattern is a
    path (``contact.email`` is masked by ``email``, ``contact.email``, ``*.email`` and ``contact.*``)."""
    patterns = column_patterns(options)
    mask, drop = patterns.mask, patterns.drop
    if not mask.size and not drop.size:
        return result

    def column(patterns_: PatternSet, name: str) -> bool:
        return column_hit(options, patterns_, name)

    if result.columns:
        names = result.columns
        keep = [not column(drop, c) for c in names]
        masked = [column(mask, c) for c in names]
        result.columns = [c for i, c in enumerate(names) if keep[i]]
        rows = []
        for row in result.rows:
            if isinstance(row, list):
                cells = [
                    MASK if (i < len(masked) and masked[i] and v is not None) else _mask_value(v, mask, drop, [names[i] if i < len(names) else ""])
                    for i, v in enumerate(row)
                ]
                rows.append([v for i, v in enumerate(cells) if i < len(keep) and keep[i]])
            else:
                rows.append(_mask_row(row, mask, drop, column))
        result.rows = rows
    else:
        result.rows = [_mask_row(row, mask, drop, column) for row in result.rows]
    return result


def _mask_row(row: Any, mask: PatternSet, drop: PatternSet, column: Callable[[PatternSet, str], bool]) -> Any:
    """A row that is an object: its keys are the top level (columns of a SQL row, fields of a document)."""
    if not isinstance(row, dict) or isinstance(row, (datetime.date, datetime.time)):
        return _mask_value(row, mask, drop, [])
    out: dict[str, Any] = {}
    for key, v in row.items():
        if column(drop, key):
            continue
        out[key] = (v if v is None else MASK) if column(mask, key) else _mask_value(v, mask, drop, [key])
    return out


# PostgreSQL: 'relation "users" does not exist', 'column "countrycode" does not exist', 'column u.countrycode does not exist'
_NOT_SPACE_DOT = '[^"' + JS_WS_CLASS[1:-1] + ".]"
MISSING_NAME_RE = re.compile(
    r"\b(relation|column) (?:\"?" + _NOT_SPACE_DOT + r"+\"?\.)?\"?(" + _NOT_SPACE_DOT + r"+)\"? does not exist", re.ASCII
)
# MySQL (table names are case-sensitive on Linux): "Table 'shop.users' doesn't exist"
MYSQL_MISSING_TABLE_RE = re.compile(r"\bTable '(?:[^'.]+\.)?([^'.]+)' doesn't exist", re.ASCII)
# SQL Server with a case-sensitive collation: "Invalid object name 'users'.", "Invalid column name 'countrycode'."
MSSQL_MISSING_NAME_RE = re.compile(r"\bInvalid (object|column) name '(?:[^'.]+\.)*([^'.]+)'", re.ASCII)


def missing_name_in(error: str) -> tuple[bool, str] | None:
    """The table (``True``) or column an error says does not exist, as the database reports it: ``(is_table, name)``."""
    m = MISSING_NAME_RE.search(error)
    if m:
        return m.group(1) == "relation", m.group(2)
    m = MYSQL_MISSING_TABLE_RE.search(error)
    if m:
        return True, m.group(1)
    m = MSSQL_MISSING_NAME_RE.search(error)
    if m:
        return m.group(1) == "object", m.group(2)
    return None


def case_match(missing: tuple[bool, str], schema: Any) -> str | None:
    """The name of ``schema`` that differs from the missing one only in case; ``None`` for none, the same name, or several."""
    is_table, name = missing
    lower = name.lower()
    if is_table:
        names = [t.name.rsplit(".", 1)[-1] for t in schema.tables]
    else:
        names = [c.name for t in schema.tables for c in t.columns]
    matches = list(dict.fromkeys(n for n in names if n.lower() == lower))
    return matches[0] if len(matches) == 1 and matches[0] != name else None


def name_case_hint(error: str, schema: Any) -> str | None:
    """For an error saying a table or column does not exist (PostgreSQL folds unquoted names to lower case): the hint naming
    the same name with its capitals, from ``schema`` as the source shows it (:func:`filter_schema`), so a hidden table or
    dropped column is never named.  ``None`` when nothing matches."""
    missing = missing_name_in(error) if schema is not None else None
    match = case_match(missing, schema) if missing else None
    return None if match is None else f'Names with capital letters need double quotes: "{match}"'


def quote_name_ansi(name: str) -> str:
    """ANSI quoting of a name: ``"Users"`` (the default of ``IDataExplorerProvider.quote_name``)."""
    return '"' + name.replace('"', '""') + '"'


#: The same function under the name the Node reference gives it.
ansi_quote_name = quote_name_ansi


def fix_name_case(
    query: str,
    error: str,
    schema: Any,
    quote: Callable[[str], str] = quote_name_ansi,
) -> str | None:
    """The query with the name an error says does not exist written as ``schema`` spells it and quoted by ``quote``, so
    ``select * from Users`` runs as ``select * from "Users"``; ``None`` when the error names no such table or column.  Only
    an unquoted name outside strings and comments under every dialect's reading (:data:`SQL_READINGS`) is changed, never a
    function name (``count(``)."""
    missing = missing_name_in(error) if schema is not None else None
    match = case_match(missing, schema) if missing else None
    if missing is None or match is None:
        return None
    lower = missing[1].lower()
    starts: set[int] | None = None
    for reading in SQL_READINGS:
        tokens = tokenize_sql(query, reading)
        here = {
            t.start
            for i, t in enumerate(tokens)
            if t.kind == "word"
            and t.raw.lower() == lower
            and not (i + 1 < len(tokens) and tokens[i + 1].kind == "punct" and tokens[i + 1].value == "(")
        }
        starts = here if starts is None else {s for s in starts if s in here}
    if not starts:
        return None
    quoted = quote(match)
    fixed = query
    for start in sorted(starts, reverse=True):
        fixed = fixed[:start] + quoted + fixed[start + len(missing[1]):]
    return fixed


def schema_table_object(table: Any) -> dict[str, Any]:
    """A schema table as the object the policy matches ``allowed_objects`` against."""
    namespace = getattr(table, "namespace", None)
    label = table.name.rsplit(".", 1)[-1] if namespace else table.name
    return {"name": table.name, "namespace": namespace, "label": label, "type": table.type}


def _dropped_column(drop: PatternSet, table: str, column: str) -> bool:
    """Whether a column is dropped: by its name, or by ``table.column`` (a pattern with a dot, ``users.ssn``, ``*.ssn``)."""
    # The table is known here, so a dotted pattern is read as a path and not by its last part
    return drop.matches(column) or drop.matches(f"{table}.{column}") or drop.matches(f"{table.rsplit('.', 1)[-1]}.{column}")


def filter_schema(schema: Any, options: Any) -> Any:
    """The schema as the source shows it: allowed tables only, without dropped columns."""
    drop = compile_patterns(rule_columns(options)[1])
    allowed = {"allowed_objects": getattr(options, "allowed_objects", None), "language": getattr(options, "language", None)}
    tables = []
    for t in schema.tables:
        if not object_allowed(schema_table_object(t), allowed):
            continue
        if drop.size:
            t = replace(t, columns=[c for c in t.columns if not _dropped_column(drop, t.name, c.name)])
        tables.append(t)
    return replace(schema, tables=tables)


_SHOW_COLLECTIONS = re.compile("show" + JS_WS_CLASS + "+collections", re.IGNORECASE | re.ASCII)


def filter_listing(result: Any, options: Any, query: str) -> Any:
    """``show collections`` (MongoDB) lists only the allowed collections."""
    allowed = getattr(options, "allowed_objects", None)
    language = language_of(options)
    if not allowed or language not in ("shell", "json") or not _SHOW_COLLECTIONS.match(js_trim(query)):
        return result
    result.rows = [
        r for r in result.rows if isinstance(r, dict) and isinstance(r.get("name"), str) and is_object_allowed(r["name"], allowed, language)
    ]
    result.row_count = len(result.rows)
    return result
