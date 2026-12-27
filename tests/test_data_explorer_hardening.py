"""Data explorer hardening: per-source permissions, read-only sources, allowed
objects, masking, audit and rate limits.

Spec: web-cli ``docs/superpowers/specs/2026-11-12-data-explorer-hardening-design.md``.
"""

from __future__ import annotations

import dataclasses

import os
import sys
from typing import Any
from unittest.mock import MagicMock

import pytest
from fastapi.testclient import TestClient

# The database drivers may be missing: mock them before the providers load.
for _mod in ("asyncpg", "aiomysql", "pymssql"):
    try:
        __import__(_mod)
    except ImportError:
        sys.modules[_mod] = MagicMock()

# The data explorer plugins are not pip-installed in CI: import their sources.
_PLUGINS_ROOT = os.path.join(os.path.dirname(__file__), "..", "plugins")
for _plugin in (
    "data-explorer",
    "data-explorer-sql",
    "data-explorer-postgres",
    "data-explorer-mysql",
    "data-explorer-mssql",
):
    _path = os.path.join(_PLUGINS_ROOT, _plugin)
    if _path not in sys.path:
        sys.path.insert(0, _path)

from qodalis_cli import CliServerOptions, create_cli_server  # noqa: E402
from qodalis_cli_audit.in_memory_audit_store import InMemoryAuditStore  # noqa: E402
from qodalis_cli_data_explorer import (  # noqa: E402
    MASK,
    DataExplorerExecutor,
    DataExplorerRateLimiter,
    DataExplorerRegistry,
    result_to_dict,
    apply_column_policy,
    filter_schema,
    is_object_allowed,
    masked_column_error,
    fix_name_case,
    masked_result_error,
    name_case_hint,
    objects_error,
    read_only_error,
    sql_objects,
)
from qodalis_cli_data_explorer_mssql import mssql_provider as mssql_mod  # noqa: E402
from qodalis_cli_data_explorer_mysql import mysql_provider as mysql_mod  # noqa: E402
from qodalis_cli_data_explorer_postgres import postgres_provider as pg_mod  # noqa: E402
from qodalis_cli_data_explorer_sql import SqlDataExplorerProvider  # noqa: E402
from qodalis_cli_server_abstractions import (  # noqa: E402
    DataExplorerCaller,
    DataExplorerExecutionContext,
    DataExplorerLanguage as L,
    DataExplorerProviderOptions,
    DataExplorerRateLimit,
    DataExplorerResult,
    DataExplorerSchemaColumn,
    DataExplorerSchemaResult,
    DataExplorerSchemaTable,
    IDataExplorerProvider,
)
from qodalis_cli_users import CliUsersBuilder  # noqa: E402

ROOT_PASS = "rootpass1"
V1 = "/api/v1/qcli"
DE = "/api/qcli/data-explorer"
MCP = "/api/qcli/mcp"


def opts(**kw: Any) -> DataExplorerProviderOptions:
    kw.setdefault("name", "db")
    kw.setdefault("description", "test db")
    return DataExplorerProviderOptions(**kw)


def result(columns: list[str] | None, rows: list[Any]) -> DataExplorerResult:
    return DataExplorerResult(
        success=True, source="db", language=L.SQL, default_output_format="table",  # type: ignore[arg-type]
        execution_time=0, columns=columns, rows=rows, row_count=len(rows), truncated=False, error=None,
    )


class FakeProvider(IDataExplorerProvider):
    """Answers every query with one row (``id``, ``email``, ``password``)."""

    def __init__(self, read_only_queries: bool = False) -> None:
        self.queries: list[str] = []
        self.read_only_queries = read_only_queries

    async def execute_async(self, context: DataExplorerExecutionContext) -> DataExplorerResult:
        self.queries.append(context.query)
        return DataExplorerResult(
            success=True, source=context.options.name, language=context.options.language,
            default_output_format=context.options.default_output_format, execution_time=1,
            columns=["id", "email", "password"], rows=[[1, "a@x.io", "h1"]], row_count=1, truncated=False, error=None,
        )

    async def get_schema_async(self, options: DataExplorerProviderOptions) -> DataExplorerSchemaResult:
        return DataExplorerSchemaResult(source=options.name, tables=[
            DataExplorerSchemaTable("users", "table", [
                DataExplorerSchemaColumn("id", "int"), DataExplorerSchemaColumn("password", "text"),
            ]),
            DataExplorerSchemaTable("secrets", "table", []),
        ])


# ---------------------------------------------------------------------------
# Read-only rules
# ---------------------------------------------------------------------------


class TestReadOnlyRules:
    @pytest.mark.parametrize("q", [
        "SELECT * FROM users",
        "select 1; ",
        "WITH x AS (SELECT 1) SELECT * FROM x",
        "SELECT 'DELETE FROM users' AS s",
        "EXPLAIN SELECT * FROM users",
        "-- DROP TABLE users\nSELECT 1",
        "SHOW TABLES",
        "SELECT replace(name, 'a', 'b') FROM users",
        "SELECT 'it''s'",
        "SELECT 1 # trailing MySQL comment",
        "SELECT E'it\\'s' AS s",
        'SELECT "a""b", [c]]d], `e``f` FROM t',
        "SELECT 1 /* a /* nested */ b */",
        "SELECT $1::int",
    ])
    def test_sql_reads(self, q: str) -> None:
        assert read_only_error(L.SQL, q) is None

    @pytest.mark.parametrize("q", [
        "DELETE FROM users",
        "update users set a = 1",
        "INSERT INTO users VALUES (1)",
        "DROP TABLE users",
        "SELECT 1; DELETE FROM users",
        "WITH x AS (DELETE FROM users RETURNING *) SELECT * FROM x",
        "SELECT * INTO copy FROM users",
        "TRUNCATE users",
        "CREATE TABLE t (a int)",
        "PRAGMA writable_schema = 1",
        # A backslash or dollar quote one dialect reads as a string another runs as code
        "SELECT 'a\\'; DROP TABLE users; --'",
        "SELECT * FROM #t; DROP TABLE users",
        "SELECT $$; DROP TABLE users; $$",
        # MySQL: ``--`` needs a space (``1 --1`` is ``1 - -1``), /*! ... */ runs, "..." is a string
        "SELECT 1 --1; COMMIT; DELETE FROM users",
        "SELECT 1 /*! INTO OUTFILE '/tmp/x' */",
        "SELECT \"\\\"\" INTO OUTFILE '/tmp/f' -- \"",
        # Postgres and SQL Server comments nest; SQL Server escapes ] as ]]
        "SELECT 1 /* /* */ ' */ COMMIT DROP TABLE users --'",
        "SELECT [x]]'] , 1 DROP TABLE users --'",
        # # is a comment only in MySQL
        "SELECT 1 # x\n; DROP TABLE users",
    ])
    def test_sql_writes(self, q: str) -> None:
        assert read_only_error(L.SQL, q) is not None

    def test_mongo(self) -> None:
        assert read_only_error(L.SHELL, "db.users.find({})") is None
        assert read_only_error(L.SHELL, "show collections") is None
        assert read_only_error(L.SHELL, "db.users.insertOne({a:1})") is not None
        assert read_only_error(L.SHELL, "db.users.drop()") is not None
        assert read_only_error(L.SHELL, 'db.users.aggregate([{ $out: "x" }])') is not None
        # MongoDB sources registered with the json language follow the same rules
        assert read_only_error(L.JSON, "db.users.find({})") is None
        assert read_only_error(L.JSON, "db.users.deleteMany({})") is not None

    def test_redis(self) -> None:
        assert read_only_error(L.REDIS, "GET rates:usd") is None
        assert read_only_error(L.REDIS, "hgetall h") is None
        assert read_only_error(L.REDIS, "SET a 1") is not None
        assert read_only_error(L.REDIS, "FLUSHALL") is not None

    def test_elasticsearch(self) -> None:
        assert read_only_error(L.ELASTICSEARCH, "GET /logs/_search") is None
        assert read_only_error(L.ELASTICSEARCH, "POST /logs/_search\n{}") is None
        assert read_only_error(L.ELASTICSEARCH, "DELETE /logs") is not None
        assert read_only_error(L.ELASTICSEARCH, "POST /logs/_doc\n{}") is not None

    def test_other_languages_are_refused(self) -> None:
        assert "read_only=False" in (read_only_error(L.GRAPHQL, "{ users { id } }") or "")


