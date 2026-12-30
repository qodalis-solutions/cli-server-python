"""SQLite-backed file storage provider."""

from __future__ import annotations

import asyncio
import os
import sqlite3
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import AsyncIterator

from qodalis_server_filesystem import (
    FileEntry,
    FileStat,
    FileStorageConflictError,
    FileStorageExistsError,
    FileStorageIsADirectoryError,
    FileStorageNotADirectoryError,
    FileStorageNotFoundError,
    FileStoragePermissionError,
    IFileStorageProvider,
    WriteCondition,
)
from qodalis_server_databases import (
    QdMigration,
    QdMigrationDatabaseOptions,
    QdMigrationRunner,
    QdMigrationRunOptions,
    QdSqlConnection,
    QdSqlSession,
    CodeSource,
    adopt_legacy_table,
    column_exists,
    code_source,
    sqlite_connection,
    table_exists,
)
from qodalis_server_abstractions import QdTableNameOptions, qd_table_name

#: The columns of a previous release (``files``), renamed by the first migration.
LEGACY_COLUMNS: dict[str, str] = {
    "id": "Id",
    "path": "Path",
    "name": "Name",
    "type": "Type",
    "content": "Content",
    "size": "Size",
    "permissions": "Permissions",
    "created_at": "CreatedAt",
    "modified_at": "ModifiedAt",
    "parent_path": "ParentPath",
}


def filesystem_sqlite_migrations(table: str, legacy: bool = False) -> CodeSource:
    """The schema of the files table as migrations (source ``qd-filesystem``); ``table`` is unquoted."""

    async def files_table(db: QdSqlSession) -> None:
        if not legacy:
            await adopt_legacy_table(db, "files", table, LEGACY_COLUMNS)
        if await table_exists(db, table):
            return
        col = (lambda n: n.lower()) if legacy else (lambda n: n)
        created, modified, parent = (
            ("created_at", "modified_at", "parent_path") if legacy else ("CreatedAt", "ModifiedAt", "ParentPath")
        )
        await db.exec(f"""CREATE TABLE "{table}" (
            "{col('Id')}" INTEGER PRIMARY KEY AUTOINCREMENT,
            "{col('Path')}" TEXT NOT NULL UNIQUE,
            "{col('Name')}" TEXT NOT NULL,
            "{col('Type')}" TEXT NOT NULL CHECK("{col('Type')}" IN ('file', 'directory')),
            "{col('Content')}" TEXT,
            "{col('Size')}" INTEGER NOT NULL DEFAULT 0,
            "{col('Permissions')}" TEXT DEFAULT '644',
            "{created}" TEXT NOT NULL,
            "{modified}" TEXT NOT NULL,
            "{parent}" TEXT
        )""")

    async def parent_index(db: QdSqlSession) -> None:
        if legacy:
            await db.exec(f'CREATE INDEX IF NOT EXISTS "idx_files_parent" ON "{table}" ("parent_path")')
            return
        await db.exec('DROP INDEX IF EXISTS "idx_files_parent"')
        await db.exec(f'CREATE INDEX IF NOT EXISTS "IX_{table}_ParentPath" ON "{table}" ("ParentPath")')

    async def revision(db: QdSqlSession) -> None:
        # A change counter per file: the etag is `<id hex>-<revision hex>`, so it changes with every write without reading the content
        column = "revision" if legacy else "Revision"
        if not await column_exists(db, table, column):
            await db.exec(f'ALTER TABLE "{table}" ADD COLUMN "{column}" INTEGER NOT NULL DEFAULT 0')

    return code_source("qd-filesystem", [
        QdMigration("1", "files table", files_table),
        QdMigration("2", "index on the parent path", parent_index),
        QdMigration("3", "revision counter (etags)", revision),
    ]).owning([] if legacy else [table])


@dataclass
class SqliteProviderOptions:
    """Configuration for the SQLite file storage provider."""

    db_path: str = "./data/files.db"
    #: Prefix of the table (default ``Qd``: ``QdFiles``); ``""`` gives ``Files``.
    table_prefix: str | None = None
    #: The table's name (``{"Files": "MyFiles"}``), winning over the prefix.
    tables: dict[str, str] = field(default_factory=dict)
    #: Keep the previous release's ``files`` table and columns instead of renaming them.
    legacy_table_names: bool = False


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


