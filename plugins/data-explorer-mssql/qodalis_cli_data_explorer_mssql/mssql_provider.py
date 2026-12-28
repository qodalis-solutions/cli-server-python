"""MS SQL Server-backed Data Explorer provider (``pymssql``).

``pymssql`` blocks, so every request runs in a worker thread with a connection of its own.  At most ``max_rows + 1`` rows are
read and the rest of the result is cancelled with the driver's own cancel; the source's timeout is the connection's query
timeout; a cancelled request is stopped on the server with the driver's cancel (the TDS attention signal) and, as a second
chance, ``KILL`` of the session from a second connection.  Names are quoted per part; values are parameters.

Tested against a real SQL Server (Azure SQL Edge in a container) by ``tests/integration/test_data_explorer_real_mssql.py`` and the other real-database files; the unit tests use a fake ``pymssql``.
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import dataclasses
import datetime
import re
import uuid
import threading
import time
from dataclasses import dataclass
from typing import Any, Awaitable, Callable, TypeVar

from ._driver import missing_driver

try:
    import pymssql
except ImportError:  # the driver is installed with the plugin's dependencies; the module imports without it
    pymssql = missing_driver("pymssql", "pymssql")

from qodalis_cli_server_abstractions import (
    scrub_secrets,
    DataExplorerBrowseRequest,
    DataExplorerBrowseResult,
    DataExplorerExecutionContext,
    DataExplorerObject,
    DataExplorerObjectDetails,
    DataExplorerOperationContext,
    DataExplorerPlan,
    DataExplorerProviderOptions,
    DataExplorerAccessRequest,
    DataExplorerAccessResult,
    DataExplorerRelationsRequest,
    DataExplorerRelationsResult,
    DataExplorerResult,
    DataExplorerResultSet,
    DataExplorerSchemaResult,
    IDataExplorerProvider,
    bind_named_parameters,
    declared_names,
    has_parameters,
)

from .mssql_catalog import (
    ACCESS_DATABASE_PERMISSIONS_SQL,
    ACCESS_GRANTS_SQL,
    ACCESS_IDENTITY_SQL,
    ACCESS_OBJECTS_SQL,
    ACCESS_ROLES_SQL,
    BROWSE_COLUMNS_SQL,
    COLUMNS_SQL,
    DESCRIBE_SQL,
    ESTIMATE_SQL,
    FOREIGN_KEYS_SQL,
    INDEXES_SQL,
    PROPERTIES_SQL,
    RELATIONS_COLUMNS_SQL,
    RELATIONS_FOREIGN_KEYS_SQL,
    RELATIONS_KEYS_SQL,
    SCHEMA_SQL,
    STATS_SQL,
    CatalogRow,
    access_of,
    describe_parts,
    object_ref_of,
    qualified_name,
    quote_ident,
    relations_of,
    schema_tables_of,
)
from .mssql_plan import plan_tree_of

T = TypeVar("T")

#: Rows handed to an export's receiver at a time.
EXPORT_CHUNK_ROWS = 500

#: A table with at least this many estimated rows is not counted for a browse page: the estimate is its total.
ESTIMATE_FROM_ROWS = 10_000

#: How long a cancelled request waits for the server to stop its statement before it gives up on the thread.
CANCEL_WAIT_SECONDS = 5

#: Threads that run SQL Server work at most at once; more requests wait for a free one.
MAX_WORKERS = 16

_CS_RE = re.compile(r"(?P<key>[^=;]+)=(?P<value>[^;]*)", re.IGNORECASE)

_pool: concurrent.futures.ThreadPoolExecutor | None = None
_pool_lock = threading.Lock()


def _executor() -> concurrent.futures.ThreadPoolExecutor:
    global _pool
    with _pool_lock:
        if _pool is None:
            _pool = concurrent.futures.ThreadPoolExecutor(max_workers=MAX_WORKERS, thread_name_prefix="qcli-mssql")
        return _pool


def _parse_connection_string(connection_string: str) -> dict[str, str]:
    """Return a lower-cased key dict from an ADO.NET connection string.  A value in ``{...}`` is taken as written (``}}`` is one ``}``), so a password
    with ``;`` or a leading space survives (the connections service composes such values that way)."""
    result: dict[str, str] = {}
    text, i, n = connection_string, 0, len(connection_string)
    while i < n:
        eq = text.find("=", i)
        if eq < 0:
            break
        semi = text.find(";", i)
        if 0 <= semi < eq:  # a segment without "=": skipped
            i = semi + 1
            continue
        key = text[i:eq].strip().lower().replace(" ", "")
        j = eq + 1
        while j < n and text[j] in " \t":
            j += 1
        if j < n and text[j] == "{":
            value, j = [], j + 1
            while j < n:
                if text[j] == "}":
                    if j + 1 < n and text[j + 1] == "}":
                        value.append("}")
                        j += 2
                        continue
                    j += 1
                    break
                value.append(text[j])
                j += 1
            end = text.find(";", j)
            i = n if end < 0 else end + 1
            result[key] = "".join(value)
        else:
            end = text.find(";", eq + 1)
            result[key] = text[eq + 1:(n if end < 0 else end)].strip()
            i = n if end < 0 else end + 1
    return result


_GUID = re.compile(r"[0-9A-Fa-f]{8}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{12}")


class OperationCancelled(Exception):
    """The request's signal was set: the statement was stopped on the server."""


