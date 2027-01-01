"""Follow-up 7: the recogniser of restricted SQL sources (``policy/sql_grammar.py``, judged by ``policy/sql_restricted.py``).  On a source with
``allowed_objects``, or with masks or drops in ``strict`` masking, a text is accepted only when ALL of it is read by a small positive grammar.
The accepted and refused texts per dialect are the shared ``policyRegressions`` vectors (names start with ``G``, ``W``, ``S``, ``F``, ``E``, ``M``, ``P``);
this file pins what a vector cannot: the facts the parser keeps, the messages, the nesting limit, the name matching and the linearity."""

from __future__ import annotations

import re
from typing import Any

import pytest

from .data_explorer_timing import assert_linear
from qodalis_server_data_explorer.data_explorer_policy import (
    MAX_DEPTH,
    is_sql_name_allowed,
    masked_column_error,
    masked_result_error,
    objects_error,
    recognise,
    sql_reading_for,
    tokenize_sql,
)
from qodalis_server_data_explorer.data_explorer_policy_ops import statement_refusal_sync
from qodalis_server_data_explorer.policy.sql_grammar import NamePart
from qodalis_server_abstractions import DataExplorerLanguage, DataExplorerProviderOptions


def options(dialect: str | None, **extra: Any) -> DataExplorerProviderOptions:
    base: dict[str, Any] = dict(allowed_objects=["users", "allowed"], mask_columns=["email"], drop_columns=["ssn"])
    base.update(extra)
    return DataExplorerProviderOptions(name="t", description="", language=DataExplorerLanguage.SQL, dialect=dialect, **base)


def refusal(dialect: str | None, text: str, **extra: Any) -> str | None:
    found = statement_refusal_sync(options(dialect, **extra), text, True)
    return found.error if found else None


def parse(dialect: str, text: str) -> Any:
    return recognise(tokenize_sql(text, sql_reading_for(dialect), True, True), dialect)


class TestTheRecogniserKeepsTheFactsOfAText:
    def test_collects_every_object_at_every_depth_in_every_clause(self) -> None:
        r = parse("postgres", "SELECT (SELECT 1 FROM a) FROM b JOIN c ON c.x IN (SELECT 1 FROM d) WHERE EXISTS (SELECT 1 FROM e) ORDER BY (SELECT 1 FROM f) LIMIT (SELECT 1 FROM g)")
        assert r.ok
        assert [".".join(p.text for p in o.parts) for o in r.objects] == ["a", "b", "c", "d", "e", "f", "g"]

    def test_keeps_the_quoting_of_each_part_and_never_lists_a_cte(self) -> None:
        r = parse("postgres", 'WITH c AS (SELECT 1 AS x) SELECT * FROM c, "Public"."Users" u, s.t')
        assert r.ok
        assert [[(p.text, p.quoted) for p in o.parts] for o in r.objects] == [[("Public", True), ("Users", True)], [("s", False), ("t", False)]]

    def test_marks_a_plain_item_of_the_outermost_select_and_nothing_else(self) -> None:
        r = parse("postgres", "SELECT email, upper(email), email AS e FROM users WHERE email = 1")
        assert r.ok
        assert [m.plain for m in r.mentions if m.name == "email"] == [True, False, False, False]

    def test_a_set_operation_takes_the_plain_mark_away(self) -> None:
        r = parse("postgres", "SELECT email FROM users UNION SELECT email FROM users")
        assert r.ok
        assert all(not m.plain for m in r.mentions)

    def test_reads_the_positional_references_of_the_outermost_select(self) -> None:
        r = parse("postgres", "SELECT id, email FROM users ORDER BY 2 DESC, 1")
        assert r.ok
        assert [(p.kind, p.n, len(p.select.items)) for p in r.positionals] == [("ORDER BY", 2, 2), ("ORDER BY", 1, 2)]

    def test_is_no_judge_of_the_rules_the_same_facts_come_out_whatever_the_source_masks(self) -> None:
        a = parse("mssql", "SELECT [email] FROM users")
        assert a.ok and [(m.name, m.plain) for m in a.mentions] == [("email", True)]


