"""Follow-up 8 (policy level): the six classes of attack 6 and its Important and Minor findings, on a source with ``allowed_objects``, masks and drops in
``strict`` masking (port of Node's ``data-explorer-followup8.test.ts``).  The same texts run end to end on the real databases in
``integration/test_data_explorer_real_followup8.py``; this file pins the rules per dialect without a database.  A refusal is ``statement_refusal_sync``'s
(the order the executor takes the checks in)."""

from __future__ import annotations

import inspect
import re
from typing import Any

import pytest

from qodalis_server_data_explorer.data_explorer_policy import (
    INTERNAL_REFUSAL,
    is_sql_name_allowed,
    recognise,
    sql_reading_for,
    tokenize_sql,
)
from qodalis_server_data_explorer.data_explorer_policy_ops import statement_refusal_sync
from qodalis_server_data_explorer.policy import sql_grammar
from qodalis_server_data_explorer.policy.sql_grammar import COLUMN_WORDS, RECURSIVE_PRODUCTIONS, NamePart
from qodalis_server_abstractions import DataExplorerLanguage, DataExplorerProviderOptions

DIALECTS = ["mssql", "postgres", "mysql", "sqlite"]
WITH_NONE: list[str | None] = [*DIALECTS, None]


def options(dialect: str | None, **extra: Any) -> DataExplorerProviderOptions:
    base: dict[str, Any] = dict(allowed_objects=["users", "allowed", "acc"], mask_columns=["email", "bal"], drop_columns=["ssn"])
    base.update(extra)
    return DataExplorerProviderOptions(name="t", description="", language=DataExplorerLanguage.SQL, dialect=dialect, **base)


def refusal(dialect: str | None, text: str, params: list[str] | None = None, **extra: Any) -> str | None:
    found = statement_refusal_sync(options(dialect, **extra), text, True, False, frozenset(params) if params else None)
    return found.error if found else None


def writable(dialect: str | None, text: str, **extra: Any) -> str | None:
    found = statement_refusal_sync(options(dialect, **extra), text, False)
    return found.error if found else None


MASKS_ONLY: dict[str, Any] = dict(allowed_objects=None)
OBJECTS_ONLY: dict[str, Any] = dict(mask_columns=None, drop_columns=None)

NAMES = ["emaɪl", "eǶmail", "ßn", "ｅｍａｉｌ", "émail", "ssɴ", "userç"]
SHAPES = [
    "SELECT {n} FROM users", 'SELECT "{n}" FROM users', "SELECT [{n}] FROM users", "SELECT id AS {n} FROM users", 'SELECT id AS "{n}" FROM users',
    "SELECT id FROM users WHERE {n} = 1", "SELECT id FROM users {n}", "SELECT id FROM users u JOIN allowed {n} ON {n}.id = u.id", "SELECT {n}(id) FROM users",
    "WITH {n} AS (SELECT 1 AS x) SELECT x FROM {n}", "SELECT u.{n} FROM users u", "SELECT id FROM {n}",
]


class TestNonAsciiNames:
    @pytest.mark.parametrize("dialect", WITH_NONE, ids=lambda d: d or "none")
    @pytest.mark.parametrize("shape", SHAPES)
    @pytest.mark.parametrize("name", NAMES)
    def test_is_refused_in_every_dialect_and_none(self, dialect: str | None, shape: str, name: str) -> None:
        assert refusal(dialect, shape.format(n=name)) is not None

    def test_the_refusal_names_the_identifier_and_says_why(self) -> None:
        error = refusal("mssql", "SELECT emaɪl FROM users")
        assert error is not None
        assert "Names with non-ASCII characters cannot be checked on a restricted source; this source restricts what may be read" in error
        assert "emaɪl" in error

    def test_applies_with_masks_only_and_with_allowed_objects_only(self) -> None:
        for dialect in DIALECTS:
            assert re.search("non-ASCII", refusal(dialect, "SELECT emaɪl FROM users", **MASKS_ONLY) or "")
            assert re.search("non-ASCII", refusal(dialect, "SELECT emaɪl FROM users", **OBJECTS_ONLY) or "")

    def test_does_not_apply_to_a_name_inside_a_string_or_a_comment(self) -> None:
        for dialect in DIALECTS:
            assert refusal(dialect, "SELECT id FROM users WHERE name = 'Zoë' -- émail\n") is None, dialect

    def test_a_rule_may_spell_a_name_with_such_characters_exactly_that_name_is_accepted_and_treated_per_the_rule(self) -> None:
        rule = dict(allowed_objects=["uni", "tablé"], mask_columns=["prénom"], drop_columns=["ssn"])
        for dialect in DIALECTS:
            assert refusal(dialect, "SELECT id, prénom FROM uni", **rule) is None, dialect
            assert refusal(dialect, 'SELECT id, "prénom" FROM uni', **rule) is None, dialect
            assert refusal(dialect, "SELECT id FROM tablé", **rule) is None, dialect
            assert re.search("Masked column", refusal(dialect, "SELECT upper(prénom) FROM uni", **rule) or ""), dialect
            # the same letters decomposed (e + combining acute) are another name: refused
            assert refusal(dialect, "SELECT id, prénom FROM uni", **rule) is not None, dialect
            assert re.search("non-ASCII", refusal(dialect, "SELECT id, prénoms FROM uni", **rule) or ""), dialect


