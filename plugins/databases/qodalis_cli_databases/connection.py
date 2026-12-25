"""Database connections the databases plugin runs on: a session holds one connection for a while (a lock, a
transaction) and runs every statement on it, in order.  Adapters wrap the usual drivers; the plugin needs none
of them installed."""

from __future__ import annotations

import asyncio
import logging
import re
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from typing import Any, AsyncIterator, Callable, Literal, Optional, Protocol, Sequence
from urllib.parse import unquote, urlsplit

CliSqlDialect = Literal["postgres", "mysql", "mssql", "sqlite"]

SQL_DIALECTS: tuple[str, ...] = ("postgres", "mysql", "mssql", "sqlite")

Row = dict[str, Any]


class CliSqlSession(Protocol):
    """One connection held for a while: every statement runs on it, in order."""

    dialect: str

    async def query(self, sql: str, params: Sequence[Any] = (), max_rows: Optional[int] = None) -> list[Row]:
        """One statement with positional parameters written ``?`` (converted to the driver's style); its
        rows as dicts, at most ``max_rows`` of them when given (the rest is not read)."""
        ...

    async def exec(self, script: str) -> None:
        """A script of one or more statements, without parameters (a migration's SQL)."""
        ...


class CliSqlConnection(Protocol):
    """A database the plugin migrates: ``async with connection.session() as db``.  Adapters also set
    ``database``: the database's name when the driver exposes it (a SQLite database: its file name), for
    descriptions; never a connection string or credentials."""

    dialect: str

    def session(self) -> Any:
        """An async context manager giving a :class:`CliSqlSession` on a dedicated connection."""
        ...


_URL_SCHEME = re.compile(r"^[a-z][a-z0-9+.-]*:", re.IGNORECASE)


def cli_database_name(value: Any, file: bool = False) -> Optional[str]:
    """A database's name for descriptions: the name itself, the last path segment of a connection URL
    (``postgres://user:pass@host/db`` gives ``db``), or a SQLite file's name.  ``None`` when there is none
    (a connection string that is not a URL is never shown)."""
    if not isinstance(value, str) or not value.strip():
        return None
    name = value.strip()
    if _URL_SCHEME.match(name) and "/" in name:
        try:
            name = unquote(urlsplit(name).path)
        except ValueError:
            return None
        file = True
    elif "://" in name or "@" in name or ";" in name or "=" in name:
        # A connection string, not a name: never shown
        return None
    if file:
        parts = [p for p in re.split(r"[\\/]", name) if p]
        name = parts[-1] if parts else ""
    return name or None


def _sqlite_file(conn: Any) -> Optional[str]:
    """The main database's file of a ``sqlite3`` connection (``None`` in memory)."""
    try:
        for row in conn.execute("PRAGMA database_list").fetchall():
            if row[1] == "main":
                return row[2] or None
    except Exception:  # noqa: BLE001 - a description only
        return None
    return None


def number_placeholders(sql: str, style: Callable[[int], str]) -> str:
    """``?`` placeholders (outside quotes) as ``$1, $2`` (PostgreSQL) or ``%s`` (MySQL, SQL Server)."""
    n = 0
    quote: str | None = None
    out: list[str] = []
    for ch in sql:
        if quote:
            if ch == quote:
                quote = None
            out.append(ch)
        elif ch in ("'", '"', "`", "["):
            quote = "]" if ch == "[" else ch
            out.append(ch)
        elif ch == "?":
            n += 1
            out.append(style(n))
        else:
            out.append(ch)
    return "".join(out)


def _percent_style(sql: str) -> str:
    """``?`` as ``%s``, a literal ``%`` doubled (the drivers format parameters with ``%``)."""
    return number_placeholders(sql.replace("%", "%%"), lambda _: "%s")


def _naive_utc(value: Any) -> Any:
    """Aware datetimes as naive UTC (MySQL ``datetime``, SQL Server ``datetime2``)."""
    if isinstance(value, datetime) and value.tzinfo is not None:
        return value.astimezone(timezone.utc).replace(tzinfo=None)
    return value


