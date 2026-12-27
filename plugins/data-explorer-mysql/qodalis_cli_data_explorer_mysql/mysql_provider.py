"""MySQL-backed Data Explorer provider (``aiomysql``).

Reads at most ``max_rows + 1`` rows through an unbuffered cursor and then drops the connection (the server ends the
statement), asks the database to stop a statement after the source's timeout (``MAX_EXECUTION_TIME``, MariaDB
``max_statement_time``), and stops a cancelled statement on the database with ``KILL QUERY`` on a second connection.
Names are quoted per part; values are parameters.  Dates and times are read as UTC.
"""

from __future__ import annotations

import asyncio
import dataclasses
import datetime
import json
import re
import time
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable, TypeVar
from urllib.parse import unquote, urlparse

from ._driver import missing_driver

try:
    import aiomysql
except ImportError:  # the driver is installed with the plugin's dependencies; the module imports without it
    aiomysql = missing_driver("aiomysql", "aiomysql")
try:
    from pymysql.constants import CLIENT
except ImportError:
    CLIENT = missing_driver("CLIENT", "aiomysql")

from qodalis_cli_server_abstractions import (
    DataExplorerAccessRequest,
    DataExplorerAccessResult,
    DataExplorerBrowseRequest,
    DataExplorerBrowseResult,
    DataExplorerExecutionContext,
    DataExplorerObject,
    DataExplorerObjectDetails,
    DataExplorerOperationContext,
    DataExplorerPlan,
    DataExplorerProviderOptions,
    DataExplorerRelationsRequest,
    DataExplorerRelationsResult,
    DataExplorerResult,
    DataExplorerResultSet,
    DataExplorerSchemaResult,
    IDataExplorerProvider,
    attempt_access,
    bind_named_parameters,
    declared_names,
    escape_percent,
    has_parameters,
)

from .mysql_catalog import (
    ACCESS_GRANTS_SQL,
    ACCESS_IDENTITY_SQL,
    BROWSE_COLUMNS_SQL,
    COLUMNS_SQL,
    ESTIMATE_SQL,
    FOREIGN_KEYS_SQL,
    INDEXES_SQL,
    PROPERTIES_SQL,
    RELATIONS_COLUMNS_SQL,
    RELATIONS_FOREIGN_KEYS_SQL,
    RELATIONS_KEYS_SQL,
    SCHEMA_SQL,
    VIEW_SQL,
    CatalogRow,
    access_of,
    describe_parts,
    grants_using_sql,
    quote_ident,
    relations_of,
    roles_of_grant,
    schema_tables_of,
    type_name_of,
)
from .mysql_plan import plan_tree_of

T = TypeVar("T")

#: Rows handed to an export's receiver at a time.
EXPORT_CHUNK_ROWS = 500

#: A table with at least this many estimated rows is not counted for a browse page: the estimate is its total.
ESTIMATE_FROM_ROWS = 10_000

#: The error numbers of a statement stopped by its time limit: MySQL ``MAX_EXECUTION_TIME``, MariaDB ``max_statement_time``.
TIMEOUT_ERRORS = {3024, 1969}

#: The protocol's code of a ``json`` column and of a ``time`` column.
_JSON = 245
_TIME = 11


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
    """A statement with its values bound as ``%s``."""

    text: str
    args: list[Any] | None = None


@dataclass
class Session:
    """One connection, and whether it must be dropped instead of ended (a read was cut short, or the request was aborted)."""

    conn: aiomysql.Connection
    hard: bool = False
    #: Cursors opened on the connection, closed with it.
    cursors: list[Any] = field(default_factory=list)


def prepare(query: str, parameters: Any, script_declared: list[str] | None = None) -> Prepared:
    """Binds the request's ``@name`` parameters as ``%s`` (a statement without parameters runs as it is; a list is the
    driver's own positional form)."""
    if has_parameters(parameters):
        bound = bind_named_parameters(query, parameters, "format", script_declared)
        return Prepared(text=bound.sql, args=[_param(v) for v in bound.values])
    return Prepared(text=query, args=[_param(v) for v in parameters] if isinstance(parameters, (list, tuple)) and parameters else None)


