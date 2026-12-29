"""The 3.1.0 table rename: ``Qcli<Base>`` tables of a store with the default prefix become ``Qd<Base>``, with their primary key,
constraints and indexes, and the migration history rows (``qcli-<x>`` sources) become ``qd-<x>``, so no migration runs again.

Each step is idempotent: a table whose old name is absent is left alone, so a rename interrupted on a database without transactional
DDL (MySQL) resumes at the next start.  A table with both names is an error naming both (``QdTableRenameConflict``); nothing is merged.
A store with a custom ``table_prefix`` or an explicit table name never gets here (its names do not start with the new default prefix
through ``old_table_name``).  A host that owns the schema through its own migrations passes ``owns_schema=True`` and renames there."""

from __future__ import annotations

from typing import Optional, Sequence

from qodalis_server_abstractions import old_table_name

from .connection import QdSqlSession
from .dialects import TRANSACTION, quote_ident, quote_table, rename_table, table_exists

__all__ = ["QdTableRenameConflict", "rename_old_prefix_tables", "rewrite_config_provider_ids", "rewrite_history_sources", "rewrite_stored_sources"]


class QdTableRenameConflict(Exception):
    """Both ``Qcli<Base>`` and ``Qd<Base>`` exist: the server never merges or picks."""

    def __init__(self, old: str, new: str) -> None:
        super().__init__(f"both tables {old} and {new} exist: remove or rename one of them (the server does not merge them)")
        self.old = old
        self.new = new


async def rename_old_prefix_tables(
    db: QdSqlSession, new_names: Sequence[str], schema: Optional[str] = None, owns_schema: bool = False,
) -> list[str]:
    """Renames the ``Qcli<Base>`` of every ``Qd<Base>`` in ``new_names`` that exists under the old name only.  Returns the new names it
    renamed.  Raises ``QdTableRenameConflict`` before changing anything when a table has both names."""
    if owns_schema:
        return []
    todo: list[tuple[str, str]] = []
    for new in new_names:
        old = old_table_name(new)
        if old is None or not await table_exists(db, old, schema):
            continue
        if await table_exists(db, new, schema):
            raise QdTableRenameConflict(old, new)
        todo.append((old, new))
    if not todo:
        return []
    tx = TRANSACTION[db.dialect] if db.dialect != "mysql" else None  # MySQL commits DDL itself: a retry resumes
    if tx:
        await db.exec(tx["begin"])
    try:
        for old, new in todo:
            await rename_table(db, old, new, schema)
            await _rename_keys(db, old, new, schema)
    except BaseException:
        if tx:
            await db.exec(tx["rollback"])
        raise
    if tx:
        await db.exec(tx["commit"])
    return [new for _, new in todo]


def _swap(name: str, old: str, new: str) -> str:
    return name.replace(old, new)