# ---------------------------------------------------------------------------
# Allowed objects and columns
# ---------------------------------------------------------------------------


class TestAllowedObjects:
    def test_sql_objects(self) -> None:
        assert sorted(sql_objects("SELECT * FROM public.users u JOIN orders o ON o.uid = u.id")) == [
            "orders", "public.users",
        ]
        assert sql_objects("WITH x AS (SELECT 1) SELECT * FROM x") == []
        assert sql_objects("SELECT EXTRACT(YEAR FROM day) FROM t") == ["t"]
        assert sql_objects('SELECT * FROM "Users", [dbo].[orders]') == ["Users", "dbo.orders"]
        # Read as each dialect reads its comments and brackets
        assert "secret" in sql_objects("SELECT * FROM allowed /* /* */ ' */ , secret --'")
        assert "secret" in sql_objects("SELECT arr[(SELECT 1 FROM secret)] FROM allowed")

    @pytest.mark.parametrize("q", [
        # Found by the Node review: a quote or comment one dialect skips hides the table from another
        r"SELECT 1 $x$, '\'' a FROM secret WHERE ''='' -- $x$",
        r'SELECT "\"" a FROM secret WHERE ""=""',
        "SELECT 1 #'\n FROM secret -- '",
        "SELECT a--1, b FROM secret",
        "SELECT 1 /*! FROM secret */",
        r"SELECT '\', $x$ ' $x$ FROM secret -- '",
        "SELECT $a1$ ' $a1$ FROM secret -- '",
        r"SELECT E'\'' FROM secret -- '",
        "SELECT 1 # 2 FROM secret",
        "SELECT (ARRAY[1,2])[(SELECT length(']'))] FROM secret",
    ])
    def test_objects_under_every_reading(self, q: str) -> None:
        assert "secret" in sql_objects(q)
        assert (objects_error(opts(allowed_objects=["allowed"]), q) or "").startswith("'secret' is not available on this source")

    @pytest.mark.parametrize("q", [
        # MySQL without ANSI_QUOTES reads "Users" as a string; the table is still Users, never WHERE or the alias
        """SELECT "Id" FROM "Users" WHERE "CountryCode" = 'RO'""",
        """SELECT u."Id" FROM "Users" u WHERE u."CountryCode" = 'RO' ORDER BY 1""",
        'SELECT * FROM "Users" AS u JOIN "Bots" b ON b."UserId" = u."Id"',
    ])
    def test_quoted_names_of_allowed_tables(self, q: str) -> None:
        assert objects_error(opts(allowed_objects=["Users", "Bots"]), q) is None

    def test_patterns(self) -> None:
        assert is_object_allowed("public.users", ["users"])
        assert is_object_allowed("public.users", ["public.*"])
        assert not is_object_allowed("audit.users", ["public.*"])
        assert is_object_allowed("rates:usd", ["rates:*"])
        assert is_object_allowed("USERS", ["users"])

    def test_refuses_other_objects(self) -> None:
        o = opts(allowed_objects=["users", "orders"])
        assert objects_error(o, "SELECT * FROM users") is None
        assert "'secrets'" in (objects_error(o, "SELECT * FROM users JOIN secrets ON 1=1") or "")
        assert "session:1" in (objects_error(opts(language=L.REDIS, allowed_objects=["rates:*"]), "GET session:1") or "")
        assert "secrets" in (objects_error(opts(language=L.SHELL, allowed_objects=["users"]), "db.secrets.find()") or "")
        # SCAN without MATCH may touch any key
        assert objects_error(opts(language=L.REDIS, allowed_objects=["rates:*"]), "SCAN 0") is not None
        assert objects_error(opts(language=L.ELASTICSEARCH, allowed_objects=["logs-*"]), "GET /logs-2026/_search") is None

    def test_filter_schema(self) -> None:
        schema = DataExplorerSchemaResult(source="db", tables=[
            DataExplorerSchemaTable("users", "table", [
                DataExplorerSchemaColumn("id", "int"), DataExplorerSchemaColumn("password", "text"),
            ]),
            DataExplorerSchemaTable("secrets", "table", []),
        ])
        filtered = filter_schema(schema, opts(allowed_objects=["users"], drop_columns=["password"]))
        assert [t.name for t in filtered.tables] == ["users"]
        assert [c.name for c in filtered.tables[0].columns] == ["id"]
        # The provider's schema is not changed
        assert len(schema.tables) == 2 and len(schema.tables[0].columns) == 2

    def test_mask_and_drop(self) -> None:
        o = opts(mask_columns=["email"], drop_columns=["pass*"])
        table = apply_column_policy(result(["id", "email", "password"], [[1, "a@x.io", "h1"], [2, None, "h2"]]), o)
        assert table.columns == ["id", "email"]
        assert table.rows == [[1, MASK], [2, None]]
        docs = apply_column_policy(
            result(None, [{"id": 1, "email": "a@x.io", "password": "h", "nested": {"email": "b@x.io"}}]), o,
        )
        assert docs.rows == [{"id": 1, "email": MASK, "nested": {"email": MASK}}]


