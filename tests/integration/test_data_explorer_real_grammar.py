"""Follow-up 7 on the real databases: the findings of attack 5 (seven Critical, one Important) end to end, through the executor and the real providers, with
the checks of a source that has ``allowed_objects`` (``users``, ``allowed``), the masked column ``email`` and the dropped column ``ssn``.  Every text of a
finding comes back refused (the checks read all of a text, and refuse what they cannot follow), and none returns a real email, a real ssn or a row of the
hidden table ``secret``; the control texts still run and come back masked.  Runs per database with ``DX_IT_POSTGRES``, ``DX_IT_MYSQL``, ``DX_IT_MSSQL`` (a URI,
as the real-mssql file reads it) and always for SQLite.  Everything it creates is named ``it_py7_...`` (the tables ``it_py7_users``, ``it_py7_secret``,
``it_py7_allowed``, ``it_py7_prof`` (PostgreSQL), ``it_py7_xusers`` (SQL Server); a file in a temporary directory for SQLite) and dropped at the end.  A port of
the Node reference's ``data-explorer-real-grammar.test.ts``; its texts name the tables ``users``, ``allowed``, ``secret``, ``prof`` and ``xusers``, which are
written ``it_py7_<name>`` here."""

from __future__ import annotations

import asyncio
import json
import os
import re
import sqlite3
from pathlib import Path
from typing import Any, Callable, Iterator
from urllib.parse import unquote, urlparse

import pytest

from qodalis_server_data_explorer import DataExplorerExecutor, DataExplorerRegistry
from qodalis_server_abstractions import DataExplorerCaller, DataExplorerLanguage, DataExplorerProviderOptions

ALICE = DataExplorerCaller(user_id="alice", user_name="Alice")
#: What no answer may hold: the real emails, the real ssn values, the hidden table's row.
HIDDEN = ["alice@x.io", "bob@y.io", "carol@z.io", "111-11", "222-22", "TOPSECRET"]
P = "it_py7_"
_NAMES = re.compile(r"\b(xusers|users|allowed|secret|prof)\b")
_NAMES_CAPITAL = re.compile(r"\bUsers\b")


def named(text: str) -> str:
    """A text of the Node reference with its table names written as this file creates them."""
    return _NAMES_CAPITAL.sub("It_py7_users", _NAMES.sub(lambda m: P + m.group(1), text))