#: A subtree is matched on the exact prefix (``LIKE`` ignores case and reads ``%`` and ``_`` of a name as wildcards, so ``/Docs`` would
#: also match ``/docs/..`` and a folder named ``%`` everything).
_BELOW = "substr(path, 1, ?) = ?"


def _below(norm: str) -> tuple[int, str]:
    """The parameters of ``_BELOW`` for the entries below the folder ``norm``."""
    prefix = norm if norm.endswith("/") else norm + "/"
    return len(prefix), prefix


def _normalize_path(path: str) -> str:
    """Normalize *path* to a canonical form with leading slash."""
    path = path.strip()
    if path in ("", ".", "/"):
        return "/"
    # Remove trailing slash, ensure leading slash
    parts: list[str] = []
    for segment in path.split("/"):
        if segment in ("", "."):
            continue
        if segment == "..":
            if parts:
                parts.pop()
        else:
            parts.append(segment)
    return "/" + "/".join(parts) if parts else "/"


def _etag_of(row: sqlite3.Row, generation: str) -> str:
    """The etag of a file row: the generation of the database (the creation time of its root, so a database made again never repeats an etag), the row id
    (never reused, AUTOINCREMENT) and its change counter, which every write raises."""
    return f"{generation}-{row['id']:x}-{(row['revision'] or 0):x}"


def _text_of(content: str | bytes | None) -> str:
    if content is None:
        return ""
    return content if isinstance(content, str) else bytes(content).decode("utf-8", errors="replace")


def _bytes_of(content: str | bytes | None) -> bytes:
    if content is None:
        return b""
    return content.encode("utf-8") if isinstance(content, str) else bytes(content)


def _parent_path(path: str) -> str | None:
    """Return the parent path, or None for root."""
    if path == "/":
        return None
    idx = path.rfind("/")
    if idx <= 0:
        return "/"
    return path[:idx]


