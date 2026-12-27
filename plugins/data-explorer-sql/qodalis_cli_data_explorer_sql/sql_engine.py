"""The SQLite work of the data explorer provider: every operation opens the database file, runs on it with the standard
``sqlite3`` module and closes it again.  It is blocking code, so the provider runs it in a thread (``sql_runner.py``)
and stops it with ``Connection.interrupt()``.  Requests carry statements the provider has already bound."""

from __future__ import annotations

import os
import re
import sqlite3
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Optional

#: Rows handed over per chunk of an export.
EXPORT_CHUNK_ROWS = 500

#: Rows read per ``fetchmany`` call.
FETCH_ROWS = 500

#: An object whose row count is read for ``describe`` is skipped when it holds more rows than this.
DESCRIBE_COUNT_LIMIT = 1_000_000


class Cancelled(Exception):
    """The request was cancelled (its connection was interrupted or the receiver of an export went away)."""


@dataclass
class EngineStatement:
    """A statement the provider prepared: text and the values it binds."""

    text: str
    params: dict[str, Any] = field(default_factory=dict)


@dataclass
class EngineTarget:
    """What a request needs about the database."""

    filename: str
    #: The source only reads: the connection is opened read-only (when the file exists) and ``query_only`` is on.
    read_only: bool


class Handle:
    """What the caller needs to stop a running request: it holds the request's connection and the call that waits for the
    receiver of an export.  :meth:`cancel` is safe to call from any thread, at any time."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._conn: Optional[sqlite3.Connection] = None
        self._pending: Any = None
        self.cancelled = False
        #: What the request opened (set by :func:`open_database`): the file and whether the connection only reads.
        self.filename = ":memory:"
        self.read_only = True

    def attach(self, conn: sqlite3.Connection) -> None:
        with self._lock:
            self._conn = conn
            if self.cancelled:
                conn.interrupt()

    def detach(self) -> None:
        with self._lock:
            self._conn = None

    def wait_for(self, future: Any) -> Any:
        """Waits for a ``concurrent.futures`` future (the receiver of an export); a cancel stops the wait."""
        with self._lock:
            if self.cancelled:
                future.cancel()
                raise Cancelled()
            self._pending = future
        try:
            return future.result()
        except Exception as err:  # noqa: BLE001 - concurrent.futures.CancelledError and the receiver's own errors
            if self.cancelled:
                raise Cancelled() from err
            raise
        finally:
            with self._lock:
                self._pending = None

    def cancel(self) -> None:
        with self._lock:
            self.cancelled = True
            if self._conn is not None:
                try:
                    self._conn.interrupt()
                except sqlite3.Error:
                    pass
            if self._pending is not None:
                self._pending.cancel()


def quote_ident(name: str) -> str:
    """Quotes an identifier for SQLite: double quotes, an embedded double quote doubled.  Every name goes through it."""
    return '"' + str(name).replace('"', '""') + '"'


def batch_error(message: str, results: list[Any]) -> Exception:
    """An error that carries the result sets of the statements that completed before it."""
    err = RuntimeError(message)
    err.results = results  # type: ignore[attr-defined]
    return err


def open_database(target: EngineTarget, force_read_only: bool, handle: Handle) -> sqlite3.Connection:
    """Opens the database.  A missing file is created as before (an empty database); only an existing one is opened with
    the read-only flag."""
    read_only = force_read_only or target.read_only
    if read_only and target.filename != ":memory:" and os.path.exists(target.filename):
        conn = sqlite3.connect(Path(os.path.abspath(target.filename)).as_uri() + "?mode=ro", uri=True, check_same_thread=False)
    else:
        conn = sqlite3.connect(target.filename, check_same_thread=False)
    # Explicit transactions only: a write is committed when it ends, a script chooses its own boundaries
    conn.isolation_level = None
    if read_only:
        conn.execute("PRAGMA query_only = ON")
    handle.filename = target.filename
    handle.read_only = read_only
    handle.attach(conn)
    return conn


@dataclass
class EngineSet:
    """A query result set as the engine builds it."""

    columns: list[str]
    rows: list[list[Any]]
    execution_time: int
    column_types: Optional[list[Optional[str]]] = None
    affected_rows: Optional[int] = None
    statement: Optional[str] = None
    truncated: bool = False

    @property
    def row_count(self) -> int:
        return len(self.rows)


def _binding(statement: EngineStatement) -> Any:
    return statement.params if statement.params else ()


def run_statement(conn: sqlite3.Connection, statement: EngineStatement, limit: int, handle: Handle) -> EngineSet:
    """Runs one statement: a reader is read in chunks up to ``limit`` rows, 0 meaning no limit (a table of millions of rows
    is never loaded whole).  Anything else is run and reports the rows it changed."""
    started = time.monotonic()
    seen: list[str] = []
    conn.set_trace_callback(lambda text: seen.append(text) if not seen else None)
    try:
        cursor = conn.execute(statement.text, _binding(statement))
    finally:
        conn.set_trace_callback(None)
    if cursor.description is not None:
        columns = [d[0] for d in cursor.description]
        rows: list[list[Any]] = []
        while True:
            want = FETCH_ROWS if limit <= 0 else min(FETCH_ROWS, limit - len(rows))
            if want <= 0:
                break
            chunk = cursor.fetchmany(want)
            if not chunk:
                break
            rows.extend(list(r) for r in chunk)
            if handle.cancelled:
                raise Cancelled()
        cursor.close()
        return EngineSet(
            columns=columns, rows=rows, execution_time=int((time.monotonic() - started) * 1000),
            column_types=declared_types(conn, handle, seen[0] if seen else "", len(columns)),
        )
    affected = cursor.rowcount
    cursor.close()
    return EngineSet(columns=[], column_types=[], rows=[], execution_time=int((time.monotonic() - started) * 1000), affected_rows=max(int(affected), 0))


_TRAILING = re.compile(r"[\s;]+\Z")


def declared_types(conn: sqlite3.Connection, handle: Handle, expanded: str, count: int) -> Optional[list[Optional[str]]]:
    """The declared type of each result column (lower case; ``None`` where the column is not a plain table column), as
    the Node reference reads it from the prepared statement.  Python's ``sqlite3`` does not expose it, so a temporary view
    over the statement (its parameters already bound into ``expanded``) is asked for its column types and dropped.  A
    read-only source asks on a second read-only connection (a read-only connection cannot create the view); ``None`` for
    all columns when the statement cannot be a view (a ``PRAGMA``, a write with ``RETURNING``) or the database has no file."""
    body = _TRAILING.sub("", expanded or "")
    if not body:
        return None
    probe: Optional[sqlite3.Connection] = None
    owned = False
    try:
        if handle.read_only:
            if handle.filename == ":memory:" or not os.path.exists(handle.filename):
                return None
            probe = sqlite3.connect(Path(os.path.abspath(handle.filename)).as_uri() + "?mode=ro", uri=True, check_same_thread=False)
            owned = True
        else:
            probe = conn
        name = "_qcli_types"
        probe.execute(f"CREATE TEMP VIEW {name} AS {body}")
        try:
            rows = probe.execute("SELECT type FROM pragma_table_xinfo(?) ORDER BY cid", (name,)).fetchall()
        finally:
            probe.execute(f"DROP VIEW temp.{name}")
        types = [(r[0] or "").lower() or None for r in rows]
        return types if len(types) == count else None
    except sqlite3.Error:
        return None
    finally:
        if owned and probe is not None:
            probe.close()


def run_batch(conn: sqlite3.Connection, read_only: bool, statements: list[EngineStatement], limit: int, handle: Handle) -> list[EngineSet]:
    """Runs the statements in order on this connection inside one transaction: rolled back at the end for a read-only
    source, committed for a writable one unless a statement failed."""
    results: list[EngineSet] = []
    conn.execute("BEGIN")
    failed: Optional[Exception] = None
    try:
        for i, statement in enumerate(statements):
            try:
                one = run_statement(conn, statement, limit, handle)
                one.statement = statement.text
                results.append(one)
            except Cancelled:
                raise
            except Exception as err:  # noqa: BLE001
                if handle.cancelled:
                    raise Cancelled() from err
                failed = batch_error(f"Statement {i + 1} failed: {err}", results)
                break
    finally:
        # ROLLBACK can fail when a statement already ended the transaction; the connection closes either way
        try:
            conn.execute("ROLLBACK" if read_only or failed or handle.cancelled else "COMMIT")
        except sqlite3.Error:
            pass
    if failed:
        raise failed
    return results


def export_rows(
    conn: sqlite3.Connection, statement: EngineStatement, limit: int, handle: Handle, emit: Callable[[list[str], list[list[Any]]], None],
) -> int:
    """Streams a query's rows in chunks of :data:`EXPORT_CHUNK_ROWS` to ``emit`` (which returns when the receiver is ready for
    the next one).  Returns the rows read."""
    cursor = conn.execute(statement.text, _binding(statement))
    if cursor.description is None:
        raise RuntimeError("Only a query that returns rows can be exported")
    columns = [d[0] for d in cursor.description]
    total = 0
    while True:
        want = EXPORT_CHUNK_ROWS if limit <= 0 else min(EXPORT_CHUNK_ROWS, limit - total)
        if want <= 0:
            break
        chunk = cursor.fetchmany(want)
        if not chunk:
            break
        total += len(chunk)
        emit(columns, [list(r) for r in chunk])
        if handle.cancelled:
            raise Cancelled()
    cursor.close()
    return total


# ---------------------------------------------------------------------------------------------------------------
# Catalog


@dataclass
class ColumnInfo:
    cid: int
    name: str
    type: str
    notnull: int
    dflt_value: Optional[str]
    pk: int
    hidden: int


def find_object(conn: sqlite3.Connection, name: str) -> tuple[str, Optional[str]]:
    """The catalog row (type, sql) of a table or view, or an error when the database has none of that name (a name is only
    ever bound)."""
    found = conn.execute("SELECT type, sql FROM sqlite_master WHERE name = ? AND type IN ('table', 'view')", (name,)).fetchone()
    if found is None:
        raise RuntimeError(f"Unknown object: {name}")
    return found[0], found[1]


def columns_of(conn: sqlite3.Connection, name: str) -> list[ColumnInfo]:
    rows = conn.execute('SELECT cid, name, type, "notnull", dflt_value, pk, hidden FROM pragma_table_xinfo(?) ORDER BY cid', (name,)).fetchall()
    return [ColumnInfo(r[0], r[1], r[2] or "", r[3], r[4], r[5], r[6]) for r in rows]


def read_schema(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    objects = conn.execute(
        "SELECT name, type FROM sqlite_master WHERE type IN ('table', 'view') AND name NOT LIKE 'sqlite\\_%' ESCAPE '\\' ORDER BY name"
    ).fetchall()
    return [
        {
            "name": name,
            "type": kind,
            "columns": [
                {"name": c.name, "type": c.type or "TEXT", "nullable": c.notnull == 0, "primary_key": c.pk > 0}
                for c in columns_of(conn, name)
                if c.hidden != 1
            ],
        }
        for name, kind in objects
    ]


def _hidden_suffix(hidden: int) -> str:
    """The marker a column's declaration adds to its type."""
    return {1: " (hidden)", 2: " (generated)", 3: " (generated, stored)"}.get(hidden, "")