def split_sqlite_script(script: str) -> list[str]:
    """A script as its complete statements (``sqlite3.complete_statement``), so each runs with ``execute``
    (``executescript`` would commit an open transaction first)."""
    statements: list[str] = []
    buf = ""
    for ch in script:
        buf += ch
        if ch == ";" and sqlite3.complete_statement(buf):
            if buf.strip().strip(";").strip():
                statements.append(buf.strip())
            buf = ""
    if buf.strip() and not all(line.strip().startswith("--") or not line.strip() for line in buf.splitlines()):
        statements.append(buf.strip())
    return statements


# ---------------------------------------------------------------------------
# SQLite (sqlite3)
# ---------------------------------------------------------------------------


class _SqliteThread:
    """The one thread a ``sqlite3`` connection's statements run on, so a slow statement does not stall the event loop (the driver is
    synchronous).  A connection that was opened with ``check_same_thread=True`` cannot be used from another thread: the first
    refusal switches it to running its statements on the loop, as before."""

    def __init__(self) -> None:
        self._executor: Optional[ThreadPoolExecutor] = None
        self.inline = False

    async def run(self, fn: Callable[[], Any]) -> Any:
        if self.inline:
            return fn()
        if self._executor is None:
            self._executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="qcli-sqlite")
        future = asyncio.get_running_loop().run_in_executor(self._executor, fn)
        try:
            return await asyncio.shield(future)
        except asyncio.CancelledError:
            # The statement is already running on the thread: let it finish, so the connection is never shared mid-way
            await asyncio.wait({future})
            raise
        except sqlite3.ProgrammingError as exc:
            if "thread" not in str(exc):
                raise
            self.inline = True
            logging.getLogger("qodalis_cli.databases").debug(
                "a SQLite connection opened with check_same_thread=True cannot run its statements on a thread: they run on the event loop (%s)", exc)
            return fn()

    async def drain(self) -> None:
        """Waits until every statement handed to the thread has finished, then stops the thread (a later statement starts a new one).  The
        connection must not be closed while a statement runs on that thread: ``sqlite3`` frees what the statement is using and the process dies
        with a segmentation fault."""
        executor, self._executor = self._executor, None
        if executor is None:
            return
        # One worker, first in first out: when this no-op has run, everything queued before it has
        await asyncio.get_running_loop().run_in_executor(executor, lambda: None)
        executor.shutdown(wait=True)


class _SqliteSession:
    dialect = "sqlite"

    def __init__(self, conn: sqlite3.Connection, thread: Optional[_SqliteThread] = None) -> None:
        self._conn = conn
        self._thread = thread or _SqliteThread()

    async def query(self, sql: str, params: Sequence[Any] = (), max_rows: Optional[int] = None) -> list[Row]:
        values = [
            v.isoformat() if isinstance(v, datetime) else int(v) if isinstance(v, bool) else v for v in params
        ]

        def run() -> list[Row]:
            cursor = self._conn.execute(sql, values)
            if cursor.description is None:
                return []
            names = [d[0] for d in cursor.description]
            fetched = cursor.fetchall() if max_rows is None else cursor.fetchmany(max_rows)
            return [dict(zip(names, row)) for row in fetched]

        return await self._thread.run(run)

    async def exec(self, script: str) -> None:
        def run() -> None:
            for statement in split_sqlite_script(script):
                self._conn.execute(statement)

        await self._thread.run(run)


class _SqliteConnection:
    dialect = "sqlite"

    def __init__(self, conn: sqlite3.Connection, database: Optional[str] = None) -> None:
        self.database = cli_database_name(database, True) or cli_database_name(_sqlite_file(conn), True)
        # Explicit transactions (BEGIN IMMEDIATE ... COMMIT): no implicit ones around statements
        conn.isolation_level = None
        self._conn = conn
        self._lock = asyncio.Lock()
        self._thread = _SqliteThread()

    @asynccontextmanager
    async def session(self) -> AsyncIterator[_SqliteSession]:
        async with self._lock:
            yield _SqliteSession(self._conn, self._thread)

    async def drain(self) -> None:
        """Lets the statements that are running finish: call it before closing the ``sqlite3`` connection (see :meth:`_SqliteThread.drain`)."""
        async with self._lock:
            await self._thread.drain()