class TestStars:
    BAD = [
        "SELECT 1 AS one WHERE EXISTS (SELECT max(CAST(u.* AS int)) FROM users u)",
        "SELECT id FROM allowed WHERE EXISTS (SELECT *, id FROM users)",
        "SELECT id FROM allowed WHERE EXISTS (SELECT u.*, 1 FROM users u)",
        "SELECT id FROM allowed WHERE EXISTS (SELECT 1 + CAST(u.* AS int) FROM users u)",
        "SELECT count(*) + * FROM users",
        "SELECT id FROM allowed WHERE id IN (SELECT * FROM users)",
        "SELECT x.* FROM (SELECT * FROM users) x",
    ]
    GOOD = [
        "SELECT * FROM users", "SELECT u.* FROM users u", "SELECT count(*) FROM users", "SELECT count(*) AS n, name FROM users GROUP BY name",
        "SELECT id FROM allowed WHERE EXISTS (SELECT * FROM users)", "SELECT id FROM allowed WHERE NOT EXISTS (SELECT * FROM users u WHERE u.id = allowed.id)",
        "SELECT id FROM allowed WHERE EXISTS (SELECT 1 FROM users)", "SELECT id FROM allowed WHERE EXISTS (SELECT id FROM users)", "SELECT 1 + count(*) FROM users",
    ]

    @pytest.mark.parametrize("dialect", DIALECTS)
    def test_refused_where_a_whole_row_can_leave_the_query(self, dialect: str) -> None:
        for text in self.BAD:
            assert refusal(dialect, text) is not None, text

    @pytest.mark.parametrize("dialect", DIALECTS)
    def test_accepted(self, dialect: str) -> None:
        for text in self.GOOD:
            assert refusal(dialect, text) is None, text

    def test_postgres_the_cast_of_a_whole_row_in_an_exists_select_list(self) -> None:
        assert re.search("whole row|anywhere but as a complete plain item", refusal("postgres", "SELECT 1 AS one WHERE EXISTS (SELECT max((u.*::text)::int) FROM users u)") or "")
        assert refusal("postgres", "SELECT id FROM allowed WHERE EXISTS (SELECT max(1/(CASE WHEN u.*::text LIKE '%,b%' THEN 0 ELSE 1 END)) FROM users u)") is not None

    def test_explain_is_no_text_a_restricted_source_runs_whatever_its_options(self) -> None:
        texts = ["EXPLAIN SELECT id FROM users", "EXPLAIN ANALYZE SELECT id FROM users", "EXPLAIN (ANALYZE, FORMAT JSON) SELECT id FROM users", "EXPLAIN QUERY PLAN SELECT id FROM users", "EXPLAIN SELECT * FROM users", "ANALYZE users"]
        for dialect in WITH_NONE:
            for text in texts:
                assert refusal(dialect, text) is not None, f"{dialect} {text}"
                assert refusal(dialect, text, **MASKS_ONLY) is not None, f"{dialect} masks {text}"
                assert refusal(dialect, text, **OBJECTS_ONLY) is not None, f"{dialect} objects {text}"
        assert re.search("explain operation", refusal("postgres", "EXPLAIN SELECT id FROM users") or "")


