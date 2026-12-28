"""SQLite-backed Data Explorer provider."""

from __future__ import annotations

import asyncio
import datetime
import decimal
import sqlite3
import time
from typing import Any, Awaitable, Callable

from qodalis_cli_server_abstractions import (
    DataExplorerAccessAccount,
    DataExplorerAccessObject,
    DataExplorerAccessRequest,
    DataExplorerAccessResult,
    DataExplorerAccessServer,
    DataExplorerAccessSummary,
    DataExplorerBrowseRequest,
    DataExplorerBrowseResult,
    DataExplorerExecutionContext,
    DataExplorerField,
    DataExplorerIndex,
    DataExplorerObject,
    DataExplorerObjectDetails,
    DataExplorerOperationContext,
    DataExplorerPlan,
    DataExplorerPlanNode,
    DataExplorerProperty,
    DataExplorerProviderOptions,
    DataExplorerReference,
    DataExplorerRelationsRequest,
    DataExplorerRelationsResult,
    DataExplorerResult,
    DataExplorerResultSet,
    DataExplorerSchemaColumn,
    DataExplorerSchemaResult,
    DataExplorerSchemaTable,
    IDataExplorerProvider,
    bind_named_parameters,
    declared_names,
    has_parameters,
)

from . import sql_engine as engine
from .sql_engine import Cancelled, EngineSet, EngineStatement, EngineTarget, Handle
from .sql_relations import SqliteAccessFacts, read_access_facts, read_relation_rows, relations_of
from .sql_runner import emit_to, run_in_thread


def _sqlite_value(value: Any) -> Any:
    """A parameter value as SQLite takes it."""
    if isinstance(value, (datetime.datetime, datetime.date, datetime.time)):
        return value.isoformat()
    if isinstance(value, bool):
        return 1 if value else 0
    if isinstance(value, decimal.Decimal):
        return float(value)
    return value


def prepare(query: str, given: dict[str, Any] | None, script_declared: list[str] | None = None) -> EngineStatement:
    """Binds the request's named parameters into one statement (an array expands to a list, a missing value is an error
    with ``code == "missing_parameter"``; ``:name`` and ``$name`` keep working; a statement without parameters runs as it
    is)."""
    text = query
    params: dict[str, Any] = {}
    if has_parameters(given):
        bound = bind_named_parameters(query, given, "named", script_declared)
        text = bound.sql
        # SQLite binds numbers, strings, bytes and None only: dates as ISO strings, booleans as 0/1
        params = {k: _sqlite_value(v) for k, v in {**(given or {}), **bound.values}.items() if not isinstance(v, (list, tuple))}
    return EngineStatement(text=text, params=params)


def _limit_of(context: Any) -> int:
    """Rows to read for a request: one past the cap, so the server can tell the result was cut; 0 means no cap."""
    return 0 if context.max_rows is None else int(context.max_rows) + 1


def _set_of(item: EngineSet) -> DataExplorerResultSet:
    return DataExplorerResultSet(
        columns=item.columns,
        rows=item.rows,
        row_count=item.row_count,
        truncated=False,
        execution_time=item.execution_time,
        column_types=item.column_types,
        affected_rows=item.affected_rows,
        statement=item.statement,
    )