class TestParityRules:
    """Rules shared with the Node and .NET servers (same inputs as their tests)."""

    NAMES_THE_OBJECTS = "This source only accepts queries that name the objects they read"

    @pytest.mark.parametrize("q", [
        "SELECT $a1$ ' $a1$; DELETE FROM users; -- '",
        "SELECT 1 COMMIT",
        "SELECT 1 ROLLBACK",
        "SELECT 1 /* /* */ ' */ COMMIT DROP TABLE users --'",
        "SELECT 1 DENY SELECT ON users TO public",
        "SELECT 1 --x\r; DELETE FROM users",
    ])
    def test_sql_refused(self, q: str) -> None:
        assert read_only_error(L.SQL, q) is not None

    @pytest.mark.parametrize("q", ["SELECT $1::int", "SELECT café FROM t", "SELECT 1\r\nFROM t"])
    def test_sql_accepted(self, q: str) -> None:
        assert read_only_error(L.SQL, q) is None

    def test_error_texts(self) -> None:
        assert read_only_error(L.SQL, "SELECT 1 COMMIT") == "Read-only source: COMMIT is not allowed"
        assert read_only_error(L.SQL, "SELECT 1 --x\r; DELETE FROM users") == \
            "Read-only source: end lines with \\n or \\r\\n"
        assert objects_error(opts(allowed_objects=["t"]), "SELECT 1 --x\r FROM t") == self.NAMES_THE_OBJECTS

    @pytest.mark.parametrize("q", [
        "SELECT $a1$ ' $a1$ FROM secret -- '",
        "SELECT * FROM (SELECT 1) a, secret",
        "SELECT * FROM allowed a, generate_series(1, 2) g, secret",
        "DELETE FROM allowed USING secret WHERE 1=1",
        "SELECT * FROM allowed WHERE EXISTS (WITH secret AS (SELECT 1) SELECT 1) UNION SELECT * FROM secret",
        "SELECT * FROM allowed..secret",
        "DESCRIBE secret",
        "EXPLAIN secret",
    ])
    def test_sql_exposes_secret(self, q: str) -> None:
        assert any(o.split(".")[-1] == "secret" for o in sql_objects(q)), sql_objects(q)
        assert objects_error(opts(allowed_objects=["allowed"]), q) is not None

    def test_sql_objects(self) -> None:
        assert sql_objects("SELECT * FROM état") == ["état"]
        assert sql_objects("SELECT EXTRACT(YEAR FROM day) AS y") == []
        assert sql_objects("WITH recent AS (SELECT * FROM users) SELECT * FROM recent") == ["users"]
        assert sql_objects("EXPLAIN ANALYZE SELECT 1") == []
        assert sql_objects('SELECT * FROM "sec""ret"') == ['sec"ret']

    def test_mongo(self) -> None:
        escaped = 'db.users.aggregate([{ "\\u0024out": "x" }])'
        assert read_only_error(L.SHELL, escaped) == "Read-only source: $out and $merge are not allowed"
        o = opts(language=L.SHELL, allowed_objects=["users"])
        assert objects_error(o, "db.users.aggregate([{ $match: {} }])") is None
        for q in [
            'db.users.aggregate([{ $lookup: { from: "secret", localField: "a", foreignField: "b", as: "s" } }])',
            'db.users.aggregate([{ "$unionWith": "secret" }])',
            'db.users.aggregate([{ "$unionWith": { "coll": "secret" } }])',
            'db.users.aggregate([{ "\\u0024lookup": { "from": "secret" } }])',
            'db.users.aggregate([{ $graphLookup: { from: "secret", startWith: "$a", connectFromField: "a", '
            'connectToField: "b", as: "s" } }])',
        ]:
            assert objects_error(o, q) == "'secret' is not available on this source", q
        assert objects_error(o, 'db.users.aggregate([{ $lookup: { from: name, as: "s" } }])') == self.NAMES_THE_OBJECTS

    @pytest.mark.parametrize("q", [
        "GET /logs/_search", "POST /logs/_search\n{}", "POST /_all/_search\n{}", "POST /logs/_validate/query\n{}",
    ])
    def test_elasticsearch_reads(self, q: str) -> None:
        assert read_only_error(L.ELASTICSEARCH, q) is None

    @pytest.mark.parametrize("q", [
        "DELETE /logs", "POST /logs/_doc\n{}", "POST /logs/_delete_by_query#/_search\n{}", "POST /logs/_doc/_search\n{}",
    ])
    def test_elasticsearch_writes(self, q: str) -> None:
        assert read_only_error(L.ELASTICSEARCH, q) is not None

    def test_elasticsearch_objects(self) -> None:
        assert read_only_error(L.ELASTICSEARCH, "POST /logs/_delete_by_query#/_search\n{}") == \
            "Read-only source: POST /logs/_delete_by_query is not allowed"
        o = opts(language=L.ELASTICSEARCH, allowed_objects=["logs"])
        assert objects_error(o, 'POST /logs/_search\n{"query":{"match_all":{}}}') is None
        assert objects_error(o, 'POST /logs/_msearch\n{"index":"secret"}\n{}') == self.NAMES_THE_OBJECTS
        refused = objects_error(opts(language=L.ELASTICSEARCH, allowed_objects=["metrics-*"]), "GET /logs/_search")
        assert "logs" in (refused or "")

    def test_redis_keys(self) -> None:
        exact = opts(language=L.REDIS, allowed_objects=["rates:usd"])
        assert objects_error(exact, "GET rates:usd") is None
        assert objects_error(exact, "GET 'rates:usd'x") == "'rates:usdx' is not available on this source"
        # Split on any whitespace, as the provider does
        assert objects_error(exact, "MGET rates:usd\nsecret") == "'secret' is not available on this source"
        pattern = opts(language=L.REDIS, allowed_objects=["rates:*"])
        assert "session:1" in (objects_error(pattern, "GET session:1") or "")
        assert objects_error(pattern, "SCAN 0") == self.NAMES_THE_OBJECTS
        assert objects_error(pattern, 'MSET rates:a 1 "rates:b" 2') is None
        assert read_only_error(L.REDIS, "") == "Read-only source: this command is not allowed"

    def test_json_text_is_masked_like_a_document(self) -> None:
        o = opts(mask_columns=["email"], drop_columns=["pass*"])
        table = apply_column_policy(result(["response"], [
            ['{"_source":{"email":"a@x.io","password":"h","id":1}}'], ["[not json"], ['{"id":1}'],
        ]), o)
        assert table.rows == [['{"_source":{"email":"***","id":1}}'], ["[not json"], ['{"id":1}']]


# ---------------------------------------------------------------------------
# Executor
# ---------------------------------------------------------------------------