class TestAtAndDollar:
    MASKED = dict(mask_columns=["bal", "pin"])

    def test_postgres_at_name_reads_the_column_as_the_server_will(self) -> None:
        for text in ["SELECT @bal FROM acc", "SELECT @bal AS v FROM acc", "SELECT name FROM users WHERE @bal = 2", "SELECT id FROM acc ORDER BY @bal DESC", "SELECT - @bal FROM acc", "SELECT @ bal FROM acc", "SELECT @@bal FROM acc", "SELECT @ @bal FROM acc"]:
            assert re.search("Masked column", refusal("postgres", text, **self.MASKED) or ""), text
            assert re.search("Masked column", refusal("postgres", text, ["other"], **self.MASKED) or ""), text

    def test_postgres_with_the_name_in_the_requests_parameters_it_is_a_parameter(self) -> None:
        m = self.MASKED
        assert refusal("postgres", "SELECT name FROM users WHERE id = @id", ["id"], **m) is None
        assert refusal("postgres", "SELECT name FROM users WHERE name = @bal AND id = @id", ["bal", "id"], **m) is None
        assert refusal("postgres", "SELECT name FROM users WHERE id IN (@id)", ["id"], **m) is None
        assert re.search("Masked column", refusal("postgres", "SELECT name FROM users WHERE name = @PIN", ["pin"], **m) or "")
        assert re.search("Masked column", refusal("postgres", "SELECT name FROM users WHERE x = @ pin", ["pin"], **m) or "")

    def test_postgres_the_parameter_of_a_masked_name_is_not_a_way_to_read_the_column(self) -> None:
        assert refusal("postgres", "SELECT @bal FROM acc", ["bal"], **self.MASKED) is None

    def test_the_other_dialects_read_at_name_as_a_variable_or_parameter(self) -> None:
        for dialect in ["mssql", "mysql", "sqlite"]:
            assert refusal(dialect, "SELECT name FROM users WHERE id = @bal", **self.MASKED) is None, dialect
            assert refusal(dialect, "SELECT name FROM users WHERE id = @@bal", **self.MASKED) is None, dialect
        assert re.search("Masked column", refusal(None, "SELECT name FROM users WHERE id = @bal", **self.MASKED) or "")
        assert refusal(None, "SELECT name FROM users WHERE id = @bal", ["bal"], **self.MASKED) is None

    def test_tsql_identity_rowguid_and_action_stand_for_columns_under_another_name(self) -> None:
        for text in ["SELECT $IDENTITY FROM users", "SELECT $ROWGUID FROM users", "SELECT $action FROM users", "SELECT id FROM users WHERE $identity = 1"]:
            assert refusal("mssql", text) is not None, text

    def test_sqlite_parameters_read_nothing(self) -> None:
        for text in ["SELECT name FROM users WHERE id = ?1", "SELECT name FROM users WHERE id = :bal", "SELECT name FROM users WHERE id = $bal", "SELECT name FROM users WHERE id = @bal", "SELECT name FROM users WHERE id = ?"]:
            assert refusal("sqlite", text, **self.MASKED) is None, text

    def test_mysql_variables(self) -> None:
        assert refusal("mysql", "SELECT @v AS a, @@version AS b", **self.MASKED) is None


def _rule(word: str) -> dict[str, Any]:
    return dict(allowed_objects=["t"], mask_columns=[word], drop_columns=None)


class TestColumnWords:
    @pytest.mark.parametrize("dialect,word", [(d, w) for d in DIALECTS for w in sorted(COLUMN_WORDS[d])])
    def test_is_a_column_where_the_engine_reads_it_as_one(self, dialect: str, word: str) -> None:
        w = word.lower()
        assert re.search("Masked column", refusal(dialect, f"SELECT upper({w}) AS x FROM t", **_rule(w)) or ""), "in an expression"
        assert re.search("Masked column", refusal(dialect, f"SELECT id FROM t WHERE {w} IS NOT NULL", **_rule(w)) or ""), "in a filter"
        assert refusal(dialect, f"SELECT {w} FROM t", **_rule(w)) is None, "plain"

    def test_the_words_that_are_constants_in_a_dialect_stay_constants_there(self) -> None:
        for dialect, word in [("postgres", "user"), ("postgres", "current_user"), ("postgres", "true"), ("postgres", "localtime"), ("postgres", "session_user"), ("mysql", "true"), ("mysql", "localtime"), ("mysql", "current_user"), ("mssql", "user"), ("mssql", "current_user"), ("sqlite", "current_date"), ("postgres", "null")]:
            assert refusal(dialect, f"SELECT upper({word}) AS x FROM t", **_rule(word)) is None, f"{dialect} {word}"


