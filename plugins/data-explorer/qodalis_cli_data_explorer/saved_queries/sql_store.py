"""Saved queries in a table of a database of the databases plugin (PostgreSQL, MySQL, SQL Server, SQLite): table
``<prefix>DataExplorerSavedQueries`` (default ``QcliDataExplorerSavedQueries``), created by the migration source
``qcli-data-explorer``."""

from __future__ import annotations

import asyncio
import json
import uuid
from typing import Any, Optional, Sequence

from qodalis_cli_databases import CliMigration, CodeSource, code_source, quote_ident, quote_table, table_exists
from qodalis_cli_databases.connection import CliSqlConnection, CliSqlSession
from qodalis_cli_databases.dialects import TRANSACTION
from qodalis_cli_databases.runner import CliMigrationDatabaseOptions, CliMigrationRunner, CliMigrationRunOptions
from qodalis_cli_server_abstractions import CliTableNameOptions, qcli_table_name

from .memory_store import now_iso
from .store import (
    DataExplorerSavedQueryStore,
    SavedQuery,
    SavedQueryFilter,
    SavedQueryInput,
    SavedQueryOwner,
    SavedQueryUpdate,
)

#: The migration source of the saved queries table (``qcli-data-explorer``).
SAVED_QUERIES_MIGRATION_SOURCE = "qcli-data-explorer"

#: The base name of the table; the full name is the prefix (default ``Qcli``) + ``DataExplorerSavedQueries``.
SAVED_QUERIES_TABLE = "DataExplorerSavedQueries"

_TYPES = {
    "postgres": {"key": "varchar(64)", "name": "varchar(200)", "text": "varchar(1000)", "long": "text", "time": "varchar(30)", "int": "integer"},
    "mysql": {"key": "varchar(64)", "name": "varchar(200)", "text": "varchar(1000)", "long": "longtext", "time": "varchar(30)", "int": "int"},
    "mssql": {"key": "nvarchar(64)", "name": "nvarchar(200)", "text": "nvarchar(1000)", "long": "nvarchar(max)", "time": "varchar(30)", "int": "int"},
    "sqlite": {"key": "TEXT", "name": "TEXT", "text": "TEXT", "long": "TEXT", "time": "TEXT", "int": "INTEGER"},
}

#: The columns, in the order the statements use them.  ``Token`` is internal: a nonce each write leaves, so a writer can
#: tell its update won (the databases plugin's ``query`` returns rows, not an affected-row count).
_COLUMNS = (
    "Id", "Name", "Description", "Source", "Language", "Query", "Parameters", "Shared", "OwnerId", "OwnerName",
    "CreatedAt", "UpdatedAt", "Version", "Token",
)


def saved_queries_migrations(
    table_prefix: Optional[str] = None, schema: Optional[str] = None, tables: Optional[dict[str, str]] = None,
) -> CodeSource:
    """The saved queries table as a migration (source ``qcli-data-explorer``)."""
    table = qcli_table_name(SAVED_QUERIES_TABLE, CliTableNameOptions(table_prefix=table_prefix, tables=dict(tables or {}), schema=schema))

    async def up(db: CliSqlSession) -> None:
        d = db.dialect
        t = _TYPES[d]

        def q(name: str) -> str:
            return quote_ident(d, name)

        if await table_exists(db, table, schema):
            return

        def col(name: str, kind: str, nullable: bool = False) -> str:
            return f"{q(name)} {t[kind]} {'NULL' if nullable else 'NOT NULL'}"

        qualified = quote_table(d, table, schema)
        columns = [
            col("Id", "key"), col("Name", "name"), col("Description", "text"), col("Source", "name", True),
            col("Language", "key"), col("Query", "long"), col("Parameters", "long", True), col("Shared", "int"),
            col("OwnerId", "name"), col("OwnerName", "name"), col("CreatedAt", "time"), col("UpdatedAt", "time"),
            col("Version", "int"), col("Token", "key", True),
            f"CONSTRAINT {q('PK_' + table)} PRIMARY KEY ({q('Id')})",
        ]
        await db.exec(f"CREATE TABLE {qualified} ({', '.join(columns)})")
        await db.exec(f"CREATE INDEX {q(f'IX_{table}_OwnerId')} ON {qualified} ({q('OwnerId')})")
        await db.exec(f"CREATE INDEX {q(f'IX_{table}_Source')} ON {qualified} ({q('Source')})")

    async def down(db: CliSqlSession) -> None:
        if await table_exists(db, table, schema):
            await db.exec(f"DROP TABLE {quote_table(db.dialect, table, schema)}")

    return code_source(SAVED_QUERIES_MIGRATION_SOURCE, [CliMigration("1", "saved queries table", up, down)])


def _json(value: Any) -> Optional[dict[str, Any]]:
    try:
        parsed = None if value is None else json.loads(str(value))
    except ValueError:
        return None
    return parsed if isinstance(parsed, dict) else None