def _param(value: Any) -> Any:
    """A parameter value as the driver can send it (a document becomes JSON text)."""
    if isinstance(value, (dict, list, tuple)):
        return json.dumps(value)
    return value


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


def _clock(value: datetime.timedelta) -> str:
    """A ``time`` value as the database writes it (``01:02:03``, ``-838:59:59``)."""
    sign = "-" if value < datetime.timedelta(0) else ""
    magnitude = abs(value)
    total = magnitude.days * 86400 + magnitude.seconds
    text = f"{sign}{total // 3600:02d}:{total % 3600 // 60:02d}:{total % 60:02d}"
    return text + (f".{magnitude.microseconds:06d}" if magnitude.microseconds else "")


def _convert(value: Any, code: int | None) -> Any:
    """A driver value as the data explorer sends it: ``json`` columns as parsed JSON, ``time`` as text."""
    if value is None:
        return None
    if code == _JSON and isinstance(value, (str, bytes, bytearray)):
        try:
            return json.loads(value)
        except ValueError:
            return value if isinstance(value, str) else bytes(value).decode("utf-8", "replace")
    if isinstance(value, datetime.timedelta):
        return _clock(value)
    return value


def _fields_of(cursor: Any) -> list[Any]:
    """The field descriptors of the cursor's current result (they carry the type code, character set and flags)."""
    result = getattr(cursor, "_result", None)
    fields = getattr(result, "fields", None)
    return list(fields) if fields else []


def _names_and_types(cursor: Any) -> tuple[list[str], list[str | None], list[int | None]]:
    fields = _fields_of(cursor)
    if fields:
        names = [str(f.name) for f in fields]
        types = [type_name_of(f.type_code, getattr(f, "charsetnr", None), getattr(f, "flags", None)) for f in fields]
        codes: list[int | None] = [f.type_code for f in fields]
        return names, types, codes
    description = cursor.description or []
    return [str(d[0]) for d in description], [type_name_of(d[1]) for d in description], [d[1] for d in description]


def _array_rows(rows: Any, codes: list[int | None]) -> list[list[Any]]:
    convert = any(c in (_JSON, _TIME) for c in codes)
    if not convert:
        return [list(r) for r in rows]
    return [[_convert(v, codes[i] if i < len(codes) else None) for i, v in enumerate(r)] for r in rows]