def describe(conn: sqlite3.Connection, name: str) -> dict[str, Any]:
    kind, sql = find_object(conn, name)
    columns = columns_of(conn, name)
    foreign_keys = [
        {"id": r[0], "seq": r[1], "table": r[2], "from": r[3], "to": r[4]}
        for r in conn.execute('SELECT id, seq, "table", "from", "to" FROM pragma_foreign_key_list(?) ORDER BY id, seq', (name,)).fetchall()
    ]

    # A foreign key written without a target column points at the parent's primary key
    parent_keys: dict[str, list[str]] = {}

    def parent_key(table: str) -> list[str]:
        if table not in parent_keys:
            parent_keys[table] = [r[0] for r in conn.execute("SELECT name FROM pragma_table_info(?) WHERE pk > 0 ORDER BY pk", (table,)).fetchall()]
        return parent_keys[table]

    def referenced_field(fk: dict[str, Any]) -> str:
        if fk["to"] is not None:
            return str(fk["to"])
        keys = parent_key(fk["table"])
        return keys[fk["seq"]] if fk["seq"] < len(keys) else ""

    groups: dict[int, list[dict[str, Any]]] = {}
    for fk in foreign_keys:
        groups.setdefault(fk["id"], []).append(fk)
    references = [
        {"fields": [fk["from"] for fk in group], "object": group[0]["table"], "referenced_fields": [referenced_field(fk) for fk in group]}
        for group in groups.values()
    ]

    index_list = conn.execute('SELECT name, "unique", origin, partial FROM pragma_index_list(?) ORDER BY seq', (name,)).fetchall()
    indexes: list[dict[str, Any]] = []
    for index_name, unique, origin, partial in index_list:
        fields = [r[0] if r[0] is not None else "<expression>" for r in conn.execute("SELECT name FROM pragma_index_info(?) ORDER BY seqno", (index_name,)).fetchall()]
        entry: dict[str, Any] = {"name": index_name, "fields": fields, "unique": unique == 1, "primary": origin == "pk"}
        if partial == 1:
            entry["type"] = "partial"
        indexes.append(entry)
    # A table keyed by an INTEGER PRIMARY KEY has no index for its key: list the key as the table's own
    key_columns = [c.name for c in sorted((c for c in columns if c.pk > 0), key=lambda c: c.pk)]
    if kind == "table" and key_columns and not any(i["primary"] for i in indexes):
        indexes.insert(0, {"name": "PRIMARY KEY", "fields": key_columns, "unique": True, "primary": True})

    foreign_columns = {fk["from"]: {"object": fk["table"], "field": referenced_field(fk)} for fk in foreign_keys}
    unique_columns = {i["fields"][0] for i in indexes if i["unique"] and not i["primary"] and len(i["fields"]) == 1}
    fields_out: list[dict[str, Any]] = []
    for c in columns:
        foreign = foreign_columns.get(c.name)
        key = "primary" if c.pk > 0 else "foreign" if foreign else "unique" if c.name in unique_columns else None
        item: dict[str, Any] = {"name": c.name, "type": c.type + _hidden_suffix(c.hidden), "nullable": c.notnull == 0 and c.pk == 0}
        if key:
            item["key"] = key
        if c.dflt_value is not None:
            item["default"] = c.dflt_value
        if foreign and c.pk == 0:
            item["references"] = foreign
        fields_out.append(item)

    properties: list[dict[str, str]] = []
    if kind == "table":
        # SQLite is counted by rows, so the work is bounded by rows: a table past the limit has no ``rows``
        counted = conn.execute(f"SELECT COUNT(*) AS n FROM (SELECT 1 FROM {quote_ident(name)} LIMIT ?)", (DESCRIBE_COUNT_LIMIT + 1,)).fetchone()[0]
        if counted <= DESCRIBE_COUNT_LIMIT:
            properties.append({"name": "rows", "value": str(counted)})
        try:
            pages, size = conn.execute("SELECT COUNT(*) AS pages, SUM(pgsize) AS size FROM dbstat WHERE name = ?", (name,)).fetchone()
            if pages > 0:
                properties.append({"name": "pages", "value": str(pages)})
                properties.append({"name": "size", "value": f"{size or 0} bytes"})
        except sqlite3.Error:
            # dbstat is not compiled into every SQLite build
            pass
    if sql:
        properties.append({"name": "definition" if kind == "view" else "sql", "value": sql})
    return {"fields": fields_out, "indexes": indexes, "references": references, "properties": properties}