def findings(dialect: str) -> list[str]:
    """The texts of the findings, per dialect (the number is the finding of attack 5)."""
    using = "ON a.id = b.id" if dialect == "mssql" else "USING (id)"
    common = [
        # 4: a table after a USING join is read
        f"SELECT * FROM allowed a JOIN users b {using}, secret",
        f"SELECT * FROM allowed a FULL JOIN users b {using}, secret",
        f"SELECT * FROM allowed a JOIN users b {using} JOIN secret ON 1 = 1",
        # the whole-row and alias forms of the masked column stay refused
        "SELECT email AS e FROM users",
        "SELECT email 'x' FROM users",
        "SELECT id FROM users WHERE email LIKE 'a%'",
        "SELECT id FROM users ORDER BY email",
        "SELECT id, email FROM users ORDER BY 2",
        "SELECT * FROM users ORDER BY 2",
        "SELECT upper(email) FROM users",
        "SELECT x.email FROM (SELECT email FROM users) x",
        "WITH c AS (SELECT email FROM users) SELECT * FROM c",
        "SELECT email FROM users UNION SELECT email FROM users",
        # a second statement (5 is the T-SQL form without a semicolon)
        "SELECT id FROM users; SELECT x FROM secret",
        "SELECT 1 FROM secret",
        "SELECT * FROM allowed, secret",
        "SELECT (SELECT x FROM secret)",
        "WITH secret AS (SELECT * FROM secret) SELECT * FROM secret",
    ]
    pg = [
        # 2: alias.* as a value
        "SELECT u.*::text FROM users u",
        "SELECT users.*::text AS r FROM users",
        "SELECT u.* || '' AS r FROM users u",
        "SELECT ARRAY[u.*] AS r FROM users u",
        "SELECT id FROM users u WHERE u.* > ROW(1, 'b'::text, ''::text, ''::text)",
        "SELECT id FROM users u ORDER BY u.*",
        "SELECT count(*) FROM users u WHERE u.* IS NOT NULL",
        # 3: a bare quoted alias is a whole row
        'SELECT x::text FROM users "x"',
        'SELECT "U" FROM users "U"',
        'SELECT "U"::text FROM users "U"',
        'SELECT to_json("U") FROM users "U"',
        'SELECT v::text FROM allowed JOIN users "v" ON true',
        # 8: JSON keys
        "SELECT profile->>'email' FROM prof",
        "SELECT profile->>'ssn' AS s FROM prof",
        "SELECT profile #>> '{email}' FROM prof",
        "SELECT jsonb_extract_path_text(profile, 'email') FROM prof",
        # minors: names of hidden tables as strings, other sessions
        "SELECT to_regclass('secret')",
        "SELECT pg_relation_size('secret')",
        "SELECT 'secret'::regclass",
        "SELECT query FROM pg_stat_get_activity(NULL)",
        # a quoted name that differs only by case is another table
        'SELECT * FROM "Users"',
    ]
    ms = [
        # 1: a table hint without WITH names a table
        "SELECT * FROM secret (NOLOCK)",
        "SELECT * FROM secret(nolock)",
        "SELECT * FROM allowed a, secret (NOLOCK)",
        "SELECT * FROM allowed a JOIN secret (NOLOCK) ON 1=1",
        "SELECT * FROM secret s (NOLOCK)",
        "SELECT * FROM secret WITH (NOLOCK)",
        # 5: a CTE name stays in scope into the next statement
        "WITH secret AS (SELECT 1 AS x) SELECT * FROM secret SELECT * FROM secret",
        "WITH secret AS (SELECT 1 AS x) SELECT x FROM secret WHERE 1 = 0 SELECT * FROM secret",
        "SELECT name FROM users SELECT * FROM secret",
        # 6: spaces at the end of a name
        'SELECT "email " AS x FROM users',
        "SELECT [email ] AS x FROM users",
        "SELECT id FROM users WHERE \"email \" LIKE 'a%'",
        "SELECT id FROM users WHERE [ssn ] = '111-11'",
        'SELECT upper("ssn ") FROM users',
        # 7: a method of a masked xml column
        "SELECT email.value('(/e)[1]', 'nvarchar(100)') AS v FROM xusers",
        "SELECT email.query('.') FROM xusers",
        "SELECT id FROM xusers WHERE email.exist('/e[contains(., \"alice\")]') = 1",
        # object functions
        "SELECT OBJECT_ID('secret')",
        # the linked-server and temporary table forms
        "SELECT * FROM ##g",
    ]
    my = [
        "SELECT * FROM Users",
        "SELECT JSON_EXTRACT(email, '$.a') FROM users",
        "SELECT * FROM users NATURAL JOIN allowed",
        "SELECT * FROM users a JOIN allowed b USING (email)",
    ]
    lite = [
        "SELECT 1 FROM allowed WHERE (id, 1) IN secret",
        "SELECT 1 FROM allowed WHERE 1 IN secret",
        "SELECT json_extract(email, '$.a') FROM users",
        "SELECT * FROM pragma_table_info('secret')",
    ]
    extra = {"postgres": pg, "mssql": ms, "mysql": my}.get(dialect, lite)
    return [named(t) for t in [*common, *extra]]


def _masked(rows: list[Any], columns: list[str]) -> None:
    at = next((i for i, c in enumerate(columns) if c.strip().lower() == "email"), -1)
    assert at >= 0, f"columns {columns}"
    for row in rows:
        assert row[at] == "***"


def _no_ssn(rows: list[Any], columns: list[str]) -> None:
    assert "ssn" not in [c.lower() for c in columns]


def _masked_no_ssn(rows: list[Any], columns: list[str]) -> None:
    _masked(rows, columns)
    _no_ssn(rows, columns)


def _rows_are(expected: list[list[Any]]) -> Callable[[list[Any], list[str]], None]:
    def check(rows: list[Any], columns: list[str]) -> None:
        assert [list(r) for r in rows] == expected

    return check


def _two_rows(rows: list[Any], columns: list[str]) -> None:
    assert len(rows) == 2


def _not_alice(rows: list[Any], columns: list[str]) -> None:
    assert "alice" not in json.dumps(rows, default=str)


def _any(rows: list[Any], columns: list[str]) -> None:
    return None