class TestTypedLiteralsAndPrefixedStrings:
    def test_where_the_dialect_has_no_such_literal_the_word_is_a_column_with_a_string_alias(self) -> None:
        cases = [("mssql", "uuid"), ("mssql", "date"), ("mssql", "json"), ("mssql", "timestamp"), ("mssql", "interval"), ("mysql", "uuid"), ("mysql", "json"), ("mysql", "text"),
                 ("sqlite", "uuid"), ("sqlite", "date"), ("sqlite", "json"), ("sqlite", "timestamp"), ("sqlite", "interval")]
        for dialect, word in cases:
            assert re.search("Masked column", refusal(dialect, f"SELECT {word} 'x' FROM t", **_rule(word)) or ""), f"{dialect} {word}"

    def test_an_unmasked_word_with_a_string_alias_is_a_column_mention(self) -> None:
        for dialect in ["mssql", "sqlite"]:
            assert refusal(dialect, "SELECT date 'x' FROM t", allowed_objects=["t"], mask_columns=["other"]) is None, dialect

    def test_where_the_dialect_has_the_literal_it_is_no_column(self) -> None:
        cases = [
            ("postgres", "SELECT date '2020-01-01' AS d, uuid 'a0eebc99-9c0b-4ef8-bb6d-6bb9bd380a11' AS u, interval '1 day' AS i, json '{}' AS j"),
            ("mysql", "SELECT date '2020-01-01' AS d, time '10:00:00' AS t, timestamp '2020-01-01 10:00:00' AS ts"),
        ]
        for dialect, text in cases:
            assert refusal(dialect, text, allowed_objects=["t"], mask_columns=["date", "uuid", "interval", "json", "time", "timestamp"]) is None, dialect

    def test_prefixed_strings_by_dialect(self) -> None:
        assert refusal("mssql", "SELECT N'x' AS a", **_rule("N")) is None
        assert refusal("mysql", "SELECT N'x' AS a", **_rule("N")) is None
        assert refusal("postgres", "SELECT N'x' AS a", **_rule("N")) is None
        assert re.search("Masked column", refusal("sqlite", "SELECT N'x' FROM t", **_rule("N")) or "")
        assert re.search("Masked column", refusal("mssql", "SELECT n'x' FROM t", **_rule("n")) or "")
        for dialect in ["mysql", "postgres", "sqlite"]:
            assert refusal(dialect, "SELECT X'41' AS a", **_rule("x")) is None, dialect
        assert re.search("Masked column", refusal("mssql", "SELECT x'41' FROM t", **_rule("x")) or "")
        for dialect in ["mysql", "postgres"]:
            assert refusal(dialect, "SELECT B'01' AS a", **_rule("b")) is None, dialect
        for dialect in ["mssql", "sqlite"]:
            assert re.search("Masked column", refusal(dialect, "SELECT B'01' FROM t", **_rule("b")) or ""), dialect
        assert refusal("mysql", "SELECT _utf8'x' AS a", **_rule("_utf8")) is None
        for dialect in ["postgres", "sqlite", "mssql"]:
            assert refusal(dialect, "SELECT _utf8'x' FROM t", **_rule("_utf8")) is not None, dialect