def _record_of(row: dict[str, Any]) -> SavedQuery:
    return SavedQuery(
        id=str(row["Id"]),
        name=str(row["Name"]),
        description=str(row.get("Description") or ""),
        source=None if row.get("Source") is None else str(row["Source"]),
        language=str(row["Language"]),
        query=str(row["Query"]),
        parameters=_json(row.get("Parameters")) or None,
        shared=int(row["Shared"]) == 1,
        owner_id=str(row["OwnerId"]),
        owner_name=str(row.get("OwnerName") or ""),
        created_at=str(row["CreatedAt"]),
        updated_at=str(row["UpdatedAt"]),
        version=int(row["Version"] or 0),
    )


def _marks(n: int) -> str:
    return ", ".join("?" for _ in range(n))


def _like_pattern(text: str) -> str:
    """A LIKE pattern for "contains ``text``", with ``!`` as the escape character (the one escape every dialect reads the
    same)."""
    escaped = "".join(f"!{c}" if c in "!%_[" else c for c in text.lower())
    return f"%{escaped}%"


class SqlSavedQueryStore(DataExplorerSavedQueryStore):
    """Saved queries in a table of a database.  Every value is a bound parameter and every identifier is quoted by the
    databases plugin's helpers.  Dates are ISO 8601 UTC text.  An update is ``UPDATE ... WHERE Id = ? AND Version = ?``,
    so a lost race is a conflict and never an overwrite.  Needs the schema first: :meth:`ready` applies the migration
    source (or let the databases plugin apply it: ``store.migration_source``)."""

    kind = "database"

    def __init__(
        self,
        connection: CliSqlConnection,
        *,
        table_prefix: Optional[str] = None,
        schema: Optional[str] = None,
        tables: Optional[dict[str, str]] = None,
        history: Optional[CliMigrationDatabaseOptions] = None,
    ) -> None:
        self.connection = connection
        self._schema = schema
        self._table = qcli_table_name(SAVED_QUERIES_TABLE, CliTableNameOptions(table_prefix=table_prefix, tables=dict(tables or {}), schema=schema))
        #: The table's migrations, to add to the databases plugin's runner for the database.
        self.migration_source = saved_queries_migrations(table_prefix, schema, tables)
        self._history = history or CliMigrationDatabaseOptions(connection, table_prefix=table_prefix, schema=schema)
        self._ready = False
        self._lock: asyncio.Lock | None = None

    async def ready(self) -> None:
        if self._ready:
            return
        if self._lock is None:
            self._lock = asyncio.Lock()
        async with self._lock:
            if self._ready:
                return
            # Only this plugin's schema: its source, applied by itself next to the host's migrations
            runner = CliMigrationRunner("data-explorer", self._history)
            runner.add_source(self.migration_source)
            run = await runner.up(CliMigrationRunOptions(trigger="startup", wait=True))
            if getattr(run, "status", None) == "failed":
                raise RuntimeError(f"saved queries schema: {getattr(run, 'error', '')}")
            self._ready = True

    async def _session(self, fn: Any) -> Any:
        await self.ready()
        async with self.connection.session() as db:
            return await fn(db, quote_table(db.dialect, self._table, self._schema), lambda name: quote_ident(db.dialect, name))

    async def _tx(self, fn: Any) -> Any:
        async def run(db: CliSqlSession, t: str, q: Any) -> Any:
            tx = TRANSACTION[db.dialect]
            await db.exec(tx["begin"])
            try:
                result = await fn(db, t, q)
                await db.exec(tx["commit"])
                return result
            except BaseException:
                try:
                    await db.exec(tx["rollback"])
                except Exception:  # noqa: BLE001 - the original error wins
                    pass
                raise

        return await self._session(run)

    async def list(self, filter: SavedQueryFilter) -> tuple[list[SavedQuery], int]:
        async def run(db: CliSqlSession, t: str, q: Any) -> tuple[list[SavedQuery], int]:
            # The same rule as ``matches_filter``, in SQL: own, or shared and visible by source, language or (managers)
            # orphaned source
            params: list[Any] = []

            def in_list(column: str, values: Sequence[str], negate: bool = False) -> str:
                if not values:
                    return "1 = 1" if negate else "1 = 0"
                params.extend(values)
                return f"{q(column)} {'NOT IN' if negate else 'IN'} ({_marks(len(values))})"

            def own() -> str:
                params.append(filter.user_id)
                return f"{q('OwnerId')} = ?"

            def shared_visible() -> str:
                parts = [
                    f"({q('Source')} IS NOT NULL AND {in_list('Source', filter.sources)})",
                    f"({q('Source')} IS NULL AND {in_list('Language', filter.languages)})",
                ]
                if filter.manage:
                    parts.append(f"({q('Source')} IS NOT NULL AND {in_list('Source', filter.known_sources, True)})")
                return f"({q('Shared')} = 1 AND ({' OR '.join(parts)}))"

            where: list[str] = []
            if filter.scope == "mine":
                where.append(own())
            elif filter.scope == "shared":
                where.append(f"({q('Shared')} = 1 AND ({own()} OR {shared_visible()}))")
            else:
                where.append(f"({own()} OR {shared_visible()})")
            if filter.source is not None:
                params.append(filter.source)
                by_source = f"{q('Source')} = ?"
                if filter.source_language is not None:
                    params.append(filter.source_language)
                    where.append(f"({by_source} OR ({q('Source')} IS NULL AND {q('Language')} = ?))")
                else:
                    where.append(by_source)
            if filter.q:
                pattern = _like_pattern(filter.q)
                params.extend([pattern, pattern])
                where.append(f"(LOWER({q('Name')}) LIKE ? ESCAPE '!' OR LOWER({q('Description')}) LIKE ? ESCAPE '!')")
            clause = " AND ".join(where)
            counted = await db.query(f"SELECT COUNT(*) AS {q('N')} FROM {t} WHERE {clause}", list(params))
            total = int((counted[0].get("N") if counted else 0) or 0)
            skip = (filter.page - 1) * filter.size
            order = f"ORDER BY LOWER({q('Name')}) ASC, {q('UpdatedAt')} DESC, {q('Id')} ASC"
            if db.dialect == "mssql":
                paging, values = " OFFSET ? ROWS FETCH NEXT ? ROWS ONLY", [skip, filter.size]
            else:
                paging, values = " LIMIT ? OFFSET ?", [filter.size, skip]
            rows = await db.query(
                f"SELECT {', '.join(q(c) for c in _COLUMNS)} FROM {t} WHERE {clause} {order}{paging}", [*params, *values],
            )
            return [_record_of(r) for r in rows], total

        return await self._session(run)

    async def get(self, id: str) -> Optional[SavedQuery]:
        async def run(db: CliSqlSession, t: str, q: Any) -> Optional[SavedQuery]:
            rows = await db.query(f"SELECT {', '.join(q(c) for c in _COLUMNS)} FROM {t} WHERE {q('Id')} = ?", [id])
            return _record_of(rows[0]) if rows else None

        return await self._session(run)

    async def create(self, input: SavedQueryInput, owner: SavedQueryOwner) -> SavedQuery:
        now = now_iso()
        record = SavedQuery(
            id=str(uuid.uuid4()),
            name=input.name,
            description=input.description,
            source=input.source,
            language=input.language,
            query=input.query,
            parameters=input.parameters or None,
            shared=input.shared,
            owner_id=owner.id,
            owner_name=owner.name,
            created_at=now,
            updated_at=now,
            version=1,
        )

        async def run(db: CliSqlSession, t: str, q: Any) -> None:
            await db.query(
                f"INSERT INTO {t} ({', '.join(q(c) for c in _COLUMNS)}) VALUES ({_marks(len(_COLUMNS))})",
                [
                    record.id, record.name, record.description, record.source, record.language, record.query,
                    json.dumps(record.parameters) if record.parameters else None, 1 if record.shared else 0,
                    record.owner_id, record.owner_name, record.created_at, record.updated_at, record.version, None,
                ],
            )

        await self._session(run)
        return record

    async def update(self, id: str, input: SavedQueryInput, expected_version: int) -> SavedQueryUpdate:
        token = str(uuid.uuid4())
        updated_at = now_iso()

        # One transaction: the UPDATE holds the row until the SELECT has read it, so a token that is ours means our update won
        async def run(db: CliSqlSession, t: str, q: Any) -> SavedQueryUpdate:
            assignments = ", ".join(
                f"{q(c)} = ?" for c in ("Name", "Description", "Source", "Language", "Query", "Parameters", "Shared", "UpdatedAt", "Version", "Token")
            )
            await db.query(
                f"UPDATE {t} SET {assignments} WHERE {q('Id')} = ? AND {q('Version')} = ?",
                [
                    input.name, input.description, input.source, input.language, input.query,
                    json.dumps(input.parameters) if input.parameters else None, 1 if input.shared else 0,
                    updated_at, expected_version + 1, token, id, expected_version,
                ],
            )
            rows = await db.query(f"SELECT {', '.join(q(c) for c in _COLUMNS)} FROM {t} WHERE {q('Id')} = ?", [id])
            if not rows:
                return SavedQueryUpdate(ok=False, reason="missing")
            if rows[0].get("Token") == token:
                return SavedQueryUpdate(ok=True, query=_record_of(rows[0]))
            return SavedQueryUpdate(ok=False, reason="conflict", current=_record_of(rows[0]))

        return await self._tx(run)

    async def delete(self, id: str) -> bool:
        async def run(db: CliSqlSession, t: str, q: Any) -> bool:
            rows = await db.query(f"SELECT {q('Id')} FROM {t} WHERE {q('Id')} = ?", [id])
            if not rows:
                return False
            await db.query(f"DELETE FROM {t} WHERE {q('Id')} = ?", [id])
            return True

        return await self._tx(run)

    async def count_by_owner(self, owner_id: str) -> int:
        async def run(db: CliSqlSession, t: str, q: Any) -> int:
            rows = await db.query(f"SELECT COUNT(*) AS {q('N')} FROM {t} WHERE {q('OwnerId')} = ?", [owner_id])
            return int((rows[0].get("N") if rows else 0) or 0)

        return await self._session(run)