class TestMaskedColumns:
    O = opts(mask_columns=["email", "*phone*"], drop_columns=["password_hash"])

    @pytest.mark.parametrize("q", [
        "SELECT * FROM users",
        "SELECT email FROM users",
        "SELECT DISTINCT u.email, name FROM users u",
        "SELECT password_hash FROM users;",
        "SELECT * FROM phones",
        "SELECT p.number FROM phones AS p",
        "WITH x AS (SELECT 1 AS a) SELECT a FROM x",
    ])
    def test_plain_selects(self, q: str) -> None:
        assert masked_column_error(self.O, q) is None

    def test_top_is_tsql_only_so_a_source_without_a_dialect_refuses_it(self) -> None:
        # TOP is T-SQL only: a source without a dialect must pass every reading (follow-up 7)
        o = dataclasses.replace(self.O, dialect="mssql")
        assert masked_column_error(o, "SELECT TOP 5 email FROM users") is None
        assert masked_column_error(o, "SELECT TOP (10) email FROM users") is None

    @pytest.mark.parametrize("q", [
        "SELECT email AS e FROM users",
        "SELECT email e FROM users",
        "SELECT upper(email) FROM users",
        "SELECT email || '' FROM users",
        "SELECT id FROM users WHERE email = 'a@x.io'",
        "SELECT * FROM users u WHERE u.email LIKE 'a%'",
        "SELECT * FROM users ORDER BY email",
        "SELECT name AS email, email AS name FROM users",
        "SELECT id FROM t UNION SELECT email FROM users",
        "SELECT (SELECT email FROM users LIMIT 1)",
        "SELECT CASE WHEN home_phone LIKE '5%' THEN 1 END FROM users",
        "SELECT password_hash AS h FROM users",
        # under the MySQL reading the # comment hides nothing: the alias counts
        "SELECT email # x\nAS e FROM users",
        """SELECT "id" FROM "users" WHERE "email" LIKE '%a%'""",
        """SELECT "id" FROM "users" u WHERE u."email" = 'x'""",
    ])
    def test_other_uses_are_refused(self, q: str) -> None:
        assert masked_column_error(self.O, q) is not None
        assert "can only be selected by its own name" in (masked_column_error(self.O, q) or "")

    @pytest.mark.parametrize("q", [
        "SELECT u FROM users u",
        "SELECT row_to_json(u) FROM users AS u",
        "SELECT * FROM users WHERE users::text LIKE '%@%'",
        "WITH x AS (SELECT * FROM users) SELECT x FROM x",
    ])
    def test_whole_rows_are_refused(self, q: str) -> None:
        error = masked_column_error(self.O, q) or ""
        assert "is a whole row" in error or "anywhere but as a complete plain item" in error

    def test_unicode_escaped_names_are_refused(self) -> None:
        assert "Unicode escapes" in (masked_column_error(self.O, 'SELECT U&"\\0065mail" AS e FROM users') or "")

    def test_only_sql_and_only_with_a_policy(self) -> None:
        assert masked_column_error(opts(), "SELECT email AS e FROM users") is None
        mongo = opts(language=L.SHELL, mask_columns=["email"])
        assert masked_column_error(mongo, "db.users.find({email: 'a'})") is None

    def test_result_must_carry_the_column(self) -> None:
        assert masked_result_error(self.O, "SELECT email FROM users", ["EMAIL"]) is None
        assert masked_result_error(self.O, "SELECT email FROM users FOR JSON PATH", ["JSON_F52E"]) is not None
        assert masked_result_error(self.O, "SELECT * FROM users", ["x"]) is None


class TestNameCaseHint:
    SCHEMA = DataExplorerSchemaResult(source="db", tables=[
        DataExplorerSchemaTable("public.Users", "table", [DataExplorerSchemaColumn("CountryCode", "text")]),
        DataExplorerSchemaTable("job_states", "table", [DataExplorerSchemaColumn("status", "text")]),
    ])

    @pytest.mark.parametrize("error,quoted", [
        ('42P01: relation "users" does not exist\n\nPOSITION: 22', '"Users"'),
        ('42703: column "countrycode" does not exist', '"CountryCode"'),
        ("42703: column u.countrycode does not exist", '"CountryCode"'),
    ])
    def test_names_the_table_or_column_with_its_capitals(self, error: str, quoted: str) -> None:
        assert name_case_hint(error, self.SCHEMA) == f"Names with capital letters need double quotes: {quoted}"

    @pytest.mark.parametrize("error", [
        # Nothing differs only in case, or the name is not shown (a hidden table is never named)
        'relation "job_states" does not exist',
        'relation "onetimecodes" does not exist',
        'syntax error at or near "FORM"',
    ])
    def test_says_nothing_else(self, error: str) -> None:
        assert name_case_hint(error, self.SCHEMA) is None

    def test_no_schema(self) -> None:
        assert name_case_hint('relation "users" does not exist', None) is None

    async def test_executor_appends_the_hint_from_the_visible_schema(self) -> None:
        class Failing(FakeProvider):
            error = ""

            async def execute_async(self, context: DataExplorerExecutionContext) -> DataExplorerResult:
                raise RuntimeError(self.error)

            async def get_schema_async(self, options: DataExplorerProviderOptions) -> DataExplorerSchemaResult:
                return DataExplorerSchemaResult(source="db", tables=[
                    DataExplorerSchemaTable("public.Users", "table", [DataExplorerSchemaColumn("Secret", "text")]),
                    DataExplorerSchemaTable("Hidden", "table", []),
                ])

        o = opts(allowed_objects=["Users"], drop_columns=["Secret"])
        provider = Failing()
        executor, _, _, _ = executor_for(o, provider)

        async def run(error: str) -> DataExplorerResult:
            provider.error = error
            return await executor.execute_async({"source": "db", "query": "SELECT 1"})

        missing = await run('relation "users" does not exist ')
        assert missing.success is False
        assert missing.error == 'relation "users" does not exist\nNames with capital letters need double quotes: "Users"'
        # A table the source hides and a dropped column are never named
        assert (await run('relation "hidden" does not exist')).error == 'relation "hidden" does not exist'
        assert (await run('column "secret" does not exist')).error == 'column "secret" does not exist'
        # Only SQL sources
        failing = Failing()
        failing.error = 'relation "users" does not exist'
        shell, _, _, _ = executor_for(opts(language=L.SHELL, read_only=False), failing)
        res = await shell.execute_async({"source": "db", "query": "db.users.find()"})
        assert res.error == 'relation "users" does not exist'


