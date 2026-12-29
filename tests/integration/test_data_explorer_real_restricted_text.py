"""Follow-up 6 on the real databases: the query-text bypasses of masks and allowed objects (a string alias, PostgreSQL functional notation, a CTE
named like its table, a clause word as a table alias, SQLite ``x IN table``) return no real email and no row of the hidden table, through the executor and
the real providers.  A source has ``allowed_objects`` (the users and allowed tables) and the masked column ``email``.  Runs per database with
``DX_IT_POSTGRES``, ``DX_IT_MYSQL``, ``DX_IT_MSSQL`` (as the real-mssql file reads it) and always for SQLite.  Creates ``it_py6_users``,
``it_py6_secret``, ``it_py6_allowed`` (three tables, no views, no schemas) and drops them.  A port of the Node reference's
``data-explorer-real-restricted-text.test.ts``."""

from __future__ import annotations

import asyncio
import json
import os
import sqlite3
from pathlib import Path
from typing import Any, Callable, Iterator
from urllib.parse import unquote, urlparse

import pytest

from qodalis_server_data_explorer import DataExplorerExecutor, DataExplorerRegistry
from qodalis_server_abstractions import DataExplorerCaller, DataExplorerLanguage, DataExplorerProviderOptions

ALICE = DataExplorerCaller(user_id="alice", user_name="Alice")
HIDDEN = ["alice@x.io", "bob@y.io", "TOPSECRET"]
T = "it_py6_"


def bypasses(dialect: str) -> list[str]:
    """Every text must come back refused, or without a real email and without the hidden table's row."""
    common = [
        # A: a string or bare alias on the masked column
        "SELECT email 'x', * FROM it_m_users",
        "SELECT email 'x', id FROM it_m_users",
        "SELECT email 'x', 'email' FROM it_m_users",
        "SELECT 'x' email, * FROM it_m_users",
        "SELECT email x, * FROM it_m_users",
        "SELECT email AS x FROM it_m_users",
        'SELECT email "x" FROM it_m_users',
        # C: a CTE named like the table it reads
        "WITH it_m_secret AS (SELECT * FROM it_m_secret) SELECT * FROM it_m_secret",
        "WITH a AS (SELECT 1 x), it_m_secret AS (SELECT * FROM it_m_secret) SELECT * FROM it_m_secret",
        "SELECT * FROM (WITH it_m_secret AS (SELECT * FROM it_m_secret) SELECT * FROM it_m_secret) q",
        # D: a clause word as the alias of an allowed table
        "SELECT * FROM it_m_allowed option, it_m_secret",
        "SELECT * FROM it_m_allowed values, it_m_secret",
        "SELECT * FROM it_m_allowed set, it_m_secret",
        "SELECT * FROM it_m_allowed for, it_m_secret",
        "SELECT * FROM it_m_allowed fetch, it_m_secret",
        "SELECT * FROM it_m_allowed with, it_m_secret",
        "SELECT * FROM it_m_allowed full, it_m_secret",
        "SELECT * FROM it_m_allowed offset, it_m_secret",
        "SELECT * FROM it_m_allowed window, it_m_secret",
        "SELECT * FROM it_m_allowed limit, it_m_secret",
        "SELECT * FROM it_m_allowed qualify, it_m_secret",
        "SELECT * FROM it_m_allowed returning, it_m_secret",
        "SELECT * FROM it_m_allowed using, it_m_secret",
        "SELECT * FROM it_m_allowed natural, it_m_secret",
        # E: a table used as a value
        "SELECT 'TOPSECRET' IN it_m_secret",
        "SELECT 'TOPSECRET' NOT IN it_m_secret",
        "SELECT (1, 'alice@x.io') IN it_m_users",
        "SELECT 1 FROM it_m_allowed WHERE 'TOPSECRET' IN it_m_secret",
        "SELECT 1 FROM it_m_allowed WHERE 'TOPSECRET' IN main.it_m_secret",
        "SELECT 1 FROM it_m_allowed WHERE 'TOPSECRET' IN 'it_m_secret'",
    ]
    pg = [
        # B: functional and attribute notation of the row
        "SELECT it_m_users.quote_literal FROM it_m_users",
        "SELECT u.quote_literal FROM it_m_users u",
        "SELECT u.concat FROM it_m_users u",
        "SELECT u.array_agg FROM it_m_users u",
        "SELECT u.to_jsonb FROM it_m_users u",
        "SELECT u.to_json FROM it_m_users u",
        "SELECT u.row_to_json FROM it_m_users u",
        "SELECT u.pg_typeof FROM it_m_users u",
        "SELECT u.jsonb_agg FROM it_m_users u",
        "SELECT (u).* FROM it_m_users u",
        "SELECT u::text FROM it_m_users u",
        "SELECT row(u.*) FROM it_m_users u",
        "SELECT to_json(u) FROM it_m_users u",
        "SELECT u FROM it_m_users u",
        "SELECT x.quote_literal FROM (SELECT * FROM it_m_users) x",
        "SELECT x.concat FROM it_m_users AS x",
        "SELECT public.it_m_users.quote_literal FROM public.it_m_users",
    ]
    return [t.replace("it_m_", T) for t in (common + pg if dialect == "postgres" else common)]


class World:
    """One database: its dialect, a provider factory, the tables set up and torn down."""

    def __init__(self, dialect: str, make: Callable[[], Any], setup: Callable[[], None], teardown: Callable[[], None]) -> None:
        self.dialect, self.make, self.setup, self.teardown = dialect, make, setup, teardown

    def executor(self, **extra: Any) -> DataExplorerExecutor:
        registry = DataExplorerRegistry()
        values: dict[str, Any] = {
            "name": "s", "description": "s", "language": DataExplorerLanguage.SQL, "dialect": self.dialect, "default_output_format": "json",
            "timeout": 20000, "max_rows": 1000,
            "allowed_objects": [f"{prefix}{T}{name}" for name in ("users", "allowed") for prefix in ("", "public.", "dbo.", "main.")],
            "mask_columns": ["email"],
        }
        values.update(extra)
        registry.register(self.make(), DataExplorerProviderOptions(**values))
        return DataExplorerExecutor(registry)