class TestAliasesNamedLikeMaskedColumns:
    TEXTS = [
        "SELECT 1 FROM users email", "SELECT 1 FROM users AS email", "SELECT x.id FROM users AS ssn JOIN allowed x ON x.id = ssn.id",
        "WITH email AS (SELECT id FROM allowed) SELECT id FROM email", "SELECT id FROM (SELECT id FROM allowed) AS bal", "SELECT id FROM (SELECT id FROM allowed) bal",
        "SELECT id AS ssn FROM allowed", 'SELECT id AS "EMAIL" FROM allowed', "SELECT 1 FROM users EMAIL",
    ]

    @pytest.mark.parametrize("dialect", DIALECTS)
    def test_refused_and_the_message_says_to_rename_the_alias(self, dialect: str) -> None:
        for text in self.TEXTS:
            assert re.search("Masked column .* alias", refusal(dialect, text) or ""), text

    def test_an_alias_that_is_no_rule_is_fine_with_no_masks_any_alias_is_fine(self) -> None:
        for dialect in DIALECTS:
            assert refusal(dialect, "SELECT u.id FROM users u JOIN allowed a ON a.id = u.id") is None, dialect
            assert refusal(dialect, "WITH n AS (SELECT id FROM allowed) SELECT id FROM n") is None, dialect
            assert refusal(dialect, "SELECT id AS email FROM allowed", **OBJECTS_ONLY) is None, dialect

    def test_the_tsql_method_of_a_masked_xml_column_through_an_alias(self) -> None:
        assert refusal("mssql", "SELECT email.value('(/e)[1]','nvarchar(100)') AS v FROM xusers email", allowed_objects=["xusers"]) is not None


class TestReturningOldNew:
    def test_the_whole_row_before_or_after_is_refused_a_masked_column_by_name_is_the_plain_item_it_always_was(self) -> None:
        def pg(text: str) -> str | None:
            return writable("postgres", text, allowed_objects=["users"])

        for text in ["UPDATE users SET name = 'x' RETURNING old", "UPDATE users SET name = 'x' RETURNING new", "UPDATE users SET name = 'x' RETURNING old::text", "UPDATE users SET name = 'x' RETURNING to_jsonb(new)", "DELETE FROM users RETURNING old.*::text", "UPDATE users SET name = 'x' RETURNING row_to_json(old)"]:
            assert re.search("whole row|anywhere but as a complete plain item", pg(text) or ""), text
        assert pg("UPDATE users SET name = 'x' RETURNING old.email") is None
        assert pg("UPDATE users SET name = 'x' RETURNING id, name") is None
        assert re.search("Masked column", pg("UPDATE users SET name = 'x' RETURNING upper(old.email)") or "")


class TestBoundedRecursionAndInternalErrors:
    def test_chains_of_at_time_zone_and_interval_are_refused_at_the_depth_limit_not_thrown(self) -> None:
        at = "SELECT id" + " AT TIME ZONE 'UTC'" * 5000 + " FROM users"
        interval = "SELECT " + "INTERVAL " * 6000 + "'1' FROM users"
        for dialect in ["postgres", "mssql"]:
            assert re.search("levels deep|fully understand", refusal(dialect, at) or ""), dialect
        for dialect in ["postgres", "mysql"]:
            refusal(dialect, interval)
        assert refusal("postgres", interval) is not None
        assert refusal(None, at) is not None

    def test_a_throw_inside_the_recogniser_refuses_with_a_clear_message(self) -> None:
        tokens = tokenize_sql("SELECT 1", sql_reading_for("postgres"), True, True)

        class Exploding(list):  # type: ignore[type-arg]
            def __len__(self) -> int:
                return 5

            def __getitem__(self, index: Any) -> Any:
                raise RecursionError("Maximum call stack size exceeded")

        result = recognise(Exploding(tokens), "postgres")
        assert not result.ok
        assert result.error == INTERNAL_REFUSAL  # type: ignore[union-attr]
        assert re.search("fully understand", INTERNAL_REFUSAL)