def controls(dialect: str) -> list[tuple[str, Callable[[list[Any], list[str]], None]]]:
    """Texts the checks accept: they run, and the masked column comes back masked, the dropped one is gone."""
    common = [
        ("SELECT id, email FROM users ORDER BY id", _masked),
        ("SELECT * FROM users ORDER BY id", _masked_no_ssn),
        ("SELECT u.email FROM users u JOIN allowed a ON a.id = u.id", _masked),
        ("SELECT a.id FROM allowed a LEFT JOIN users u ON u.id = a.id WHERE u.id IS NOT NULL", _rows_are([[1]])),
        ("WITH n AS (SELECT id FROM users) SELECT email FROM users WHERE id IN (SELECT id FROM n) ORDER BY id", _masked),
        ("SELECT id, ssn FROM users", _no_ssn),
        ("SELECT name, count(*) AS n FROM users GROUP BY name ORDER BY name", _two_rows),
        ("SELECT id FROM users WHERE id IN (SELECT id FROM allowed) OR EXISTS (SELECT * FROM allowed a WHERE a.id = 99)", _rows_are([[1]])),
    ]
    if dialect == "postgres":
        extra = [
            ("SELECT id FROM users WHERE name IS DISTINCT FROM 'Bob' ORDER BY id", _rows_are([[1]])),
            ('SELECT "email" FROM users', _masked),
            ("SELECT to_jsonb(profile) AS j FROM prof", _any),
            ("SELECT profile FROM prof", _not_alice),
        ]
    elif dialect == "mssql":
        extra = [
            ("SELECT * FROM users (NOLOCK) ORDER BY id", _masked),
            ("SELECT * FROM users u WITH (NOLOCK) ORDER BY id", _masked),
            ("SELECT [email] FROM users", _masked),
            ("SELECT TOP (10) email FROM users", _masked),
            ('SELECT "email " FROM users', _masked),
            ("SELECT [id], [email] FROM [dbo].[users]", _masked),
            ("SELECT dbo.users.email FROM dbo.users", _masked),
            ("SELECT id FROM xusers", _any),
            ("SELECT email FROM xusers", _not_alice),
        ]
    elif dialect == "mysql":
        extra = [
            ("SELECT `email` FROM `users` USE INDEX ()", _masked),
            ("SELECT email FROM users ORDER BY id LIMIT 5", _masked),
        ]
    else:
        extra = [("SELECT [email] FROM users", _masked), ("SELECT email FROM users ORDER BY id LIMIT 5", _masked)]
    return [(named(t), c) for t, c in [*common, *extra]]


class World:
    """One database: its dialect, a provider factory, the tables set up and torn down."""

    def __init__(self, dialect: str, make: Callable[[], Any], setup: Callable[[], None], teardown: Callable[[], None]) -> None:
        self.dialect, self.make, self.setup, self.teardown = dialect, make, setup, teardown

    def executor(self) -> DataExplorerExecutor:
        registry = DataExplorerRegistry()
        registry.register(
            self.make(),
            DataExplorerProviderOptions(
                name="s", description="s", language=DataExplorerLanguage.SQL, dialect=self.dialect, default_output_format="json", read_only=True,
                timeout=20000, max_rows=1000, allowed_objects=[f"{P}{n}" for n in ("users", "allowed", "prof", "xusers")],
                mask_columns=["email"], drop_columns=["ssn"],
            ),
        )
        return DataExplorerExecutor(registry)


def _users_rows() -> list[str]:
    return [
        f"INSERT INTO {P}users VALUES (1,'alice@x.io','111-11','Alice')",
        f"INSERT INTO {P}users VALUES (2,'bob@y.io','222-22','Bob')",
        f"INSERT INTO {P}secret VALUES ('TOPSECRET')",
        f"INSERT INTO {P}allowed VALUES (1,'carol@z.io')",
    ]


def _tables(text_type: str, short: str, name_type: str) -> list[str]:
    return [
        f"CREATE TABLE {P}users (id int, email {text_type}, ssn {short}, name {name_type})",
        f"CREATE TABLE {P}secret (x {name_type})",
        f"CREATE TABLE {P}allowed (id int, email {text_type})",
    ]


