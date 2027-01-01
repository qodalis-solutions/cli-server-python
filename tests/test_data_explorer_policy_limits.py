"""Data explorer policy: the length bound and the hostile-input timing at exactly 100,000 characters, for every shape of the
Node reference's timing tables (star runs, dotted runs, emoji runs, the SQL sweep), no regular expression built from request
text, and the rules that need a returned value rather than an allowed / refused decision.

Timing is judged by linearity (see ``data_explorer_timing``): every check runs on an input of n characters and on one of 4 n, each
time is the fastest of several runs, the second may be at most 9 times the first (a linear scan takes 4 times as long, a quadratic
one 16 times), a failing comparison is measured once more, and one generous absolute bound (10 s) guards against a hang.  The file
The timing checks run twice: once at a small size that only shows the call returns (every PR), and once at the bound with the linearity rule
(marked ``heavy``: ``pytest -m heavy``, not run by CI's Build & Test).  The rules that need a returned value are in the normal run.

Set ``DATA_EXPLORER_FULL_SWEEP=1`` to run every call of the policy on every shape ; by default every shape
runs the calls that take distinct paths, and the slowest shapes run all of them.
"""

from __future__ import annotations

import os
import re
from typing import Any, Callable

import pytest
from qodalis_server_abstractions import DataExplorerLanguage, DataExplorerProviderOptions, DataExplorerResult

from . import data_explorer_timing as timing
from .data_explorer_vector_helpers import load_vectors  # noqa: F401  (puts the plugin sources on the path)
from qodalis_server_data_explorer.data_explorer_policy import (
    MAX_QUERY_LENGTH,
    apply_column_policy,
    filter_schema,
    is_object_allowed,
    masked_column_error,
    masked_result_error,
    objects_error,
    outside_access_error,
    query_length_error,
    query_objects,
    query_text_function_error,
    read_only_error,
    split_sql_statements,
    sql_objects,
    statement_kind,
    tokenize_sql,
    write_estimate_query,
)
from qodalis_server_data_explorer.policy.patterns import PatternSet, wildcard_match
from qodalis_server_data_explorer.policy.sql_lexer import SQL_READINGS

L = DataExplorerLanguage
N = MAX_QUERY_LENGTH
FULL = os.environ.get("DATA_EXPLORER_FULL_SWEEP") == "1"


def opts(**extra: Any) -> DataExplorerProviderOptions:
    language = extra.pop("language", L.SQL)
    return DataExplorerProviderOptions(name="t", description="", language=language, **extra)


#: The largest text of a measurement.  The helper measures at n and 4 n, growing n until the small run is measurable, and never
#: past this: a quarter of the bound (and 4 x that) is the smallest size that still gives stable timings for every case.
MAX_N = 32_000


#: The size of the small run of a timing check (characters): the same call on the same shape, only shown to return.
SMALL_N = 1_500
_at_the_bound = False


@pytest.fixture(params=["small", pytest.param("bound", marks=pytest.mark.heavy)])
def scale(request: pytest.FixtureRequest) -> Any:
    """``small``: every timing check of the test calls once on a short text (no clock); ``bound`` (heavy): the linearity rule at the bound."""
    global _at_the_bound
    _at_the_bound = request.param == "bound"
    yield request.param
    _at_the_bound = False


def assert_linear(build: Callable[[int], Callable[[], Any]], label: str) -> None:
    """``build(n)`` makes the call on an input of ``n`` characters; see :mod:`.data_explorer_timing` for the rule."""
    if _at_the_bound:
        timing.assert_linear(label, build, MAX_N)
    else:
        build(SMALL_N)()