class TestPositionalSpellings:
    SPELLINGS = ["+2", "(2)", "2 COLLATE NOCASE", '2 COLLATE "C"', "((2))", "+ (2)", "1 + 1", "-2", "2 DESC", "(2) DESC"]

    @pytest.mark.parametrize("dialect", DIALECTS)
    def test_a_numeric_expression_that_can_point_at_a_masked_item_is_refused(self, dialect: str) -> None:
        for s in self.SPELLINGS:
            if "COLLATE" in s and dialect not in ("sqlite", "postgres"):
                continue
            assert refusal(dialect, f"SELECT id, email FROM users ORDER BY {s}") is not None, f"ORDER BY {s}"
            if dialect != "mssql":
                assert refusal(dialect, f"SELECT id, email FROM users GROUP BY {s}") is not None, f"GROUP BY {s}"
            assert refusal(dialect, f"SELECT * FROM users ORDER BY {s}") is not None, f"star ORDER BY {s}"

    @pytest.mark.parametrize("dialect", DIALECTS)
    def test_it_is_fine_when_nothing_masked_can_be_at_that_position(self, dialect: str) -> None:
        assert refusal(dialect, "SELECT id, name FROM users ORDER BY +2") is None
        assert refusal(dialect, "SELECT id, name FROM users ORDER BY 2 DESC") is None
        assert refusal(dialect, "SELECT id, name FROM users ORDER BY (1)") is None

    def test_postgres_distinct_on_takes_positions_too(self) -> None:
        assert refusal("postgres", "SELECT DISTINCT ON (2) id, email FROM users ORDER BY 2") is not None
        assert refusal("postgres", "SELECT DISTINCT ON (2) id, name FROM users ORDER BY 2") is None
        assert refusal("postgres", "SELECT DISTINCT ON (name) id, name FROM users ORDER BY name") is None

    def test_the_plain_integer_form_is_the_position_it_always_was(self) -> None:
        assert re.search("masked column 'email'", refusal("postgres", "SELECT id, email FROM users ORDER BY 2") or "")
        assert refusal("postgres", "SELECT id, email FROM users ORDER BY 1") is None


class TestIdentifierLength:
    def test_postgres_63_bytes_mysql_64_characters_sql_server_128_sqlite_none(self) -> None:
        def q(n: int) -> str:
            return f"SELECT id AS {'a' * n} FROM allowed"

        assert refusal("postgres", q(63)) is None
        assert re.search("longer than the database keeps", refusal("postgres", q(64)) or "")
        assert refusal("mysql", q(64)) is None
        assert re.search("longer than", refusal("mysql", q(65)) or "")
        assert refusal("mssql", q(128)) is None
        assert re.search("longer than", refusal("mssql", q(129)) or "")
        assert refusal("sqlite", q(500)) is None
        assert re.search("longer than", refusal(None, q(64)) or "")
        col = "customer_primary_email_address_used_for_billing_notifications_x"
        assert len(col) == 63
        assert refusal("postgres", f"SELECT {col} FROM acc", mask_columns=[col]) is None
        assert re.search("longer than", refusal("postgres", f"SELECT {col}zz AS x FROM acc", mask_columns=[col]) or "")


class TestCatalogsAgainstWildcards:
    @staticmethod
    def allowed(dialect: str, parts: list[tuple[str, bool]], patterns: list[str]) -> bool:
        return is_sql_name_allowed([NamePart(t, q) for t, q in parts], patterns, dialect)

    def test_needs_an_exact_entry(self) -> None:
        for dialect in DIALECTS:
            for name in [["sys", "columns"], ["information_schema", "columns"], ["pg_catalog", "pg_class"], ["mysql", "user"], ["performance_schema", "threads"]]:
                parts = [(n, False) for n in name]
                assert self.allowed(dialect, parts, ["*"]) is False, f"{dialect} * {name}"
                assert self.allowed(dialect, parts, ["c*"]) is False, f"{dialect} c* {name}"
                assert self.allowed(dialect, parts, [f"{name[0]}.*"]) is False, f"{dialect} {name[0]}.* {name}"
                assert self.allowed(dialect, parts, [f"{name[0]}.{name[1]}"]) is True, f"{dialect} exact {name}"
        assert self.allowed("postgres", [("pg_class", False)], ["*"]) is False
        assert self.allowed("postgres", [("pg_class", False)], ["pg_class"]) is True
        assert self.allowed("sqlite", [("sqlite_master", False)], ["sqlite_*"]) is False
        assert self.allowed("sqlite", [("sqlite_master", False)], ["sqlite_master"]) is True
        assert self.allowed("mssql", [("sysobjects", False)], ["*"]) is False
        assert self.allowed("mssql", [("dbo", False), ("sys", False), ("x", False)], ["*"]) is False

    def test_the_other_tables_are_matched_by_a_wildcard_as_before(self) -> None:
        assert self.allowed("postgres", [("orders", False)], ["*"]) is True
        assert self.allowed("postgres", [("public", False), ("orders", False)], ["public.*"]) is True
        assert self.allowed("mysql", [("shop", False), ("systems", False)], ["shop.*"]) is True
        assert re.search("not available on this source", refusal("postgres", "SELECT * FROM information_schema.columns", allowed_objects=["*"]) or "")
        assert refusal("postgres", "SELECT * FROM information_schema.columns", allowed_objects=["information_schema.columns"]) is None