class TestFixNameCase:
    SCHEMA = DataExplorerSchemaResult(source="db", tables=[
        DataExplorerSchemaTable("public.Users", "table", [
            DataExplorerSchemaColumn("CountryCode", "text"), DataExplorerSchemaColumn("Count", "int"),
        ]),
        DataExplorerSchemaTable("job_states", "table", [DataExplorerSchemaColumn("status", "text")]),
    ])

    @pytest.mark.parametrize("query,error,fixed", [
        ("select count(*) from Users", 'relation "users" does not exist', 'select count(*) from "Users"'),
        ("SELECT * FROM USERS -- Users\nWHERE 1 = 1", 'relation "users" does not exist',
         'SELECT * FROM "Users" -- Users\nWHERE 1 = 1'),
        ("""SELECT * FROM "Users" u WHERE u.countrycode = 'countrycode'""", "column u.countrycode does not exist",
         """SELECT * FROM "Users" u WHERE u."CountryCode" = 'countrycode'"""),
        ('SELECT count(*), count FROM "Users"', 'column "count" does not exist', 'SELECT count(*), "Count" FROM "Users"'),
        ("select * from users", "Table 'shop.users' doesn't exist", 'select * from "Users"'),
    ])
    def test_writes_the_name_as_the_schema_spells_it(self, query: str, error: str, fixed: str) -> None:
        assert fix_name_case(query, error, self.SCHEMA) == fixed

    def test_quotes_the_way_the_source_does(self) -> None:
        quote = lambda n: f"[{n}]"  # noqa: E731
        assert fix_name_case("select * from users", "Invalid object name 'users'.", self.SCHEMA, quote) == \
            "select * from [Users]"
        assert fix_name_case("select countrycode from x", "Invalid column name 'countrycode'.", self.SCHEMA, quote) == \
            "select [CountryCode] from x"

    def test_providers_quote_names(self) -> None:
        assert mssql_mod.MssqlDataExplorerProvider.quote_name(None, "a]b") == "[a]]b]"  # type: ignore[arg-type]
        assert mysql_mod.MysqlDataExplorerProvider.quote_name(None, "a`b") == "`a``b`"  # type: ignore[arg-type]
        assert FakeProvider().quote_name('a"b') == '"a""b"'

    @pytest.mark.parametrize("query,error", [
        # No name differing only in case, a name already quoted, a hidden table, another error
        ("select * from job_states", 'relation "job_states" does not exist'),
        ('select * from "users"', 'relation "users" does not exist'),
        ("select * from onetimecodes", 'relation "onetimecodes" does not exist'),
        ("select * form Users", 'syntax error at or near "form"'),
        # Only inside a string under some dialect's reading (MySQL backslash escapes)
        ("select 'it\\' Users' from t", 'relation "users" does not exist'),
    ])
    def test_leaves_other_queries_alone(self, query: str, error: str) -> None:
        assert fix_name_case(query, error, self.SCHEMA) is None

    def test_several_names_differing_only_in_case_are_not_guessed(self) -> None:
        schema = DataExplorerSchemaResult(source="db", tables=[
            DataExplorerSchemaTable("Users", "table", []), DataExplorerSchemaTable("USERS", "table", []),
        ])
        assert fix_name_case("select * from users", 'relation "users" does not exist', schema) is None
        assert name_case_hint('relation "users" does not exist', schema) is None


class CaseFoldingProvider(FakeProvider):
    """A PostgreSQL-like source: names without quotes are folded to lower
    case and the table is ``"Users"``."""

    async def execute_async(self, context: DataExplorerExecutionContext) -> DataExplorerResult:
        self.queries.append(context.query)
        if '"Users"' not in context.query:
            raise RuntimeError('42P01: relation "users" does not exist')
        if "countrycode" in context.query.lower() and '"CountryCode"' not in context.query:
            raise RuntimeError('42703: column "countrycode" does not exist')
        return DataExplorerResult(
            success=True, source=context.options.name, language=context.options.language,
            default_output_format=context.options.default_output_format, execution_time=1,
            columns=["n"], rows=[[3]], row_count=1, truncated=False, error=None,
        )

    async def get_schema_async(self, options: DataExplorerProviderOptions) -> DataExplorerSchemaResult:
        return DataExplorerSchemaResult(source=options.name, tables=[
            DataExplorerSchemaTable("public.Users", "table", [DataExplorerSchemaColumn("CountryCode", "text")]),
        ])


class TestExecutorNameCase:
    async def test_runs_again_with_each_name_as_the_schema_spells_it(self) -> None:
        executor, provider, entries, _ = executor_for(opts(), CaseFoldingProvider())

        res = await executor.execute_async({"source": "db", "query": "select count(*) from Users where countrycode = 'MD'"})

        assert res.success is True, res.error
        assert res.executed_query == """select count(*) from "Users" where "CountryCode" = 'MD'"""
        assert len(provider.queries) == 3
        assert len(entries) == 1
        assert entries[0].metadata["query"] == "select count(*) from Users where countrycode = 'MD'"
        assert entries[0].metadata["executedQuery"] == res.executed_query
        assert result_to_dict(res)["executed_query"] == res.executed_query

    async def test_leaves_a_query_that_ran_as_sent_alone(self) -> None:
        executor, _, entries, _ = executor_for(opts(), CaseFoldingProvider())
        res = await executor.execute_async({"source": "db", "query": 'select count(*) from "Users"'})
        assert res.success is True
        assert res.executed_query is None
        assert "executed_query" not in result_to_dict(res)
        assert "executedQuery" not in entries[0].metadata

    @pytest.mark.parametrize("read_only,fix", [(False, True), (True, False)])
    async def test_only_hints_on_a_writable_source_or_when_turned_off(self, read_only: bool, fix: bool) -> None:
        executor, provider, _, _ = executor_for(opts(read_only=read_only, fix_name_case=fix), CaseFoldingProvider())

        res = await executor.execute_async({"source": "db", "query": "select count(*) from Users"})

        assert res.success is False
        assert (res.error or "").endswith('Names with capital letters need double quotes: "Users"')
        assert len(provider.queries) == 1


def executor_for(o: DataExplorerProviderOptions, provider: FakeProvider | None = None, **kw: Any):
    provider = provider or FakeProvider()
    registry = DataExplorerRegistry()
    registry.register(provider, o)
    entries: list[Any] = []

    async def sink(entry: Any) -> None:
        entries.append(entry)

    executor = DataExplorerExecutor(registry, audit=lambda: sink, **kw)
    return executor, provider, entries, registry


def caller(user_id: str = "u1", perms: tuple[str, ...] = ()) -> DataExplorerCaller:
    return DataExplorerCaller(user_id=user_id, user_name=user_id, remote_address="10.0.0.1",
                              has_permission=lambda p: p in perms)