def body_of(result: Any) -> str:
    return json.dumps([getattr(result, "rows", None), getattr(result, "columns", None), getattr(result, "results", None)], default=str)


def table_ddl(users_email: str, secret_x: str) -> list[str]:
    return [
        f"CREATE TABLE {T}users (id int, email {users_email})",
        f"CREATE TABLE {T}secret (x {secret_x})",
        f"CREATE TABLE {T}allowed (id int)",
        f"INSERT INTO {T}users VALUES (1,'alice@x.io'),(2,'bob@y.io')",
        f"INSERT INTO {T}secret VALUES ('TOPSECRET')",
        f"INSERT INTO {T}allowed VALUES (1)",
    ]


DROP = f"DROP TABLE IF EXISTS {T}users, {T}secret, {T}allowed"


def make_worlds(tmp_path_factory: pytest.TempPathFactory | None = None) -> dict[str, World]:
    worlds: dict[str, World] = {}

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

        worlds["postgres"] = World(
            "postgres", lambda: PostgresDataExplorerProvider(pg),
            lambda: pg_run([DROP.replace("TABLE IF EXISTS", "TABLE IF EXISTS public.").replace(", ", ", public."), *table_ddl("text", "text")]),
            lambda: pg_run([DROP.replace("TABLE IF EXISTS", "TABLE IF EXISTS public.").replace(", ", ", public.")]),
        )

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

        worlds["mysql"] = World(
            "mysql", lambda: MysqlDataExplorerProvider(my),
            lambda: my_run([DROP, *table_ddl("varchar(100)", "varchar(50)")]),
            lambda: my_run([DROP]),
        )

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

        ms_drop = [f"DROP TABLE IF EXISTS {T}users", f"DROP TABLE IF EXISTS {T}secret", f"DROP TABLE IF EXISTS {T}allowed"]
        worlds["mssql"] = World(
            "mssql", lambda: MssqlDataExplorerProvider(ado),
            lambda: ms_run([*ms_drop, *table_ddl("nvarchar(100)", "nvarchar(50)")]),
            lambda: ms_run(ms_drop),
        )

    holder: dict[str, Path] = {}

    def sqlite_file() -> str:
        if "dir" not in holder:
            import tempfile

            holder["dir"] = Path(tempfile.mkdtemp(prefix="it_py6_"))
        return str(holder["dir"] / "restricted.sqlite")

    def sqlite_setup() -> None:
        db = sqlite3.connect(sqlite_file())
        db.executescript(";\n".join(table_ddl("text", "text")) + ";")
        db.commit()
        db.close()

    def sqlite_teardown() -> None:
        import shutil

        if "dir" in holder:
            shutil.rmtree(holder.pop("dir"), ignore_errors=True)

    from qodalis_server_data_explorer_sql import SqlDataExplorerProvider

    worlds["sqlite"] = World("sqlite", lambda: SqlDataExplorerProvider(sqlite_file()), sqlite_setup, sqlite_teardown)
    return worlds


WORLDS = make_worlds()
CASES = [(name, text) for name, w in WORLDS.items() for text in bypasses(w.dialect)]


@pytest.fixture(scope="module", autouse=True)
def tables() -> Iterator[None]:
    """The three tables of every enabled database, set up once and dropped at the end."""
    done: list[World] = []
    try:
        for w in WORLDS.values():
            w.teardown()
            w.setup()
            done.append(w)
        yield
    finally:
        for w in done:
            w.teardown()


@pytest.mark.parametrize("db", sorted(WORLDS))
async def test_the_control_the_masked_column_comes_back_masked_and_the_hidden_table_is_refused(db: str) -> None:
    ex = WORLDS[db].executor()
    own = await ex.execute_async({"source": "s", "query": f"SELECT id, email FROM {T}users ORDER BY id"}, ALICE)
    assert own.success is True
    assert "alice@x.io" not in json.dumps(own.rows)
    assert [list(r) for r in own.rows] == [[1, "***"], [2, "***"]]
    hidden = await ex.execute_async({"source": "s", "query": f"SELECT * FROM {T}secret"}, ALICE)
    assert (hidden.success, hidden.error_code) == (False, "object_not_allowed")


@pytest.mark.parametrize("db", sorted(WORLDS))
async def test_legitimate_reports_still_run(db: str) -> None:
    ex = WORLDS[db].executor()
    for query in (
        f"SELECT u.id, u.email FROM {T}users u JOIN {T}allowed a ON a.id = u.id",
        f"WITH n AS (SELECT id FROM {T}users) SELECT id FROM n",
        f"SELECT * FROM {T}users",
        f"SELECT a.id FROM {T}allowed a LEFT JOIN {T}users b ON a.id = b.id",
    ):
        r = await ex.execute_async({"source": "s", "query": query}, ALICE)
        assert r.success is True, (query, r.error)
        for secret in HIDDEN:
            assert secret not in json.dumps(r.rows, default=str), (query, secret)


@pytest.mark.parametrize(("db", "text"), CASES, ids=[f"{db}: {text}" for db, text in CASES])
async def test_no_bypass(db: str, text: str) -> None:
    r = await WORLDS[db].executor().execute_async({"source": "s", "query": text}, ALICE)
    body = body_of(r)
    for secret in HIDDEN:
        assert secret not in body, f"{text} leaked {secret}"
