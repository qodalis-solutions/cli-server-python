"""PostgreSQL-backed Data Explorer provider (``asyncpg``).

Reads at most ``max_rows + 1`` rows through a server-side cursor, asks the database to stop a statement after the source's
timeout (``statement_timeout``), and stops a cancelled statement on the database with ``pg_cancel_backend`` from a second
connection.  Names are quoted per part and values are always parameters.
"""

from __future__ import annotations

import asyncio
import datetime
import decimal
import json
import re
import time
import uuid
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable, TypeVar

from ._driver import missing_driver

try:
    import asyncpg
except ImportError:  # the driver is installed with the plugin's dependencies; the module imports without it
    asyncpg = missing_driver("asyncpg", "asyncpg")

from qodalis_cli_server_abstractions import (
    DataExplorerBrowseRequest,
    DataExplorerBrowseResult,
    DataExplorerExecutionContext,
    DataExplorerObject,
    DataExplorerObjectDetails,
    DataExplorerOperationContext,
    DataExplorerPlan,
    DataExplorerProperty,
    DataExplorerAccessRequest,
    DataExplorerAccessResult,
    DataExplorerProviderOptions,
    DataExplorerRelationsRequest,
    DataExplorerRelationsResult,
    DataExplorerResult,
    DataExplorerResultSet,
    DataExplorerSchemaResult,
    IDataExplorerProvider,
    attempt_access,
    bind_named_parameters,
    has_parameters,
)

from .postgres_catalog import (
    ACCESS_GRANTS_SQL,
    ACCESS_IDENTITY_SQL,
    ACCESS_OBJECTS_SQL,
    ACCESS_ROLES_SQL,
    BROWSE_COLUMNS_SQL,
    COLUMNS_SQL,
    CONSTRAINTS_SQL,
    ESTIMATE_SQL,
    INDEXES_SQL,
    PROPERTIES_SQL,
    RELATIONS_COLUMNS_SQL,
    RELATIONS_FOREIGN_KEYS_SQL,
    RELATIONS_KEYS_SQL,
    SCHEMA_SQL,
    CatalogRow,
    access_of,
    describe_parts,
    object_ref_of,
    qualified_name,
    quote_ident,
    relations_of,
    schema_tables_of,
    type_of_kind,
)
from .postgres_plan import plan_tree_of

T = TypeVar("T")

#: Rows handed to an export's receiver at a time.
EXPORT_CHUNK_ROWS = 500

#: A table with at least this many estimated rows is not counted for a browse page: the estimate is its total.
ESTIMATE_FROM_ROWS = 10_000

#: The names of the type OIDs a result commonly has; any other is reported by the driver's name for it, else as ``oid:<n>``.
TYPE_NAMES: dict[int, str] = {
    16: "bool", 17: "bytea", 18: "char", 19: "name", 20: "int8", 21: "int2", 23: "int4", 25: "text", 26: "oid",
    114: "json", 142: "xml", 700: "float4", 701: "float8", 790: "money", 1000: "_bool", 1005: "_int2", 1007: "_int4",
    1009: "_text", 1014: "_bpchar", 1015: "_varchar", 1016: "_int8", 1021: "_float4", 1022: "_float8", 1042: "bpchar",
    1043: "varchar", 1082: "date", 1083: "time", 1114: "timestamp", 1115: "_timestamp", 1182: "_date", 1184: "timestamptz",
    1185: "_timestamptz", 1186: "interval", 1231: "_numeric", 1266: "timetz", 1700: "numeric", 2950: "uuid", 2951: "_uuid",
    3802: "jsonb", 3807: "_jsonb",
}

#: The integer type OIDs, for coercing a parameter that arrived as text.
_INT_OIDS = {20, 21, 23, 26}
_FLOAT_OIDS = {700, 701}


def type_name_of(oid: int | None, driver_name: str | None = None) -> str | None:
    """The database's name for a result column's type: the usual ones by their ``int4``-style names, any other by the name the
    driver read from the catalog (``inet``, ``point``), and ``oid:<n>`` when it has none."""
    if oid is None:
        return None
    return TYPE_NAMES.get(oid) or driver_name or f"oid:{oid}"


class OperationCancelled(Exception):
    """The request's signal was set: the statement was stopped on the database."""