def repeat(unit: str, length: int = N) -> str:
    """``unit`` repeated and cut to exactly ``length`` characters."""
    return (unit * (length // len(unit) + 1))[:length]


class TestTheLengthBound:
    def test_exports_the_bound_and_the_check(self) -> None:
        assert MAX_QUERY_LENGTH == 100000
        assert query_length_error("a" * 100000) is None
        assert query_length_error("a" * 100001) == "The query is longer than 100,000 characters"
        assert query_length_error("") is None

    def test_the_bound_counts_utf16_code_units_like_the_node_reference(self) -> None:
        # 50,000 emoji are 100,000 code units: at the bound; one more is over it
        assert query_length_error("\U0001f600" * 50000) is None
        assert query_length_error("\U0001f600" * 50000 + "a") == "The query is longer than 100,000 characters"
        assert query_length_error("\U0001f600" * 50001) == "The query is longer than 100,000 characters"

    def test_every_checking_function_answers_at_once_for_a_longer_text(self) -> None:
        over = "SELECT 1 /* " + " " * N + " */"
        message = "The query is longer than 100,000 characters"
        assert read_only_error(L.SQL, over) == message
        assert read_only_error(L.REDIS, over) == message
        assert read_only_error(L.ELASTICSEARCH, over) == message
        assert read_only_error(L.JSON, over) == message
        assert outside_access_error(L.SQL, over) == message
        assert query_text_function_error(L.SQL, over) == message
        assert objects_error(opts(allowed_objects=["t"]), over) == message
        assert masked_column_error(opts(mask_columns=["email"]), over) == message
        assert masked_column_error(opts(language=L.ELASTICSEARCH, mask_columns=["email"]), over) == message
        assert masked_result_error(opts(mask_columns=["email"]), over, ["a"]) == message
        assert split_sql_statements(over) == [over]
        assert split_sql_statements(over, "mssql") == [over]
        assert statement_kind(L.SQL, over) == "other-write"
        assert statement_kind(L.REDIS, over) == "other-write"
        assert write_estimate_query(L.SQL, "DELETE FROM t WHERE " + " " * N) is None
        assert query_objects(L.SQL, over) is None
        # Every call answers from the length alone: the helper's hang guard, no speed bound
        assert timing.time_of(lambda: (read_only_error(L.SQL, over), split_sql_statements(over), query_objects(L.SQL, over))) < timing.HANG_GUARD

    def test_a_text_of_exactly_the_bound_is_still_read(self) -> None:
        q = "SELECT 1" + " " * (N - 8)
        assert len(q) == N
        assert read_only_error(L.SQL, q) is None
        assert split_sql_statements(q) == ["SELECT 1"]
        assert statement_kind(L.SQL, q) == "read"


def sql_calls(everything: bool) -> list[tuple[str, Callable[[str], Any]]]:
    """The calls of the policy on one SQL text; ``everything`` for all of them, else the ones that take distinct paths."""
    calls: list[tuple[str, Callable[[str], Any]]] = [
        ("read_only_error mssql", lambda text: read_only_error(L.SQL, text, "mssql")),
        ("outside_access_error", lambda text: outside_access_error(L.SQL, text)),
        ("query_text_function_error", lambda text: query_text_function_error(L.SQL, text)),
        ("objects_error", lambda text: objects_error(opts(allowed_objects=["public.*", "orders"]), text)),
        ("masked_column_error mask", lambda text: masked_column_error(opts(mask_columns=["email", "*.ssn"]), text)),
        ("statement_kind", lambda text: statement_kind(L.SQL, text)),
        ("split postgres", lambda text: split_sql_statements(text, "postgres")),
        ("split None", lambda text: split_sql_statements(text, None)),
        ("write_estimate_query None", lambda text: write_estimate_query(L.SQL, text, None)),
        ("write_estimate_query mssql", lambda text: write_estimate_query(L.SQL, text, "mssql")),
    ]
    if everything:
        calls += [
            ("read_only_error", lambda text: read_only_error(L.SQL, text)),
            ("outside_access_error mssql", lambda text: outside_access_error(L.SQL, text, "mssql")),
            ("masked_column_error drop, restricted, writable", lambda text: masked_column_error(opts(drop_columns=["email"], allowed_objects=["orders"], read_only=False), text)),
            ("masked_result_error", lambda text: masked_result_error(opts(mask_columns=["email", "*.ssn"]), text, ["a"])),
            ("query_objects", lambda text: query_objects(L.SQL, text)),
            ("sql_objects", lambda text: sql_objects(text)),
            *((f"split {d}", lambda text, d=d: split_sql_statements(text, d)) for d in ("mssql", "mysql", "sqlite")),
            *((f"write_estimate_query {d}", lambda text, d=d: write_estimate_query(L.SQL, text, d)) for d in ("postgres", "mysql")),
        ]
    return calls


# The words of the review's table, the structural shapes of its sweep, and what the last round reads
UNITS = [
    "EXEC ", "EXECUTE ", "EXEC /*!", "EXEC --", "EXECUTE/*!*/ /*!", "/*!", "IF ", "WHILE ", "DECLARE ", "BEGIN ", "BEGIN TRAN ", "DO ", "CALL ",
    "PREPARE ", "CREATE FUNCTION ", "CREATE OR REPLACE ", "USE ", "SHUTDOWN ", "WAITFOR ", "DBCC SHOW_STATISTICS ", "INTO OUTFILE ", "INTO ", "DELETE ",
    "DELETE FROM ", "DELETE TOP (", "INSERT INTO ", "TRUNCATE ", "GRANT SELECT ON ", "LOCK ", "COPY ", "DROP TABLE ", "DROP TABLE a, ", "DROP INDEX i ON ",
    "RENAME TABLE a TO b, ", "COMMENT ON COLUMN ", "SHOW COLUMNS IN ", "UPDATE ", "WITH ", "SELECT ", "ON ", "ON\n", "END\n", "END.", "END, ",
    "dm_exec_sql_text/**/(", "dblink_exec -- c\n(", "pg_sleep /* c */ (", "SLEEP (", "(", "[", "{", ")", "a.", "a..", '"a".', "a AS (SELECT 1), ",
    "a(x) AS (SELECT 1), ", 'U&"a" ', "\r", "$a$ ", "'", '"', "`", "/* /* ", "*/ ", "/*!50000 ", "BEGIN SELECT 1; ", "IF 1=1 BEGIN ",
    "WHERE a IN (SELECT 1) AND ", "FROM (", "FROM a)", "UPDATE a, ", "TRUNCATE a, ", "LOCK a, ", "EXEC @a ", "N'", "SELECT a INTO b ", "REFERENCES a ",
    "FROM (SELECT * ", "WITH x(a) AS (", "SELECT * UNION ", "a * ", "FOR XML ", "FOR SYSTEM_TIME ", "JOIN a USING (", "STRAIGHT_JOIN a ", "CROSS APPLY a ",
    "FROM (a, ", "FROM ((((", "EXISTS (SELECT * ", "TABLE a UNION ", "WINDOW w AS (", "USE INDEX (", "AS t(a, b) ", "SELECT [use], ", "x CASCADE ",
    "é", "\U0001f600", "\U0001f600a", "a\U0001f600",
]
#: Shapes whose every call is timed, whatever the sweep: the slowest of the sweep and one of each family.
SLOWEST = ["\U0001f600", "a.", "(", "SELECT ", "FROM (", "EXEC ", "$a$ ", '"', "BEGIN SELECT 1; ", "IF 1=1 BEGIN ", "a AS (SELECT 1), ", "FROM (SELECT * "]


@pytest.mark.usefixtures("scale")
@pytest.mark.parametrize("prefix", ["", "SELECT 1 "], ids=["bare", "after SELECT 1"])
@pytest.mark.parametrize("unit", UNITS, ids=lambda u: repr(u))
def test_the_sql_sweep_at_the_bound_is_linear(unit: str, prefix: str) -> None:
    assert len((prefix + repeat(unit))[:N]) == N
    for name, fn in sql_calls(FULL or unit in SLOWEST):
        assert_linear(lambda n: (lambda text=(prefix + repeat(unit, n))[:n]: fn(text)), f"{name}: {prefix}{unit!r}")


@pytest.mark.usefixtures("scale")
@pytest.mark.parametrize("unit", ["\U0001f600", "END\n", "END.", "END, ", "ON\n", "IF ", "WHERE ", "(a = 1) AND ", "open = 1 AND ", "a = ') ' AND "], ids=repr)
def test_a_write_whose_condition_is_made_of_the_words_is_estimated_in_linear_time(unit: str) -> None:
    heads = ("UPDATE t SET a=1 WHERE ", "DELETE FROM t WHERE ")
    for head in heads:
        assert len(head + repeat(unit, N - len(head))) == N
        for name, fn in sql_calls(unit in ("\U0001f600", "END\n", "IF ")):
            assert_linear(lambda n: (lambda text=head + repeat(unit, n - len(head)): fn(text)), f"{name}: {head!r}")


@pytest.mark.usefixtures("scale")
def test_a_run_of_emoji_is_read_in_linear_time_and_is_one_token_per_emoji() -> None:
    for reading in SQL_READINGS:
        assert_linear(lambda n: (lambda emoji="\U0001f600" * (n // 2): tokenize_sql(emoji, reading)), "tokenize emoji")
    tokens = tokenize_sql("SELECT \U0001f600\U0001f600 FROM t")
    assert [t.raw for t in tokens] == ["SELECT", "\U0001f600", "\U0001f600", "FROM", "t"]


@pytest.mark.usefixtures("scale")
def test_stars_in_a_field_in_every_place_a_request_names_one_on_a_source_with_masks() -> None:
    def requests_of(stars: str) -> list[str]:
        return [
            f"GET /orders/_search?sort={stars}z",
            f"GET /orders/_search?fields={stars}z",
            f"GET /orders/_search?docvalue_fields={stars}z",
            f"GET /orders/_search?stored_fields={stars}z",
            f"GET /orders/_search?_source={stars}z",
            f"GET /orders/_search?q={stars}z:x",
            f"GET /orders/_search?q={stars}z&df={stars}",
            f'POST /orders/_search\n{{"sort":["{stars}z"]}}',
            f'POST /orders/_search\n{{"sort":[{{"{stars}z":"asc"}}]}}',
            f'POST /orders/_search\n{{"fields":["{stars}z"]}}',
            f'POST /orders/_search\n{{"docvalue_fields":["{stars}z"]}}',
            f'POST /orders/_search\n{{"aggs":{{"a":{{"terms":{{"field":"{stars}z"}}}}}}}}',
            f'POST /orders/_search\n{{"aggs":{{"{stars}z":{{"terms":{{"field":"a"}}}}}}}}',
            f'POST /orders/_search\n{{"highlight":{{"fields":{{"{stars}z":{{}}}}}}}}',
            f'POST /orders/_search\n{{"_source":{{"includes":["{stars}z"]}}}}',
            f'POST /orders/_search\n{{"query":{{"multi_match":{{"query":"x","fields":["{stars}z"]}}}}}}',
        ]

    sources = [opts(language=L.ELASTICSEARCH, mask_columns=["email", "*.ssn", "c*c*c*c*c*x"]), opts(language=L.ELASTICSEARCH, drop_columns=["email"])]
    restricted = opts(language=L.ELASTICSEARCH, allowed_objects=["orders"])
    for source in sources:
        for index in range(16):
            def build(n: int, index: int = index, source: Any = source) -> Callable[[], Any]:
                text = requests_of("*" * (n - 60))[index][:n]
                return lambda: (masked_column_error(source, text), read_only_error(L.ELASTICSEARCH, text), objects_error(restricted, text))

            assert_linear(build, f"request {index}")


@pytest.mark.usefixtures("scale")
def test_the_matcher_takes_the_star_runs_a_regular_expression_made_exponential_in_linear_time() -> None:
    text = "a" * N
    assert_linear(lambda n: (lambda: wildcard_match("*a*a*a*a*a*a*a*a*a*b", "a" * n)), "wildcard_match")
    assert wildcard_match("*a*a*a*a*a*a*a*a*a*b", text) is False
    assert wildcard_match("*a*a*a*a*a*a*a*a*a*", text) is True
    patterns = PatternSet(["c*c*c*c*c*c*c*c*x", "email"], True)
    assert_linear(lambda n: (lambda: patterns.matches("c" * n + "z")), "PatternSet")
    assert_linear(lambda n: (lambda: is_object_allowed("a" * n, ["*a*a*a*a*a*a*b"], L.SQL)), "is_object_allowed sql")
    assert_linear(lambda n: (lambda: is_object_allowed("a" * n, ["*a*a*a*a*a*a*b"], L.REDIS)), "is_object_allowed redis")


@pytest.mark.usefixtures("scale")
def test_dotted_runs_in_mongo_elasticsearch_and_scripts_on_sources_with_masks_and_drops() -> None:
    masks = [opts(language=L.JSON, mask_columns=["email", "*.ssn"]), opts(language=L.SHELL, drop_columns=["email", "x.*.y"])]

    def mongo_texts(dotted: str) -> list[str]:
        return [
            f"db.orders.distinct('{dotted}a')",
            f"db.orders.aggregate([{{$project: {{x: '${dotted}a'}}}}])",
            f"db.orders.aggregate([{{$group: {{_id: null, '{dotted}a': {{$sum: 1}}}}}}])",
            f"db.orders.find({{}}).sort({{'{dotted}a': 1}})",
            f"db.orders.aggregate([{{$lookup: {{from: 'c', localField: '{dotted}a', foreignField: 'x', as: 'y'}}}}])",
        ]

    for source in masks:
        for index in range(5):
            assert_linear(lambda n, index=index, source=source: (lambda text=mongo_texts(repeat("a.", n - 80))[index]: masked_column_error(source, text)), f"mongo {index}")
    es = opts(language=L.ELASTICSEARCH, mask_columns=["email", "*.ssn"])

    def es_texts(dotted: str) -> list[str]:
        return [
            f"GET /orders/_search?sort={dotted}a",
            f"GET /orders/_search?q={dotted}a:x",
            f'POST /orders/_search\n{{"fields":["{dotted}a"]}}',
            f'POST /orders/_search\n{{"script_fields":{{"x":{{"script":"doc[\'{dotted}a\']"}}}}}}',
            f'POST /orders/_search\n{{"query":{{"script":{{"script":{{"source":"{dotted}a"}}}}}}}}',
        ]

    for index in range(5):
        assert_linear(lambda n, index=index: (lambda text=es_texts(repeat("a.", n - 80))[index]: masked_column_error(es, text)), f"es {index}")


@pytest.mark.usefixtures("scale")
def test_mongo_elasticsearch_and_redis_on_hostile_bodies() -> None:
    def documents(n: int) -> list[tuple[str, str, DataExplorerLanguage]]:
        return [
            ("mongo deep arrays", "db.u.aggregate(" + "[" * (n - 20), L.JSON),
            ("mongo many stages", "db.u.aggregate([" + repeat('{$project: {a: "$email"}},', n - 20) + "])", L.JSON),
            ("mongo many keys", "db.u.aggregate([{$group: {" + repeat("a: 1, ", n - 20) + "}}])", L.JSON),
            ("es deep object", "POST /a/_search\n" + repeat('{"a":', 4 * n // 5) + "1" + "}" * (n // 25), L.ELASTICSEARCH),
            ("es many keys", "POST /a/_search\n{" + repeat('"a":1,', n - 40) + '"b":2}', L.ELASTICSEARCH),
            ("es ndjson", "POST /a/_msearch\n" + repeat("{}\n", n - 20), L.ELASTICSEARCH),
            ("es many parameters", "GET /a/_search?" + repeat("a=b&", n - 20), L.ELASTICSEARCH),
            ("es many sort items", "GET /a/_search?sort=" + repeat("x,", n - 30), L.ELASTICSEARCH),
            ("es encoded path", "GET /" + repeat("%25", n - 30) + "/_search", L.ELASTICSEARCH),
            ("es long index list", "GET /" + repeat("a,", n - 30) + "/_search", L.ELASTICSEARCH),
            ("es many dots in the path", "GET /" + repeat("./", n - 30) + "_search", L.ELASTICSEARCH),
            ("redis many words", "MGET " + repeat("k ", n - 20), L.REDIS),
            ("redis many quotes", "GET " + repeat('"', n - 20), L.REDIS),
            ("redis long pattern", "KEYS " + repeat("*a", n - 20), L.REDIS),
        ]

    for index in range(14):
        def checks(n: int, index: int = index) -> Callable[[], Any]:
            name, text, language = documents(n)[index]
            return lambda: (
                masked_column_error(opts(language=language, mask_columns=["email", "*.ssn"]), text),
                objects_error(opts(language=language, allowed_objects=["a*", "k*"]), text),
                read_only_error(language, text),
                statement_kind(language, text),
            )

        assert_linear(checks, documents(N)[index][0])


class TestNoRegularExpressionIsBuiltFromRequestText:
    def test_the_checks_construct_none_on_every_language_whatever_the_request_holds(self, monkeypatch: pytest.MonkeyPatch) -> None:
        compiled: list[Any] = []
        real = re._compile  # type: ignore[attr-defined]

        def counting(pattern: Any, flags: Any) -> Any:
            compiled.append(pattern)
            return real(pattern, flags)

        sql = ["SELECT * FROM orders WHERE a.b.c = 1", "SELECT [use] FROM orders o JOIN (customers) c ON 1=1", "SELECT '(' FROM t"]
        # Warm the caches the standard library keeps, then count
        with monkeypatch.context() as m:
            m.setattr(re, "_compile", counting)
            for q in sql:
                for o in ({"allowed_objects": ["orders*", "public.*"]}, {"mask_columns": ["email", "*.ssn", "users.ssn"]}, {"drop_columns": ["email*"], "read_only": True}):
                    objects_error(opts(**o), q)
                    masked_column_error(opts(**o), q)
                    read_only_error(L.SQL, q, "mssql")
                    outside_access_error(L.SQL, q)
                    statement_kind(L.SQL, q)
                    write_estimate_query(L.SQL, "DELETE FROM t WHERE " + q[:20])
            for q in ("GET /orders/_search?sort=a*b*c*d:desc&q=x*:y", 'GET /orders/_search\n{"fields":["a*"],"aggs":{"x":{"terms":{"field":"y"}}}}'):
                for o in ({"allowed_objects": ["orders*"]}, {"mask_columns": ["email", "*.ssn"]}):
                    objects_error(opts(language=L.ELASTICSEARCH, **o), q)
                    masked_column_error(opts(language=L.ELASTICSEARCH, **o), q)
            for q in ("db.orders.find({email: 'a'}).sort({'a.b': 1})", "db.orders.aggregate([{$group: {_id: '$a.b.c'}}])"):
                masked_column_error(opts(language=L.SHELL, mask_columns=["email", "a.*"]), q)
                objects_error(opts(language=L.SHELL, allowed_objects=["orders*"]), q)
            objects_error(opts(language=L.REDIS, allowed_objects=["rates:*"]), "KEYS rates:a*b*")
            is_object_allowed("a.b", ["a.*", "b"], L.SQL)
            apply_column_policy(DataExplorerResult(True, "s", L.SQL, "table", 1, ["a", "ssn"], [[1, 2]], 1, False, None), opts(mask_columns=["*.ssn"]))  # type: ignore[arg-type]
        assert compiled == []


class TestADottedMaskPatternWorksForResults:
    @staticmethod
    def result(columns: list[str] | None, rows: list[Any]) -> Any:
        return DataExplorerResult(True, "s", L.SQL, "table", 1, columns, rows, len(rows), False, None)  # type: ignore[arg-type]

    def test_sql_a_dotted_pattern_matches_a_result_column_called_ssn_in_rows_of_lists_and_dicts(self) -> None:
        for pattern in ("ssn", "users.ssn", "*.ssn", "SSN", "users.SSN"):
            array = apply_column_policy(self.result(["id", "ssn"], [[1, "123"]]), opts(mask_columns=[pattern]))
            assert array.rows == [[1, "***"]], pattern
            obj = apply_column_policy(self.result(None, [{"id": 1, "ssn": "123"}]), opts(mask_columns=[pattern]))
            assert obj.rows == [{"id": 1, "ssn": "***"}], pattern
            dropped = apply_column_policy(self.result(["id", "ssn"], [[1, "123"]]), opts(drop_columns=[pattern]))
            assert dropped.columns == ["id"] and dropped.rows == [[1]], pattern

    def test_sql_a_pattern_that_ends_in_a_wildcard_names_no_column_of_a_result_and_masks_nothing(self) -> None:
        assert apply_column_policy(self.result(["id", "ssn"], [[1, "123"]]), opts(mask_columns=["users.*"])).rows == [[1, "123"]]

    def test_sql_a_json_column_is_masked_as_a_document(self) -> None:
        out = apply_column_policy(self.result(["id", "data"], [[1, '{"contact":{"email":"a@b.c","name":"n"}}']]), opts(mask_columns=["contact.email"]))
        assert out.rows == [[1, '{"contact":{"email":"***","name":"n"}}']]

    def test_documents_contact_email_is_masked_by_email_contact_email_star_email_and_contact_star(self) -> None:
        for pattern in ("email", "contact.email", "*.email", "contact.*", "CONTACT.EMAIL"):
            doc = {"name": "n", "contact": {"email": "a@b.c", "phone": "1"}, "other": {"email": "x"}}
            row = apply_column_policy(self.result(None, [doc]), opts(language=L.SHELL, mask_columns=[pattern])).rows[0]
            assert row["contact"]["email"] == "***", pattern
            assert row["name"] == "n"
            if pattern.lower() == "contact.email":
                assert row["contact"]["phone"] == "1" and row["other"]["email"] == "x"
            if pattern == "contact.*":
                assert row["contact"]["phone"] == "***" and row["other"]["email"] == "x"

    def test_documents_a_dotted_pattern_drops_the_nested_key(self) -> None:
        out = apply_column_policy(self.result(None, [{"contact": {"email": "a@b.c", "phone": "1"}}]), opts(language=L.SHELL, drop_columns=["contact.email"]))
        assert out.rows == [{"contact": {"phone": "1"}}]

    def test_elasticsearch_a_flattened_key_of_the_fields_response_is_masked(self) -> None:
        for pattern in ("email", "contact.email", "*.email", "contact.*"):
            out = apply_column_policy(
                self.result(None, [{"fields": {"contact.email": ["a@b.c"], "status": ["paid"]}}]), opts(language=L.ELASTICSEARCH, mask_columns=[pattern])
            )
            assert out.rows == [{"fields": {"contact.email": "***", "status": ["paid"]}}], pattern

    def test_elasticsearch_a_hit_under_source_is_masked_by_a_path_from_the_hit(self) -> None:
        out = apply_column_policy(
            self.result(None, [{"hits": {"hits": [{"_source": {"contact": {"email": "a@b.c"}}}]}}]), opts(language=L.ELASTICSEARCH, mask_columns=["contact.email"])
        )
        assert out.rows[0]["hits"]["hits"][0]["_source"]["contact"]["email"] == "***"


class TestTheDialectDecidesWhichWordsAreStatements:
    def test_use_is_a_mysql_and_sql_server_statement_no_postgresql_one(self) -> None:
        q = "SELECT 1 USE otherdb"
        assert read_only_error(L.SQL, q, "postgres") is None
        assert read_only_error(L.SQL, q, "sqlite") is None
        assert read_only_error(L.SQL, q, "mysql") == "Read-only source: USE is not allowed"
        assert read_only_error(L.SQL, q, "mssql") == "Read-only source: USE is not allowed"
        assert read_only_error(L.SQL, q) == "Read-only source: USE is not allowed"

    def test_a_word_is_a_statement_in_statement_position_only(self) -> None:
        assert read_only_error(L.SQL, "SELECT id, backup FROM orders", "postgres") is None  # an ordinary name on PostgreSQL
        assert read_only_error(L.SQL, "SELECT a FROM orders BACKUP DATABASE x") == "Read-only source: BACKUP is not allowed"
        assert read_only_error(L.SQL, "SELECT a FROM orders WHERE b = 1 KILL 53", "mssql") == "Read-only source: KILL is not allowed"
        assert read_only_error(L.SQL, "SELECT o.lock FROM orders o") is None
        assert read_only_error(L.SQL, "SELECT a FROM orders LOCK TABLES x") == "Read-only source: LOCK is not allowed"

    def test_a_text_read_only_error_accepts_without_a_dialect_is_a_read_for_statement_kind(self) -> None:
        for q in ("SELECT id, archive FROM orders", "SELECT o.status FROM orders o", "SHOW CREATE TABLE orders", "SELECT [use] FROM orders"):
            assert read_only_error(L.SQL, q) is None, q
            assert statement_kind(L.SQL, q) == "read", q


def test_the_schema_filter_keeps_working_on_a_namespace() -> None:
    from qodalis_server_abstractions import DataExplorerSchemaResult, DataExplorerSchemaTable

    schema = DataExplorerSchemaResult("s", [DataExplorerSchemaTable("public.users", "table", [], "public"), DataExplorerSchemaTable("secret.users", "table", [], "secret")])
    assert [t.name for t in filter_schema(schema, opts(allowed_objects=["public.*"])).tables] == ["public.users"]