def sqlite_connection(conn: sqlite3.Connection, database: Optional[str] = None) -> CliSqlConnection:
    """A SQLite database from a ``sqlite3`` connection (one connection: sessions run one after another).
    The connection is switched to autocommit (``isolation_level = None``): migrations open their own
    transactions.  ``database``: its name in descriptions (default: the file's name)."""
    return _SqliteConnection(conn, database)


# ---------------------------------------------------------------------------
# PostgreSQL (asyncpg)
# ---------------------------------------------------------------------------


class _PostgresSession:
    dialect = "postgres"

    def __init__(self, conn: Any) -> None:
        self._conn = conn

    async def query(self, sql: str, params: Sequence[Any] = (), max_rows: Optional[int] = None) -> list[Row]:
        text = number_placeholders(sql, lambda n: f"${n}")
        if max_rows is None:
            return [dict(r) for r in await self._conn.fetch(text, *params)]
        # A cursor reads only what is asked for (it lives in a transaction, which the caller may already have open)
        statement = await self._conn.prepare(text)
        if self._conn.is_in_transaction():
            cursor = await statement.cursor(*params)
            return [dict(r) for r in await cursor.fetch(max_rows)]
        async with self._conn.transaction():
            cursor = await statement.cursor(*params)
            return [dict(r) for r in await cursor.fetch(max_rows)]

    async def exec(self, script: str) -> None:
        await self._conn.execute(script)


def _postgres_database(pool: Any) -> Optional[str]:
    """asyncpg keeps the pool's ``database`` keyword and DSN."""
    kwargs = getattr(pool, "_connect_kwargs", None)
    if isinstance(kwargs, dict):
        name = cli_database_name(kwargs.get("database"))
        if name:
            return name
        name = cli_database_name(kwargs.get("dsn"))
        if name:
            return name
    args = getattr(pool, "_connect_args", None)
    if isinstance(args, (list, tuple)) and args:
        return cli_database_name(args[0])
    return None


class _PostgresConnection:
    dialect = "postgres"

    def __init__(self, pool: Any, database: Optional[str] = None) -> None:
        self._pool = pool
        self.database = cli_database_name(database) or _postgres_database(pool)

    @asynccontextmanager
    async def session(self) -> AsyncIterator[_PostgresSession]:
        async with self._pool.acquire() as conn:
            yield _PostgresSession(conn)


def postgres_connection(pool: Any, database: Optional[str] = None) -> CliSqlConnection:
    """A PostgreSQL database from an ``asyncpg`` pool (``await asyncpg.create_pool(dsn)``).  ``database``:
    its name in descriptions (default: the pool's database or the DSN's path)."""
    return _PostgresConnection(pool, database)


# ---------------------------------------------------------------------------
# MySQL / MariaDB (aiomysql)
# ---------------------------------------------------------------------------


class _MysqlSession:
    dialect = "mysql"

    def __init__(self, conn: Any) -> None:
        self._conn = conn

    async def query(self, sql: str, params: Sequence[Any] = (), max_rows: Optional[int] = None) -> list[Row]:
        async with self._conn.cursor() as cursor:
            await cursor.execute(_percent_style(sql), [_naive_utc(p) for p in params] if params else None)
            if cursor.description is None:
                return []
            names = [d[0] for d in cursor.description]
            fetched = await cursor.fetchall() if max_rows is None else await cursor.fetchmany(max_rows)
            return [dict(zip(names, row)) for row in fetched]

    async def exec(self, script: str) -> None:
        async with self._conn.cursor() as cursor:
            await cursor.execute(script)
            while await cursor.nextset():
                pass


