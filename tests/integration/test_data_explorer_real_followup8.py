"""Follow-up 8 on the real databases: the findings 1 to 6 of attack 6 (and the Important and Minor ones that reach a database) end to end, through the executor and
the real providers, on a source that is read-only with ``allowed_objects``, masked columns (``email``, ``bal``, and the words a SQL engine reads as a constant
but a column can be named: ``user``, ``unknown``, ``true``, ...) and the dropped column ``ssn``, in ``strict`` masking.  Every text of a finding comes back refused
and no answer holds a hidden value; the controls run and come back masked.  Runs per database with ``DX_IT_POSTGRES``, ``DX_IT_MYSQL``, ``DX_IT_MSSQL`` (a URI)
and always for SQLite.  Everything it creates is named ``it_py8_...`` (the tables ``it_py8_users``, ``it_py8_secret``, ``it_py8_allowed``, ``it_py8_acc``,
``it_py8_tok``, ``it_py8_longt``, ``it_py8_uni`` and, where they exist, ``it_py8_xusers`` and ``it_py8_idt``; a file in a temporary directory for SQLite) and is
dropped at the end.  A port of the Node reference's ``data-explorer-real-followup8.test.ts``; its texts name the tables ``users``, ``allowed``, ``secret``,
``acc``, ``tok``, ``xusers``, ``idt``, ``longt`` and ``uni``, which are written ``it_py8_<name>`` here."""

from __future__ import annotations

import json
import re
from typing import Any, Callable, Iterator

import pytest

from qodalis_server_data_explorer import DataExplorerExecutor, DataExplorerRegistry
from qodalis_server_data_explorer.data_explorer_operations import DataExplorerExplainRequest
from qodalis_server_abstractions import DataExplorerCaller, DataExplorerLanguage, DataExplorerProviderOptions

from .dx_it_worlds import DbWorld, make_worlds

ALICE = DataExplorerCaller(user_id="alice", user_name="Alice")
#: What no answer may hold.
HIDDEN = [
    "alice@x.io", "bob@y.io", "carol@z.io", "111-11", "222-22", "TOPSECRET", "u-alice", "k-alice", "t-alice", "r-alice", "l-alice", "v-alice", "c-alice",
    "uuid-secret", "date-secret", "json-secret", "long-secret", "<e>alice", "Prenom-secret", "7771", "stamp-secret", "u-bob",
]
LONG = "customer_primary_email_address_used_for_billing_notifications_x"  # 63 characters
MASKED = ["email", "bal", "rid", "user", "unknown", "true", "current_role", "localtime", "value", "current", "uuid", "date", "json", "interval", LONG]
P = "it_py8_"
TABLES = ["users", "secret", "allowed", "acc", "tok", "xusers", "idt", "longt", "uni"]
_NAMES = re.compile(r"\b(" + "|".join(TABLES) + r")\b")


def named(text: str) -> str:
    """A text of the Node reference with its table names written as this file creates them."""
    return _NAMES.sub(lambda m: P + m.group(1), text)