class BatchError(Exception):
    """A statement of a script failed; ``results`` holds the sets of the statements that completed."""

    def __init__(self, message: str, results: list[DataExplorerResultSet]) -> None:
        super().__init__(message)
        self.results = results


@dataclass
class RawSet:
    """The rows one result set answered, before the server's caps and column rules."""

    columns: list[str]
    column_types: list[str | None]
    rows: list[list[Any]]
    affected_rows: int | None = None


@dataclass
class Prepared:
    """A statement with its values bound by name (``%(name)s``, filled in by the driver)."""

    text: str
    values: dict[str, Any] | None = None


class Handle:
    """What the awaiting coroutine and the worker thread share: the connection the thread works on, and the cancel."""

    def __init__(self) -> None:
        self.conn: Any = None
        self.spid: int | None = None
        #: The id of the physical connection (``sys.dm_exec_connections.connection_id``) of the session ``spid``, so a ``KILL``
        #: can tell the session is still this connection's and not another one that was given the same id.
        self.connection_guid: str | None = None
        self.cancelled = threading.Event()
        self._lock = threading.Lock()
        self._provider: "MssqlDataExplorerProvider | None" = None

    def cancel(self) -> None:
        """Stops the running statement: the driver's cancel first, then ``KILL`` of the session from a second connection."""
        self.cancelled.set()
        with self._lock:
            conn, spid, guid = self.conn, self.spid, self.connection_guid
        if conn is not None:
            try:
                conn._conn.cancel()
            except Exception:  # noqa: BLE001 - the statement may be over already
                pass
        # The session is killed only while it verifiably still runs a request on this job's own connection: the id of a
        # finished session may already belong to another connection.  Without the guid (the account may not read it) the
        # driver's cancel is all there is.
        if conn is not None and spid is not None and guid is not None and self._provider is not None:
            self._provider._kill_session(spid, guid)

    def wait_for(self, future: "concurrent.futures.Future[Any]") -> Any:
        """Waits in the worker thread for a coroutine the event loop runs; gives up when the request is cancelled."""
        while True:
            try:
                return future.result(timeout=0.1)
            except concurrent.futures.TimeoutError:
                if self.cancelled.is_set():
                    future.cancel()
                    raise OperationCancelled() from None


def prepare(query: str, parameters: Any, script_declared: list[str] | None = None) -> Prepared:
    """Binds the request's ``@name`` parameters as ``%(name)s`` (a statement without parameters runs as it is)."""
    if has_parameters(parameters):
        bound = bind_named_parameters(query, parameters, "pyformat", script_declared)
        return Prepared(text=bound.sql, values=dict(bound.values))
    return Prepared(text=query)


def is_read_only(options: Any) -> bool:
    """The source reads only unless it says otherwise."""
    return getattr(options, "read_only", True) is not False


def timeout_of(options: Any) -> int | None:
    """The request timeout: the source's timeout when it has one."""
    value = getattr(options, "timeout", None)
    return int(value) if isinstance(value, (int, float)) and not isinstance(value, bool) and value > 0 else None


def limit_of(context: Any) -> int | None:
    """Rows to read for a request: one past the cap, so the server can tell the result was cut; ``None`` means no cap."""
    return None if context.max_rows is None else int(context.max_rows) + 1


def _is_timeout(exc: BaseException) -> bool:
    """Whether the driver gave up waiting for the server (the connection's query timeout)."""
    text = str(exc).lower()
    return "timed out" in text or "timeout" in text