# ---------------------------------------------------------------------------------------------------------------
# Browse, count, explain


def count(conn: sqlite3.Connection, name: str) -> tuple[int, bool]:
    find_object(conn, name)
    row = conn.execute(f"SELECT COUNT(*) AS n FROM {quote_ident(name)}").fetchone()
    return int(row[0]), False


def browse(
    conn: sqlite3.Connection, name: str, fields: Optional[list[str]], page: int, size: int, sort: Optional[dict[str, Any]],
) -> dict[str, Any]:
    started = time.monotonic()
    kind, _ = find_object(conn, name)
    columns = columns_of(conn, name)
    names = {c.name for c in columns}
    for field_name in fields or []:
        if field_name not in names:
            raise RuntimeError(f"Unknown column: {field_name}")
    if sort and sort["field"] not in names:
        raise RuntimeError(f"Cannot sort by {sort['field']}: not a column of {name}")

    # The key that makes a page stable: the primary key, else the rowid (a table that has one), else the first column
    tie_break = [quote_ident(c.name) for c in sorted((c for c in columns if c.pk > 0), key=lambda c: c.pk)]
    if not tie_break and kind == "table":
        try:
            conn.execute(f"SELECT rowid FROM {quote_ident(name)} LIMIT 0")
            tie_break = ["rowid"]
        except sqlite3.Error:
            # WITHOUT ROWID (its key is the primary key, handled above)
            pass
    order: list[str] = []
    if sort:
        order.append(f"{quote_ident(sort['field'])} {'DESC' if sort.get('descending') else 'ASC'}")
    for part in tie_break:
        if not sort or part != quote_ident(sort["field"]):
            order.append(part)
    if not order and columns:
        order.append(quote_ident(columns[0].name))

    select = ", ".join(quote_ident(f) for f in fields) if fields else "*"
    size = max(1, int(size))
    page = max(1, int(page))
    cursor = conn.execute(
        f"SELECT {select} FROM {quote_ident(name)}{' ORDER BY ' + ', '.join(order) if order else ''} LIMIT ? OFFSET ?",
        (size, (page - 1) * size),
    )
    result_columns = [d[0] for d in cursor.description]
    rows = [list(r) for r in cursor.fetchall()]
    total = count(conn, name)[0]
    declared = {c.name: (c.type.lower() or None) for c in columns}
    return {
        "columns": result_columns,
        "column_types": [declared.get(c) for c in result_columns],
        "rows": rows,
        "row_count": len(rows),
        "truncated": False,
        "page": page,
        "size": size,
        "total": total,
        "execution_time": int((time.monotonic() - started) * 1000),
    }