class BatchError(Exception):
    """A statement of a script failed; ``results`` holds the sets of the statements that completed."""

    def __init__(self, message: str, results: list[DataExplorerResultSet]) -> None:
        super().__init__(message)
        self.results = results


@dataclass
class RawSet:
    """The rows one statement answered, before the server's caps and column rules."""

    columns: list[str]
    column_types: list[str | None]
    rows: list[list[Any]]
    affected_rows: int | None = None


@dataclass
class Prepared:
    """A statement with its values bound as ``$1``, ``$2``..."""

    text: str
    values: list[Any] = field(default_factory=list)


def prepare(query: str, parameters: dict[str, Any] | None) -> Prepared:
    """Binds the request's ``@name`` parameters as ``$1``, ``$2``... (a statement without parameters runs as it is; a list
    is the driver's own positional form)."""
    if has_parameters(parameters):
        bound = bind_named_parameters(query, parameters, "dollar")
        return Prepared(text=bound.sql, values=list(bound.values))
    return Prepared(text=query, values=list(parameters) if isinstance(parameters, (list, tuple)) else [])


def is_read_only(options: Any) -> bool:
    """The source reads only unless it says otherwise."""
    return getattr(options, "read_only", True) is not False


def timeout_of(options: Any) -> int | None:
    """The database-side timeout: the source's timeout when it has one."""
    value = getattr(options, "timeout", None)
    return int(value) if isinstance(value, (int, float)) and not isinstance(value, bool) and value > 0 else None


def limit_of(context: Any) -> int | None:
    """Rows to read for a request: one past the cap, so the server can tell the result was cut; ``None`` means no cap."""
    return None if context.max_rows is None else int(context.max_rows) + 1


def _strip_leading(text: str) -> str:
    """The text without its leading whitespace and comments."""
    rest = text
    while True:
        stripped = rest.lstrip()
        if stripped.startswith("--"):
            newline = stripped.find("\n")
            stripped = "" if newline < 0 else stripped[newline + 1:]
        elif stripped.startswith("/*"):
            end = stripped.find("*/")
            stripped = stripped if end < 0 else stripped[end + 2:]
        if stripped == rest:
            return rest
        rest = stripped


def cursorable(text: str, read_only: bool) -> bool:
    """Whether a statement can sit behind a cursor.  A read-only source can only hold queries (a ``WITH`` that changes data
    fails in a read-only transaction anyway); a writable one keeps ``WITH`` and ``SELECT ... INTO`` on the plain path."""
    head = _strip_leading(text).lower()
    words = ("select", "values", "table", "with") if read_only else ("select", "values", "table")
    starts = head.startswith("(") or any(head.startswith(w) and (len(head) == len(w) or not (head[len(w)].isalnum() or head[len(w)] == "_")) for w in words)
    if not starts:
        return False
    if read_only:
        return True
    return re.search(r"\binto\b", text, re.IGNORECASE) is None


def _coerce(value: Any, oid: int) -> Any:
    """A parameter value as the statement's parameter type needs it: a client sends JSON, so numbers, dates and ids may
    arrive as text, and ``asyncpg`` takes only the exact Python type."""
    if value is None or isinstance(value, (list, tuple)):
        return value
    try:
        # an exact number (``parameterTypes``) bound where the statement says text (``@a::text``): its own digits, never a rounded float
        if oid in (25, 1042, 1043, 19) and isinstance(value, (int, decimal.Decimal)) and not isinstance(value, bool):
            return str(value)
        if oid in _INT_OIDS and isinstance(value, (str, float)) and not isinstance(value, bool):
            return int(value)
        if oid in _FLOAT_OIDS and isinstance(value, (str, int)) and not isinstance(value, bool):
            return float(value)
        if oid == 1700 and isinstance(value, (str, int, float)) and not isinstance(value, bool):
            return decimal.Decimal(str(value))
        if oid == 16 and isinstance(value, str):
            return value.strip().lower() in ("true", "t", "1", "yes", "on")
        if oid == 1082 and isinstance(value, str):
            return datetime.date.fromisoformat(value[:10])
        if oid in (1114, 1184) and isinstance(value, str):
            parsed = datetime.datetime.fromisoformat(value.replace("Z", "+00:00"))
            if oid == 1114 and parsed.tzinfo is not None:
                parsed = parsed.astimezone(datetime.timezone.utc).replace(tzinfo=None)
            if oid == 1184 and parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=datetime.timezone.utc)
            return parsed
        if oid == 1083 and isinstance(value, str):
            return datetime.time.fromisoformat(value)
        if oid == 2950 and isinstance(value, str):
            return uuid.UUID(value)
        if oid == 17 and isinstance(value, str):
            return value.encode("utf-8")
    except ValueError:
        return value
    return value