def _mysql_database(pool: Any) -> Optional[str]:
    """aiomysql keeps the pool's connection keywords (``db``)."""
    kwargs = getattr(pool, "_conn_kwargs", None)
    if isinstance(kwargs, dict):
        return cli_database_name(kwargs.get("db") or kwargs.get("database"))
    return None


class _MysqlConnection:
    dialect = "mysql"

    def __init__(self, pool: Any, database: Optional[str] = None) -> None:
        self._pool = pool
        self.database = cli_database_name(database) or _mysql_database(pool)

    @asynccontextmanager
    async def session(self) -> AsyncIterator[_MysqlSession]:
        async with self._pool.acquire() as conn:
            await conn.autocommit(True)
            yield _MysqlSession(conn)


def mysql_connection(pool: Any, database: Optional[str] = None) -> CliSqlConnection:
    """A MySQL / MariaDB database from an ``aiomysql`` pool.  Migration scripts with several statements need
    the pool created with ``client_flag=pymysql.constants.CLIENT.MULTI_STATEMENTS``.  MySQL commits DDL
    statements on its own: a failing migration that created a table leaves it behind.  ``database``: its
    name in descriptions (default: the pool's ``db``)."""
    return _MysqlConnection(pool, database)


# ---------------------------------------------------------------------------
# SQL Server (pymssql, run on a thread of its own per session)
# ---------------------------------------------------------------------------


def _split_batches(script: str) -> list[str]:
    import re

    return [b for b in re.split(r"^\s*GO\s*;?\s*$", script, flags=re.IGNORECASE | re.MULTILINE) if b.strip()]


class _MssqlSession:
    dialect = "mssql"

    def __init__(self, conn: Any, executor: ThreadPoolExecutor) -> None:
        self._conn = conn
        self._executor = executor

    async def _run(self, fn: Callable[[], Any]) -> Any:
        return await asyncio.get_running_loop().run_in_executor(self._executor, fn)

    async def query(self, sql: str, params: Sequence[Any] = (), max_rows: Optional[int] = None) -> list[Row]:
        def run() -> list[Row]:
            cursor = self._conn.cursor()
            try:
                if params:
                    cursor.execute(_percent_style(sql), tuple(_naive_utc(p) for p in params))
                else:
                    cursor.execute(sql)
                # The first result set with rows (a batch may run statements without one first)
                while cursor.description is None:
                    if not cursor.nextset():
                        return []
                names = [d[0] for d in cursor.description]
                fetched = cursor.fetchall() if max_rows is None else cursor.fetchmany(max_rows)
                rows = [dict(zip(names, row)) for row in fetched]
                while cursor.nextset():
                    pass
                return rows
            finally:
                cursor.close()

        return await self._run(run)

    async def exec(self, script: str) -> None:
        def run() -> None:
            cursor = self._conn.cursor()
            try:
                for batch in _split_batches(script):
                    cursor.execute(batch)
                    while cursor.nextset():
                        pass
            finally:
                cursor.close()

        await self._run(run)


class _MssqlConnection:
    dialect = "mssql"

    def __init__(self, connect: Callable[[], Any], database: Optional[str] = None) -> None:
        self._connect = connect
        self.database = cli_database_name(database)

    @asynccontextmanager
    async def session(self) -> AsyncIterator[_MssqlSession]:
        executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="qcli-mssql")
        loop = asyncio.get_running_loop()
        try:
            conn = await loop.run_in_executor(executor, self._connect)
            try:
                await loop.run_in_executor(executor, lambda: conn.autocommit(True))
                yield _MssqlSession(conn, executor)
            finally:
                await loop.run_in_executor(executor, conn.close)
        finally:
            executor.shutdown(wait=False)


def mssql_connection(connect: Callable[[], Any], database: Optional[str] = None) -> CliSqlConnection:
    """A SQL Server database from a function opening a ``pymssql`` connection
    (``lambda: pymssql.connect(server, user, password, database)``).  Each session opens its own connection,
    so locks and transactions stay on it; ``GO`` lines split a script into batches.  ``database``: its
    name in descriptions (the connect function does not tell it)."""
    return _MssqlConnection(connect, database)