class MssqlDataExplorerProvider(IDataExplorerProvider):
    """Executes SQL queries against a Microsoft SQL Server database.

    Connection string format (ADO.NET style)::

        Server=host,1433;Database=mydb;User Id=sa;Password=secret;TrustServerCertificate=true

    Browse by page and sort, named parameters.  Cancel is ``database``: the running statement is stopped with the driver's
    cancel, which sends the attention signal to the server.
    """

    capabilities = {"browse": "page", "browse_sort": True, "cancel": "database", "parameters": True}

    def __init__(self, connection_string: str) -> None:
        self._connection_string = connection_string
        params = _parse_connection_string(connection_string)

        server_raw = params.get("server", "localhost")
        if "," in server_raw:
            host_part, port_part = server_raw.split(",", 1)
            self._host = host_part.strip()
            try:
                self._port = int(port_part.strip())
            except ValueError:
                self._port = 1433
        else:
            self._host = server_raw
            self._port = 1433

        self._database = params.get("database", "master")
        self._user = params.get("userid") or params.get("uid", "sa")
        self._password = params.get("password") or params.get("pwd", "")

    def quote_name(self, name: str) -> str:
        """SQL Server quotes names in brackets: ``[Users]``."""
        return quote_ident(name)

    def _connect(self, timeout_seconds: int = 0) -> Any:
        """Open a connection to the SQL Server instance.  ``timeout_seconds`` is the query timeout (0: none).  Autocommit is
        on: transactions are written out (``BEGIN TRANSACTION``) where a request needs one."""
        return pymssql.connect(
            server=self._host,
            port=self._port,
            user=self._user,
            password=self._password,
            database=self._database,
            timeout=timeout_seconds,
            login_timeout=15,
            autocommit=True,
        )

    # ── Running work in a thread ────────────────────────────────────

    async def _run(self, signal: Any, options: Any, work: Callable[[Any, Handle], T]) -> T:
        """Runs ``work(conn, handle)`` in a thread on a connection of its own, with the source's timeout as the connection's
        query timeout.  When ``signal`` is set (or the awaiting task is cancelled) the running statement is cancelled and the
        call ends with :class:`OperationCancelled` (or the cancellation); the thread is given a few seconds to end."""
        if signal is not None and signal.is_set():
            raise OperationCancelled()
        handle = Handle()
        handle._provider = self
        timeout = timeout_of(options)
        timeout_seconds = 0 if timeout is None else max(1, -(-timeout // 1000))

        def job() -> T:
            conn = self._connect(timeout_seconds)
            with handle._lock:
                handle.conn = conn
            try:
                if signal is not None:
                    spid, guid = _session_of(conn)
                    with handle._lock:
                        handle.spid, handle.connection_guid = spid, guid
                if handle.cancelled.is_set():
                    raise OperationCancelled()
                return work(conn, handle)
            except OperationCancelled:
                raise
            except Exception:
                if handle.cancelled.is_set():
                    raise OperationCancelled() from None
                raise
            finally:
                with handle._lock:
                    # The session id may be given to another connection from now on
                    handle.conn = None
                    handle.spid = None
                    handle.connection_guid = None
                try:
                    conn.close()
                except Exception:  # noqa: BLE001 - closing a broken connection is not an error of the operation
                    pass

        loop = asyncio.get_running_loop()
        future = loop.run_in_executor(_executor(), job)
        watcher = asyncio.ensure_future(signal.wait()) if signal is not None else None
        try:
            if watcher is None:
                return await future
            done, _ = await asyncio.wait({future, watcher}, return_when=asyncio.FIRST_COMPLETED)
            if future in done:
                return future.result()
            await self._stop(handle, future)
            raise OperationCancelled()
        except asyncio.CancelledError:
            await self._stop(handle, future)
            raise
        finally:
            if watcher is not None:
                watcher.cancel()

    async def _stop(self, handle: Handle, future: "asyncio.Future[Any]") -> None:
        """Cancels the statement a worker thread is running and waits a little for the thread to end."""
        if future.done():
            return
        loop = asyncio.get_running_loop()
        try:
            await asyncio.wait_for(asyncio.shield(loop.run_in_executor(None, handle.cancel)), CANCEL_WAIT_SECONDS)
        except Exception:  # noqa: BLE001 - best effort: the query timeout still ends the work
            pass
        try:
            await asyncio.wait_for(asyncio.shield(future), CANCEL_WAIT_SECONDS)
        except asyncio.CancelledError:
            # The awaiting task was cancelled again while it waited: that stays a cancellation
            future.add_done_callback(lambda f: f.cancelled() or f.exception())
            raise
        except Exception:  # noqa: BLE001 - whatever the stopped statement raised; a thread that does not end is left to finish
            future.add_done_callback(lambda f: f.cancelled() or f.exception())

    def _kill_session(self, spid: int, guid: str) -> None:
        """Ends a session from a second connection, in one batch that checks first that the session is still running a request
        on the connection with this ``guid`` (best effort: the account may lack the permission)."""
        if not isinstance(spid, int) or isinstance(spid, bool) or spid <= 0 or not isinstance(guid, str) or not _GUID.fullmatch(guid):
            return
        second = None
        try:
            second = self._connect(5)
            cursor = second.cursor()
            # ``KILL`` takes no parameter: the session id is an integer the server gave and the guid is checked above
            cursor.execute(
                "IF EXISTS (SELECT 1 FROM sys.dm_exec_requests r JOIN sys.dm_exec_connections c ON c.session_id = r.session_id "
                f"WHERE r.session_id = {spid} AND c.connection_id = '{guid}') KILL {spid}"
            )
        except Exception:  # noqa: BLE001
            pass
        finally:
            if second is not None:
                try:
                    second.close()
                except Exception:  # noqa: BLE001
                    pass

    # ── Execute ─────────────────────────────────────────────────────

    async def execute_async(self, context: DataExplorerExecutionContext) -> DataExplorerResult:
        """Execute a SQL query against the SQL Server database."""
        start = time.monotonic()
        try:
            statement = prepare(context.query, context.parameters)
            read_only = is_read_only(context.options)
            limit = limit_of(context)

            def work(conn: Any, handle: Handle) -> list[RawSet]:
                if read_only:
                    return _in_read_only(conn, lambda: _run_batch(conn, statement, limit, handle))
                return _run_batch(conn, statement, limit, handle)

            sets = await self._run(context.signal, context.options, work)
            first = sets[0] if sets else RawSet(columns=[], column_types=[], rows=[])
            result = DataExplorerResult(
                success=True,
                source=context.options.name,
                language=context.options.language,
                default_output_format=context.options.default_output_format,
                execution_time=_elapsed(start),
                columns=first.columns,
                column_types=first.column_types,
                rows=first.rows,
                row_count=len(first.rows),
                truncated=False,
                error=None,
                affected_rows=first.affected_rows,
            )
            if len(sets) > 1:
                # A batch with several recordsets answers the first as the result and all of them as ``results``
                result.results = [_set_of(raw, start) for raw in sets]
            return result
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
            # a name one statement declares (``DECLARE @x``) is the script's own variable in the others too
            own = [name for text in statements for name in declared_names(text, "pyformat")]
            prepared = [prepare(text, context.parameters, own) for text in statements]
        except Exception as exc:  # noqa: BLE001
            exc.results = results  # type: ignore[attr-defined]
            raise
        read_only = is_read_only(context.options)
        limit = limit_of(context)

        def work(conn: Any, handle: Handle) -> None:
            def run() -> None:
                for index, statement in enumerate(prepared):
                    started = time.monotonic()
                    try:
                        # Each statement is one batch; every recordset of it is a result set, a batch with none gives one with the rows it changed
                        for raw in _run_batch(conn, statement, limit, handle):
                            results.append(_set_of(raw, started, statements[index]))
                    except OperationCancelled:
                        raise
                    except Exception as exc:  # noqa: BLE001
                        if handle.cancelled.is_set():
                            raise OperationCancelled() from None
                        raise BatchError(f"Statement {index + 1} failed: {_message_of(exc)}", results) from exc

            if read_only:
                _in_read_only(conn, run)
            else:
                _in_writable(conn, run)

        await self._run(context.signal, context.options, work)
        return results

    async def get_schema_async(self, options: DataExplorerProviderOptions) -> DataExplorerSchemaResult | None:
        """Return every table and view of every schema the account can see, with its columns."""
        rows = await self._run(None, options, lambda conn, handle: _catalog(conn, SCHEMA_SQL))
        return DataExplorerSchemaResult(source=options.name, tables=schema_tables_of(rows))

    # ── Describe, browse, count ─────────────────────────────────────

    async def describe_object_async(self, obj: DataExplorerObject, context: DataExplorerOperationContext) -> DataExplorerObjectDetails:
        ref = object_ref_of(obj.name, obj.namespace)
        names = [ref.schema, ref.table]

        def work(conn: Any, handle: Handle) -> DataExplorerObjectDetails:
            def run() -> DataExplorerObjectDetails:
                found = _catalog(conn, PROPERTIES_SQL, names)
                if not found:
                    raise ValueError(f"Unknown object: {obj.name}")
                columns = _catalog(conn, COLUMNS_SQL, names)
                indexes = _catalog(conn, INDEXES_SQL, names)
                foreign_keys = _catalog(conn, FOREIGN_KEYS_SQL, names)
                stats: CatalogRow | None = None
                try:
                    rows = _catalog(conn, STATS_SQL, names)
                    stats = rows[0] if rows else None
                except Exception:  # noqa: BLE001 - the partition statistics need a permission the account may lack: described without them
                    if handle.cancelled.is_set():
                        raise
                parts = describe_parts(columns, indexes, foreign_keys, found[0], stats)
                return DataExplorerObjectDetails(
                    source=context.options.name, object=obj, fields=parts.fields, indexes=parts.indexes,
                    references=parts.references, properties=parts.properties,
                )

            return _in_read_only(conn, run)

        return await self._run(context.signal, context.options, work)

    async def list_relations_async(self, request: DataExplorerRelationsRequest, context: DataExplorerOperationContext) -> DataExplorerRelationsResult:
        """The relations: one catalog query for the tables and columns, one for the keys, one for the foreign keys."""
        namespace = [request.namespace, request.namespace]

        def work(conn: Any, handle: Handle) -> DataExplorerRelationsResult:
            def run() -> DataExplorerRelationsResult:
                columns = _catalog(conn, RELATIONS_COLUMNS_SQL, namespace)
                keys = _catalog(conn, RELATIONS_KEYS_SQL, namespace)
                foreign_keys = _catalog(conn, RELATIONS_FOREIGN_KEYS_SQL, namespace)
                return relations_of(columns, keys, foreign_keys)

            return _in_read_only(conn, run)

        return await self._run(context.signal, context.options, work)

    async def describe_access_async(self, request: DataExplorerAccessRequest, context: DataExplorerOperationContext) -> DataExplorerAccessResult:
        """The account: ``SUSER_SNAME()``, ``USER_NAME()``, ``IS_SRVROLEMEMBER('sysadmin')``, the database permissions of
        ``fn_my_permissions(NULL, 'DATABASE')``, the database roles and ``HAS_PERMS_BY_NAME`` per table.  A query that fails
        (a catalog the account cannot read) becomes ``unknown`` and a note."""
        notes: list[str] = []

        def work(conn: Any, handle: Handle) -> DataExplorerAccessResult:
            def read(what: str, text: str) -> list[CatalogRow] | None:
                try:
                    return _catalog(conn, text)
                except Exception as error:  # noqa: BLE001 - becomes a note
                    if handle.cancelled.is_set():
                        raise
                    notes.append(f"Could not read {what}: {scrub_secrets(str(error) or type(error).__name__)}")
                    return None

            def run() -> DataExplorerAccessResult:
                identity_rows = read("the account", ACCESS_IDENTITY_SQL)
                permissions = read("the database permissions", ACCESS_DATABASE_PERMISSIONS_SQL)
                roles = read("the account's roles", ACCESS_ROLES_SQL)
                objects = read("the object permissions", ACCESS_OBJECTS_SQL)
                grants = read("the grants", ACCESS_GRANTS_SQL)
                return access_of(identity_rows[0] if identity_rows else None, permissions, roles, objects, grants, notes, request.allowed)

            return _in_read_only(conn, run)

        return await self._run(context.signal, context.options, work)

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

        def work(conn: Any, handle: Handle) -> DataExplorerBrowseResult:
            def run() -> DataExplorerBrowseResult:
                columns = _catalog(conn, BROWSE_COLUMNS_SQL, [ref.schema, ref.table])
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
                # The page bounds are integers written into the text, so the statement has no parameters: the driver applies no ``%``
                # formatting (a ``%`` in a name stays as it is) and the server can analyse the text for the declared type of each column
                text = f"SELECT {select} FROM {qualified_name(ref)} ORDER BY {', '.join(order)} OFFSET {(page - 1) * size} ROWS FETCH NEXT {size} ROWS ONLY"
                raw = _run_batch(conn, Prepared(text), None, handle)[0]
                total = _total_of(conn, ref.schema, ref.table, qualified_name(ref))
                return DataExplorerBrowseResult(
                    columns=raw.columns, rows=raw.rows, row_count=len(raw.rows), truncated=False, execution_time=_elapsed(started),
                    column_types=raw.column_types, page=page, size=size, total=total,
                )

            return _in_read_only(conn, run)

        return await self._run(context.signal, context.options, work)

    async def count_object_async(self, obj: DataExplorerObject, context: DataExplorerOperationContext) -> tuple[int, bool]:
        ref = object_ref_of(obj.name, obj.namespace)
        timeout = timeout_of(context.options)
        # The count gets half the time, so a table too big to count can still answer with the catalog's estimate
        count_options = context.options if timeout is None else dataclasses.replace(context.options, timeout=max(1000, timeout // 2))

        def work(conn: Any, handle: Handle) -> tuple[int, bool]:
            def run() -> tuple[int, bool]:
                if not _catalog(conn, BROWSE_COLUMNS_SQL, [ref.schema, ref.table]):
                    raise ValueError(f"Unknown object: {obj.name}")
                rows = _catalog(conn, f"SELECT COUNT_BIG(*) AS n FROM {qualified_name(ref)}")
                return int(rows[0]["n"]), False

            return _in_read_only(conn, run)

        try:
            return await self._run(context.signal, count_options, work)
        except Exception as exc:  # noqa: BLE001
            if (context.signal is not None and context.signal.is_set()) or isinstance(exc, OperationCancelled) or not _is_timeout(exc):
                raise
            estimate = await self._run(context.signal, context.options, lambda conn, handle: _estimate_of(conn, ref.schema, ref.table))
            if estimate is None:
                raise
            return estimate, True

    # ── Explain ─────────────────────────────────────────────────────

    async def explain_async(self, context: DataExplorerExecutionContext) -> DataExplorerPlan:
        statement = prepare(context.query, context.parameters)

        def work(conn: Any, handle: Handle) -> str:
            def run() -> str:
                # ``SET SHOWPLAN_XML ON`` makes the server answer the plan instead of running the next batch; each of the
                # three is a batch of its own, on one connection, in a transaction that is rolled back
                cursor = conn.cursor()
                cursor.execute("SET SHOWPLAN_XML ON")
                try:
                    if statement.values:
                        cursor.execute(statement.text, statement.values)
                    else:
                        cursor.execute(statement.text)
                    row = cursor.fetchone()
                    return "" if not row or row[0] is None else str(row[0])
                finally:
                    try:
                        conn.cursor().execute("SET SHOWPLAN_XML OFF")
                    except Exception:  # noqa: BLE001 - the transaction is rolled back and the connection closed next
                        pass

            return _in_read_only(conn, run)

        xml = await self._run(context.signal, context.options, work)
        plan = plan_tree_of(xml)
        if plan is not None:
            return DataExplorerPlan(source=context.options.name, format="tree", plan=plan, raw=xml)
        return DataExplorerPlan(source=context.options.name, format="text", text=xml, raw=xml)

    # ── Export ──────────────────────────────────────────────────────

    async def export_rows_async(
        self,
        context: DataExplorerExecutionContext,
        on_rows: Callable[[list[str] | None, list[Any]], Awaitable[None]],
    ) -> None:
        """Streams the rows of the first result set of a query in chunks of 500, one at a time: the thread reads on only
        after ``on_rows`` finished with the previous chunk."""
        statement = prepare(context.query, context.parameters)
        read_only = is_read_only(context.options)
        limit = limit_of(context)
        loop = asyncio.get_running_loop()

        def work(conn: Any, handle: Handle) -> None:
            def emit(columns: list[str], rows: list[list[Any]]) -> None:
                handle.wait_for(asyncio.run_coroutine_threadsafe(on_rows(columns, rows), loop))

            def run() -> None:
                cursor = _execute(conn, statement, None)
                if not cursor.description:
                    raise ValueError("Only a query that returns rows can be exported")
                names = [str(d[0]) for d in cursor.description]
                total = 0
                while True:
                    wanted = EXPORT_CHUNK_ROWS if limit is None else min(EXPORT_CHUNK_ROWS, limit - total)
                    if wanted <= 0:
                        _discard(conn)
                        break
                    rows = [_row_values(r) for r in cursor.fetchmany(wanted)]
                    if rows:
                        emit(names, rows)
                    total += len(rows)
                    if len(rows) < wanted:
                        break
                    if handle.cancelled.is_set():
                        raise OperationCancelled()

            if read_only:
                _in_read_only(conn, run)
            else:
                _in_writable(conn, run)

        await self._run(context.signal, context.options, work)


# ── Blocking helpers (run in the worker thread) ─────────────────────


def _session_of(conn: Any) -> tuple[int | None, str | None]:
    """The server's id of the connection's session and of its physical connection (the guid), for the ``KILL`` of a cancel.
    The guid needs ``VIEW SERVER STATE``; without it only the driver's cancel is used."""
    try:
        cursor = conn.cursor()
        cursor.execute("SELECT @@SPID")
        row = cursor.fetchone()
        spid = int(row[0]) if row else None
    except Exception:  # noqa: BLE001
        return None, None
    try:
        cursor = conn.cursor()
        cursor.execute("SELECT CAST(connection_id AS varchar(36)) FROM sys.dm_exec_connections WHERE session_id = @@SPID")
        row = cursor.fetchone()
        guid = str(row[0]) if row and row[0] is not None else None
    except Exception:  # noqa: BLE001 - no permission to read it
        guid = None
    return spid, (guid if guid is not None and _GUID.fullmatch(guid) else None)


def _discard(conn: Any) -> None:
    """Drops the rest of the running result (the driver's cancel)."""
    try:
        conn._conn.cancel()
    except Exception:  # noqa: BLE001 - there may be nothing left to cancel
        pass


def _in_read_only(conn: Any, run: Callable[[], T]) -> T:
    """A transaction that is always rolled back (SQL Server has no read-only one)."""
    conn.cursor().execute("BEGIN TRANSACTION")
    try:
        return run()
    finally:
        try:
            conn.cursor().execute("IF @@TRANCOUNT > 0 ROLLBACK TRANSACTION")
        except Exception:  # noqa: BLE001 - the connection is closed right after; the server rolls back an open transaction itself
            pass


def _in_writable(conn: Any, run: Callable[[], T]) -> T:
    """One transaction of a writable source: committed when ``run`` succeeds, rolled back when it fails."""
    conn.cursor().execute("BEGIN TRANSACTION")
    try:
        result = run()
        conn.cursor().execute("COMMIT TRANSACTION")
        return result
    except BaseException:
        try:
            conn.cursor().execute("IF @@TRANCOUNT > 0 ROLLBACK TRANSACTION")
        except Exception:  # noqa: BLE001 - the connection is closed right after
            pass
        raise


def _execute(conn: Any, statement: Prepared, args: list[Any] | None) -> Any:
    """Runs one batch and answers the cursor (``args`` are positional values for ``%s``, ``statement.values`` named ones)."""
    cursor = conn.cursor()
    if args is not None:
        cursor.execute(statement.text, tuple(args))
    elif statement.values:
        cursor.execute(statement.text, statement.values)
    else:
        cursor.execute(statement.text)
    return cursor


def _catalog(conn: Any, text: str, values: list[Any] | None = None) -> list[CatalogRow]:
    """The catalog rows of a query (objects, by column name), with the schema and table as bound parameters."""
    cursor = conn.cursor()
    if values:
        cursor.execute(text, tuple(values))
    else:
        cursor.execute(text)
    names = [str(d[0]) for d in (cursor.description or [])]
    return [dict(zip(names, row)) for row in cursor.fetchall()]


def _column_types(conn: Any, statement: Prepared, count: int) -> list[str | None]:
    """The declared type of each column (``varchar(120)``, ``decimal(10,2)``), asked of the server by analysing the statement
    (``sys.dm_exec_describe_first_result_set``).  ``None`` where the server cannot say or the statement has parameters
    (the driver fills those in, so the text the server sees is not the one analysed)."""
    if statement.values or count == 0:
        return [None] * count
    try:
        cursor = conn.cursor()
        cursor.execute(DESCRIBE_SQL, (statement.text,))
        names = [str(r[0]) if r[0] is not None else None for r in cursor.fetchall()]
    except Exception:  # noqa: BLE001 - the account may lack the permission, or the text cannot be analysed
        return [None] * count
    return names if len(names) == count else [None] * count


#: Every word that starts a T-SQL statement or joins two queries (the same list as the Node provider's ``STATEMENT_STARTERS``).
_STATEMENT_STARTERS = frozenset((
    "SELECT INSERT UPDATE DELETE MERGE EXEC EXECUTE DECLARE SET DROP CREATE ALTER TRUNCATE IF WHILE PRINT "
    "RAISERROR BEGIN USE WITH THROW WAITFOR DBCC KILL BULK BACKUP RESTORE GRANT REVOKE DENY OPEN CLOSE "
    "DEALLOCATE COMMIT ROLLBACK SAVE CHECKPOINT RECONFIGURE SHUTDOWN SETUSER READTEXT WRITETEXT UPDATETEXT GOTO "
    "RETURN BREAK CONTINUE RECEIVE SEND MOVE GET ENABLE DISABLE LOAD FETCH GO UNION EXCEPT INTERSECT INTO OUTPUT"
).split())

#: What holds no statement: comments, string literals, quoted and bracketed names (a ``'`` or ``]`` doubled inside is one more of them).
_NO_CODE = re.compile(r"--[^\n]*|/\*.*?(?:\*/|\Z)|N?'(?:[^']|'')*(?:'|\Z)|\"(?:[^\"]|\"\")*(?:\"|\Z)|\[(?:[^\]]|\]\])*(?:\]|\Z)", re.DOTALL)
_TOKEN = re.compile(r"[A-Za-z_@#][A-Za-z0-9_@#$]*|[();]|[^\sA-Za-z0-9_@#();]+|[0-9]+")


def is_single_select(text: str) -> bool:
    """Whether a batch is one plain ``SELECT`` and nothing else: it starts with ``SELECT``, has no ``;`` before its end and no word
    that starts a statement or joins queries outside parentheses (``OFFSET ... FETCH NEXT`` is let through).  Only then may the
    rest of its result be cancelled at the row cap, because no later statement of the batch is lost; every other text is read to
    its end and the rows past the cap dropped.  Conservative: a word that is also a column name only costs a read, never a lost
    statement."""
    code = _NO_CODE.sub(" ", text)
    tokens = _TOKEN.findall(code)
    depth = 0
    first = True
    for i, token in enumerate(tokens):
        if token == "(":
            depth += 1
            continue
        if token == ")":
            depth = max(0, depth - 1)
            continue
        if token == ";":
            if depth == 0 and i < len(tokens) - 1:
                return False
            continue
        word = token.upper()
        if not (token[0].isalpha() or token[0] == "_"):
            if first:
                return False
            continue
        if first:
            if word != "SELECT":
                return False
            first = False
            continue
        if depth > 0:
            continue
        if word == "FETCH" and i + 1 < len(tokens) and tokens[i + 1].upper() == "NEXT":
            continue
        if word in _STATEMENT_STARTERS:
            return False
    return not first


def _run_batch(conn: Any, statement: Prepared, limit: int | None, handle: Handle, args: list[Any] | None = None) -> list[RawSet]:
    """Runs one batch and reads every result set of it: at most ``limit`` rows of each (the rest is cancelled); a batch with
    no result set is a write and gives one set with the rows it changed."""
    cursor = _execute(conn, statement, args)
    sets: list[RawSet] = []
    affected = 0
    while True:
        if cursor.description:
            names = [str(d[0]) for d in cursor.description]
            # The types are asked for after the batch was read (below): a second statement on this connection while rows are still
            # waiting in the first cursor drops them (a real SQL Server answered every read with no rows)
            rows = [_row_values(r) for r in (cursor.fetchmany(limit) if limit is not None else cursor.fetchall())]
            sets.append(RawSet(columns=names, column_types=[None] * len(names), rows=rows))
            if limit is not None and len(rows) >= limit:
                if is_single_select(statement.text):
                    # The rest of the result is not wanted and nothing follows it: the statement is cancelled
                    _discard(conn)
                    break
                # A batch may hold statements after this one (an ``INSERT`` behind a ``SELECT``): cancelling would skip them
                # without a word.  The rows past the cap are read and dropped (memory stays bounded; the server's work is not)
                while cursor.fetchmany(1000):
                    if handle.cancelled.is_set():
                        raise OperationCancelled()
        elif isinstance(cursor.rowcount, int) and cursor.rowcount > 0:
            affected += cursor.rowcount
        if handle.cancelled.is_set():
            raise OperationCancelled()
        try:
            more = cursor.nextset()
        except Exception:  # noqa: BLE001 - after a cancel the driver has nothing more to give
            more = None
        if not more:
            break
    if not sets:
        return [RawSet(columns=[], column_types=[], rows=[], affected_rows=affected)]
    sets[0].column_types = _column_types(conn, statement, len(sets[0].columns))
    return sets


def _estimate_of(conn: Any, schema: str, table: str) -> int | None:
    """The catalog's row estimate (a view has none, and the account may lack the permission), or ``None``."""
    try:
        rows = _catalog(conn, ESTIMATE_SQL, [schema, table])
    except Exception:  # noqa: BLE001
        return None
    value = rows[0].get("estimated_rows") if rows else None
    return int(value + 0.5) if isinstance(value, (int, float)) and value >= 0 else None


def _total_of(conn: Any, schema: str, table: str, qualified: str) -> int:
    """The total of a browsed object: the catalog's estimate for a big table, an exact count for a small one."""
    estimate = _estimate_of(conn, schema, table)
    if estimate is not None and estimate >= ESTIMATE_FROM_ROWS:
        return estimate
    rows = _catalog(conn, f"SELECT COUNT_BIG(*) AS n FROM {qualified}")
    return int(rows[0]["n"])


# ── Helpers ─────────────────────────────────────────────────────────


def time_text(value: datetime.time) -> str:
    """A ``time`` as SQL Server writes it: ``HH:mm:ss`` and the fraction (up to 100 ns; the driver keeps microseconds) with its trailing
    zeros trimmed, no fraction when there is none: ``03:04:05.1234567`` is ``03:04:05.1234567``, ``03:04:05.500000`` is ``03:04:05.5``."""
    fraction = f"{value.microsecond * 10:07d}".rstrip("0")
    return f"{value.hour:02d}:{value.minute:02d}:{value.second:02d}" + (f".{fraction}" if fraction else "")


def _row_values(row: Any) -> list[Any]:
    """The values of one row as the other servers give them: a ``time`` as its SQL Server text, a ``uniqueidentifier`` in lower
    case with dashes (``str`` of a ``UUID`` is that already; a driver that answers text gets it lower-cased)."""
    values = list(row)
    for i, value in enumerate(values):
        if isinstance(value, datetime.time):
            values[i] = time_text(value)
        elif isinstance(value, uuid.UUID):
            values[i] = str(value)
    return values


def _elapsed(start: float) -> int:
    return int((time.monotonic() - start) * 1000)


def _message_of(exc: BaseException) -> str:
    """The server's message of an error (``pymssql`` errors carry ``(code, message bytes)``)."""
    args = getattr(exc, "args", ())
    if len(args) >= 2 and isinstance(args[0], int):
        message = args[1]
        text = message.decode("utf-8", "replace") if isinstance(message, (bytes, bytearray)) else str(message)
        # The driver appends its own state lines after the server's message
        first = text.split("DB-Lib error", 1)[0].strip()
        return first or text
    return str(exc) or type(exc).__name__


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