def _array_rows(records: list[Any]) -> list[list[Any]]:
    return [list(r.values()) for r in records]


def _encode_json(value: Any) -> str:
    return value if isinstance(value, str) else json.dumps(value)


def _encode_temporal(value: Any) -> str:
    """A date or timestamp parameter as text (a text codec takes strings: the ISO form of a value the statement was handed)."""
    return value.isoformat() if isinstance(value, (datetime.date, datetime.datetime)) else str(value)


def _decode_date(text: str) -> Any:
    """``date`` as a ``date``; ``infinity`` and ``-infinity`` stay the text (the driver's binary reader turns both into the
    largest and smallest date, which a real ``9999-12-31`` cannot be told from); a date it cannot hold (BC, past 9999) stays text."""
    try:
        return datetime.date.fromisoformat(text)
    except ValueError:
        return text


def _decode_timestamp(text: str) -> Any:
    """``timestamp`` / ``timestamptz`` as a ``datetime`` (``timestamptz`` carries its offset); ``infinity`` stays text."""
    try:
        return datetime.datetime.fromisoformat(text)
    except ValueError:
        return text


async def _init_connection(conn: asyncpg.Connection) -> None:
    """The type conversions of a data explorer connection: JSON values as parsed JSON (the driver's default is text),
    intervals, numerics and ``timetz`` as the database's own text (one representation on every server: a numeric of any
    precision is exact, ``NaN`` and infinities are text, an interval keeps its months), and dates and timestamps read from
    text so that ``infinity`` is the text ``infinity``, not the largest date."""
    for name in ("json", "jsonb"):
        await conn.set_type_codec(name, encoder=_encode_json, decoder=json.loads, schema="pg_catalog")
    for name in ("interval", "numeric", "timetz"):
        await conn.set_type_codec(name, encoder=str, decoder=str, schema="pg_catalog", format="text")
    await conn.set_type_codec("date", encoder=_encode_temporal, decoder=_decode_date, schema="pg_catalog", format="text")
    for name in ("timestamp", "timestamptz"):
        await conn.set_type_codec(name, encoder=_encode_temporal, decoder=_decode_timestamp, schema="pg_catalog", format="text")