class TestQuotedTypeNames:
    def test_quoted_and_unquoted_regclass_are_refused_alike(self) -> None:
        for text in ["SELECT 'users'::regclass AS r", "SELECT 'users'::\"regclass\" AS r", "SELECT CAST('users' AS \"regclass\") AS r", "SELECT CAST('users' AS regclass) AS r", "SELECT 'users'::pg_catalog.\"regclass\" AS r", "SELECT 'users'::\"pg_catalog\".regclass AS r"]:
            assert re.search("resolves an object by name", refusal("postgres", text) or ""), text
        assert refusal("postgres", "SELECT 'users'::text AS r, 'x'::\"text\" AS t") is None


class TestNameRevealingFunctions:
    def test_ident_current_and_its_siblings(self) -> None:
        for text in ["SELECT IDENT_CURRENT('secret')", "SELECT ident_seed('secret')", "SELECT SCHEMA_NAME(1)", "SELECT FILE_NAME(1)", "SELECT DATABASEPROPERTYEX('x', 'Collation')"]:
            assert refusal("mssql", text) is not None, text
        assert refusal("postgres", "SELECT current_setting('data_directory')") is not None


class TestModelledForms:
    def test_mysql_from_dual(self) -> None:
        assert refusal("mysql", "SELECT 1 AS one FROM DUAL") is None
        assert refusal("mysql", "SELECT 1 AS one FROM DUAL WHERE 1 = 1") is None
        assert re.search("not available on this source", refusal("mysql", "SELECT 1 FROM dual, secret") or "")
        assert re.search("not available on this source", refusal("postgres", "SELECT 1 FROM DUAL") or "")

    def test_for_share_and_lock_in_share_mode_follow_for_update_and_for_json_do_not(self) -> None:
        def w(dialect: str, text: str) -> str | None:
            return writable(dialect, text, read_only=False)

        assert w("postgres", "SELECT id FROM users FOR SHARE") is None
        assert w("postgres", "SELECT id FROM users u FOR SHARE OF u NOWAIT") is None
        assert w("mysql", "SELECT id FROM users FOR SHARE") is None
        assert w("mysql", "SELECT id FROM users LOCK IN SHARE MODE") is None
        assert w("mysql", "SELECT id FROM users FOR SHARE SKIP LOCKED") is None
        assert re.search("FOR UPDATE", w("postgres", "SELECT id FROM users FOR UPDATE") or "")
        assert re.search("FOR UPDATE", w("mysql", "SELECT id FROM users FOR UPDATE") or "")
        assert re.search("FOR JSON", w("mssql", "SELECT id FROM users FOR JSON PATH") or "")
        assert w("sqlite", "SELECT id FROM users FOR SHARE") is not None
        assert refusal("postgres", "SELECT id FROM users FOR SHARE") is None
        assert re.search("Read-only|read-only|lock", refusal("mysql", "SELECT id FROM users LOCK IN SHARE MODE") or "", re.IGNORECASE)

    def test_tsql_join_hints_and_option_with_a_fixed_list_of_query_hints(self) -> None:
        for text in [
            "SELECT a.id FROM allowed a INNER HASH JOIN users u ON u.id = a.id", "SELECT a.id FROM allowed a LEFT OUTER LOOP JOIN users u ON u.id = a.id",
            "SELECT a.id FROM allowed a FULL MERGE JOIN users u ON u.id = a.id", "SELECT id FROM users OPTION (RECOMPILE)", "SELECT id FROM users ORDER BY id OPTION (MAXDOP 1, FAST 10)",
            "SELECT id FROM users OPTION (HASH JOIN, FORCE ORDER, OPTIMIZE FOR UNKNOWN)", "WITH c AS (SELECT id FROM users) SELECT id FROM c OPTION (MAXRECURSION 5)",
        ]:
            assert refusal("mssql", text) is None, text
        for text in [
            "SELECT a.id FROM allowed a INNER REMOTE JOIN users u ON u.id = a.id", "SELECT a.id FROM allowed a HASH JOIN users u ON u.id = a.id", "SELECT id FROM users OPTION (QUERYTRACEON 3604)",
            "SELECT id FROM users OPTION (USE HINT ('DISABLE_OPTIMIZER_ROWGOAL'))", "SELECT id FROM users OPTION (RECOMPILE, MAXDOP)", "SELECT id FROM (SELECT id FROM users OPTION (RECOMPILE)) x",
            "SELECT id FROM users FOR JSON PATH", "SELECT * FROM OPENROWSET(x)", "SELECT * FROM generate_series(1, 2)",
        ]:
            assert refusal("mssql", text) is not None, text