class MysqlDataExplorerProvider(IDataExplorerProvider):
    """Executes SQL queries against a MySQL database.

    Browse by page and sort, named parameters.  Cancel is ``database``: a running statement is stopped with
    ``KILL QUERY <thread id>`` on a second connection.
    """

    capabilities = {"browse": "page", "browse_sort": True, "cancel": "database", "parameters": True}

    def __init__(self, connection_string: str) -> None:
        parsed = urlparse(connection_string)
        self._host = parsed.hostname or "localhost"
        self._port = parsed.port or 3306
        self._user = unquote(parsed.username) if parsed.username else "root"
        self._password = unquote(parsed.password) if parsed.password else ""
        self._db = parsed.path.lstrip("/") if parsed.path else None

    def quote_name(self, name: str) -> str:
        """MySQL quotes names in backticks (double quotes are strings without ``ANSI_QUOTES``)."""
        return quote_ident(name)

    # ── Execute ─────────────────────────────────────────────────────

    async def execute_async(self, context: DataExplorerExecutionContext) -> DataExplorerResult:
        """Execute a SQL query against the MySQL database."""
        start = time.monotonic()
        try:
            statement = prepare(context.query, context.parameters)
            read_only = is_read_only(context.options)
            limit = limit_of(context)

            async def work(session: Session) -> RawSet:
                if not read_only:
                    return await self._read(session, statement, limit)
                return await self._in_read_only(session, lambda: self._read(session, statement, limit))

            raw = await self._with_session(context.signal, context.options, work)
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
                error=_message_of(exc),
            )
            if getattr(exc, "code", None) == "missing_parameter":
                failed.error_code = "missing_parameter"
            return failed

    async def execute_batch_async(self, context: DataExplorerExecutionContext, statements: list[str]) -> list[DataExplorerResultSet]:
        """Runs the statements on one connection inside one transaction (rolled back for a read-only source, committed
        otherwise); a failing statement raises an error whose ``results`` holds the sets that completed."""
        results: list[DataExplorerResultSet] = []
        try:
            # a name one statement declares (``SET @x := 1``) is the script's own variable in the others too
            own = [name for text in statements for name in declared_names(text, "format")]
            prepared = [prepare(text, context.parameters, own) for text in statements]
        except Exception as exc:  # noqa: BLE001
            exc.results = results  # type: ignore[attr-defined]
            raise
        read_only = is_read_only(context.options)
        limit = limit_of(context)

        async def work(session: Session) -> None:
            async def run() -> None:
                for index, statement in enumerate(prepared):
                    started = time.monotonic()
                    try:
                        results.append(_set_of(await self._read(session, statement, limit), started, statements[index]))
                    except asyncio.CancelledError:
                        raise
                    except Exception as exc:  # noqa: BLE001
                        if context.signal is not None and context.signal.is_set():
                            raise
                        raise BatchError(f"Statement {index + 1} failed: {_message_of(exc)}", results) from exc

            if read_only:
                await self._in_read_only(session, run)
            else:
                await self._in_writable(session, run)

        await self._with_session(context.signal, context.options, work)
        return results

    async def get_schema_async(self, options: DataExplorerProviderOptions) -> DataExplorerSchemaResult | None:
        """Return the current database's tables and views, with their columns."""
        rows = await self._with_session(None, options, lambda session: self._catalog(session, SCHEMA_SQL))
        return DataExplorerSchemaResult(source=options.name, tables=schema_tables_of(rows))

    # ── Describe, browse, count ─────────────────────────────────────

    async def describe_object_async(self, obj: DataExplorerObject, context: DataExplorerOperationContext) -> DataExplorerObjectDetails:
        name = [obj.name]

        async def work(session: Session) -> DataExplorerObjectDetails:
            async def run() -> DataExplorerObjectDetails:
                found = await self._catalog(session, PROPERTIES_SQL, name)
                if not found:
                    raise ValueError(f"Unknown object: {obj.name}")
                properties = found[0]
                columns = await self._catalog(session, COLUMNS_SQL, name)
                foreign_keys = await self._catalog(session, FOREIGN_KEYS_SQL, name)
                indexes = await self._catalog(session, INDEXES_SQL, name)
                definition: str | None = None
                if "VIEW" in str(properties.get("table_type")):
                    views = await self._catalog(session, VIEW_SQL, name)
                    if views and views[0].get("definition") is not None:
                        definition = str(views[0]["definition"])
                parts = describe_parts(columns, foreign_keys, indexes, properties, definition)
                return DataExplorerObjectDetails(
                    source=context.options.name, object=obj, fields=parts.fields, indexes=parts.indexes,
                    references=parts.references, properties=parts.properties,
                )

            return await self._in_read_only(session, run)

        return await self._with_session(context.signal, context.options, work)  # type: ignore[no-any-return]

    async def list_relations_async(self, request: DataExplorerRelationsRequest, context: DataExplorerOperationContext) -> DataExplorerRelationsResult:
        """The relations: one catalog query for the tables and columns, one for the indexes, one for the foreign keys (of the
        current database)."""

        async def work(session: Session) -> DataExplorerRelationsResult:
            async def run() -> DataExplorerRelationsResult:
                columns = await self._catalog(session, RELATIONS_COLUMNS_SQL)
                keys = await self._catalog(session, RELATIONS_KEYS_SQL)
                foreign_keys = await self._catalog(session, RELATIONS_FOREIGN_KEYS_SQL)
                return relations_of(columns, keys, foreign_keys)

            return await self._in_read_only(session, run)

        return await self._with_session(context.signal, context.options, work)  # type: ignore[no-any-return]

    async def describe_access_async(self, request: DataExplorerAccessRequest, context: DataExplorerOperationContext) -> DataExplorerAccessResult:
        """The account: ``CURRENT_USER()`` and ``SHOW GRANTS`` parsed into per-object privileges.  When the account holds roles
        (MySQL 8) the grants are read again ``USING`` them, so the roles' privileges count.  A grant statement that fails
        becomes ``unknown`` and a note."""
        objects = await request.objects()
        notes: list[str] = []

        async def work(session: Session) -> DataExplorerAccessResult:
            async def lines_of(text: str) -> list[str]:
                async with session.conn.cursor() as cursor:
                    await cursor.execute(text)
                    return [str(row[0]) for row in await cursor.fetchall()]

            identity_rows = await attempt_access(notes, "the account", context.signal, lambda: self._catalog(session, ACCESS_IDENTITY_SQL))
            identity = identity_rows[0] if identity_rows else None
            lines = await attempt_access(notes, "the grants", context.signal, lambda: lines_of(ACCESS_GRANTS_SQL))
            roles = [r for line in (lines or []) for r in roles_of_grant(line)]
            if lines is not None and roles:
                using = await attempt_access(notes, "the grants of the roles", context.signal, lambda: lines_of(grants_using_sql([r["quoted"] for r in roles])))
                if using is not None:
                    lines = using
            product = "MariaDB" if re.search("mariadb", str(identity["version"]) if identity else "", re.IGNORECASE) else "MySQL"
            return access_of(identity, lines, [r["label"] for r in roles], objects, notes, product)

        return await self._with_session(context.signal, context.options, work)  # type: ignore[no-any-return]

    async def browse_object_async(
        self,
        obj: DataExplorerObject,
        request: DataExplorerBrowseRequest,
        fields: list[str] | None,
        context: DataExplorerOperationContext,
    ) -> DataExplorerBrowseResult:
        started = time.monotonic()
        size = max(1, int(request.size or 50))
        page = max(1, int(request.page or 1))
        sort = request.sort

        async def work(session: Session) -> DataExplorerBrowseResult:
            async def run() -> DataExplorerBrowseResult:
                columns = await self._catalog(session, BROWSE_COLUMNS_SQL, [obj.name])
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
                # The driver applies ``%`` formatting to the text (it has arguments): a ``%`` in a name is doubled
                text = escape_percent(f"SELECT {select} FROM {quote_ident(obj.name)} ORDER BY {', '.join(order)}") + " LIMIT %s OFFSET %s"
                raw = await self._read(session, Prepared(text, [size, (page - 1) * size]), None)
                total = await self._total_of(session, obj.name)
                return DataExplorerBrowseResult(
                    columns=raw.columns, rows=raw.rows, row_count=len(raw.rows), truncated=False, execution_time=_elapsed(started),
                    column_types=raw.column_types, page=page, size=size, total=total,
                )

            return await self._in_read_only(session, run)

        return await self._with_session(context.signal, context.options, work)  # type: ignore[no-any-return]

    async def count_object_async(self, obj: DataExplorerObject, context: DataExplorerOperationContext) -> tuple[int, bool]:
        timeout = timeout_of(context.options)
        # The count gets half the time, so a table too big to count can still answer with the engine's estimate
        count_options = context.options if timeout is None else _with_timeout(context.options, max(1, timeout // 2))

        async def work(session: Session) -> tuple[int, bool]:
            async def run() -> tuple[int, bool]:
                if not await self._catalog(session, ESTIMATE_SQL, [obj.name]):
                    raise ValueError(f"Unknown object: {obj.name}")
                return await self._scalar(session, f"SELECT COUNT(*) AS n FROM {quote_ident(obj.name)}"), False

            return await self._in_read_only(session, run)

        try:
            return await self._with_session(context.signal, count_options, work)  # type: ignore[no-any-return]
        except Exception as exc:  # noqa: BLE001
            if (context.signal is not None and context.signal.is_set()) or _errno_of(exc) not in TIMEOUT_ERRORS:
                raise
            estimate = await self._with_session(context.signal, context.options, lambda session: self._estimate_of(session, obj.name))
            if estimate is None:
                raise
            return estimate, True

    # ── Explain ─────────────────────────────────────────────────────

    async def explain_async(self, context: DataExplorerExecutionContext) -> DataExplorerPlan:
        statement = prepare(context.query, context.parameters)

        async def work(session: Session) -> Any:
            async def run() -> Any:
                # The plan is only asked for (no ANALYZE), and the statement is never executed; the transaction is read-only anyway
                raw = await self._read(session, Prepared(f"EXPLAIN FORMAT=JSON {statement.text}", statement.args), None)
                return raw.rows[0][0] if raw.rows and raw.rows[0] else None

            return await self._in_read_only(session, run)

        answer = await self._with_session(context.signal, context.options, work)
        plan = plan_tree_of(answer)
        if plan is not None:
            return DataExplorerPlan(source=context.options.name, format="tree", plan=plan, raw=answer)
        if isinstance(answer, str):
            try:
                text = json.dumps(json.loads(answer), indent=2)
            except ValueError:
                text = answer
        else:
            text = json.dumps(answer, indent=2, default=str)
        return DataExplorerPlan(source=context.options.name, format="text", text=text, raw=answer)

    # ── Export ──────────────────────────────────────────────────────

    async def export_rows_async(
        self,
        context: DataExplorerExecutionContext,
        on_rows: Callable[[list[str] | None, list[Any]], Awaitable[None]],
    ) -> None:
        """Streams the rows of a query in chunks of 500 through an unbuffered cursor, one chunk at a time."""
        statement = prepare(context.query, context.parameters)
        read_only = is_read_only(context.options)
        limit = limit_of(context)

        async def work(session: Session) -> None:
            async def run() -> None:
                cursor = await session.conn.cursor(aiomysql.SSCursor)
                session.cursors.append(cursor)
                await cursor.execute(statement.text, statement.args)
                if not cursor.description:
                    raise ValueError("Only a query that returns rows can be exported")
                names, _types, codes = _names_and_types(cursor)
                total = 0
                while True:
                    wanted = EXPORT_CHUNK_ROWS if limit is None else min(EXPORT_CHUNK_ROWS, limit - total)
                    if wanted <= 0:
                        session.hard = True
                        break
                    rows = _array_rows(await cursor.fetchmany(wanted), codes)
                    if rows:
                        try:
                            await on_rows(names, rows)
                        except BaseException:
                            # The receiver stopped the export (the limit, a closed download): the rest is not read
                            session.hard = True
                            raise
                    total += len(rows)
                    if len(rows) < wanted:
                        break
                    if context.signal is not None and context.signal.is_set():
                        session.hard = True
                        break

            if read_only:
                await self._in_read_only(session, run)
            else:
                await self._in_writable(session, run)

        await self._with_session(context.signal, context.options, work)

    # ── Reading a statement ─────────────────────────────────────────

    async def _read(self, session: Session, statement: Prepared, limit: int | None) -> RawSet:
        """Reads one statement.  With a row limit the read stops after ``limit`` rows (the connection is then dropped, which
        ends the statement on the server); the rows of a procedure's later result sets are ignored."""
        cursor = await session.conn.cursor(aiomysql.SSCursor)
        session.cursors.append(cursor)
        await cursor.execute(statement.text, statement.args)
        if not cursor.description:
            return RawSet(columns=[], column_types=[], rows=[], affected_rows=int(cursor.rowcount) if cursor.rowcount and cursor.rowcount > 0 else 0)
        names, types, codes = _names_and_types(cursor)
        if limit is not None:
            records = await cursor.fetchmany(limit)
            if len(records) >= limit:
                session.hard = True
        else:
            records = await cursor.fetchall()
        result = getattr(cursor, "_result", None)
        if getattr(result, "has_next", False):
            # A procedure's later result sets are not read
            session.hard = True
        return RawSet(columns=names, column_types=types, rows=_array_rows(records, codes))

    async def _catalog(self, session: Session, text: str, values: list[Any] | None = None) -> list[CatalogRow]:
        """The catalog rows of a query (objects, by column name), with the table name as a bound parameter."""
        async with session.conn.cursor(aiomysql.DictCursor) as cursor:
            await cursor.execute(text, values)
            return [dict(r) for r in await cursor.fetchall()]

    async def _scalar(self, session: Session, text: str) -> int:
        async with session.conn.cursor() as cursor:
            await cursor.execute(text)
            row = await cursor.fetchone()
            return int(row[0]) if row else 0

    # ── Connection, transactions, cancel ────────────────────────────

    async def _in_read_only(self, session: Session, run: Callable[[], Awaitable[T]]) -> T:
        """A read-only transaction that is always rolled back.  The session is made read-only first: a DDL statement ends a
        transaction by an implicit commit, and the ``START TRANSACTION READ ONLY`` mode ends with it, so a ``CREATE TABLE`` (and
        every statement after it) would run; with the session mode every DDL and DML statement fails
        (``ER_CANT_EXECUTE_IN_READ_ONLY_TRANSACTION``)."""
        await self._statement(session, "SET SESSION TRANSACTION READ ONLY")
        await self._statement(session, "START TRANSACTION READ ONLY")
        try:
            return await run()
        finally:
            if not session.hard:
                try:
                    await self._statement(session, "ROLLBACK")
                except Exception:  # noqa: BLE001 - the connection is closed right after; the server rolls back an open transaction itself
                    pass

    async def _in_writable(self, session: Session, run: Callable[[], Awaitable[T]]) -> T:
        """One transaction of a writable source: committed when ``run`` succeeds, rolled back when it fails."""
        await self._statement(session, "START TRANSACTION")
        try:
            result = await run()
            await self._statement(session, "COMMIT")
            return result
        except BaseException:
            if not session.hard:
                try:
                    await self._statement(session, "ROLLBACK")
                except Exception:  # noqa: BLE001 - the connection is closed right after
                    pass
            raise

    @staticmethod
    async def _statement(session: Session, text: str, args: list[Any] | None = None) -> None:
        async with session.conn.cursor() as cursor:
            await cursor.execute(text, args)

    async def _connect(self, timeout: float | None = None) -> aiomysql.Connection:
        # ``FOUND_ROWS`` makes the affected count the rows matched, as the other drivers of this server answer.  Several
        # statements in one text are refused (the driver's default allows them): a hidden ``COMMIT; ...`` could end the
        # read-only transaction.
        conn = aiomysql.Connection(
            host=self._host, port=self._port, user=self._user, password=self._password, db=self._db,
            charset="utf8mb4", autocommit=True, client_flag=CLIENT.FOUND_ROWS, connect_timeout=timeout,
        )
        conn.client_flag &= ~CLIENT.MULTI_STATEMENTS
        await conn._connect()
        return conn

    async def _with_session(self, signal: Any, options: Any, work: Callable[[Session], Awaitable[T]]) -> T:
        """Runs ``work`` on a connection of its own, with the source's timeout set on the database too.  When ``signal`` is
        set (or the awaiting task is cancelled) the running statement is stopped with ``KILL QUERY`` on a second connection
        (a failure of that is swallowed: the time limit still bounds the work), the connection is dropped and the call ends
        with :class:`OperationCancelled` (or the cancellation)."""
        if signal is not None and signal.is_set():
            raise OperationCancelled()
        session = Session(conn=await self._connect())
        aborted = False
        task: "asyncio.Future[T] | None" = None
        watcher: "asyncio.Future[Any] | None" = None
        try:
            # so a ``timestamp`` column reads the same whatever the server's time zone
            await self._statement(session, "SET time_zone = '+00:00'")
            timeout = timeout_of(options)
            if timeout is not None:
                await self._set_time_limit(session, timeout)
            task = asyncio.ensure_future(work(session))
            if signal is None:
                return await task
            watcher = asyncio.ensure_future(signal.wait())
            await asyncio.wait({task, watcher}, return_when=asyncio.FIRST_COMPLETED)
            if task.done():
                return task.result()
            aborted = True
            await self._kill_query(session.conn)
            task.cancel()
            try:
                await task
            except BaseException:  # noqa: BLE001 - whatever the stopped statement raised
                pass
            raise OperationCancelled()
        except asyncio.CancelledError:
            aborted = True
            if task is not None and not task.done():
                task.cancel()
                await self._kill_query(session.conn)
            raise
        finally:
            if watcher is not None:
                watcher.cancel()
            if task is not None and not task.done():
                task.cancel()
            if aborted or session.hard:
                session.conn.close()
            else:
                try:
                    await session.conn.ensure_closed()
                except Exception:  # noqa: BLE001 - closing a broken connection is not an error of the operation
                    session.conn.close()

    async def _set_time_limit(self, session: Session, timeout_ms: int) -> None:
        """The database's own time limit of a statement: MySQL ``MAX_EXECUTION_TIME`` (selects), MariaDB ``max_statement_time``."""
        try:
            await self._statement(session, "SET SESSION MAX_EXECUTION_TIME = %s", [max(1, int(timeout_ms))])
        except Exception:  # noqa: BLE001
            try:
                await self._statement(session, "SET SESSION max_statement_time = %s", [max(1, int(timeout_ms)) / 1000])
            except Exception:  # noqa: BLE001 - the server has neither: the request's own timeout still stops the wait
                pass

    async def _kill_query(self, conn: aiomysql.Connection) -> None:
        """Stops the statement a connection is running (``KILL QUERY`` takes no parameter, so the thread id, an integer from
        the driver, is checked first)."""
        try:
            thread_id = conn.thread_id()
        except Exception:  # noqa: BLE001
            return
        if not isinstance(thread_id, int) or isinstance(thread_id, bool) or thread_id < 0:
            return
        second = None
        try:
            second = await self._connect(5)
            async with second.cursor() as cursor:
                await cursor.execute(f"KILL QUERY {thread_id}")
        except Exception:  # noqa: BLE001 - best effort: the time limit still ends the work
            pass
        finally:
            if second is not None:
                try:
                    await second.ensure_closed()
                except Exception:  # noqa: BLE001
                    second.close()

    # ── Counts ──────────────────────────────────────────────────────

    async def _estimate_of(self, session: Session, name: str) -> int | None:
        """The engine's row estimate (a view has none), or ``None``."""
        rows = await self._catalog(session, ESTIMATE_SQL, [name])
        estimate = rows[0].get("table_rows") if rows else None
        return int(estimate + 0.5) if isinstance(estimate, (int, float)) and estimate >= 0 else None

    async def _total_of(self, session: Session, name: str) -> int:
        """The total of a browsed object: the engine's estimate for a big table, an exact count for a small one."""
        estimate = await self._estimate_of(session, name)
        if estimate is not None and estimate >= ESTIMATE_FROM_ROWS:
            return estimate
        return await self._scalar(session, f"SELECT COUNT(*) AS n FROM {quote_ident(name)}")


# ── Helpers ─────────────────────────────────────────────────────────


def _elapsed(start: float) -> int:
    return int((time.monotonic() - start) * 1000)


def _errno_of(exc: BaseException) -> int | None:
    args = getattr(exc, "args", ())
    return args[0] if args and isinstance(args[0], int) else None


def _message_of(exc: BaseException) -> str:
    """The database's message of an error (``pymysql`` errors carry ``(code, message)``)."""
    args = getattr(exc, "args", ())
    if len(args) >= 2 and isinstance(args[0], int) and isinstance(args[1], str):
        return args[1]
    return str(exc) or type(exc).__name__


def _with_timeout(options: Any, timeout: int) -> Any:
    return dataclasses.replace(options, timeout=timeout)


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