class TestATextTheGrammarCannotFollowIsRefusedWithTheConstructAndTheAcceptedForm:
    def test_names_the_construct_and_its_position(self) -> None:
        message = refusal("postgres", "SELECT * FROM generate_series(1, 3) g") or ""
        assert "cannot follow `generate_series`" in message
        assert "at position 15" in message
        assert "expected a table name" in message

    def test_names_the_second_statement(self) -> None:
        assert re.search(r"cannot follow `SELECT` at position 21 after the end of the statement", refusal("mssql", "SELECT 1 FROM users SELECT 2 FROM users") or "")

    def test_says_what_to_change_for_a_masked_column(self) -> None:
        assert re.search(r"Masked column 'email' can only be selected by its own name: it is in WHERE\. Select it as a plain item of the outermost SELECT list, without an alias", refusal("postgres", "SELECT id FROM users WHERE email = 'a'") or "")
        assert "inside an expression or with an alias" in (refusal("postgres", "SELECT email AS e FROM users") or "")
        assert "used as a name before a dot" in (refusal("mssql", "SELECT email.value('x') FROM users") or "")

    def test_says_why_a_whole_row_is_refused_and_where_star_is_read(self) -> None:
        assert re.search(r"`u\.\*` anywhere but as a complete plain item of the outermost select list", refusal("postgres", "SELECT u.*::text FROM users u") or "")
        assert re.search(r"'u' is a whole row", refusal("postgres", "SELECT u FROM users u") or "")

    def test_names_the_hidden_object_and_on_a_case_sensitive_dialect_how_names_match(self) -> None:
        assert refusal("postgres", 'SELECT 1 FROM "Users"') == "'Users' is not available on this source (names match as the database reads them: an unquoted name is folded to lower case, a quoted one is exact)"
        assert refusal("mysql", "SELECT 1 FROM Users") == "'Users' is not available on this source (names match as the database reads them: case matters)"
        assert refusal("mssql", "SELECT 1 FROM secret") == "'secret' is not available on this source"

    def test_says_which_statements_are_read(self) -> None:
        assert re.search(r"cannot follow a SHOW statement at position 1 \(expected SELECT, WITH, VALUES, INSERT, UPDATE or DELETE", refusal("mysql", "SHOW TABLES") or "")
        found = statement_refusal_sync(options("mysql"), "CREATE VIEW v AS SELECT 1", False)
        assert found is not None and "cannot follow a query (SELECT) inside a CREATE statement" in found.error

    def test_json_operators_on_a_masked_source_say_why(self) -> None:
        assert "the JSON operator or function ->>" in (refusal("postgres", "SELECT meta->>'email' FROM allowed") or "")
        assert refusal("postgres", "SELECT meta->>'k' FROM allowed", mask_columns=None, drop_columns=None) is None


class TestWhatASourceWithoutMasksOrWithoutAllowedObjectsIsNotAsked:
    def test_a_source_with_only_allowed_objects_reads_natural_join_json_operators_and_a_positional_sort(self) -> None:
        only: dict[str, Any] = dict(mask_columns=None, drop_columns=None)
        assert refusal("postgres", "SELECT * FROM users NATURAL JOIN allowed", **only) is None
        assert refusal("postgres", "SELECT meta->>'k' FROM users ORDER BY 1", **only) is None
        assert refusal("postgres", "SELECT u.*::text FROM users u", **only) is None

    def test_a_source_with_only_masks_reads_any_table(self) -> None:
        assert refusal("postgres", "SELECT id FROM anything", allowed_objects=None) is None
        assert "Masked column 'email'" in (refusal("postgres", "SELECT id FROM anything WHERE email = 1", allowed_objects=None) or "")

    def test_a_source_without_either_option_runs_no_check_of_this_kind(self) -> None:
        plain = DataExplorerProviderOptions(name="t", description="", language=DataExplorerLanguage.SQL, dialect="postgres")
        assert statement_refusal_sync(plain, "SELECT * FROM generate_series(1, 3) g; SELECT 2", False) is None

    def test_masking_results_and_off_never_refuse_text_because_of_a_mask(self) -> None:
        assert refusal("postgres", "SELECT upper(email) FROM users WHERE email = 'a'", masking="results") is None
        assert refusal("postgres", "SELECT upper(email) FROM users WHERE email = 'a'", masking="off") is None
        assert "not available" in (refusal("postgres", "SELECT 1 FROM secret", masking="results") or "")