#: The operations ``EXPLAIN QUERY PLAN`` names at the start of a detail, longest first.
PLAN_OPERATIONS = (
    "CORRELATED SCALAR SUBQUERY", "SCALAR SUBQUERY", "LEFT-MOST SUBQUERY", "MULTI-INDEX OR", "COMPOUND QUERY", "USE TEMP B-TREE",
    "LIST SUBQUERY", "RECURSIVE STEP", "BLOOM FILTER", "MATERIALIZE", "CO-ROUTINE", "UNION ALL", "INTERSECT", "EXCEPT", "SEARCH",
    "UNION", "SCAN", "MERGE", "SETUP", "RIGHT", "LEFT",
)

_NOT_WORD = re.compile(r"[^A-Z0-9_]")


def plan_node(detail: str) -> dict[str, Any]:
    upper = detail.upper()
    for operation in PLAN_OPERATIONS:
        if upper.startswith(operation) and (len(upper) == len(operation) or _NOT_WORD.match(upper[len(operation)])):
            rest = detail[len(operation):].strip()
            node: dict[str, Any] = {"label": detail[: len(operation)], "children": []}
            if rest:
                node["detail"] = rest
            return node
    return {"label": detail, "children": []}


def explain(conn: sqlite3.Connection, statement: EngineStatement) -> dict[str, Any]:
    # Planning only: the statement itself never runs (and this connection cannot write)
    rows = [
        {"id": r[0], "parent": r[1], "notused": r[2], "detail": r[3]}
        for r in conn.execute(f"EXPLAIN QUERY PLAN {statement.text}", _binding(statement)).fetchall()
    ]
    root: dict[str, Any] = {"label": "Query plan", "children": []}
    nodes = {row["id"]: plan_node(str(row["detail"])) for row in rows}
    for row in rows:
        parent = nodes.get(row["parent"], root)
        parent["children"].append(nodes[row["id"]])
    return {"format": "tree", "plan": root, "raw": rows}