async def _rename_keys(db: QdSqlSession, old: str, new: str, schema: Optional[str]) -> None:
    """Gives the primary key, constraints and indexes of a renamed table the names the new table would have had
    (``PK_QcliFiles`` -> ``PK_QdFiles``: every name that contains the old table name)."""
    d = db.dialect
    if d == "sqlite":
        # An index keeps its old name through ALTER TABLE: recreate it.  The names of constraints written in the table's own
        # definition (``CONSTRAINT "PK_QcliFiles" PRIMARY KEY``) stay: SQLite cannot rename them and nothing reads them.
        rows = await db.query("SELECT name, sql FROM sqlite_master WHERE type = 'index' AND tbl_name = ? AND sql IS NOT NULL", [new])
        for r in rows:
            if old in r["name"]:
                await db.exec(f"DROP INDEX {quote_ident(d, r['name'])}")
                await db.exec(_swap(r["sql"], old, new))
    elif d == "postgres":
        t = quote_table(d, new, schema)
        for r in await db.query(
            "SELECT c.conname AS n FROM pg_constraint c JOIN pg_class t ON t.oid = c.conrelid JOIN pg_namespace s ON s.oid = t.relnamespace "
            "WHERE t.relname = ? AND s.nspname = COALESCE(?::text, current_schema())", [new, schema],
        ):
            if old in r["n"]:
                await db.exec(f"ALTER TABLE {t} RENAME CONSTRAINT {quote_ident(d, r['n'])} TO {quote_ident(d, _swap(r['n'], old, new))}")
        for r in await db.query(
            "SELECT indexname AS n FROM pg_indexes WHERE tablename = ? AND schemaname = COALESCE(?::text, current_schema())", [new, schema],
        ):
            if old in r["n"]:
                await db.exec(f"ALTER INDEX {quote_table(d, r['n'], schema)} RENAME TO {quote_ident(d, _swap(r['n'], old, new))}")
    elif d == "mysql":
        t = quote_table(d, new, schema)
        for r in await db.query(
            "SELECT DISTINCT INDEX_NAME AS n FROM information_schema.STATISTICS WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = ?", [new],
        ):
            if old in r["n"]:
                await db.exec(f"ALTER TABLE {t} RENAME INDEX {quote_ident(d, r['n'])} TO {quote_ident(d, _swap(r['n'], old, new))}")
    elif d == "mssql":
        qualified = f"{schema + '.' if schema else ''}{new}"
        prefix = f"{schema + '.' if schema else ''}"
        for r in await db.query(
            "SELECT name AS n FROM sys.objects WHERE parent_object_id = OBJECT_ID(?) AND type IN ('PK', 'UQ', 'C', 'F', 'D')", [qualified],
        ):
            if old in r["n"]:
                await db.query("EXEC sp_rename ?, ?, 'OBJECT'", [f"{prefix}{r['n']}", _swap(r["n"], old, new)])
        for r in await db.query("SELECT name AS n FROM sys.indexes WHERE object_id = OBJECT_ID(?) AND name IS NOT NULL", [qualified]):
            if old in r["n"]:
                await db.query("EXEC sp_rename ?, ?, 'INDEX'", [f"{qualified}.{r['n']}", _swap(r["n"], old, new)])


async def rewrite_history_sources(db: QdSqlSession, migrations_table: str, runs_table: str, schema: Optional[str] = None) -> int:
    """Rewrites the sources of the migration history from ``qcli-<x>`` to ``qd-<x>`` (the rows of ``Migrations``, the ``Applied`` JSON of
    ``MigrationRuns``), so no migration runs a second time.  Returns the number of ``Migrations`` rows changed."""
    d = db.dialect
    changed = 0
    if await table_exists(db, migrations_table, schema):
        t = quote_table(d, migrations_table, schema)
        src = quote_ident(d, "Source")
        rows = await db.query(f"SELECT COUNT(*) AS n FROM {t} WHERE {src} LIKE 'qcli-%'")
        changed = int(rows[0]["n"]) if rows else 0
        if changed:
            await db.exec(f"UPDATE {t} SET {src} = REPLACE({src}, 'qcli-', 'qd-') WHERE {src} LIKE 'qcli-%'")
    if await table_exists(db, runs_table, schema):
        t = quote_table(d, runs_table, schema)
        applied = quote_ident(d, "Applied")
        await db.exec(f"UPDATE {t} SET {applied} = REPLACE({applied}, 'qcli-', 'qd-') WHERE {applied} LIKE '%qcli-%'")
    return changed


#: The stored names the first start rewrites where a reader validates them: ``(old prefix, new prefix)``.
_SOURCE_REWRITES = (("qcli/", "qd/"), ("qodalis-cli-server-plugin-", "qodalis-server-plugin-"), ("qodalis-cli-server", "qodalis-server"))