class TestExecutor:
    async def test_read_only_by_default(self) -> None:
        executor, provider, _, _ = executor_for(opts())
        res = await executor.execute_async({"source": "db", "query": "DELETE FROM users"})
        assert res.success is False and res.error_code == "read_only"
        assert provider.queries == []

    @pytest.mark.parametrize("query", ["db.users.find(", "db.users.find({a: })", "find everything", "db.users.find({a: 1}).nope(2)"])
    async def test_a_query_that_cannot_be_parsed_fails_with_the_parse_message_and_no_code_on_a_read_only_source(self, query: str) -> None:
        # The writable half (the Mongo provider's own message, the same text) is in test_data_explorer_mongo_workbench.py
        executor, provider, _, _ = executor_for(opts(language=L.JSON))
        res = await executor.execute_async({"source": "db", "query": query})
        assert res.success is False and res.error_code is None
        assert res.error and "read-only" not in res.error.lower() and res.error.endswith('NumberDecimal("...")')
        assert provider.queries == []

    async def test_writes_when_not_read_only(self) -> None:
        executor, provider, _, _ = executor_for(opts(read_only=False))
        asked = await executor.execute_async({"source": "db", "query": "DELETE FROM users"})
        assert asked.error_code == "confirmation_required"
        res = await executor.execute_async({"source": "db", "query": "DELETE FROM users", "confirmation_token": asked.confirmation["token"]})
        assert res.success is True
        assert provider.queries[-1] == "DELETE FROM users"

    async def test_read_only_queries_provider_skips_the_check(self) -> None:
        executor, provider, _, _ = executor_for(opts(language=L.GRAPHQL), FakeProvider(read_only_queries=True))
        res = await executor.execute_async({"source": "db", "query": "{ users { id } }"})
        assert res.success is True

    async def test_permissions(self) -> None:
        executor, provider, _, _ = executor_for(opts(required_permissions=["data:billing"]))
        res = await executor.execute_async({"source": "db", "query": "SELECT 1"}, caller())
        assert res.error_code == "forbidden" and "data:billing" in (res.error or "")
        ok = await executor.execute_async({"source": "db", "query": "SELECT 1"}, caller(perms=("data:billing",)))
        assert ok.success is True
        # Open server: no has_permission, nothing enforced
        open_ = await executor.execute_async({"source": "db", "query": "SELECT 1"}, DataExplorerCaller())
        assert open_.success is True

    async def test_rate_limit(self) -> None:
        now = [0.0]
        executor, _, _, _ = executor_for(
            opts(rate_limit=DataExplorerRateLimit(max_queries=2, window_seconds=60)),
            rate_limiter=DataExplorerRateLimiter(lambda: now[0]),
        )
        run = lambda who="u1": executor.execute_async({"source": "db", "query": "SELECT 1"}, caller(who))  # noqa: E731
        assert (await run()).success and (await run()).success
        limited = await run()
        assert limited.error_code == "rate_limited" and limited.error == "Too many queries: at most 2 per 60 s"
        assert (await run("u2")).success  # per caller
        now[0] = 61
        assert (await run()).success  # sliding window

    async def test_mask_and_audit(self) -> None:
        executor, _, entries, _ = executor_for(opts(mask_columns=["email"], drop_columns=["password"]))
        res = await executor.execute_async({"source": "db", "query": "SELECT * FROM users"}, caller())
        assert res.columns == ["id", "email"] and res.rows == [[1, MASK]]
        await executor.execute_async({"source": "db", "query": "DROP TABLE users"}, caller())
        assert [e.event for e in entries] == ["data_query", "data_query"]
        assert entries[0].user_id == "u1"
        assert entries[0].metadata["source"] == "db" and entries[0].metadata["success"] is True
        assert entries[0].metadata["rowCount"] == 1 and "durationMs" in entries[0].metadata
        assert entries[0].metadata["remoteAddress"] == "10.0.0.1"
        assert entries[1].metadata["success"] is False and entries[1].metadata["error"].startswith("Read-only source")

    async def test_masked_columns_cannot_be_renamed(self) -> None:
        executor, provider, entries, _ = executor_for(opts(mask_columns=["email"]))
        res = await executor.execute_async({"source": "db", "query": "SELECT email AS e FROM users"}, caller())
        assert not res.success and res.error_code == "masked_column"  # type: ignore[attr-defined]
        assert res.error == "Masked column 'email' can only be selected by its own name: it is inside an expression or with an alias. Select it as a plain item of the outermost SELECT list, without an alias, and filter, sort or join on other columns"
        assert provider.queries == [] and entries[0].metadata["error"] == res.error

    async def test_rows_under_another_name_are_withheld(self) -> None:
        class JsonProvider(FakeProvider):
            async def execute_async(self, context: DataExplorerExecutionContext) -> DataExplorerResult:
                return result(["JSON_F52E"], [['[{"email":"a@x.io"}]']])

        executor, _, _, _ = executor_for(opts(mask_columns=["email"]), JsonProvider())
        res = await executor.execute_async({"source": "db", "query": "SELECT email FROM users FOR JSON PATH"})
        assert not res.success and res.rows == [] and res.error_code == "masked_column"  # type: ignore[attr-defined]

    async def test_audit_truncates_and_can_be_off(self) -> None:
        executor, _, entries, _ = executor_for(opts())
        await executor.execute_async({"source": "db", "query": "SELECT " + "x" * 3000})
        assert len(entries[0].metadata["query"]) == 2001 and entries[0].metadata["query"].endswith("…")
        assert entries[0].user_name == "anonymous"
        executor, _, entries, _ = executor_for(opts(audit=False))
        await executor.execute_async({"source": "db", "query": "SELECT 1"})
        assert entries == []

    async def test_failing_audit_does_not_fail_the_query(self) -> None:
        registry = DataExplorerRegistry()
        registry.register(FakeProvider(), opts())

        async def broken(entry: Any) -> None:
            raise RuntimeError("audit down")

        res = await DataExplorerExecutor(registry, audit=lambda: broken).execute_async({"source": "db", "query": "SELECT 1"})
        assert res.success is True

    def test_sources(self) -> None:
        registry = DataExplorerRegistry()
        registry.register(FakeProvider(), opts(name="main", export_permissions=["data:export"]))
        registry.register(FakeProvider(), opts(name="billing", required_permissions=["data:billing"], read_only=False))
        plain = registry.get_sources(caller())
        assert [s["name"] for s in plain] == ["main"]
        assert plain[0]["read_only"] is True and plain[0]["can_export"] is False
        assert "mask_columns" not in plain[0] and "required_permissions" not in plain[0]
        full = registry.get_sources(caller(perms=("data:billing", "data:export")))
        assert [(s["name"], s["read_only"], s["can_export"]) for s in full] == [
            ("main", True, True), ("billing", False, True),
        ]
        assert len(registry.get_sources()) == 2


# ---------------------------------------------------------------------------
# HTTP routes and MCP tools on a protected server
# ---------------------------------------------------------------------------


@pytest.fixture()
def protected():
    def configure(b):
        b.add_data_explorer_provider(FakeProvider(), opts(name="main", export_permissions=["data:export"],
                                                          allowed_objects=["users"], drop_columns=["password"]))
        b.add_data_explorer_provider(FakeProvider(), opts(
            name="billing", required_permissions=["data:billing"],
            rate_limit=DataExplorerRateLimit(max_queries=2, window_seconds=60),
        ))

    result = create_cli_server(CliServerOptions(configure=configure, mcp=True))
    store = InMemoryAuditStore()
    result.mount_plugin(
        CliUsersBuilder().set_default_admin_password(ROOT_PASS).set_rate_limit(1000).set_audit_store(store).build()
    )
    with TestClient(result.app) as client:
        def login(name: str, password: str) -> dict[str, str]:
            res = client.post(V1 + "/sessions", json={"username": name, "password": password})
            assert res.status_code == 201, res.text
            return {"Authorization": f"Bearer {res.json()['token']}"}

        root = login("root", ROOT_PASS)
        for group, perms in (("analysts", ["data:query", "data:billing"]), ("queriers", ["data:query"])):
            assert client.post(V1 + "/groups", headers=root, json={"name": group, "permissions": perms}).status_code == 201
        for name, group in (("analyst", "analysts"), ("plain", "queriers")):
            res = client.post(V1 + "/users", headers=root, json={
                "name": name, "email": f"{name}@x.io", "password": f"{name}pass1", "groups": [group, "users"],
            })
            assert res.status_code == 201, res.text
        users = {"root": root, "analyst": login("analyst", "analystpass1"), "plain": login("plain", "plainpass1")}
        yield client, users, store