class TestTheResultCheckFollowsThePlainMentions:
    def test_a_plain_mention_is_a_reference_the_result_must_carry_under_that_name(self) -> None:
        assert masked_result_error(options("postgres"), "SELECT email FROM users", ["email"]) is None
        assert "Masked column 'email'" in (masked_result_error(options("postgres"), "SELECT email FROM users", ["x"]) or "")
        # The name SQL Server answers has spaces at its end: the same name
        assert masked_result_error(options("mssql"), 'SELECT "email " FROM users', ["email "]) is None


class TestNestingIsBounded:
    def test_reads_nested_parentheses_refuses_deeper_ones_without_overflowing_the_stack(self) -> None:
        def nest(n: int) -> str:
            return f"SELECT {'(' * n}1{')' * n} FROM allowed"

        assert refusal("postgres", nest(30)) is None
        assert re.search(rf"more than {MAX_DEPTH} levels deep", refusal("postgres", nest(70)) or "")
        assert "levels deep" in (refusal("postgres", nest(40_000)) or "")
        assert re.search(r"levels deep|nesting of at most", refusal("mssql", f"SELECT * FROM {'(' * 40_000}allowed") or "")

    @staticmethod
    def _no_shape_overflows(sizes: tuple[int, ...]) -> None:
        shapes = [
            lambda n: f"SELECT {'f(' * n}1{')' * n} FROM allowed",
            lambda n: f"SELECT {'CASE WHEN ' * n}1{' THEN 1 END' * n} FROM allowed",
            lambda n: f"SELECT 1 FROM allowed WHERE id IN {'(SELECT id FROM allowed WHERE id IN ' * n}(1){')' * n}",
            lambda n: f"SELECT 1 FROM {'(allowed JOIN ' * n}allowed ON 1=1{' ON 1=1)' * n}",
            lambda n: f"SELECT {'x BETWEEN ' * n}1{' AND 2' * n} FROM allowed",
            lambda n: f"SELECT {'x AT TIME ZONE ' * n}1 FROM allowed",
            lambda n: f"SELECT {'INTERVAL ' * n}'1' FROM allowed",
            lambda n: f"SELECT {'EXISTS (SELECT ' * n}1{')' * n} FROM allowed",
            lambda n: f"SELECT {'x[' * n}1{']' * n} FROM allowed",
            lambda n: f"WITH {'a AS (SELECT 1), ' * n}z AS (SELECT 1) SELECT 1 FROM allowed",
            lambda n: f"SELECT 1 FROM allowed WHERE {'NOT ' * n}1 = 1",
        ]
        for dialect in ("postgres", "mssql", "mysql", "sqlite"):
            for shape in shapes:
                for n in sizes:
                    message = refusal(dialect, shape(n))
                    assert message is None or "RecursionError" not in message

    def test_every_nesting_shape_refuses_with_the_message_never_a_recursion_error(self) -> None:
        self._no_shape_overflows((3, 70, 1_500))  # past Python's recursion limit (1,000), which is the point

    @pytest.mark.heavy
    def test_every_nesting_shape_at_five_and_forty_thousand_levels_refuses_with_the_message_never_a_recursion_error(self) -> None:
        self._no_shape_overflows((5_000, 40_000))

    def test_a_long_unary_or_cast_chain_is_a_loop_not_a_recursion(self) -> None:
        assert refusal("postgres", f"SELECT {'- ' * 20_000}1 FROM allowed") is None
        assert refusal("postgres", f"SELECT id{'::int' * 10_000} FROM allowed") is None