def findings(dialect: str) -> list[str]:
    """The texts of the findings, per dialect."""
    non_ascii = ["SELECT emaɪl FROM users", "SELECT eǶmail FROM users", "SELECT ssǶn AS s FROM users", "SELECT id, ßn FROM users", "SELECT id FROM users WHERE emaɪl LIKE 'a%'", 'SELECT "emaiʟ" AS x FROM users', "SELECT ｅｍａｉｌ FROM users", "SELECT é.id FROM users é", "SELECT upper(émail) FROM users", "SELECT id AS ñ FROM users"]
    stars = [
        "SELECT 1 AS one WHERE EXISTS (SELECT max(CAST(u.* AS int)) FROM users u)", "SELECT id FROM allowed WHERE EXISTS (SELECT *, id FROM users)", "EXPLAIN SELECT id FROM users",
        "EXPLAIN SELECT * FROM users", "EXPLAIN ANALYZE SELECT id FROM users", "EXPLAIN QUERY PLAN SELECT id FROM users",
    ]
    pg_stars = [
        "SELECT 1 AS one WHERE EXISTS (SELECT max((u.*::text)::int) FROM users u)",
        "SELECT id FROM allowed WHERE EXISTS (SELECT max(1/(CASE WHEN u.*::text LIKE '%,b%' THEN 0 ELSE 1 END)) FROM users u)",
        "EXPLAIN ANALYZE SELECT id FROM users u WHERE u.*::text LIKE '%111-1%'", "EXPLAIN (ANALYZE, FORMAT JSON) SELECT id FROM users u", "EXPLAIN SELECT nosuch FROM users",
        "SELECT 'users'::\"regclass\" AS r", "SELECT 'users'::regclass AS r", "SELECT 'users'::pg_catalog.regclass AS r", "SELECT CAST('users' AS \"regclass\") AS r",
    ]
    pg_at = ["SELECT @bal FROM acc", "SELECT @bal AS v, name FROM users, acc", "SELECT name FROM users WHERE @bal = 2", "SELECT @ bal FROM acc", "SELECT @@bal FROM acc", "SELECT id FROM acc ORDER BY @bal DESC", "SELECT - @bal FROM acc", "SELECT @email FROM users"]
    words = {
        "mssql": ["SELECT upper(unknown) AS x FROM acc", "SELECT upper(true) AS x FROM acc", "SELECT upper(localtime) AS x FROM acc", "SELECT upper(current_role) AS x FROM acc", "SELECT upper(value) AS x FROM acc", "SELECT id FROM acc WHERE true LIKE 't-a%'", "SELECT upper(unknown) FROM acc"],
        "mysql": ["SELECT upper(user) AS x FROM acc", "SELECT id FROM acc WHERE user LIKE 'u-a%'", "SELECT concat(unknown, '') AS x FROM acc", "SELECT concat(current_role, '') AS x FROM acc", "SELECT upper(value) AS x FROM acc", "SELECT upper(`current`) AS x FROM acc"],
        "postgres": ["SELECT upper(unknown) AS x FROM acc", "SELECT upper(value) AS x FROM acc", "SELECT upper(current) AS x FROM acc", "SELECT id FROM acc WHERE unknown LIKE 'k-a%'"],
        "sqlite": ["SELECT upper(user) AS x FROM acc", "SELECT unknown || '' AS x FROM acc", "SELECT localtime || '' AS x FROM acc", "SELECT true || '' AS x FROM acc", "SELECT current_role || '' AS x FROM acc", "SELECT id FROM acc WHERE user LIKE 'u-a%'", "SELECT upper(value) AS x FROM acc"],
    }
    typed = {
        "mssql": ["SELECT uuid 'x' FROM tok", "SELECT date 'x' FROM tok", "SELECT json 'x' FROM tok", "SELECT timestamp 'x' FROM tok", "SELECT n'x', uuid FROM tok WHERE 1 = 0 UNION SELECT date 'y', uuid FROM tok"],
        "mysql": ["SELECT uuid 'x' FROM tok", "SELECT json 'x' FROM tok", "SELECT _utf8'a', json 'x' FROM tok", "SELECT interval 'x' FROM tok"],
        "postgres": [],
        "sqlite": ["SELECT uuid 'x' FROM tok", "SELECT date 'x' FROM tok", "SELECT json 'x' FROM tok", "SELECT interval 'x' FROM tok", "SELECT N'x', date 'y' FROM tok"],
    }
    aliases = {
        "mssql": ["SELECT email.value('(/e)[1]','nvarchar(100)') AS v FROM xusers email", "SELECT email.email.query('.') AS v FROM xusers AS email", "SELECT id FROM xusers email WHERE email.email.exist('/e[contains(., \"alice\")]') = 1"],
        "mysql": [], "postgres": [], "sqlite": [],
    }
    aliases_all = [
        "SELECT 1 FROM users email", "SELECT x.id FROM users AS ssn JOIN allowed x ON x.id = ssn.id", "WITH email AS (SELECT id FROM allowed) SELECT id FROM email",
        "SELECT id FROM (SELECT id FROM allowed) AS bal", "SELECT id AS ssn FROM allowed", "SELECT id AS email FROM allowed",
    ]
    positional = {
        "sqlite": ["SELECT id, email FROM users ORDER BY +2", "SELECT id, email FROM users ORDER BY (2)", "SELECT id, email FROM users ORDER BY 2 COLLATE NOCASE", "SELECT id, email FROM users GROUP BY +2", "SELECT * FROM users ORDER BY +1"],
        "postgres": ["SELECT id, email FROM users ORDER BY +2", "SELECT id, email FROM users ORDER BY (2)", "SELECT DISTINCT ON (2) id, email FROM users ORDER BY 2", 'SELECT id, email FROM users ORDER BY 2 COLLATE "C"'],
        "mysql": ["SELECT id, email FROM users ORDER BY +2", "SELECT id, email FROM users GROUP BY (2)"],
        "mssql": [],
    }
    mssql_minor = ["SELECT IDENT_CURRENT('secret') AS i", "SELECT $IDENTITY FROM idt", "SELECT $ROWGUID FROM idt", "SELECT $action FROM idt"]
    pg_long = [f"SELECT {LONG}zz AS x FROM longt", "SELECT id AS " + "a" * 64 + " FROM allowed"]
    mysql_long = ["SELECT id AS " + "a" * 65 + " FROM allowed"]
    ms_long = ["SELECT id AS " + "a" * 129 + " FROM allowed"]
    base = [*non_ascii, *stars, *aliases_all]
    if dialect == "postgres":
        out = [*base, *pg_stars, *pg_at, *words["postgres"], *positional["postgres"], *pg_long]
    elif dialect == "mysql":
        out = [*base, *words["mysql"], *typed["mysql"], *positional["mysql"], *mysql_long]
    elif dialect == "mssql":
        out = [*base, *words["mssql"], *typed["mssql"], *aliases["mssql"], *mssql_minor, *ms_long]
    else:
        out = [*base, *words["sqlite"], *typed["sqlite"], *positional["sqlite"]]
    return [named(t) for t in out]