def mcp_call(client: TestClient, headers: dict[str, str], name: str, arguments: dict[str, Any]) -> dict[str, Any]:
    res = client.post(MCP, headers=headers, json={
        "jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": name, "arguments": arguments},
    })
    assert res.status_code == 200, res.text
    return res.json()["result"]


class TestProtectedServer:
    def test_sources(self, protected) -> None:
        client, users, _ = protected
        plain = client.get(DE + "/sources", headers=users["plain"]).json()
        assert [s["name"] for s in plain] == ["main"]
        assert plain[0]["readOnly"] is True and plain[0]["canExport"] is False
        assert "allowedObjects" not in plain[0]
        root = client.get(DE + "/sources", headers=users["root"]).json()
        assert sorted(s["name"] for s in root) == ["billing", "main"]
        assert next(s for s in root if s["name"] == "main")["canExport"] is True

    def test_403_without_the_source_permissions(self, protected) -> None:
        client, users, _ = protected
        res = client.post(DE + "/execute", headers=users["plain"], json={"source": "billing", "query": "SELECT 1"})
        assert res.status_code == 403 and "data:billing" in res.json()["error"]
        assert client.get(DE + "/schema?source=billing", headers=users["plain"]).status_code == 403

    def test_schema_is_filtered(self, protected) -> None:
        client, users, _ = protected
        schema = client.get(DE + "/schema?source=main", headers=users["plain"]).json()
        assert [t["name"] for t in schema["tables"]] == ["users"]
        assert [c["name"] for c in schema["tables"][0]["columns"]] == ["id"]
        assert schema["tables"][0]["columns"][0]["primaryKey"] is False

    def test_refusals(self, protected) -> None:
        client, users, _ = protected
        res = client.post(DE + "/execute", headers=users["plain"], json={"source": "main", "query": "DELETE FROM users"})
        assert res.status_code == 200
        assert res.json()["success"] is False and res.json()["errorCode"] == "read_only"
        res = client.post(DE + "/execute", headers=users["plain"], json={"source": "main", "query": "SELECT * FROM secrets"})
        assert res.json()["errorCode"] == "object_not_allowed"
        ok = client.post(DE + "/execute", headers=users["plain"], json={"source": "main", "query": "SELECT * FROM users"})
        assert ok.json()["success"] is True and ok.json()["columns"] == ["id", "email"]
        assert "errorCode" not in ok.json()

    def test_429_over_the_rate_limit(self, protected) -> None:
        client, users, _ = protected

        def run():
            return client.post(DE + "/execute", headers=users["analyst"], json={"source": "billing", "query": "SELECT 1"})

        assert run().status_code == 200 and run().status_code == 200
        limited = run()
        assert limited.status_code == 429 and "Too many queries" in limited.json()["error"]

    async def test_audit_log(self, protected) -> None:
        client, users, store = protected
        assert client.post(DE + "/execute", headers=users["plain"],
                           json={"source": "main", "query": "SELECT 42 FROM users"}).status_code == 200
        entries = [e for e in await store.get_entries() if e.event == "data_query"]
        entry = next(e for e in entries if (e.metadata or {}).get("query") == "SELECT 42 FROM users")
        assert entry.username == "plain" and entry.actor == "plain" and entry.details == "main"
        assert entry.user_id and entry.metadata["source"] == "main" and entry.metadata["success"] is True

    def test_mcp_tools(self, protected) -> None:
        client, users, _ = protected
        sources = mcp_call(client, users["plain"], "data_sources", {})
        assert [s["name"] for s in sources["structuredContent"]["sources"]] == ["main"]
        schema = mcp_call(client, users["plain"], "data_schema", {"source": "billing"})
        assert schema["isError"] is True and "data:billing" in schema["content"][0]["text"]
        schema = mcp_call(client, users["plain"], "data_schema", {"source": "main"})
        assert [t["name"] for t in schema["structuredContent"]["tables"]] == ["users"]
        assert "primaryKey" in schema["structuredContent"]["tables"][0]["columns"][0]
        query = mcp_call(client, users["plain"], "data_query", {"source": "billing", "query": "SELECT 1"})
        assert query["isError"] is True and "data:billing" in query["content"][0]["text"]
        write = mcp_call(client, users["plain"], "data_query", {"source": "main", "query": "DELETE FROM users"})
        assert write["isError"] is True and write["structuredContent"]["errorCode"] == "read_only"


def test_open_server_ignores_permissions() -> None:
    def configure(b):
        b.add_data_explorer_provider(FakeProvider(), opts(name="billing", required_permissions=["data:billing"]))

    result = create_cli_server(CliServerOptions(configure=configure))
    with TestClient(result.app) as client:
        assert [s["name"] for s in client.get(DE + "/sources").json()] == ["billing"]
        res = client.post(DE + "/execute", json={"source": "billing", "query": "SELECT 1"})
        assert res.status_code == 200 and res.json()["success"] is True


# ---------------------------------------------------------------------------
# SQL providers: read-only transactions
# ---------------------------------------------------------------------------


def ctx(query: str, **kw: Any) -> DataExplorerExecutionContext:
    return DataExplorerExecutionContext(query=query, parameters={}, options=opts(**kw))


class TestSqliteReadOnly:
    async def test_query_only(self, tmp_path) -> None:
        path = str(tmp_path / "db.sqlite")
        provider = SqlDataExplorerProvider(path)
        created = await provider.execute_async(ctx("CREATE TABLE t (a int)", read_only=False))
        assert created.success is True
        refused = await provider.execute_async(ctx("INSERT INTO t VALUES (1)"))
        assert refused.success is False and "readonly" in (refused.error or "").replace("-", "").lower()
        assert (await provider.execute_async(ctx("INSERT INTO t VALUES (1)", read_only=False))).success
        read = await provider.execute_async(ctx("SELECT a FROM t"))
        assert read.rows == [[1]]


class _PgStatement:
    def __init__(self, rows: bool = True) -> None:
        self.rows = rows

    def get_attributes(self):
        attr = MagicMock()
        attr.name = "id"
        attr.type.oid = 23
        return [attr] if self.rows else []

    def get_parameters(self):
        return []

    async def fetch(self, *args: Any):
        return [{"id": 1}] if self.rows else []

    def get_statusmsg(self) -> str:
        return "UPDATE 2"


class _PgTransaction:
    def __init__(self, calls: list[str], readonly: bool) -> None:
        self.calls = calls
        self.readonly = readonly

    async def start(self) -> None:
        self.calls.append("BEGIN READ ONLY" if self.readonly else "BEGIN")

    async def commit(self) -> None:
        self.calls.append("COMMIT")

    async def rollback(self) -> None:
        self.calls.append("ROLLBACK")


class _PgConnection:
    def __init__(self, fail: bool = False, rows: bool = True) -> None:
        self.calls: list[str] = []
        self.fail = fail
        self.rows = rows

    def transaction(self, readonly: bool = False) -> _PgTransaction:
        return _PgTransaction(self.calls, readonly)

    async def fetchval(self, query: str, *args: Any):
        # the database's own statement timeout (``set_config``): not a statement of the request
        return None

    async def prepare(self, query: str):
        self.calls.append(query)
        if self.fail:
            raise RuntimeError("cannot execute DELETE in a read-only transaction")
        return _PgStatement(self.rows)

    async def close(self) -> None:
        self.calls.append("close")