class TestNamesMatchAsTheEngineResolvesThem:
    @staticmethod
    def q(text: str) -> NamePart:
        return NamePart(text, True)

    @staticmethod
    def u(text: str) -> NamePart:
        return NamePart(text, False)

    def test_postgresql_folds_an_unquoted_name_and_compares_a_quoted_one_exactly(self) -> None:
        assert is_sql_name_allowed([self.u("USERS")], ["users"], "postgres") is True
        assert is_sql_name_allowed([self.q("users")], ["users"], "postgres") is True
        assert is_sql_name_allowed([self.q("Users")], ["users"], "postgres") is False

    def test_mysql_compares_exactly(self) -> None:
        assert is_sql_name_allowed([self.u("Users")], ["users"], "mysql") is False
        assert is_sql_name_allowed([self.u("users")], ["users"], "mysql") is True

    def test_sql_server_and_sqlite_ignore_ascii_case_sql_server_also_the_spaces_at_the_end(self) -> None:
        assert is_sql_name_allowed([self.u("USERS")], ["users"], "mssql") is True
        assert is_sql_name_allowed([self.q("users  ")], ["users"], "mssql") is True
        assert is_sql_name_allowed([self.q("users  ")], ["users"], "sqlite") is False
        assert is_sql_name_allowed([self.u("USERS")], ["users"], "sqlite") is True

    def test_star_stays_inside_a_part(self) -> None:
        assert is_sql_name_allowed([self.u("sales"), self.u("orders")], ["sales.*"], "postgres") is True
        assert is_sql_name_allowed([self.u("sales"), self.u("dbo"), self.u("secret")], ["sales.*"], "mssql") is False
        assert is_sql_name_allowed([self.u("a"), self.u("b")], ["*"], "postgres") is True
        assert is_sql_name_allowed([self.u("ord_1")], ["ord_*"], "postgres") is True

    def test_a_bare_pattern_matches_the_last_part_a_dotted_one_the_whole_name(self) -> None:
        assert is_sql_name_allowed([self.u("db"), self.u("dbo"), self.u("users")], ["users"], "mssql") is True
        assert is_sql_name_allowed([self.u("users")], ["dbo.users"], "mssql") is False
        assert is_sql_name_allowed([self.u("dbo"), self.u("users")], ["dbo.users"], "mssql") is True
        assert is_sql_name_allowed([self.u("db"), self.u("dbo"), self.u("users")], ["dbo.users"], "mssql") is False


class TestASourceWithoutADialectMustPassEveryReading:
    def test_tsql_only_and_postgresql_only_forms_are_each_refused(self) -> None:
        assert refusal(None, "SELECT TOP 5 id FROM allowed") is not None
        assert refusal(None, "SELECT id FROM allowed LIMIT 5") is not None
        assert refusal(None, "SELECT id FROM allowed") is None


_SHAPES: list[tuple[str, str, str, str]] = [
    ("wide select list", "SELECT id", ", id + 1 AS x", " FROM allowed"),
    ("AND chain", "SELECT id FROM allowed WHERE id = 1", " AND id = 1", ""),
    ("FROM list", "SELECT 1 FROM allowed a0", ", allowed a", ""),
    ("JOIN chain", "SELECT 1 FROM allowed a0", " JOIN allowed a ON a.id = a0.id", ""),
    ("UNION chain", "SELECT id FROM allowed", " UNION ALL SELECT id FROM allowed", ""),
    ("IN list", "SELECT id FROM allowed WHERE id IN (1", ", 2", ")"),
    ("CASE whens", "SELECT CASE", " WHEN id = 1 THEN 1", " END FROM allowed"),
    ("CTE chain", "WITH c0 AS (SELECT 1 AS x)", ", c AS (SELECT x FROM c0)", " SELECT * FROM c0"),
    ("plain masked items", "SELECT email", ", email", " FROM users"),
]


@pytest.mark.parametrize("label,head,unit,tail", _SHAPES, ids=[s[0] for s in _SHAPES])
def test_the_checks_are_linear_in_the_length_of_the_text(label: str, head: str, unit: str, tail: str) -> None:
    def build(n: int) -> Any:
        text = head + unit * max(1, (n - len(head) - len(tail)) // len(unit)) + tail

        def run() -> None:
            for d in ("mssql", "postgres", "mysql", "sqlite", None):
                objects_error(options(d), text)
                masked_column_error(options(d), text)

        return run

    assert_linear(label, build, 100_000)