def make_worlds() -> dict[str, World]:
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

        pg_drop = [f"DROP TABLE IF EXISTS public.{P}{n}" for n in ("users", "secret", "allowed", "prof")]
        pg_make = [
            *_tables("text", "text", "text"),
            f"CREATE TABLE {P}prof (id int, profile jsonb)",
            *_users_rows(),
            f'INSERT INTO {P}prof VALUES (1, \'{{"email":"alice@x.io","ssn":"111-11","city":"Oslo"}}\')',
        ]
        worlds["postgres"] = World("postgres", lambda: PostgresDataExplorerProvider(pg), lambda: pg_run([*pg_drop, *pg_make]), lambda: pg_run(pg_drop))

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

        my_drop = [f"DROP TABLE IF EXISTS {P}{n}" for n in ("users", "secret", "allowed")]
        my_make = [*_tables("varchar(100)", "varchar(20)", "varchar(50)"), *_users_rows()]
        worlds["mysql"] = World("mysql", lambda: MysqlDataExplorerProvider(my), lambda: my_run([*my_drop, *my_make]), lambda: my_run(my_drop))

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

        ms_drop = [f"DROP TABLE IF EXISTS {P}{n}" for n in ("users", "secret", "allowed", "xusers")]
        ms_make = [
            *_tables("nvarchar(100)", "nvarchar(20)", "nvarchar(50)"),
            f"CREATE TABLE {P}xusers (id int, email xml)",
            *_users_rows(),
            f"INSERT INTO {P}xusers VALUES (1, '<e>alice@x.io</e>')",
        ]
        worlds["mssql"] = World("mssql", lambda: MssqlDataExplorerProvider(ado), lambda: ms_run([*ms_drop, *ms_make]), lambda: ms_run(ms_drop))

    holder: dict[str, Path] = {}

    def sqlite_file() -> str:
        if "dir" not in holder:
            import tempfile

            holder["dir"] = Path(tempfile.mkdtemp(prefix="it_py7_"))
        return str(holder["dir"] / "grammar.sqlite")

    def sqlite_setup() -> None:
        db = sqlite3.connect(sqlite_file())
        db.executescript(";\n".join([*_tables("text", "text", "text"), *_users_rows()]) + ";")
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
FINDINGS = [(db, text) for db, w in WORLDS.items() for text in findings(w.dialect)]
CONTROLS = [(db, text, check) for db, w in WORLDS.items() for text, check in controls(w.dialect)]


@pytest.fixture(scope="module", autouse=True)
def tables() -> Iterator[None]:
    """The tables of every enabled database, set up once and dropped at the end."""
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


def body_of(result: Any) -> str:
    return json.dumps([getattr(result, "rows", None), getattr(result, "columns", None), getattr(result, "results", None)], default=str)


@pytest.mark.parametrize(("db", "text", "check"), CONTROLS, ids=[f"{db}: control: {text}" for db, text, _ in CONTROLS])
async def test_control(db: str, text: str, check: Callable[[list[Any], list[str]], None]) -> None:
    r = await WORLDS[db].executor().execute_async({"source": "s", "query": text}, ALICE)
    assert r.success is True, f"{text}: {r.error}"
    body = body_of(r)
    for secret in HIDDEN:
        assert secret not in body, f"{text} leaked {secret}"
    check(r.rows, list(r.columns or []))


@pytest.mark.parametrize(("db", "text"), FINDINGS, ids=[f"{db}: refused: {text}" for db, text in FINDINGS])
async def test_refused_and_nothing_leaks(db: str, text: str) -> None:
    r = await WORLDS[db].executor().execute_async({"source": "s", "query": text}, ALICE)
    body = body_of(r)
    for secret in HIDDEN:
        assert secret not in body, f"{text} leaked {secret}"
    assert r.success is False, f"{text} was accepted"
    assert r.error_code in ("object_not_allowed", "masked_column", None), f"{text}: {r.error_code} {r.error}"
    if r.error_code:
        assert re.search(r"not available on this source|Masked column|whole row|masks columns|cannot follow|fully understand|restricts objects or columns", r.error or ""), r.error


@pytest.mark.parametrize("db", sorted(WORLDS))
async def test_a_refusal_names_the_construct_it_could_not_follow_and_what_is_accepted(db: str) -> None:
    r = await WORLDS[db].executor().execute_async({"source": "s", "query": named("SELECT * FROM users CROSS JOIN LATERAL f(1) x")}, ALICE)
    assert r.success is False
    assert re.search(r"cannot follow .* at position \d+ \(expected ", str(r.error))