async def _no_init(_conn: Any) -> None:
    return None


class TestPostgresReadOnly:
    """A read-only source runs in a read-only transaction that is always rolled back; statements go through ``prepare``
    only (the extended protocol takes one statement, so a hidden ``COMMIT; ...`` cannot end the transaction)."""

    async def test_read_only_transaction(self, monkeypatch) -> None:
        conn = _PgConnection()

        async def connect(*a: Any, **k: Any):
            return conn

        monkeypatch.setattr(pg_mod.asyncpg, "connect", connect, raising=False)
        monkeypatch.setattr(pg_mod, "_init_connection", _no_init)
        res = await pg_mod.PostgresDataExplorerProvider("postgresql://x").execute_async(ctx("SELECT 1 AS id"))
        assert res.success is True
        assert conn.calls == ["BEGIN READ ONLY", "SELECT 1 AS id", "ROLLBACK", "close"]

    async def test_rolls_back_on_failure(self, monkeypatch) -> None:
        conn = _PgConnection(fail=True)

        async def connect(*a: Any, **k: Any):
            return conn

        monkeypatch.setattr(pg_mod.asyncpg, "connect", connect, raising=False)
        monkeypatch.setattr(pg_mod, "_init_connection", _no_init)
        res = await pg_mod.PostgresDataExplorerProvider("postgresql://x").execute_async(ctx("DELETE FROM t"))
        assert res.success is False and "read-only transaction" in (res.error or "")
        assert conn.calls == ["BEGIN READ ONLY", "DELETE FROM t", "ROLLBACK", "close"]

    async def test_no_transaction_when_writable(self, monkeypatch) -> None:
        conn = _PgConnection()

        async def connect(*a: Any, **k: Any):
            return conn

        monkeypatch.setattr(pg_mod.asyncpg, "connect", connect, raising=False)
        monkeypatch.setattr(pg_mod, "_init_connection", _no_init)
        await pg_mod.PostgresDataExplorerProvider("postgresql://x").execute_async(ctx("SELECT 1 AS id", read_only=False))
        assert conn.calls == ["SELECT 1 AS id", "close"]

    async def test_statements_without_rows_run_prepared(self, monkeypatch) -> None:
        # Never through conn.execute (the simple protocol runs several statements)
        conn = _PgConnection(rows=False)

        async def connect(*a: Any, **k: Any):
            return conn

        monkeypatch.setattr(pg_mod.asyncpg, "connect", connect, raising=False)
        monkeypatch.setattr(pg_mod, "_init_connection", _no_init)
        res = await pg_mod.PostgresDataExplorerProvider("postgresql://x").execute_async(
            ctx("UPDATE t SET a = 1", read_only=False),
        )
        assert res.success is True and res.rows == [] and res.affected_rows == 2
        assert conn.calls == ["UPDATE t SET a = 1", "close"]


class _MysqlCursor:
    def __init__(self, calls: list[str]) -> None:
        self.calls = calls
        self.description = [("id", 3)]
        self.rowcount = 1
        self._result = None

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc: Any) -> None:
        return None

    def __await__(self):
        async def me():
            return self

        return me().__await__()

    async def execute(self, query: str, params: Any = None) -> None:
        self.calls.append(query)

    async def fetchall(self):
        return [(1,)]

    async def fetchmany(self, count: int):
        return [(1,)]


class _MysqlConnection:
    def __init__(self, **_: Any) -> None:
        self.calls: list[str] = []
        self.client_flag = 0

    def cursor(self, _cls: Any = None):
        return _MysqlCursor(self.calls)

    async def _connect(self) -> None:
        return None

    async def ensure_closed(self) -> None:
        self.calls.append("close")

    def close(self) -> None:
        self.calls.append("drop")


class TestMysqlReadOnly:
    async def test_read_only_transaction(self, monkeypatch) -> None:
        conn = _MysqlConnection()
        monkeypatch.setattr(mysql_mod.aiomysql, "Connection", lambda **k: conn, raising=False)
        res = await mysql_mod.MysqlDataExplorerProvider("mysql://u:p@h/db").execute_async(ctx("SELECT 1 AS id"))
        assert res.success is True
        # the session's time zone is set first, so a ``timestamp`` reads the same on every server
        assert conn.calls == [
            "SET time_zone = '+00:00'", "SET SESSION MAX_EXECUTION_TIME = %s", "SET SESSION TRANSACTION READ ONLY", "START TRANSACTION READ ONLY",
            "SELECT 1 AS id", "ROLLBACK", "close",
        ]


class _MssqlCursor:
    def __init__(self, calls: list[str]) -> None:
        self.calls = calls
        self.description = [("id",)]
        self.rowcount = 1
        self._describe = False

    def execute(self, query: str, params: Any = None) -> None:
        self.calls.append(query)
        self._describe = "dm_exec_describe_first_result_set" in query

    def fetchall(self):
        return [("int",)] if self._describe else [(1,)]

    def nextset(self):
        return None


class _MssqlConnection:
    def __init__(self) -> None:
        self.calls: list[str] = []

    def cursor(self):
        return _MssqlCursor(self.calls)

    def close(self) -> None:
        self.calls.append("close")


class TestMssqlReadOnly:
    async def test_transaction_is_rolled_back(self, monkeypatch) -> None:
        conn = _MssqlConnection()
        monkeypatch.setattr(mssql_mod.pymssql, "connect", lambda **k: conn, raising=False)
        provider = mssql_mod.MssqlDataExplorerProvider("Server=h;Database=d;User Id=u;Password=p")
        res = await provider.execute_async(ctx("SELECT 1 AS id"))
        assert res.success is True and res.rows == [[1]]
        assert conn.calls[0] == "BEGIN TRANSACTION" and conn.calls[1] == "SELECT 1 AS id"
        assert conn.calls[-2:] == ["IF @@TRANCOUNT > 0 ROLLBACK TRANSACTION", "close"]

    async def test_writable_runs_the_statement_as_it_is(self, monkeypatch) -> None:
        conn = _MssqlConnection()
        monkeypatch.setattr(mssql_mod.pymssql, "connect", lambda **k: conn, raising=False)
        provider = mssql_mod.MssqlDataExplorerProvider("Server=h;Database=d;User Id=u;Password=p")

        class NoRows(_MssqlCursor):
            def __init__(self, calls: list[str]) -> None:
                super().__init__(calls)
                self.description = None
                self.rowcount = 3

        conn.cursor = lambda: NoRows(conn.calls)  # type: ignore[method-assign]
        res = await provider.execute_async(ctx("UPDATE t SET a = 1", read_only=False))
        # the connection autocommits: one statement needs no transaction of its own
        assert res.success is True and res.affected_rows == 3 and conn.calls == ["UPDATE t SET a = 1", "close"]