async def rewrite_stored_sources(db: QdSqlSession, table: str, column: str = "Source", schema: Optional[str] = None) -> int:
    """Rewrites a column that stores an event ``source`` (``qcli/…`` and the official package names) with the new names, so the official
    plugins keep their standing (who may claim ``system``).  A no-op when the table is absent."""
    if not await table_exists(db, table, schema):
        return 0
    d = db.dialect
    t = quote_table(d, table, schema)
    c = quote_ident(d, column)
    total = 0
    for old, new in _SOURCE_REWRITES:
        rows = await db.query(f"SELECT COUNT(*) AS n FROM {t} WHERE {c} LIKE '{old}%'")
        n = int(rows[0]["n"]) if rows else 0
        if n:
            await db.exec(f"UPDATE {t} SET {c} = REPLACE({c}, '{old}', '{new}') WHERE {c} LIKE '{old}%'")
            total += n
    return total



async def rewrite_stored_text(db: QdSqlSession, table: str, columns: Sequence[str], schema: Optional[str] = None) -> int:
    """Rewrites the old names inside a text or JSON column (a flow's trigger filter and definition, the options of a queued event): the event sources
    ``qcli/…``, the official package names and the ``/qcli/`` of a route.  Anything else in the text stays.  A no-op when the table is absent."""
    if not await table_exists(db, table, schema):
        return 0
    d = db.dialect
    t = quote_table(d, table, schema)
    total = 0
    for column in columns:
        c = quote_ident(d, column)
        for old, new in (("qcli/", "qd/"), ("qodalis-cli-server", "qodalis-server")):
            rows = await db.query(f"SELECT COUNT(*) AS n FROM {t} WHERE {c} LIKE '%{old}%'")
            n = int(rows[0]["n"]) if rows else 0
            if n:
                await db.exec(f"UPDATE {t} SET {c} = REPLACE({c}, '{old}', '{new}') WHERE {c} LIKE '%{old}%'")
                total += n
    return total


async def rewrite_permission_names(db: QdSqlSession, table: str, columns: Sequence[str], schema: Optional[str] = None) -> int:
    """Grants stored under a removed permission name (``dashboard:install``) get the current name (``console:install``) in the JSON of the given
    columns.  A no-op when the table is absent."""
    from qodalis_server_abstractions import REMOVED_PERMISSION_NAMES

    if not await table_exists(db, table, schema):
        return 0
    d = db.dialect
    t = quote_table(d, table, schema)
    total = 0
    for column in columns:
        c = quote_ident(d, column)
        for old, new in REMOVED_PERMISSION_NAMES.items():
            rows = await db.query(f"SELECT COUNT(*) AS n FROM {t} WHERE {c} LIKE '%\"{old}\"%'")
            n = int(rows[0]["n"]) if rows else 0
            if n:
                await db.exec(f"UPDATE {t} SET {c} = REPLACE({c}, '\"{old}\"', '\"{new}\"') WHERE {c} LIKE '%\"{old}\"%'")
                total += n
    return total


#: The provider ids the 3.0.0 server stored settings under, and their new ids.
CONFIG_PROVIDER_IDS = (("qcli.secrets", "qd.secrets"), ("qcli.data-sources", "qd.data-sources"))


async def rewrite_config_provider_ids(db: QdSqlSession, table: str, schema: Optional[str] = None) -> int:
    """Moves the settings stored under the provider ids ``qcli.secrets`` and ``qcli.data-sources`` to ``qd.secrets`` / ``qd.data-sources`` in a
    config table (``Provider``, ``Section``), so the vault, its mounts and the data sources are found.  A section that already exists under the new id
    is left (nothing is merged)."""
    if not await table_exists(db, table, schema):
        return 0
    d = db.dialect
    t = quote_table(d, table, schema)
    p, s = quote_ident(d, "Provider"), quote_ident(d, "Section")
    moved = 0
    for old, new in CONFIG_PROVIDER_IDS:
        rows = await db.query(f"SELECT {s} AS s FROM {t} WHERE {p} = ?", [old])
        for r in rows:
            if await db.query(f"SELECT 1 AS x FROM {t} WHERE {p} = ? AND {s} = ?", [new, r["s"]]):
                continue
            await db.query(f"UPDATE {t} SET {p} = ? WHERE {p} = ? AND {s} = ?", [new, old, r["s"]])
            moved += 1
    return moved
