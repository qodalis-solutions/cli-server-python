"""The real databases of the Follow-up 8 integration files (``DX_IT_POSTGRES``, ``DX_IT_MYSQL``, ``DX_IT_MSSQL`` and always SQLite): for each, a provider factory
and a runner of setup statements.  Every object a file creates is named ``it_py8_...`` (tables in the database the variable names; a file in a temporary
directory for SQLite) and is dropped by the file at the end; no statement touches the instance."""

from __future__ import annotations

import asyncio
import os
import shutil
import sqlite3
import tempfile
from pathlib import Path
from typing import Any, Callable
from urllib.parse import unquote, urlparse


class DbWorld:
    """One database: its dialect, a provider factory, and a runner of statements."""

    def __init__(self, dialect: str, make: Callable[[], Any], run: Callable[[list[str]], None], cleanup: Callable[[], None] | None = None) -> None:
        self.dialect, self.make, self.run, self.cleanup = dialect, make, run, cleanup or (lambda: None)


def make_worlds(prefix: str) -> dict[str, DbWorld]:
    worlds: dict[str, DbWorld] = {}
    pg = os.environ.get("DX_IT_POSTGRES")
    if pg:
        import asyncpg

        from qodalis_server_data_explorer_postgres import PostgresDataExplorerProvider

        def pg_run(statements: list[str]) -> None:
            async def go() -> None:
                conn = await asyncpg.connect(pg)
                try:
                    for s in statements:
                        await conn.execute(s)
                finally:
                    await conn.close()

            asyncio.run(go())

        worlds["postgres"] = DbWorld("postgres", lambda: PostgresDataExplorerProvider(pg), pg_run)

    my = os.environ.get("DX_IT_MYSQL")
    if my:
        import aiomysql

        from qodalis_server_data_explorer_mysql import MysqlDataExplorerProvider

        def my_run(statements: list[str]) -> None:
            parsed = urlparse(my)

            async def go() -> None:
                conn = await aiomysql.connect(
                    host=parsed.hostname, port=parsed.port or 3306, user=parsed.username, password=parsed.password or "",
                    db=parsed.path.lstrip("/"), autocommit=True,
                )
                try:
                    async with conn.cursor() as cursor:
                        for s in statements:
                            await cursor.execute(s)
                finally:
                    conn.close()

            asyncio.run(go())

        worlds["mysql"] = DbWorld("mysql", lambda: MysqlDataExplorerProvider(my), my_run)

    ms = os.environ.get("DX_IT_MSSQL")
    if ms:
        import pymssql

        from qodalis_server_data_explorer_mssql import MssqlDataExplorerProvider

        url = urlparse(ms)
        ado = (
            f"Server={url.hostname},{url.port or 1433};Database={url.path[1:]};User Id={unquote(url.username or '')};"
            f"Password={unquote(url.password or '')};Encrypt=false;TrustServerCertificate=true;"
        )

        def ms_run(statements: list[str]) -> None:
            conn = pymssql.connect(
                server=url.hostname, port=url.port or 1433, user=unquote(url.username or ""), password=unquote(url.password or ""),
                database=url.path[1:], autocommit=True, login_timeout=15,
            )
            try:
                cursor = conn.cursor()
                for s in statements:
                    cursor.execute(s)
            finally:
                conn.close()

        worlds["mssql"] = DbWorld("mssql", lambda: MssqlDataExplorerProvider(ado), ms_run)

    holder: dict[str, Path] = {}

    def sqlite_file() -> str:
        if "dir" not in holder:
            holder["dir"] = Path(tempfile.mkdtemp(prefix=prefix))
        return str(holder["dir"] / "world.sqlite")

    def sqlite_run(statements: list[str]) -> None:
        db = sqlite3.connect(sqlite_file())
        for s in statements:
            db.executescript(s + ";")
        db.commit()
        db.close()

    def sqlite_cleanup() -> None:
        if "dir" in holder:
            shutil.rmtree(holder.pop("dir"), ignore_errors=True)

    from qodalis_server_data_explorer_sql import SqlDataExplorerProvider

    worlds["sqlite"] = DbWorld("sqlite", lambda: SqlDataExplorerProvider(sqlite_file()), sqlite_run, sqlite_cleanup)
    return worlds
