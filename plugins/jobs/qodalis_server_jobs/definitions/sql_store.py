"""Definitions in a database (PostgreSQL, MySQL, SQL Server, SQLite) through the databases plugin's connection, created by the migration source
``qd-jobs``: the tables ``QdJobDefinitions`` and ``QdJobDefinitionVersions``."""

from __future__ import annotations

import asyncio
import json
from typing import Any, Callable, Optional

from qodalis_server_databases import code_source, quote_ident, quote_table, table_exists
from qodalis_server_databases.connection import QdSqlConnection, QdSqlSession
from qodalis_server_databases.dialects import TRANSACTION
from qodalis_server_databases.runner import QdMigrationDatabaseOptions, QdMigrationRunner, QdMigrationRunOptions
from qodalis_server_abstractions import QdTableNameOptions, qd_table_name

from .store import Record

try:  # the flows plugin has the same check; the jobs plugin does not depend on it
    from qodalis_server_flows.db_errors import is_unique_violation
except ImportError:  # pragma: no cover
    def is_unique_violation(err: Any) -> bool:
        codes = [str(getattr(err, n, "")) for n in ("sqlstate", "pgcode", "code", "errno", "number")]
        return any(c in ("23505", "1062", "2627", "2601") or c.startswith("SQLITE_CONSTRAINT") for c in codes) or "UNIQUE" in str(err).upper()

__all__ = ["JOBS_MIGRATION_SOURCE", "JOBS_TABLES", "SqlJobDefinitionStore", "jobs_migrations", "table_names"]

#: The migration source of the job definition tables.
JOBS_MIGRATION_SOURCE = "qd-jobs"
JOBS_TABLES = ("JobDefinitions", "JobDefinitionVersions")

_TYPES = {
    "postgres": {"short": "varchar(200)", "long": "text", "time": "varchar(30)", "int": "integer"},
    "mysql": {"short": "varchar(200)", "long": "longtext", "time": "varchar(30)", "int": "int"},
    "mssql": {"short": "nvarchar(200)", "long": "nvarchar(max)", "time": "varchar(30)", "int": "int"},
    "sqlite": {"short": "TEXT", "long": "TEXT", "time": "TEXT", "int": "INTEGER"},
}


def table_names(table_prefix: Optional[str] = None, schema: Optional[str] = None, tables: Optional[dict[str, str]] = None) -> dict[str, str]:
    options = QdTableNameOptions(table_prefix=table_prefix, tables=dict(tables or {}), schema=schema)
    return {base: qd_table_name(base, options) for base in JOBS_TABLES}


def _upgrade_names(names: dict[str, str], schema: Optional[str]) -> Any:
    """The first start of 3.1: the removed permission names inside a definition (and each saved version): only the keys ``permission`` and ``permissions``."""
    async def upgrade(db: QdSqlSession) -> None:
        from qodalis_server_abstractions import previous_names
        from qodalis_server_databases import rewrite_column

        for base in ("JobDefinitions", "JobDefinitionVersions"):
            await rewrite_column(db, names[base], "DefinitionJson", lambda text: previous_names.rewrite_document_text(text, ("permission", "permissions")), (), schema)

    return upgrade


def jobs_migrations(names: dict[str, str], schema: Optional[str] = None) -> Any:
    """The two tables as migrations (source ``qd-jobs``, migration ``1``)."""

    async def up(db: QdSqlSession) -> None:
        d = db.dialect
        t = _TYPES[d]

        def q(name: str) -> str:
            return quote_ident(d, name)

        def col(name: str, kind: str, null: bool = False) -> str:
            return f"{q(name)} {t[kind]} {'NULL' if null else 'NOT NULL'}"

        async def create(base: str, columns: list[str], key: list[str]) -> None:
            if await table_exists(db, names[base], schema):
                return
            pk = f"CONSTRAINT {q('PK_' + names[base])} PRIMARY KEY ({', '.join(q(k) for k in key)})"
            await db.exec(f"CREATE TABLE {quote_table(d, names[base], schema)} ({', '.join(columns + [pk])})")

        await create("JobDefinitions", [col("Name", "short"), col("DefinitionJson", "long"), col("Revision", "int"), col("Version", "int"), col("CreatedAt", "time"),
                                        col("CreatedBy", "short", True), col("UpdatedAt", "time"), col("UpdatedBy", "short", True)], ["Name"])
        await create("JobDefinitionVersions", [col("Name", "short"), col("Version", "int"), col("DefinitionJson", "long"), col("SavedAt", "time"), col("SavedBy", "short", True),
                                               col("Note", "short", True)], ["Name", "Version"])

    async def down(db: QdSqlSession) -> None:
        for base in reversed(JOBS_TABLES):
            if await table_exists(db, names[base], schema):
                await db.exec(f"DROP TABLE {quote_table(db.dialect, names[base], schema)}")

    from qodalis_server_databases import QdMigration

    return code_source(JOBS_MIGRATION_SOURCE, [QdMigration(id="1", name="job definition tables", up=up, down=down)]).owning(names.values(), _upgrade_names(names, schema))


