"""SQLite-backed Data Explorer provider."""

from __future__ import annotations

import datetime
import decimal
import sqlite3
import time
from typing import Any

from qodalis_cli_server_abstractions import (
    bind_named_parameters,
    has_parameters,
    DataExplorerExecutionContext,
    DataExplorerProviderOptions,
    DataExplorerResult,
    DataExplorerSchemaColumn,
    DataExplorerSchemaResult,
    DataExplorerSchemaTable,
    IDataExplorerProvider,
)


def _sqlite_value(value: Any) -> Any:
    """A parameter value as SQLite takes it."""
    if isinstance(value, (datetime.datetime, datetime.date, datetime.time)):
        return value.isoformat()
    if isinstance(value, bool):
        return 1 if value else 0
    if isinstance(value, decimal.Decimal):
        return float(value)
    return value


class SqlDataExplorerProvider(IDataExplorerProvider):
    """Executes SQL queries against a SQLite database."""

    def __init__(self, filename: str = ":memory:") -> None:
        self._filename = filename

    async def execute_async(
        self, context: DataExplorerExecutionContext
    ) -> DataExplorerResult:
        """Execute a SQL query against the SQLite database."""
        start = time.monotonic()
        conn: sqlite3.Connection | None = None
        try:
            # ``@name`` parameters: an array expands to a list, a missing one is an error (``:name`` and ``$name`` keep
            # working as before); a query without parameters runs as it is
            text = context.query
            args: Any = context.parameters or {}
            if has_parameters(context.parameters):
                bound = bind_named_parameters(context.query, context.parameters, "named")
                text = bound.sql
                # SQLite binds numbers, strings, bytes and None only: dates as ISO strings, booleans as 0/1
                args = {k: _sqlite_value(v) for k, v in {**context.parameters, **bound.values}.items() if not isinstance(v, (list, tuple))}
            conn = sqlite3.connect(self._filename)
            conn.row_factory = sqlite3.Row
            # Read-only sources (the default): SQLite refuses every write on
            # this connection (read with getattr: older abstractions have no
            # read_only option)
            if getattr(context.options, "read_only", True) is not False:
                conn.execute("PRAGMA query_only = ON")
            cursor = conn.cursor()
            cursor.execute(text, args)

            if cursor.description:
                columns = [desc[0] for desc in cursor.description]
                rows_raw = cursor.fetchall()
                rows = [list(row) for row in rows_raw]
                return DataExplorerResult(
                    success=True,
                    source=context.options.name,
                    language=context.options.language,
                    default_output_format=context.options.default_output_format,
                    execution_time=int((time.monotonic() - start) * 1000),
                    columns=columns,
                    rows=rows,
                    row_count=len(rows),
                    truncated=False,
                    error=None,
                )
            else:
                conn.commit()
                return DataExplorerResult(
                    success=True,
                    source=context.options.name,
                    language=context.options.language,
                    default_output_format=context.options.default_output_format,
                    execution_time=int((time.monotonic() - start) * 1000),
                    columns=["changes"],
                    rows=[[cursor.rowcount]],
                    row_count=1,
                    truncated=False,
                    error=None,
                )
        except Exception as exc:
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
        finally:
            if conn is not None:
                conn.close()

    async def get_schema_async(
        self, options: DataExplorerProviderOptions
    ) -> DataExplorerSchemaResult | None:
        """Return the database schema (tables, views, and their columns)."""
        conn: sqlite3.Connection | None = None
        try:
            conn = sqlite3.connect(self._filename)
            cursor = conn.cursor()

            cursor.execute(
                "SELECT name, type FROM sqlite_master "
                "WHERE type IN ('table', 'view') AND name NOT LIKE 'sqlite_%' "
                "ORDER BY name"
            )
            table_rows = cursor.fetchall()

            tables: list[DataExplorerSchemaTable] = []
            for table_name, table_type in table_rows:
                cursor.execute(f'PRAGMA table_info("{table_name}")')
                col_rows = cursor.fetchall()
                columns = [
                    DataExplorerSchemaColumn(
                        name=row[1],
                        type=row[2] or "TEXT",
                        nullable=row[3] == 0,
                        primary_key=row[5] > 0,
                    )
                    for row in col_rows
                ]
                tables.append(DataExplorerSchemaTable(
                    name=table_name,
                    type=table_type,
                    columns=columns,
                ))

            return DataExplorerSchemaResult(source=options.name, tables=tables)
        finally:
            if conn is not None:
                conn.close()