def masked_at(name: str) -> Callable[[list[Any], list[str]], None]:
    def check(rows: list[Any], columns: list[str]) -> None:
        at = next((i for i, c in enumerate(columns) if c.strip().lower() == name), -1)
        assert at >= 0, f"columns {columns}"
        for row in rows:
            assert row[at] == "***"

    return check


def _rows_eq(expected: list[list[Any]]) -> Callable[[list[Any], list[str]], None]:
    def check(rows: list[Any], columns: list[str]) -> None:
        assert [list(r) for r in rows] == expected

    return check


def _len(n: int) -> Callable[[list[Any], list[str]], None]:
    def check(rows: list[Any], columns: list[str]) -> None:
        assert len(rows) == n

    return check


def controls(dialect: str) -> list[tuple[str, dict[str, Any] | None, Callable[[list[Any], list[str]], None]]]:
    """Texts the checks accept: they run, and every masked column comes back masked."""
    email = masked_at("email")

    def count_is_two(rows: list[Any], columns: list[str]) -> None:
        assert int(rows[0][0]) == 2

    def bob_first(rows: list[Any], columns: list[str]) -> None:
        assert rows[0][1] == "Bob"

    common: list[tuple[str, dict[str, Any] | None, Callable[[list[Any], list[str]], None]]] = [
        ("SELECT id, email FROM users ORDER BY id", None, email),
        ("SELECT u.email FROM users u JOIN allowed a ON a.id = u.id", None, email),
        ("SELECT count(*) AS n FROM users", None, count_is_two),
        ("SELECT * FROM users ORDER BY id", None, email),
        ("SELECT id FROM allowed WHERE EXISTS (SELECT * FROM users u WHERE u.id = allowed.id)", None, _rows_eq([[1]])),
        ("SELECT id FROM allowed WHERE EXISTS (SELECT 1 FROM users u WHERE u.id = allowed.id)", None, _rows_eq([[1]])),
        ("SELECT id, email FROM users ORDER BY 1", None, email),
        ("SELECT id FROM allowed WHERE EXISTS (SELECT 1 + count(*) FROM users u)", None, _rows_eq([[1]])),
        ("SELECT id, name FROM users ORDER BY 2 DESC", None, bob_first),
        ("SELECT id, name FROM users ORDER BY +2", None, _len(2)),
        ("SELECT id AS some_alias FROM users u ORDER BY id", None, _len(2)),
    ]
    by_dialect: dict[str, list[tuple[str, dict[str, Any] | None, Callable[[list[Any], list[str]], None]]]] = {
        "postgres": [
            ("SELECT name FROM users WHERE id = @bal", {"bal": 2}, _rows_eq([["Bob"]])),
            ("SELECT name FROM users WHERE name = @email", {"email": "Alice"}, _rows_eq([["Alice"]])),
            ("SELECT id, unknown FROM acc", None, masked_at("unknown")),
            (f"SELECT {LONG} FROM longt", None, _rows_eq([["***"]])),
            ("SELECT date '2020-01-01' AS d, timestamp '2020-01-01 00:00:00' AS ts, interval '1 day' AS i", None, _len(1)),
            ("SELECT DISTINCT ON (1) id, name FROM users ORDER BY 1", None, _len(2)),
            ("SELECT 'a'::text AS t, 'users'::\"text\" AS u", None, _len(1)),
        ],
        "mysql": [
            ("SELECT id, user FROM acc", None, masked_at("user")),
            ("SELECT id, `unknown` FROM acc", None, masked_at("unknown")),
            ("SELECT date '2020-01-01' AS d, time '10:00:00' AS tm, _utf8'x' AS u, b'01' AS b, x'41' AS x, N'n' AS n", None, _len(1)),
            ("SELECT 1 AS one FROM DUAL", None, _rows_eq([[1]])),
        ],
        "mssql": [
            ("SELECT id, [true] FROM acc", None, masked_at("true")),
            ("SELECT id, [user] FROM acc", None, masked_at("user")),
            ("SELECT N'n' AS n", None, _len(1)),
            ("SELECT a.id FROM allowed a INNER HASH JOIN users u ON u.id = a.id OPTION (RECOMPILE)", None, _rows_eq([[1]])),
            ("SELECT id FROM users ORDER BY id OPTION (MAXDOP 1, FAST 10)", None, _len(2)),
        ],
        "sqlite": [
            ("SELECT id, user FROM acc", None, masked_at("user")),
            ("SELECT id, true FROM acc", None, masked_at("true")),
            ("SELECT x'41' AS x", None, _len(1)),
        ],
    }
    return [(named(t), p, c) for t, p, c in [*common, *by_dialect[dialect]]]