def _str(v: Any) -> Optional[str]:
    return None if v is None else str(v)


def _record(r: dict[str, Any]) -> Record:
    return {"name": str(r["Name"]), "definition": json.loads(str(r["DefinitionJson"])), "revision": int(r["Revision"] or 0), "version": int(r["Version"] or 0),
            "createdAt": str(r["CreatedAt"]), "createdBy": _str(r["CreatedBy"]), "updatedAt": str(r["UpdatedAt"]), "updatedBy": _str(r["UpdatedBy"])}


class SqlJobDefinitionStore:
    """:meth:`ready` applies the migration source ``qd-jobs`` (or let the databases plugin apply it: ``store.migration_source``)."""

    kind = "sql"

    def __init__(self, connection: QdSqlConnection, table_prefix: Optional[str] = None, schema: Optional[str] = None, tables: Optional[dict[str, str]] = None,
                 runner: Optional[QdMigrationRunner] = None) -> None:
        self.connection = connection
        self.schema = schema
        self.names = table_names(table_prefix, schema, tables)
        self.migration_source = jobs_migrations(self.names, schema)
        self._runner = runner
        self._table_prefix = table_prefix
        self._ready = False
        self._lock: Optional[asyncio.Lock] = None

    async def ready(self) -> None:
        if self._ready:
            return
        if self._lock is None:
            self._lock = asyncio.Lock()
        async with self._lock:
            if self._ready:
                return
            if self._runner is None:
                runner = QdMigrationRunner("jobs", QdMigrationDatabaseOptions(self.connection, table_prefix=self._table_prefix, schema=self.schema))
            else:
                runner = QdMigrationRunner(self._runner.name, self._runner.options)
            runner.add_source(self.migration_source)
            run = await runner.up(QdMigrationRunOptions(trigger="startup", wait=True))
            if getattr(run, "status", None) == "failed":
                raise RuntimeError(f"jobs schema: {getattr(run, 'error', '')}")
            self._ready = True

    async def close(self) -> None:
        return None

    async def _run(self, fn: Callable[..., Any]) -> Any:
        await self.ready()
        async with self.connection.session() as db:
            return await fn(db, lambda b, d=db.dialect: quote_table(d, self.names[b], self.schema), lambda n, d=db.dialect: quote_ident(d, n))

    async def _tx(self, fn: Callable[..., Any]) -> Any:
        async def inner(db: QdSqlSession, t: Callable[[str], str], q: Callable[[str], str]) -> Any:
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

        return await self._run(inner)

    async def list(self) -> list[Record]:
        async def go(db: QdSqlSession, t: Any, q: Any) -> list[Record]:
            return [_record(r) for r in await db.query(f"SELECT * FROM {t('JobDefinitions')} ORDER BY {q('Name')}")]

        return await self._run(go)

    async def get(self, name: str) -> Optional[Record]:
        async def go(db: QdSqlSession, t: Any, q: Any) -> Optional[Record]:
            rows = await db.query(f"SELECT * FROM {t('JobDefinitions')} WHERE {q('Name')} = ?", [name])
            return _record(rows[0]) if rows else None

        return await self._run(go)

    @staticmethod
    async def _insert_version(db: QdSqlSession, t: Any, q: Any, v: Record) -> None:
        cols = ", ".join(q(c) for c in ("Name", "Version", "DefinitionJson", "SavedAt", "SavedBy", "Note"))
        await db.query(f"INSERT INTO {t('JobDefinitionVersions')} ({cols}) VALUES (?, ?, ?, ?, ?, ?)",
                       [v["name"], v["version"], json.dumps(v["definition"], ensure_ascii=False), v["savedAt"], v["savedBy"], v["note"]])

    async def insert(self, record: Record, version: Record) -> bool:
        async def go(db: QdSqlSession, t: Any, q: Any) -> bool:
            cols = ", ".join(q(c) for c in ("Name", "DefinitionJson", "Revision", "Version", "CreatedAt", "CreatedBy", "UpdatedAt", "UpdatedBy"))
            await db.query(f"INSERT INTO {t('JobDefinitions')} ({cols}) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                           [record["name"], json.dumps(record["definition"], ensure_ascii=False), record["revision"], record["version"], record["createdAt"], record["createdBy"],
                            record["updatedAt"], record["updatedBy"]])
            await self._insert_version(db, t, q, version)
            return True

        try:
            return await self._tx(go)
        except Exception as err:  # noqa: BLE001
            if is_unique_violation(err):
                return False
            raise

    async def update(self, record: Record, expected_revision: int, version: Record) -> bool:
        async def go(db: QdSqlSession, t: Any, q: Any) -> bool:
            hint = " WITH (UPDLOCK, HOLDLOCK)" if db.dialect == "mssql" else ""
            suffix = " FOR UPDATE" if db.dialect in ("postgres", "mysql") else ""
            rows = await db.query(f"SELECT {q('Name')} FROM {t('JobDefinitions')}{hint} WHERE {q('Name')} = ? AND {q('Revision')} = ?{suffix}", [record["name"], expected_revision])
            if not rows:
                return False
            sets = ", ".join(f"{q(c)} = ?" for c in ("DefinitionJson", "Revision", "Version", "UpdatedAt", "UpdatedBy"))
            await db.query(f"UPDATE {t('JobDefinitions')} SET {sets} WHERE {q('Name')} = ?",
                           [json.dumps(record["definition"], ensure_ascii=False), record["revision"], record["version"], record["updatedAt"], record["updatedBy"], record["name"]])
            await self._insert_version(db, t, q, version)
            return True

        return await self._tx(go)

    async def remove(self, name: str) -> None:
        async def go(db: QdSqlSession, t: Any, q: Any) -> None:
            await db.query(f"DELETE FROM {t('JobDefinitionVersions')} WHERE {q('Name')} = ?", [name])
            await db.query(f"DELETE FROM {t('JobDefinitions')} WHERE {q('Name')} = ?", [name])

        await self._tx(go)

    async def list_versions(self, name: str, skip: int = 0, size: int = 20) -> dict[str, Any]:
        async def go(db: QdSqlSession, t: Any, q: Any) -> dict[str, Any]:
            total = int((await db.query(f"SELECT COUNT(*) AS {q('N')} FROM {t('JobDefinitionVersions')} WHERE {q('Name')} = ?", [name]))[0]["N"] or 0)
            page, params = (" OFFSET ? ROWS FETCH NEXT ? ROWS ONLY", [skip, size]) if db.dialect == "mssql" else (" LIMIT ? OFFSET ?", [size, skip])
            cols = ", ".join(q(c) for c in ("Name", "Version", "SavedAt", "SavedBy", "Note"))
            rows = await db.query(f"SELECT {cols} FROM {t('JobDefinitionVersions')} WHERE {q('Name')} = ? ORDER BY {q('Version')} DESC{page}", [name, *params])
            return {"items": [{"name": str(r["Name"]), "version": int(r["Version"] or 0), "savedAt": str(r["SavedAt"]), "savedBy": _str(r["SavedBy"]), "note": _str(r["Note"])} for r in rows], "total": total}

        return await self._run(go)

    async def get_version(self, name: str, version: int) -> Optional[Record]:
        async def go(db: QdSqlSession, t: Any, q: Any) -> Optional[Record]:
            rows = await db.query(f"SELECT * FROM {t('JobDefinitionVersions')} WHERE {q('Name')} = ? AND {q('Version')} = ?", [name, version])
            r = rows[0] if rows else None
            return None if r is None else {"name": str(r["Name"]), "version": int(r["Version"] or 0), "definition": json.loads(str(r["DefinitionJson"])), "savedAt": str(r["SavedAt"]),
                                           "savedBy": _str(r["SavedBy"]), "note": _str(r["Note"])}

        return await self._run(go)