class SqliteFileStorageProvider(IFileStorageProvider):
    """File storage provider backed by a SQLite database.

    Uses Python's built-in ``sqlite3`` module with no external dependencies.
    All interface methods are async but use synchronous sqlite3 calls internally.

    The table is ``QdFiles`` (PascalCase columns), versioned by the databases
    plugin's migrations (source ``qd-filesystem``): the first operation after an
    upgrade renames the previous release's ``files`` table and its columns,
    keeping the data.  ``connection`` and ``migration_source`` show it in the
    databases plugin.
    """

    def __init__(self, options: SqliteProviderOptions | None = None) -> None:
        if options is None:
            options = SqliteProviderOptions()
        self._db_path = options.db_path

        if self._db_path != ":memory:":
            parent_dir = os.path.dirname(self._db_path)
            if parent_dir:
                os.makedirs(parent_dir, exist_ok=True)

        self._conn = sqlite3.connect(self._db_path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode=WAL")

        legacy = options.legacy_table_names
        name = qd_table_name(
            "Files",
            QdTableNameOptions(
                table_prefix=options.table_prefix, tables=dict(options.tables or {}), legacy_table_names=legacy,
            ),
            "files",
        )
        #: The files table, quoted, and its columns with an underscore in the previous release.
        self._t = f'"{name}"'
        created, modified, parent = (
            ("created_at", "modified_at", "parent_path") if legacy else ("CreatedAt", "ModifiedAt", "ParentPath")
        )
        revision = "revision" if legacy else "Revision"
        self._created, self._modified, self._parent = f'"{created}"', f'"{modified}"', f'"{parent}"'
        self._revision = f'"{revision}"'
        #: Every column, aliased to the names the provider reads.
        self._row = (
            f"id AS id, path AS path, name AS name, type AS type, content AS content, size AS size, "
            f"permissions AS permissions, {self._created} AS created_at, {self._modified} AS modified_at, "
            f"{self._parent} AS parent_path, {self._revision} AS revision"
        )
        self._insert = (
            f"INSERT INTO {self._t} (path, name, type, content, size, permissions, {self._created}, "
            f"{self._modified}, {self._parent}) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)"
        )
        #: The database, for the databases plugin (``add_database("files", ...)``).
        self.connection: QdSqlConnection = sqlite_connection(self._conn)
        #: The files table's migrations (``qd-filesystem``), to show them in the databases plugin.
        self.migration_source: CodeSource = filesystem_sqlite_migrations(name, legacy)
        self._runner = QdMigrationRunner(
            "files", QdMigrationDatabaseOptions(self.connection, table_prefix=options.table_prefix),
        ).add_source(self.migration_source)
        #: The creation time of the root row in hex (set when the database is ready).
        self._generation = "0"
        self._ready = False
        self._ready_lock: asyncio.Lock | None = None

    async def _ensure_ready(self) -> None:
        """Migrates the schema and creates the root, once, before the first operation."""
        if self._ready:
            return
        if self._ready_lock is None:
            self._ready_lock = asyncio.Lock()
        async with self._ready_lock:
            if self._ready:
                return
            run = await self._runner.up(QdMigrationRunOptions(trigger="startup", wait=True))
            if getattr(run, "status", None) == "failed":
                raise RuntimeError(f"filesystem-sqlite schema: {run.error}")  # type: ignore[union-attr]
            self._ensure_root()
            self._ready = True

    def _ensure_root(self) -> None:
        """Insert the root directory row if it does not exist."""
        row = self._conn.execute(f"SELECT id FROM {self._t} WHERE path = ?", ("/",)).fetchone()
        if row is None:
            now = _now_iso()
            self._conn.execute(self._insert, ("/", "", "directory", None, 0, "drwxr-xr-x", now, now, None))
            self._conn.commit()
        created = self._conn.execute(f"SELECT {self._created} AS created FROM {self._t} WHERE path = ?", ("/",)).fetchone()["created"]
        try:
            from datetime import datetime

            self._generation = format(int(datetime.fromisoformat(str(created).replace("Z", "+00:00")).timestamp() * 1000), "x")
        except Exception:  # noqa: BLE001
            self._generation = "0"

    def _get(self, path: str) -> sqlite3.Row | None:
        return self._conn.execute(f"SELECT {self._row} FROM {self._t} WHERE path = ?", (path,)).fetchone()

    @property
    def name(self) -> str:
        return "sqlite"

    async def list(self, path: str) -> list[FileEntry]:
        await self._ensure_ready()
        norm = _normalize_path(path)
        row = self._get(norm)
        if row is None:
            raise FileStorageNotFoundError(path)
        if row["type"] != "directory":
            raise FileStorageNotADirectoryError(path)

        rows = self._conn.execute(
            f"SELECT {self._row} FROM {self._t} WHERE {self._parent} = ? ORDER BY name",
            (norm,),
        ).fetchall()

        return [
            FileEntry(
                name=r["name"],
                type=r["type"],
                size=r["size"],
                modified=r["modified_at"],
                permissions=r["permissions"],
                etag=_etag_of(r, self._generation) if r["type"] == "file" else None,
            )
            for r in rows
        ]

    async def read_file(self, path: str) -> str:
        await self._ensure_ready()
        norm = _normalize_path(path)
        row = self._get(norm)
        if row is None:
            raise FileStorageNotFoundError(path)
        if row["type"] == "directory":
            raise FileStorageIsADirectoryError(path)
        return _text_of(row["content"])

    async def write_file(self, path: str, content: str | bytes) -> None:
        await self._ensure_ready()
        try:
            self._write_sync(path, content)
            self._conn.commit()
        except BaseException:
            self._conn.rollback()
            raise

    def _write_sync(self, path: str, content: str | bytes) -> None:
        """Writes the file without committing (the caller does)."""
        norm = _normalize_path(path)
        if norm == "/":
            raise FileStorageIsADirectoryError(path)

        # Text is stored as text; bytes that are not UTF-8 (a picture, an archive) as a BLOB, so they come back unchanged
        data = _bytes_of(content)
        stored: str | bytes = content if isinstance(content, str) else data
        if isinstance(content, (bytes, bytearray)):
            try:
                stored = data.decode("utf-8")
            except UnicodeDecodeError:
                stored = data
        size = len(data)
        now = _now_iso()
        file_name = norm.rsplit("/", 1)[-1]
        parent = _parent_path(norm)

        # Ensure parent directories exist
        if parent and parent != "/":
            self._ensure_parents_sync(parent)

        # Check if it already exists
        existing = self._get(norm)
        if existing is not None and existing["type"] == "directory":
            raise FileStorageIsADirectoryError(path)

        if existing is not None:
            self._conn.execute(
                f"UPDATE {self._t} SET content = ?, size = ?, {self._modified} = ?, {self._revision} = {self._revision} + 1 "
                f"WHERE path = ?",
                (stored, size, now, norm),
            )
        else:
            self._conn.execute(self._insert, (norm, file_name, "file", stored, size, "-rw-r--r--", now, now, parent))

    async def etag(self, path: str) -> str:
        """``<row id hex>-<revision hex>``; no content is read."""
        await self._ensure_ready()
        row = self._get(_normalize_path(path))
        if row is None:
            raise FileStorageNotFoundError(path)
        if row["type"] == "directory":
            raise FileStorageIsADirectoryError(path)
        return _etag_of(row, self._generation)

    async def write_file_if(self, path: str, content: bytes, condition: WriteCondition) -> str:
        """Checks the condition and writes in one immediate transaction; returns the new etag."""
        await self._ensure_ready()
        norm = _normalize_path(path)
        self._conn.execute("BEGIN IMMEDIATE")
        try:
            row = self._get(norm)
            if row is not None and row["type"] == "directory":
                raise FileStorageIsADirectoryError(path)
            current = _etag_of(row, self._generation) if row is not None else None
            if condition.if_none_match == "*" and current is not None:
                raise FileStorageExistsError(path)
            if condition.if_match is not None and (current is None or current != condition.if_match):
                raise FileStorageConflictError(path, current)
            self._write_sync(path, content)
            written = self._get(norm)
            assert written is not None
            etag = _etag_of(written, self._generation)
            self._conn.commit()
            return etag
        except BaseException:
            self._conn.rollback()
            raise

    async def read_bytes(self, path: str, max_bytes: int) -> bytes:
        """At most ``max_bytes`` from the start of the file."""
        return (await self._content(path))[:max_bytes]

    async def read_range(self, path: str, start: int, end: int) -> AsyncIterator[bytes]:
        """The bytes ``start`` to ``end`` (both inclusive)."""
        yield (await self._content(path))[start : end + 1]

    async def _content(self, path: str) -> bytes:
        await self._ensure_ready()
        row = self._get(_normalize_path(path))
        if row is None:
            raise FileStorageNotFoundError(path)
        if row["type"] == "directory":
            raise FileStorageIsADirectoryError(path)
        return _bytes_of(row["content"])

    async def stat(self, path: str) -> FileStat:
        await self._ensure_ready()
        norm = _normalize_path(path)
        row = self._get(norm)
        if row is None:
            raise FileStorageNotFoundError(path)
        return FileStat(
            name=row["name"],
            type=row["type"],
            size=row["size"],
            created=row["created_at"],
            modified=row["modified_at"],
            permissions=row["permissions"],
            etag=_etag_of(row, self._generation) if row["type"] == "file" else None,
        )

    async def mkdir(self, path: str, recursive: bool = False) -> None:
        await self._ensure_ready()
        norm = _normalize_path(path)
        if norm == "/":
            return  # root always exists

        if recursive:
            await self._ensure_parents(norm)
        else:
            parent = _parent_path(norm)
            # Check parent exists
            if parent:
                p_row = self._get(parent)
                if p_row is None:
                    raise FileStorageNotFoundError(path)
                if p_row["type"] != "directory":
                    raise FileStorageNotADirectoryError(path)

            existing = self._get(norm)
            if existing is not None:
                if existing["type"] != "directory":
                    raise FileStorageExistsError(path)
                return  # already exists

            dir_name = norm.rsplit("/", 1)[-1]
            now = _now_iso()
            self._conn.execute(self._insert, (norm, dir_name, "directory", None, 0, "drwxr-xr-x", now, now, parent))
            self._conn.commit()

    async def remove(self, path: str, recursive: bool = False) -> None:
        await self._ensure_ready()
        norm = _normalize_path(path)
        if norm == "/":
            raise FileStoragePermissionError(path)

        row = self._get(norm)
        if row is None:
            raise FileStorageNotFoundError(path)

        if row["type"] == "directory" and not recursive:
            # Check if directory has children
            child = self._conn.execute(
                f"SELECT id FROM {self._t} WHERE {self._parent} = ? LIMIT 1", (norm,)
            ).fetchone()
            if child is not None:
                raise FileStorageNotADirectoryError(path)

        if recursive:
            # Delete the entry and all descendants (path starts with norm/)
            self._conn.execute(f"DELETE FROM {self._t} WHERE path = ? OR {_BELOW}", (norm, *_below(norm)))
        else:
            self._conn.execute(f"DELETE FROM {self._t} WHERE path = ?", (norm,))
        self._conn.commit()

    async def copy(self, src: str, dest: str) -> None:
        await self._ensure_ready()
        src_norm = _normalize_path(src)
        dest_norm = _normalize_path(dest)

        if dest_norm == "/":
            raise FileStorageIsADirectoryError(dest)

        src_row = self._get(src_norm)
        if src_row is None:
            raise FileStorageNotFoundError(src)

        dest_parent = _parent_path(dest_norm)
        if dest_parent and dest_parent != "/":
            await self._ensure_parents(dest_parent)

        now = _now_iso()
        dest_name = dest_norm.rsplit("/", 1)[-1]

        # Remove existing destination if any
        self._conn.execute(f"DELETE FROM {self._t} WHERE path = ?", (dest_norm,))

        # Copy the source entry
        self._conn.execute(self._insert, (
            dest_norm, dest_name, src_row["type"], src_row["content"],
            src_row["size"], src_row["permissions"], now, now, dest_parent,
        ))

        # If directory, copy all descendants
        if src_row["type"] == "directory":
            descendants = self._conn.execute(
                f"SELECT {self._row} FROM {self._t} WHERE {_BELOW}", _below(src_norm)
            ).fetchall()
            for desc in descendants:
                new_path = dest_norm + desc["path"][len(src_norm):]
                new_parent = _parent_path(new_path)
                # Remove existing at new path
                self._conn.execute(f"DELETE FROM {self._t} WHERE path = ?", (new_path,))
                self._conn.execute(self._insert, (
                    new_path, desc["name"], desc["type"], desc["content"],
                    desc["size"], desc["permissions"], now, now, new_parent,
                ))

        self._conn.commit()

    async def move(self, src: str, dest: str) -> None:
        await self._ensure_ready()
        src_norm = _normalize_path(src)
        if src_norm == "/":
            raise FileStoragePermissionError(src)

        dest_norm = _normalize_path(dest)
        if dest_norm == "/":
            raise FileStorageIsADirectoryError(dest)

        if self._get(src_norm) is None:
            raise FileStorageNotFoundError(src)

        if dest_norm == src_norm:
            return
        dest_parent = _parent_path(dest_norm)
        if dest_parent and dest_parent != "/":
            await self._ensure_parents(dest_parent)
        # The rows are renamed where they are, so a moved file keeps its id and revision (its etag)
        self._conn.execute(f"DELETE FROM {self._t} WHERE path = ? OR {_BELOW}", (dest_norm, *_below(dest_norm)))
        rows = self._conn.execute(
            f"SELECT path FROM {self._t} WHERE path = ? OR {_BELOW}", (src_norm, *_below(src_norm))
        ).fetchall()
        for row in rows:
            new_path = dest_norm + row["path"][len(src_norm):]
            self._conn.execute(
                f"UPDATE {self._t} SET path = ?, name = ?, {self._parent} = ? WHERE path = ?",
                (new_path, new_path.rsplit("/", 1)[-1], _parent_path(new_path), row["path"]),
            )
        self._conn.commit()

    async def exists(self, path: str) -> bool:
        await self._ensure_ready()
        return self._get(_normalize_path(path)) is not None

    async def get_download_stream(self, path: str) -> AsyncIterator[bytes]:
        await self._ensure_ready()
        norm = _normalize_path(path)
        row = self._get(norm)
        if row is None:
            raise FileStorageNotFoundError(path)
        if row["type"] == "directory":
            raise FileStorageIsADirectoryError(path)

        content = _bytes_of(row["content"])

        async def _stream() -> AsyncIterator[bytes]:
            yield content

        return _stream()

    async def upload_file(self, path: str, content: bytes) -> None:
        await self.write_file(path, content)

    async def _ensure_parents(self, path: str) -> None:
        """Ensure all ancestor directories exist up to and including *path*."""
        self._ensure_parents_sync(path)
        self._conn.commit()

    def _ensure_parents_sync(self, path: str) -> None:
        """As ``_ensure_parents``, without committing."""
        norm = _normalize_path(path)
        if norm == "/":
            return

        # Build list of ancestors that need to exist
        parts = norm.strip("/").split("/")
        current = ""
        for part in parts:
            current = current + "/" + part
            existing = self._get(current)
            if existing is not None:
                if existing["type"] != "directory":
                    raise FileStorageNotADirectoryError(current)
                continue
            now = _now_iso()
            self._conn.execute(self._insert, (current, part, "directory", None, 0, "drwxr-xr-x", now, now, _parent_path(current)))