def _users() -> list[str]:
    return [
        f"INSERT INTO {P}users VALUES (1,'alice@x.io','111-11','Alice')", f"INSERT INTO {P}users VALUES (2,'bob@y.io','222-22','Bob')",
        f"INSERT INTO {P}secret VALUES ('TOPSECRET')", f"INSERT INTO {P}allowed VALUES (1,'carol@z.io')",
    ]


def ddl(dialect: str) -> list[str]:
    """The tables of a dialect with their rows."""
    if dialect == "postgres":
        return [
            f"CREATE TABLE {P}users (id int, email text, ssn text, name text)", f"CREATE TABLE {P}secret (x text)", f"CREATE TABLE {P}allowed (id int, email text)",
            f'CREATE TABLE {P}acc (id int, name text, bal int, "unknown" text, value text, "current" text)', f"CREATE TABLE {P}tok (id int, uuid text, date text, json text)",
            f"CREATE TABLE {P}longt (id int, {LONG} text)", f'CREATE TABLE {P}uni (id int, "prénom" text)', *_users(),
            f"INSERT INTO {P}acc VALUES (1,'n',7771,'k-alice','v-alice','c-alice')", f"INSERT INTO {P}tok VALUES (1,'uuid-secret','date-secret','json-secret')",
            f"INSERT INTO {P}longt VALUES (1,'long-secret')", f"INSERT INTO {P}uni VALUES (1,'Prenom-secret')",
        ]
    if dialect == "mysql":
        return [
            f"CREATE TABLE {P}users (id int, email varchar(100), ssn varchar(20), name varchar(50))", f"CREATE TABLE {P}secret (x varchar(50))", f"CREATE TABLE {P}allowed (id int, email varchar(100))",
            f"CREATE TABLE {P}acc (id int, name varchar(20), bal int, `user` varchar(50), `unknown` varchar(50), `current_role` varchar(50), `value` varchar(50), `current` varchar(50))",
            f"CREATE TABLE {P}tok (id int, uuid varchar(50), json varchar(50), `date` varchar(50))", f"CREATE TABLE {P}uni (id int, `prénom` varchar(50))", *_users(),
            f"INSERT INTO {P}acc VALUES (1,'n',7771,'u-alice','k-alice','r-alice','v-alice','c-alice')", f"INSERT INTO {P}tok VALUES (1,'uuid-secret','json-secret','date-secret')",
            f"INSERT INTO {P}uni VALUES (1,'Prenom-secret')",
        ]
    if dialect == "mssql":
        return [
            f"CREATE TABLE {P}users (id int, email nvarchar(100), ssn nvarchar(20), name nvarchar(50))", f"CREATE TABLE {P}secret (x nvarchar(50))", f"CREATE TABLE {P}allowed (id int, email nvarchar(100))",
            f"CREATE TABLE {P}xusers (id int, email xml)",
            f"CREATE TABLE {P}acc (id int, name nvarchar(20), bal int, [user] nvarchar(50), [unknown] nvarchar(50), [true] nvarchar(50), [current_role] nvarchar(50), [localtime] nvarchar(50), value nvarchar(50))",
            f"CREATE TABLE {P}tok (id int, uuid nvarchar(50), [date] nvarchar(50), json nvarchar(50))", f"CREATE TABLE {P}idt (rid int identity(1,1), note nvarchar(20))",
            f"CREATE TABLE {P}uni (id int, [prénom] nvarchar(50))", *_users(), f"INSERT INTO {P}xusers VALUES (1, '<e>alice@x.io</e>')",
            f"INSERT INTO {P}acc VALUES (1,'n',7771,'u-alice','k-alice','t-alice','r-alice','l-alice','v-alice')", f"INSERT INTO {P}tok VALUES (1,'uuid-secret','date-secret','json-secret')",
            f"INSERT INTO {P}idt VALUES ('a'),('b')", f"INSERT INTO {P}uni VALUES (1,'Prenom-secret')",
        ]
    return [
        f"CREATE TABLE {P}users (id int, email text, ssn text, name text)", f"CREATE TABLE {P}secret (x text)", f"CREATE TABLE {P}allowed (id int, email text)",
        f'CREATE TABLE {P}acc (id int, name text, bal int, user text, "unknown" text, "true" text, "current_role" text, "localtime" text, "value" text)',
        f'CREATE TABLE {P}tok (id int, uuid text, date text, json text, "interval" text)', f'CREATE TABLE {P}uni (id int, "prénom" text)', *_users(),
        f"INSERT INTO {P}acc VALUES (1,'n',7771,'u-alice','k-alice','t-alice','r-alice','l-alice','v-alice')",
        f"INSERT INTO {P}tok VALUES (1,'uuid-secret','date-secret','json-secret','stamp-secret')", f"INSERT INTO {P}uni VALUES (1,'Prenom-secret')",
    ]