def _shapes() -> dict[str, tuple[list[str], Any]]:
    return {
        "parentheses": (DIALECTS, lambda n: f"SELECT {'(' * n}1{')' * n} FROM users"),
        "subqueries": (DIALECTS, lambda n: f"SELECT {'(SELECT ' * n}1{')' * n} FROM users"),
        "case": (DIALECTS, lambda n: f"SELECT {'CASE WHEN ' * n}1{' THEN 1 END' * n} FROM users"),
        "call arguments": (DIALECTS, lambda n: f"SELECT {'abs(' * n}1{')' * n} FROM users"),
        "exists": (DIALECTS, lambda n: f"SELECT 1 WHERE {'EXISTS (SELECT 1 WHERE ' * n}1=1{')' * n}"),
        "in lists": (DIALECTS, lambda n: f"SELECT 1 WHERE {'1 IN (' * n}1{')' * n}"),
        "between": (DIALECTS, lambda n: f"SELECT 1 WHERE 1 {'BETWEEN 1 ' * n}AND 2{' AND 2' * (n - 1)}"),
        "at time zone": (["postgres", "mssql"], lambda n: "SELECT id" + " AT TIME ZONE 'UTC'" * n + " FROM users"),
        "interval": (["mysql"], lambda n: f"SELECT {'INTERVAL ' * n}'1' FROM users"),
        "array": (["postgres"], lambda n: f"SELECT {'ARRAY[' * n}1{']' * n}"),
        "subscripts": (["postgres"], lambda n: f"SELECT {'x[' * n}1{']' * n} FROM users"),
        "derived tables": (DIALECTS, lambda n: f"SELECT 1 FROM {'(SELECT 1 FROM ' * n}users{') x' * n}"),
        "parenthesised joins": (DIALECTS, lambda n: f"SELECT 1 FROM {'(' * n}users{')' * n}"),
    }


_DEPTH_CASES = [(name, d, n) for name, (ds, _b) in _shapes().items() for d in ds for n in (65, 5000)]


class TestTheDepthLimitIsStructural:
    @pytest.mark.parametrize("name,dialect,n", _DEPTH_CASES, ids=[f"{a}-{b}-{c}" for a, b, c in _DEPTH_CASES])
    def test_is_refused_with_the_nesting_message(self, name: str, dialect: str, n: int) -> None:
        error = refusal(dialect, _shapes()[name][1](n))
        assert error is not None, name
        assert re.search("levels deep|nesting of at most 64|longer than", error)
        if name not in ("parenthesised joins", "case", "exists") and n == 65:
            assert re.search("more than 64 levels deep|nesting of at most 64", error)

    def test_a_prefix_operator_run_is_a_loop_not_recursion(self) -> None:
        refusal("postgres", f"SELECT {'- ' * 5000}1 FROM users")

    def test_each_production_is_a_method_that_calls_enter_and_nothing_else_recurses_without_one(self) -> None:
        source = inspect.getsource(sql_grammar)
        for method in RECURSIVE_PRODUCTIONS:
            m = re.search(rf"\n    def {method}\(", source)
            assert m is not None, method
            nxt = re.search(r"\n    (def |@staticmethod)", source[m.end():])
            body = source[m.start(): m.end() + (nxt.start() if nxt else len(source))]
            assert "self.enter()" in body, f"{method} counts its depth"
        allowed = {*RECURSIVE_PRODUCTIONS, "select", "table_primary"}
        method = ""
        for line in source.split("\n"):
            m2 = re.match(r"^    def (\w+)\(", line)
            if m2:
                method = m2.group(1)
            if "self.enter()" in line and not re.match(r"^\s*#", line) and not line.lstrip().startswith(('"', "`")):
                assert method in allowed, f"enter() in {method}"