class SqlDataExplorerProvider(IDataExplorerProvider):
    """Executes SQL queries against a SQLite database.  The work runs in a thread, so a long statement does not block the
    server, and a cancel or timeout stops it on the database with ``Connection.interrupt()``."""

    #: Browse by page and sort, named parameters.  A cancelled request is stopped on the database (``interrupt``).
    capabilities = {"browse": "page", "browse_sort": True, "cancel": "database", "parameters": True}

    def __init__(self, filename: str = ":memory:") -> None:
        self._filename = filename

    def dispose(self) -> None:
        """Nothing is kept between requests (every request opens and closes its own connection); here for parity with the
        other servers."""

    async def dispose_async(self) -> None:
        self.dispose()

    def quote_name(self, name: str) -> str:
        """A name quoted for SQLite, for the server's case fixing of names a query wrote without quotes."""
        return engine.quote_ident(name)

    def _target(self, options: Any) -> EngineTarget:
        return EngineTarget(filename=self._filename, read_only=getattr(options, "read_only", True) is not False)

    async def _run(self, options: Any, force_read_only: bool, signal: Any, work: Callable[[Any, Handle], Any]) -> Any:
        """Opens the database in a thread, runs ``work(conn, handle)`` and closes it again."""
        target = self._target(options)

        def job(handle: Handle) -> Any:
            conn = engine.open_database(target, force_read_only, handle)
            try:
                return work(conn, handle)
            except Cancelled:
                raise
            except Exception:
                if handle.cancelled:
                    raise Cancelled() from None
                raise
            finally:
                handle.detach()
                conn.close()

        return await run_in_thread(job, signal)

    async def execute_async(self, context: DataExplorerExecutionContext) -> DataExplorerResult:
        """Execute a SQL query against the SQLite database."""
        start = time.monotonic()
        try:
            statement = prepare(context.query, context.parameters)
            item: EngineSet = await self._run(
                context.options, False, context.signal,
                lambda conn, handle: engine.run_statement(conn, statement, _limit_of(context), handle),
            )
            return DataExplorerResult(
                success=True,
                source=context.options.name,
                language=context.options.language,
                default_output_format=context.options.default_output_format,
                execution_time=int((time.monotonic() - start) * 1000),
                columns=item.columns,
                rows=item.rows,
                row_count=item.row_count,
                truncated=False,
                error=None,
                column_types=item.column_types,
                affected_rows=item.affected_rows,
            )
        except Cancelled:
            raise
        except Exception as exc:
            if context.signal is not None and context.signal.is_set():
                raise
            failed = DataExplorerResult(
                success=False,
                source=context.options.name,
                language=context.options.language,
                default_output_format=context.options.default_output_format,
                execution_time=int((time.monotonic() - start) * 1000),
                columns=None,
                rows=[],
                row_count=0,
                truncated=False,
                error=str(exc),
            )
            if getattr(exc, "code", None) == "missing_parameter":
                failed.error_code = "missing_parameter"
            return failed

    async def get_schema_async(self, options: DataExplorerProviderOptions) -> DataExplorerSchemaResult | None:
        """Return the database schema (tables, views, and their columns)."""
        raw = await self._run(options, True, None, lambda conn, handle: engine.read_schema(conn))
        tables = [
            DataExplorerSchemaTable(
                name=t["name"],
                type=t["type"],
                columns=[DataExplorerSchemaColumn(name=c["name"], type=c["type"], nullable=c["nullable"], primary_key=c["primary_key"]) for c in t["columns"]],
            )
            for t in raw
        ]
        return DataExplorerSchemaResult(source=options.name, tables=tables)

    async def execute_batch_async(self, context: DataExplorerExecutionContext, statements: list[str]) -> list[DataExplorerResultSet]:
        """Runs the statements on one connection inside one transaction (rolled back for a read-only source, committed
        otherwise); a failing statement raises an error whose ``results`` holds the sets that completed."""
        # a name one statement declares is the script's own variable in the others too
        own = [name for s in statements for name in declared_names(s, "named")]
        prepared = [prepare(s, context.parameters, own) for s in statements]
        read_only = getattr(context.options, "read_only", True) is not False
        try:
            sets: list[EngineSet] = await self._run(
                context.options, False, context.signal,
                lambda conn, handle: engine.run_batch(conn, read_only, prepared, _limit_of(context), handle),
            )
        except Exception as err:
            done = getattr(err, "results", None)
            if isinstance(done, list):
                err.results = [_set_of(s) for s in done]  # type: ignore[attr-defined]
            raise
        return [_set_of(s) for s in sets]

    async def list_relations_async(self, request: DataExplorerRelationsRequest, context: DataExplorerOperationContext) -> DataExplorerRelationsResult:
        """The relations: one query for the tables and columns, one for the unique indexes, one for the foreign keys
        (table-valued pragmas joined to the catalog)."""
        rows = await self._run(context.options, True, context.signal, lambda conn, handle: read_relation_rows(conn))
        return relations_of(rows)

    async def describe_access_async(self, request: DataExplorerAccessRequest, context: DataExplorerOperationContext) -> DataExplorerAccessResult:
        """SQLite has no accounts: the report is about the file.  ``account.name`` is the file's name (``:memory:`` for a memory
        database).  The account may read everything it can open, so ``read`` is ``all``; ``write`` is ``all`` when the file is
        writable on disk and ``none`` when it is not, ``ddl`` is ``yes`` exactly then, ``admin`` is ``no``.  Per object: ``select``,
        and ``insert``, ``update`` and ``delete`` on a table of a writable file.  The source's own ``read_only`` is a separate
        layer (``read_only_source``)."""
        objects = await request.objects()
        filename = self._filename
        facts: SqliteAccessFacts = await self._run(context.options, True, context.signal, lambda conn, handle: read_access_facts(conn, filename))
        items = [
            DataExplorerAccessObject(
                object=o.name,
                privileges=["select"] if o.type == "view" or not facts.writable else ["select", "insert", "update", "delete"],
            )
            for o in objects
        ]
        note = (
            "SQLite has no accounts: this is an in-memory database."
            if facts.memory
            else f"SQLite has no accounts: the rights are those the file system gives the server on {facts.name}."
        )
        return DataExplorerAccessResult(
            account=DataExplorerAccessAccount(name=facts.name),
            server=DataExplorerAccessServer(product="SQLite", version=facts.version),
            summary=DataExplorerAccessSummary(read="all", write="all" if facts.writable else "none", ddl="yes" if facts.writable else "no", admin="no"),
            objects=items,
            notes=[note],
        )

    async def describe_object_async(self, obj: DataExplorerObject, context: DataExplorerOperationContext) -> DataExplorerObjectDetails:
        raw = await self._run(context.options, True, context.signal, lambda conn, handle: engine.describe(conn, obj.name))
        return DataExplorerObjectDetails(
            source=context.options.name,
            object=obj,
            fields=[
                DataExplorerField(
                    name=f["name"], type=f["type"], nullable=f["nullable"], key=f.get("key"), default=f.get("default"),
                    references=f.get("references"),
                )
                for f in raw["fields"]
            ],
            indexes=[DataExplorerIndex(name=i["name"], fields=i["fields"], unique=i["unique"], primary=i["primary"], type=i.get("type")) for i in raw["indexes"]],
            references=[DataExplorerReference(fields=r["fields"], object=r["object"], referenced_fields=r["referenced_fields"]) for r in raw["references"]],
            properties=[DataExplorerProperty(name=p["name"], value=p["value"]) for p in raw["properties"]],
        )

    async def browse_object_async(
        self,
        obj: DataExplorerObject,
        request: DataExplorerBrowseRequest,
        fields: list[str] | None,
        context: DataExplorerOperationContext,
    ) -> DataExplorerBrowseResult:
        raw = await self._run(
            context.options, True, context.signal,
            lambda conn, handle: engine.browse(conn, obj.name, fields, request.page or 1, request.size or 50, request.sort),
        )
        return DataExplorerBrowseResult(**raw)

    async def count_object_async(self, obj: DataExplorerObject, context: DataExplorerOperationContext) -> tuple[int, bool]:
        return await self._run(context.options, True, context.signal, lambda conn, handle: engine.count(conn, obj.name))  # type: ignore[no-any-return]

    async def explain_async(self, context: DataExplorerExecutionContext) -> DataExplorerPlan:
        statement = prepare(context.query, context.parameters)
        raw = await self._run(context.options, True, context.signal, lambda conn, handle: engine.explain(conn, statement))

        def node(item: dict[str, Any]) -> DataExplorerPlanNode:
            return DataExplorerPlanNode(label=item["label"], detail=item.get("detail"), children=[node(c) for c in item["children"]])

        return DataExplorerPlan(source=context.options.name, format="tree", raw=raw["raw"], plan=node(raw["plan"]))

    async def export_rows_async(
        self,
        context: DataExplorerExecutionContext,
        on_rows: Callable[[list[str] | None, list[Any]], Awaitable[None]],
    ) -> None:
        """Streams the rows of a query in chunks of 500, one at a time: the thread reads on only after ``on_rows`` finished
        with the previous chunk."""
        statement = prepare(context.query, context.parameters)
        loop = asyncio.get_running_loop()

        def work(conn: sqlite3.Connection, handle: Handle) -> int:
            return engine.export_rows(conn, statement, _limit_of(context), handle, emit_to(handle, loop, on_rows))

        await self._run(context.options, False, context.signal, work)