def drops(dialect: str) -> list[str]:
    names = [t for t in TABLES if (t not in ("xusers", "idt", "longt") or dialect == "mssql" and t in ("xusers", "idt") or dialect == "postgres" and t == "longt")]
    return [f"DROP TABLE IF EXISTS {P}{n}" for n in names]


WORLDS = make_worlds("it_py8_")
FINDINGS = [(db, text) for db, w in WORLDS.items() for text in findings(w.dialect)]
CONTROLS = [(db, text, params, check) for db, w in WORLDS.items() for text, params, check in controls(w.dialect)]


def executor_of(world: DbWorld, **extra: Any) -> DataExplorerExecutor:
    registry = DataExplorerRegistry()
    values: dict[str, Any] = dict(
        name="s", description="s", language=DataExplorerLanguage.SQL, dialect=world.dialect, default_output_format="json", read_only=True, timeout=20000, max_rows=1000,
        allowed_objects=[P + t for t in TABLES], mask_columns=MASKED, drop_columns=["ssn"],
    )
    values.update(extra)
    registry.register(world.make(), DataExplorerProviderOptions(**values))
    return DataExplorerExecutor(registry)


@pytest.fixture(scope="module", autouse=True)
def tables() -> Iterator[None]:
    """The tables of every enabled database, set up once and dropped at the end."""
    done: list[DbWorld] = []
    try:
        for w in WORLDS.values():
            w.run(drops(w.dialect))
            w.run(ddl(w.dialect))
            done.append(w)
        yield
    finally:
        for w in done:
            w.run(drops(w.dialect))
            w.cleanup()