class PostgresDataExplorerProvider(IDataExplorerProvider):
    """Executes SQL queries against a PostgreSQL database.

    Browse by page and sort, named parameters.  Cancel is ``database``: a running statement is stopped with
    ``pg_cancel_backend(pid)`` on a second connection.
    """

    capabilities = {"browse": "page", "browse_sort": True, "cancel": "database", "parameters": True}

    def __init__(self, connection_string: str) -> None:
        self._connection_string = connection_string

    def quote_name(self, name: str) -> str:
        """A name quoted for PostgreSQL, for the server's case fixing of names a query wrote without quotes."""
        return quote_ident(name)

    # ── Execute ─────────────────────────────────────────────────────

    async def execute_async(self, context: DataExplorerExecutionContext) -> DataExplorerResult:
        """Execute a SQL query against the PostgreSQL database."""
        start = time.monotonic()
        try:
            statement = prepare(context.query, context.parameters)
            read_only = is_read_only(context.options)
            limit = limit_of(context)
            raw = await self._with_connection(
                context.signal, lambda conn: self._execute_one(conn, statement, context.options, read_only, limit)
            )
            return DataExplorerResult(
                success=True,
                source=context.options.name,
                language=context.options.language,
                default_output_format=context.options.default_output_format,
                execution_time=_elapsed(start),
                columns=raw.columns,
                column_types=raw.column_types,
                rows=raw.rows,
                row_count=len(raw.rows),
                truncated=False,
                error=None,
                affected_rows=raw.affected_rows,
            )
        except Exception as exc:  # noqa: BLE001 - reported in the result, unless the run was cancelled
            if context.signal is not None and context.signal.is_set():
                raise
            failed = DataExplorerResult(
                success=False,
                source=context.options.name,
                language=context.options.language,
                default_output_format=context.options.default_output_format,
                execution_time=_elapsed(start),
                columns=None,
                rows=[],
                row_count=0,
                truncated=False,
                error=str(exc) or type(exc).__name__,
            )
            if getattr(exc, "code", None) == "missing_parameter":
                failed.error_code = "missing_parameter"
            return failed

    async def execute_batch_async(self, context: DataExplorerExecutionContext, statements: list[str]) -> list[DataExplorerResultSet]:
        """Runs the statements on one connection inside one transaction (rolled back for a read-only source, committed
        otherwise); a failing statement raises an error whose ``results`` holds the sets that completed."""
        results: list[DataExplorerResultSet] = []
        try:
            prepared = [prepare(text, context.parameters) for text in statements]
        except Exception as exc:  # noqa: BLE001
            exc.results = results  # type: ignore[attr-defined]
            raise
        read_only = is_read_only(context.options)
        limit = limit_of(context)

        async def work(conn: asyncpg.Connection) -> None:
            async def run() -> None:
                for index, statement in enumerate(prepared):
                    started = time.monotonic()
                    try:
                        cursor = limit is not None and cursorable(statement.text, read_only)
                        raw = await self._run_statement(conn, statement, limit, cursor)
                        results.append(_set_of(raw, started, statements[index]))
                    except asyncio.CancelledError:
                        raise
                    except Exception as exc:  # noqa: BLE001
                        if context.signal is not None and context.signal.is_set():
                            raise
                        raise BatchError(f"Statement {index + 1} failed: {str(exc) or type(exc).__name__}", results) from exc

            timeout = timeout_of(context.options)
            if read_only:
                await self._in_read_only(conn, timeout, run)
            else:
                await self._in_writable(conn, timeout, run)

        await self._with_connection(context.signal, work)
        return results

    async def get_schema_async(self, options: DataExplorerProviderOptions) -> DataExplorerSchemaResult | None:
        """Return every table, view and similar object of every schema the account can use, with its columns."""
        rows = await self._with_connection(None, lambda conn: self._catalog(conn, SCHEMA_SQL))
        return DataExplorerSchemaResult(source=options.name, tables=schema_tables_of(rows))

    # ── Describe, browse, count ─────────────────────────────────────

    async def describe_object_async(self, obj: DataExplorerObject, context: DataExplorerOperationContext) -> DataExplorerObjectDetails:
        ref = object_ref_of(obj.name, obj.namespace)
        names = [ref.schema, ref.table]

        async def work(conn: asyncpg.Connection) -> DataExplorerObjectDetails:
            async def run() -> DataExplorerObjectDetails:
                found = await self._catalog(conn, PROPERTIES_SQL, names)
                if not found:
                    raise ValueError(f"Unknown object: {obj.name}")
                properties = found[0]
                columns = await self._catalog(conn, COLUMNS_SQL, names)
                constraints = await self._catalog(conn, CONSTRAINTS_SQL, names)
                indexes = await self._catalog(conn, INDEXES_SQL, names)
                parts = describe_parts(columns, constraints, indexes, properties)
                return DataExplorerObjectDetails(
                    source=context.options.name,
                    object=obj,
                    fields=parts.fields,
                    indexes=parts.indexes,
                    references=parts.references,
                    properties=[DataExplorerProperty(name="type", value=type_of_kind(properties["kind"])), *parts.properties],
                )

            return await self._in_read_only(conn, timeout_of(context.options), run)

        return await self._with_connection(context.signal, work)  # type: ignore[no-any-return]

    async def list_relations_async(self, request: DataExplorerRelationsRequest, context: DataExplorerOperationContext) -> DataExplorerRelationsResult:
        """The relations: one catalog query for the tables and columns, one for the keys, one for the foreign keys."""
        namespace = [request.namespace]

        async def work(conn: asyncpg.Connection) -> DataExplorerRelationsResult:
            async def run() -> DataExplorerRelationsResult:
                columns = await self._catalog(conn, RELATIONS_COLUMNS_SQL, namespace)
                keys = await self._catalog(conn, RELATIONS_KEYS_SQL, namespace)
                foreign_keys = await self._catalog(conn, RELATIONS_FOREIGN_KEYS_SQL, namespace)
                return relations_of(columns, keys, foreign_keys)

            return await self._in_read_only(conn, timeout_of(context.options), run)

        return await self._with_connection(context.signal, work)  # type: ignore[no-any-return]

    async def describe_access_async(self, request: DataExplorerAccessRequest, context: DataExplorerOperationContext) -> DataExplorerAccessResult:
        """The account: its role attributes and memberships, the effective table privileges (``has_table_privilege``) of every
        table and view the source allows, the database and schema CREATE rights and the ACL entries that apply to it.  Each
        query runs in its own read-only transaction, so one that fails (a restricted catalog) becomes ``unknown`` and a note,
        not a failure."""
        notes: list[str] = []
        timeout = timeout_of(context.options)

        async def work(conn: asyncpg.Connection) -> DataExplorerAccessResult:
            async def read(what: str, text: str) -> list[CatalogRow] | None:
                async def run() -> list[CatalogRow]:
                    return await self._in_read_only(conn, timeout, lambda: self._catalog(conn, text))

                return await attempt_access(notes, what, context.signal, run)

            identity_rows = await read("the account", ACCESS_IDENTITY_SQL)
            roles = await read("the account's roles", ACCESS_ROLES_SQL)
            objects = await read("the object privileges", ACCESS_OBJECTS_SQL)
            grants = await read("the grants", ACCESS_GRANTS_SQL)
            identity = identity_rows[0] if identity_rows else None
            return access_of(identity, roles, objects, grants, notes, request.allowed)

        return await self._with_connection(context.signal, work)  # type: ignore[no-any-return]

    async def browse_object_async(
        self,
        obj: DataExplorerObject,
        request: DataExplorerBrowseRequest,
        fields: list[str] | None,
        context: DataExplorerOperationContext,
    ) -> DataExplorerBrowseResult:
        started = time.monotonic()
        ref = object_ref_of(obj.name, obj.namespace)
        size = max(1, int(request.size or 50))
        page = max(1, int(request.page or 1))
        sort = request.sort

        async def work(conn: asyncpg.Connection) -> DataExplorerBrowseResult:
            async def run() -> DataExplorerBrowseResult:
                columns = await self._catalog(conn, BROWSE_COLUMNS_SQL, [ref.schema, ref.table])
                if not columns:
                    raise ValueError(f"Unknown object: {obj.name}")
                known = {str(c["name"]) for c in columns}
                for name in fields or []:
                    if name not in known:
                        raise ValueError(f"Unknown column: {name}")
                if sort and sort["field"] not in known:
                    raise ValueError(f"Cannot sort by {sort['field']}: not a column of {obj.name}")
                key = [str(c["name"]) for c in sorted((c for c in columns if int(c["pk_position"]) > 0), key=lambda c: int(c["pk_position"]))]
                order: list[str] = []
                if sort:
                    order.append(f"{quote_ident(sort['field'])} {'DESC' if sort.get('descending') else 'ASC'}")
                for name in key:
                    if not sort or name != sort["field"]:
                        order.append(f"{quote_ident(name)} ASC")
                if not order:
                    order.append(f"{quote_ident(str(columns[0]['name']))} ASC")
                select = ", ".join(quote_ident(f) for f in fields) if fields else "*"
                text = f"SELECT {select} FROM {qualified_name(ref)} ORDER BY {', '.join(order)} LIMIT $1 OFFSET $2"
                raw = await self._run_statement(conn, Prepared(text, [size, (page - 1) * size]), None, False)
                total = await self._total_of(conn, ref, obj.name)
                return DataExplorerBrowseResult(
                    columns=raw.columns, rows=raw.rows, row_count=len(raw.rows), truncated=False, execution_time=_elapsed(started),
                    column_types=raw.column_types, page=page, size=size, total=total,
                )

            return await self._in_read_only(conn, timeout_of(context.options), run)

        return await self._with_connection(context.signal, work)  # type: ignore[no-any-return]

    async def count_object_async(self, obj: DataExplorerObject, context: DataExplorerOperationContext) -> tuple[int, bool]:
        ref = object_ref_of(obj.name, obj.namespace)
        timeout = timeout_of(context.options)
        # The count gets half the time, so a table too big to count can still answer with the planner's estimate
        count_timeout = None if timeout is None else max(1, timeout // 2)

        async def work(conn: asyncpg.Connection) -> tuple[int, bool]:
            async def run() -> tuple[int, bool]:
                rows = await self._catalog(conn, ESTIMATE_SQL, [ref.schema, ref.table])
                if not rows:
                    raise ValueError(f"Unknown object: {obj.name}")
                counted = await conn.fetchval(f"SELECT COUNT(*) AS n FROM {qualified_name(ref)}")
                return int(counted), False

            return await self._in_read_only(conn, count_timeout, run)

        try:
            return await self._with_connection(context.signal, work)  # type: ignore[no-any-return]
        except asyncpg.QueryCanceledError:
            if context.signal is not None and context.signal.is_set():
                raise
            estimate = await self._with_connection(context.signal, lambda conn: self._estimate_of(conn, ref))
            if estimate is None:
                raise
            return estimate, True

    # ── Explain ─────────────────────────────────────────────────────

    async def explain_async(self, context: DataExplorerExecutionContext) -> DataExplorerPlan:
        statement = prepare(context.query, context.parameters)

        async def work(conn: asyncpg.Connection) -> Any:
            async def run() -> Any:
                # The plan is only asked for (no ANALYZE), and the statement is never executed; the transaction is read-only anyway
                stmt = await conn.prepare(f"EXPLAIN (FORMAT JSON) {statement.text}")
                values = self._coerced(stmt, statement.values)
                return await stmt.fetchval(*values)

            return await self._in_read_only(conn, timeout_of(context.options), run)

        raw = await self._with_connection(context.signal, work)
        plan = plan_tree_of(raw)
        if plan is not None:
            return DataExplorerPlan(source=context.options.name, format="tree", plan=plan, raw=raw)
        text = raw if isinstance(raw, str) else json.dumps(raw, indent=2, default=str)
        return DataExplorerPlan(source=context.options.name, format="text", text=text, raw=raw)

    # ── Export ──────────────────────────────────────────────────────

    async def export_rows_async(
        self,
        context: DataExplorerExecutionContext,
        on_rows: Callable[[list[str] | None, list[Any]], Awaitable[None]],
    ) -> None:
        """Streams the rows of a query in chunks of 500 through a server-side cursor, one chunk at a time."""
        statement = prepare(context.query, context.parameters)
        read_only = is_read_only(context.options)
        limit = limit_of(context)

        async def work(conn: asyncpg.Connection) -> None:
            async def run() -> None:
                stmt = await conn.prepare(statement.text)
                attributes = stmt.get_attributes()
                if not attributes:
                    raise ValueError("Only a query that returns rows can be exported")
                columns = [a.name for a in attributes]
                values = self._coerced(stmt, statement.values)
                # Every text is read through a portal inside the transaction around it, the ones a cursor cannot wrap
                # (a ``WITH`` that changes data, ``EXPLAIN``) included: no path reads the whole result.
                cursor = await stmt.cursor(*values)
                total = 0
                while True:
                    wanted = EXPORT_CHUNK_ROWS if limit is None else min(EXPORT_CHUNK_ROWS, limit - total)
                    if wanted <= 0:
                        break
                    chunk = _array_rows(await cursor.fetch(wanted))
                    if chunk:
                        await on_rows(columns, chunk)
                    total += len(chunk)
                    if len(chunk) < wanted or (context.signal is not None and context.signal.is_set()):
                        break

            timeout = timeout_of(context.options)
            if read_only:
                await self._in_read_only(conn, timeout, run)
            else:
                await self._in_writable(conn, timeout, run)

        await self._with_connection(context.signal, work)

    # ── One statement ───────────────────────────────────────────────

    async def _execute_one(
        self, conn: asyncpg.Connection, statement: Prepared, options: Any, read_only: bool, limit: int | None
    ) -> RawSet:
        """Runs one statement in the transaction mode its source needs."""
        cursor = limit is not None and cursorable(statement.text, read_only)
        timeout = timeout_of(options)
        if read_only:
            return await self._in_read_only(conn, timeout, lambda: self._run_statement(conn, statement, limit, cursor))
        if cursor:
            return await self._in_writable(conn, timeout, lambda: self._run_statement(conn, statement, limit, cursor))
        if timeout is not None:
            await self._set_statement_timeout(conn, timeout, False)
        return await self._run_statement(conn, statement, limit, False)

    async def _run_statement(self, conn: asyncpg.Connection, statement: Prepared, limit: int | None, cursor: bool) -> RawSet:
        """Reads the statement's rows: at most ``limit`` through a server-side cursor, or all of them through a plain query.
        Only through a prepared statement (the extended protocol): it refuses several statements, so a hidden
        ``COMMIT; ...`` cannot end the read-only transaction."""
        stmt = await conn.prepare(statement.text)
        attributes = stmt.get_attributes()
        values = self._coerced(stmt, statement.values)
        if not attributes:
            await stmt.fetch(*values)
            return RawSet(columns=[], column_types=[], rows=[], affected_rows=_affected(stmt.get_statusmsg()))
        names = [a.name for a in attributes]
        types = [type_name_of(a.type.oid, getattr(a.type, "name", None)) for a in attributes]
        if limit is not None:
            # Every read is bounded, also of a statement a cursor cannot wrap (``INSERT ... RETURNING``, a ``WITH`` that changes
            # data, ``EXPLAIN``, ``SHOW``): the portal answers ``limit`` rows and the rest is never sent.  A statement that
            # changes data has finished its effects when the first rows arrive.  A portal needs a transaction: a single
            # statement outside one gets its own (a statement that returns no rows never gets here, so ``VACUUM`` and the
            # like run as they did).
            if conn.is_in_transaction():
                records = await (await stmt.cursor(*values)).fetch(limit)
            else:
                async with conn.transaction():
                    records = await (await stmt.cursor(*values)).fetch(limit)
        else:
            records = await stmt.fetch(*values)
        rows = _array_rows(records)
        if limit is not None and len(rows) > limit:
            rows = rows[:limit]
        return RawSet(columns=names, column_types=types, rows=rows)

    @staticmethod
    def _coerced(stmt: Any, values: list[Any]) -> list[Any]:
        parameters = stmt.get_parameters()
        return [_coerce(v, parameters[i].oid) if i < len(parameters) else v for i, v in enumerate(values)]

    # ── Connection, transactions, cancel ────────────────────────────

    @staticmethod
    async def _catalog(conn: asyncpg.Connection, text: str, values: list[Any] | None = None) -> list[CatalogRow]:
        """The catalog rows of a query (objects, by column name), with the schema and table as bound parameters."""
        return [dict(r) for r in await conn.fetch(text, *(values or []))]

    async def _in_read_only(self, conn: asyncpg.Connection, timeout_ms: int | None, run: Callable[[], Awaitable[T]]) -> T:
        """A read-only transaction that is always rolled back; the database stops a statement after ``timeout_ms``."""
        transaction = conn.transaction(readonly=True)
        await transaction.start()
        try:
            if timeout_ms is not None:
                await self._set_statement_timeout(conn, timeout_ms, True)
            return await run()
        finally:
            try:
                await transaction.rollback()
            except Exception:  # noqa: BLE001 - the connection is closed right after; a failed rollback leaves nothing behind
                pass

    async def _in_writable(self, conn: asyncpg.Connection, timeout_ms: int | None, run: Callable[[], Awaitable[T]]) -> T:
        """One transaction of a writable source: committed when ``run`` succeeds, rolled back when it fails."""
        transaction = conn.transaction()
        await transaction.start()
        try:
            if timeout_ms is not None:
                await self._set_statement_timeout(conn, timeout_ms, True)
            result = await run()
            await transaction.commit()
            return result
        except BaseException:
            try:
                await transaction.rollback()
            except Exception:  # noqa: BLE001 - the connection is closed right after
                pass
            raise

    @staticmethod
    async def _set_statement_timeout(conn: asyncpg.Connection, timeout_ms: int, local: bool) -> None:
        """Sets the database's own statement timeout (bound through ``set_config``, so the value is never part of the text)."""
        await conn.fetchval("SELECT set_config($1, $2, $3)", "statement_timeout", str(max(1, int(timeout_ms))), local)

    async def _with_connection(self, signal: Any, work: Callable[[asyncpg.Connection], Awaitable[T]]) -> T:
        """Runs ``work`` on a connection of its own.  When ``signal`` is set (or the awaiting task is cancelled) the running
        statement is cancelled with ``pg_cancel_backend`` on a second connection (a failure of that is swallowed: the
        statement timeout still bounds the work), the connection is dropped and the call ends with
        :class:`OperationCancelled` (or the cancellation)."""
        if signal is not None and signal.is_set():
            raise OperationCancelled()
        conn = await asyncpg.connect(self._connection_string)
        aborted = False
        task: "asyncio.Future[T] | None" = None
        watcher: "asyncio.Future[Any] | None" = None
        try:
            await _init_connection(conn)
            task = asyncio.ensure_future(work(conn))
            if signal is None:
                return await task
            watcher = asyncio.ensure_future(signal.wait())
            await asyncio.wait({task, watcher}, return_when=asyncio.FIRST_COMPLETED)
            if task.done():
                return task.result()
            aborted = True
            await self._cancel_backend(conn)
            task.cancel()
            try:
                await task
            except BaseException:  # noqa: BLE001 - whatever the cancelled statement raised
                pass
            raise OperationCancelled()
        except asyncio.CancelledError:
            aborted = True
            if task is not None and not task.done():
                task.cancel()
                await self._cancel_backend(conn)
            raise
        finally:
            if watcher is not None:
                watcher.cancel()
            if task is not None and not task.done():
                task.cancel()
            if aborted:
                conn.terminate()
            else:
                try:
                    await conn.close()
                except Exception:  # noqa: BLE001 - closing a broken connection is not an error of the operation
                    conn.terminate()

    async def _cancel_backend(self, conn: asyncpg.Connection) -> None:
        """Stops the statement a connection is running, from a second connection (best effort)."""
        try:
            pid = conn.get_server_pid()
            second = await asyncpg.connect(self._connection_string, timeout=5)
            try:
                await second.fetchval("SELECT pg_cancel_backend($1)", pid)
            finally:
                await second.close()
        except Exception:  # noqa: BLE001 - the statement timeout still ends the work
            pass

    # ── Counts ──────────────────────────────────────────────────────

    async def _estimate_of(self, conn: asyncpg.Connection, ref: Any) -> int | None:
        """The planner's row estimate, or ``None`` when the table was never analysed."""
        rows = await self._catalog(conn, ESTIMATE_SQL, [ref.schema, ref.table])
        estimate = rows[0]["estimated_rows"] if rows else None
        if isinstance(estimate, (int, float)) and estimate >= 0:
            return int(estimate + 0.5)
        return None

    async def _total_of(self, conn: asyncpg.Connection, ref: Any, name: str) -> int:
        """The total of a browsed object: the planner's estimate for a big table, an exact count for a small one."""
        estimate = await self._estimate_of(conn, ref)
        if estimate is not None and estimate >= ESTIMATE_FROM_ROWS:
            return estimate
        count = await conn.fetchval(f"SELECT COUNT(*) AS n FROM {qualified_name(ref)}")
        if count is None:
            raise ValueError(f"Unknown object: {name}")
        return int(count)


# ── Helpers ─────────────────────────────────────────────────────────


def _elapsed(start: float) -> int:
    return int((time.monotonic() - start) * 1000)


def _affected(status: str | None) -> int:
    """The rows a write changed, from the command tag (``INSERT 0 3``, ``UPDATE 2``); statements with no count answer 0."""
    try:
        return int((status or "").split()[-1])
    except (ValueError, IndexError):
        return 0


def _set_of(raw: RawSet, started: float, statement: str | None = None) -> DataExplorerResultSet:
    """A result set of the data explorer for a raw one."""
    return DataExplorerResultSet(
        columns=raw.columns,
        rows=raw.rows,
        row_count=len(raw.rows),
        truncated=False,
        execution_time=_elapsed(started),
        column_types=raw.column_types,
        affected_rows=raw.affected_rows,
        statement=statement,
    )