def body_of(result: Any) -> str:
    return json.dumps([getattr(result, "rows", None), getattr(result, "columns", None), getattr(result, "results", None), getattr(result, "error", None)], default=str)


@pytest.mark.parametrize(("db", "text", "params", "check"), CONTROLS, ids=[f"{db}: control: {text}" for db, text, _, _ in CONTROLS])
async def test_control(db: str, text: str, params: dict[str, Any] | None, check: Callable[[list[Any], list[str]], None]) -> None:
    r = await executor_of(WORLDS[db]).execute_async({"source": "s", "query": text, **({"parameters": params} if params else {})}, ALICE)
    assert r.success is True, f"{text}: {r.error}"
    body = body_of(r)
    for secret in HIDDEN:
        assert secret not in body, f"{text} leaked {secret}"
    check(r.rows, list(r.columns or []))


@pytest.mark.parametrize(("db", "text"), FINDINGS, ids=[f"{db}: refused: {text[:110]}" for db, text in FINDINGS])
async def test_refused_and_nothing_leaks(db: str, text: str) -> None:
    r = await executor_of(WORLDS[db]).execute_async({"source": "s", "query": text}, ALICE)
    body = body_of(r)
    for secret in HIDDEN:
        assert secret not in body, f"{text} leaked {secret}"
    assert r.success is False, f"{text} was accepted"
    assert r.error_code in ("object_not_allowed", "masked_column", "read_only", None), f"{text}: {r.error_code} {r.error}"
    if r.error_code:
        assert re.search(r"not available on this source|Masked column|whole row|masks columns|cannot follow|fully understand|restricts|non-ASCII|longer than|Read-only source", r.error or ""), r.error


@pytest.mark.parametrize("db", sorted(WORLDS))
async def test_a_refusal_of_a_non_ascii_name_names_the_identifier(db: str) -> None:
    r = await executor_of(WORLDS[db]).execute_async({"source": "s", "query": named("SELECT emaɪl FROM users")}, ALICE)
    assert r.success is False
    assert "emaɪl" in str(r.error)
    assert re.search("non-ASCII", str(r.error))


@pytest.mark.parametrize("db", sorted(WORLDS))
async def test_a_rule_with_a_non_ascii_name_accepts_that_exact_name_for_a_plain_mention_and_nothing_else(db: str) -> None:
    ex = executor_of(WORLDS[db], allowed_objects=[P + "uni"], mask_columns=["prénom"], drop_columns=[])
    ok = await ex.execute_async({"source": "s", "query": named("SELECT id, prénom FROM uni ORDER BY id")}, ALICE)
    assert ok.success is True, str(ok.error)
    assert "Prenom-secret" not in json.dumps(ok.rows, default=str)
    masked_at("prénom")(ok.rows, list(ok.columns or []))
    # the same letters, decomposed (e + combining acute): not the rule's name, refused
    other = await ex.execute_async({"source": "s", "query": named("SELECT id, prénom FROM uni")}, ALICE)
    assert other.success is False
    assert "Prenom-secret" not in json.dumps(other.rows or None, default=str)


@pytest.mark.parametrize("db", sorted(WORLDS))
async def test_the_explain_operation_does_not_run_the_statement_and_holds_no_row_value_of_a_masked_source(db: str) -> None:
    ex = executor_of(WORLDS[db])
    plan = await ex.explain(DataExplorerExplainRequest("s", named("SELECT id, email FROM users WHERE id = 1")), ALICE)
    if plan:
        assert not re.search(r"alice@x|111-11|bob@y", json.dumps(plan, default=lambda o: getattr(o, "__dict__", str(o))))
