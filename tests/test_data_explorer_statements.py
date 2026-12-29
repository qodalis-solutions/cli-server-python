"""The data explorer policy for the workbench: SQL statement splitting, write kinds, confirmation estimates and the
policy decisions (the shared vectors of spec ``2026-12-26-data-explorer-vectors.json``, which every server runs)."""

from __future__ import annotations

from typing import Any

import pytest

from .data_explorer_vector_helpers import load_vectors, same
from qodalis_server_data_explorer.data_explorer_policy import (
    SQL_DBLINK_FUNCTIONS,
    SQL_OUTSIDE_FUNCTIONS_MYSQL,
    SQL_OUTSIDE_FUNCTIONS_POSTGRES,
    SQL_OUTSIDE_FUNCTIONS_SQLITE,
    SQL_QUERY_TEXT_FUNCTIONS_MSSQL,
    SQL_QUERY_TEXT_FUNCTIONS_POSTGRES,
    SQL_QUERY_TEXT_PROCEDURES_MSSQL,
    SQL_SIDE_EFFECT_FUNCTIONS,
    filter_listing,
    filter_schema,
    is_object_allowed,
    masked_column_error,
    mongo_query_collections,
    object_allowed,
    objects_error,
    outside_access_error,
    query_objects,
    query_text_function_error,
    read_only_error,
    split_sql_statements,
    sql_reading_for,
    statement_kind,
    write_estimate_query,
)
from qodalis_server_abstractions import (
    DataExplorerLanguage,
    DataExplorerProviderOptions,
    DataExplorerResult,
    DataExplorerSchemaColumn,
    DataExplorerSchemaResult,
    DataExplorerSchemaTable,
    parse_mongo_query,
)

VECTORS = load_vectors()
L = DataExplorerLanguage


def opts(**extra: Any) -> DataExplorerProviderOptions:
    language = extra.pop("language", L.SQL)
    return DataExplorerProviderOptions(name="t", description="", language=language, **extra)


@pytest.mark.parametrize("vector", VECTORS["sqlStatements"], ids=lambda v: v["name"])
def test_split_sql_statements_vectors(vector: dict[str, Any]) -> None:
    assert split_sql_statements(vector["input"], vector.get("dialect")) == vector["expected"]


@pytest.mark.parametrize("vector", VECTORS["writeKinds"], ids=lambda v: v["name"])
def test_statement_kind_vectors(vector: dict[str, Any]) -> None:
    assert statement_kind(vector["language"], vector["input"], vector.get("dialect")) == vector["expected"]


def _estimate(vector: dict[str, Any]) -> dict[str, str] | None:
    estimate = write_estimate_query(vector["language"], vector["input"], vector.get("dialect"))
    return None if estimate is None else {"object": estimate.object, "countQuery": estimate.count_query}


@pytest.mark.parametrize("vector", VECTORS["confirmationEstimates"], ids=lambda v: v["name"])
def test_write_estimate_query_vectors(vector: dict[str, Any]) -> None:
    assert same(_estimate(vector), vector.get("expected"))


def policy_decision(vector: dict[str, Any]) -> str:
    """The decision of the policy for a vector of ``policyRegressions``, the way the executor takes it for each statement:
    on a read-only source (``options.readOnly``, absent means not read-only) ``read_only_error`` and ``outside_access_error``
    (both with the vector's ``dialect``); on a source with ``allowedObjects``, ``maskColumns`` or ``dropColumns``
    ``query_text_function_error``; then ``objects_error`` and ``masked_column_error``.  Refused when any returns an error."""
    o = vector.get("options") or {}
    language = vector["language"]
    dialect = vector.get("dialect")
    source = opts(
        language=L(language),
        dialect=dialect,
        read_only=bool(o.get("readOnly")),
        allowed_objects=o.get("allowedObjects"),
        mask_columns=o.get("maskColumns"),
        drop_columns=o.get("dropColumns"),
    )
    restricted = bool(o.get("allowedObjects") or o.get("maskColumns") or o.get("dropColumns"))
    if o.get("readOnly") and read_only_error(language, vector["input"], dialect):
        return "refused"
    if o.get("readOnly") and outside_access_error(language, vector["input"], dialect):
        return "refused"
    if restricted and query_text_function_error(language, vector["input"], dialect):
        return "refused"
    if objects_error(source, vector["input"]):
        return "refused"
    if masked_column_error(source, vector["input"]):
        return "refused"
    return "allowed"


@pytest.mark.parametrize("vector", VECTORS["policyRegressions"], ids=lambda v: v["name"][:80])
def test_policy_regressions_vectors(vector: dict[str, Any]) -> None:
    assert policy_decision(vector) == vector["expected"]


def test_sql_reading_for_maps_each_dialect_to_one_reading_and_an_unknown_one_to_the_standard_reading() -> None:
    assert sql_reading_for("postgres").dollar_quotes is True
    assert sql_reading_for("mssql").brackets is True
    assert sql_reading_for("mysql").mysql_comments is True
    assert sql_reading_for("sqlite").brackets is True
    assert sql_reading_for(None) == sql_reading_for("unknown")


def test_the_executor_checks_each_split_statement_on_its_own() -> None:
    parts = split_sql_statements("SELECT 1; DELETE FROM t; SELECT 2")
    assert read_only_error(L.SQL, "SELECT 1; DELETE FROM t; SELECT 2") is not None
    assert [read_only_error(L.SQL, p) is None for p in parts] == [True, False, True]
    assert read_only_error(L.SQL, "SELECT 1; SELECT 2") == "Read-only source: run one statement at a time"


class TestObjectAllowed:
    obj = {"name": "public.users", "namespace": "public", "label": "users", "type": "table"}

    def test_allows_everything_without_patterns(self) -> None:
        assert object_allowed(self.obj, {})
        assert object_allowed(self.obj, {"allowed_objects": []})

    def test_matches_the_name_or_namespace_dot_label(self) -> None:
        assert object_allowed(self.obj, {"allowed_objects": ["public.*"], "language": "sql"})
        assert object_allowed({"name": "users", "namespace": "public", "label": "users", "type": "table"}, {"allowed_objects": ["public.users"], "language": "sql"})
        assert not object_allowed(self.obj, {"allowed_objects": ["orders"], "language": "sql"})


class TestPolicyUnits:
    def test_outside_access_error_names_the_function_the_statement_word_or_the_syntax(self) -> None:
        assert outside_access_error(L.SQL, "SELECT dblink_exec('x', 'y')") == "Read-only source: function dblink_exec is not allowed"
        assert outside_access_error(L.SQL, "SELECT pg_sleep(5)") == "Read-only source: function pg_sleep is not allowed"
        assert outside_access_error(L.SQL, "SELECT 1 SHUTDOWN") == "Read-only source: SHUTDOWN is not allowed"
        assert outside_access_error(L.SQL, "SELECT 1 EXEC xp_cmdshell 'dir'") == "Read-only source: EXEC is not allowed"
        assert outside_access_error(L.SQL, "SELECT xp_cmdshell('dir')") == "Read-only source: xp_cmdshell is not allowed"
        assert outside_access_error(L.SQL, "SELECT * INTO OUTFILE '/tmp/x' FROM t") == "Read-only source: INTO OUTFILE is not allowed"
        assert outside_access_error(L.SQL, "SELECT 1\r-- x\rSELECT 2") == "Read-only source: end lines with \\n or \\r\\n"
        assert "Unicode" in (outside_access_error(L.SQL, 'SELECT U&"pg\\005fsleep"(1)') or "")

    def test_outside_access_error_does_not_judge_the_statement_structure(self) -> None:
        assert outside_access_error(L.SQL, "DELETE FROM t") is None
        assert outside_access_error(L.SQL, "SELECT 1; SELECT 2") is None
        # `execute` is a name on PostgreSQL and MySQL; on SQL Server (and when the dialect is not known) it is a reserved word, a call
        assert outside_access_error(L.SQL, "SELECT copy, call, execute, prepare, do FROM t", "postgres") is None
        assert outside_access_error(L.SQL, "SELECT execute FROM t") == "Read-only source: EXECUTE is not allowed"
        assert outside_access_error(L.REDIS, "FLUSHALL") is None
        assert outside_access_error(L.ELASTICSEARCH, "DELETE /logs") is None

    def test_the_sql_server_words_depend_on_the_dialect(self) -> None:
        for word in ("SHUTDOWN", "KILL 5", "DBCC FREEPROCCACHE", "RECONFIGURE", "BACKUP DATABASE x", "RESTORE DATABASE x", "USE x", "WAITFOR DELAY 1", "CHECKPOINT"):
            q = f"SELECT 1 {word}"
            assert outside_access_error(L.SQL, q), word
            assert outside_access_error(L.SQL, q, "mssql"), word
        assert outside_access_error(L.SQL, "SELECT 1 USE x", "mysql")
        assert outside_access_error(L.SQL, "SELECT 1 KILL 5", "mysql")
        assert outside_access_error(L.SQL, "SELECT 1 SHUTDOWN", "mysql") is None
        assert outside_access_error(L.SQL, "SELECT backup, restore, checkpoint, use FROM t", "postgres") is None
        assert outside_access_error(L.SQL, "SELECT pg_sleep(1)", "postgres")
        assert outside_access_error(L.SQL, "SELECT SLEEP(1)", "mysql")

    def test_query_text_function_error_names_what_it_refused(self) -> None:
        assert query_text_function_error(L.SQL, "SELECT query_to_xml('select 1', true, true, '')") == "This source restricts objects or columns: function query_to_xml is not allowed"
        assert query_text_function_error(L.SQL, "EXEC sp_executesql N'select 1'") == "This source restricts objects or columns: sp_executesql is not allowed"
        assert query_text_function_error(L.SQL, "EXEC ('select 1')") == "This source restricts objects or columns: EXEC of query text is not allowed"
        assert query_text_function_error(L.SQL, "DO $$ BEGIN END $$") == "This source restricts objects or columns: DO is not allowed"
        assert "server-side JavaScript" in (query_text_function_error(L.JSON, 'db.u.find({$where: "1"})') or "")
        assert query_text_function_error(L.REDIS, "EVAL x 0") is None
        assert query_text_function_error(L.SQL, "DELETE FROM secret") is None

    def test_every_name_of_the_lists_is_refused_where_it_should_be(self) -> None:
        for name in [*SQL_OUTSIDE_FUNCTIONS_POSTGRES, *SQL_OUTSIDE_FUNCTIONS_MYSQL, *SQL_OUTSIDE_FUNCTIONS_SQLITE, *SQL_SIDE_EFFECT_FUNCTIONS]:
            for q in (f"SELECT {name}('x')", f"SELECT {name.upper()}\n('x')", f"SELECT {name} /* c */ ('x')", f'SELECT "{name}"(\'x\')', f"SELECT x.{name}('x')"):
                assert read_only_error(L.SQL, q) == f"Read-only source: function {name} is not allowed", q
                assert statement_kind(L.SQL, q) == "other-write", q
        for name in [*SQL_QUERY_TEXT_FUNCTIONS_POSTGRES, *SQL_DBLINK_FUNCTIONS, *SQL_QUERY_TEXT_FUNCTIONS_MSSQL]:
            for q in (f"SELECT {name}('x')", f"SELECT * FROM {name.upper()} /* c */ ('x') t", f'SELECT * FROM pg_catalog . "{name}" (\'x\')'):
                assert name in (query_text_function_error(L.SQL, q) or ""), q
        for name in SQL_QUERY_TEXT_PROCEDURES_MSSQL:
            assert name in (query_text_function_error(L.SQL, f"EXEC {name} N'select 1'") or ""), name

    def test_a_table_column_or_alias_of_the_name_of_a_refused_function_stays_usable(self) -> None:
        o = opts(allowed_objects=["dblink", "prepare", "sleep"], read_only=True)
        for q in ("SELECT * FROM dblink", "SELECT prepare, sleep FROM prepare", "SELECT a AS do, b AS call FROM sleep", "SELECT count(*) FROM dblink"):
            assert read_only_error(L.SQL, q) is None, q
            assert outside_access_error(L.SQL, q) is None, q
            assert query_text_function_error(L.SQL, q) is None, q
            assert objects_error(o, q) is None, q

    def test_the_count_query_of_a_write_is_one_read_around_the_condition_on_lines_of_its_own(self) -> None:
        assert write_estimate_query(L.SQL, "DELETE FROM t WHERE id = 1").count_query == "SELECT COUNT(*) FROM t WHERE (\nid = 1\n)"
        assert write_estimate_query(L.SQL, "DELETE FROM t WHERE id = 1 -- x").count_query == "SELECT COUNT(*) FROM t WHERE (\nid = 1 -- x\n)"
        assert write_estimate_query(L.SQL, "DELETE FROM t").count_query == "SELECT COUNT(*) FROM t"

    def test_a_count_it_returns_passes_every_check_and_is_one_statement_under_every_reading(self) -> None:
        inputs = [
            "DELETE FROM t WHERE id = 1", "DELETE FROM t WHERE id = 1 -- x", "DELETE FROM t WHERE a = 1 /* c */", "UPDATE t SET a = 1 WHERE id IN (SELECT id FROM u WHERE b = 2)",
            "DELETE FROM t WHERE name = 'a;b'", "DELETE FROM t WHERE a = 1 SHUTDOWN", "DELETE FROM t WHERE (a = 1", "DELETE FROM t WHERE a = 1)", "DELETE FROM t WHERE a = 1) OR (1 = 1",
            "DELETE FROM t WHERE pg_sleep(1) IS NULL", "DELETE FROM t WHERE a = 1 KILL 5", "DELETE FROM t WHERE a = '\\' ) ; DROP TABLE u; --'", "DELETE FROM t WHERE a = 1 -- )\n) OR (1=1",
        ]
        for text in inputs:
            for dialect in ("postgres", "mssql", "mysql", "sqlite", None):
                estimate = write_estimate_query(L.SQL, text, dialect)
                if estimate is None:
                    continue
                q = estimate.count_query
                assert read_only_error(L.SQL, q) is None, (dialect, text)
                assert outside_access_error(L.SQL, q, dialect) is None
                assert query_text_function_error(L.SQL, q, dialect) is None
                assert statement_kind(L.SQL, q) == "read"
                for d in ("postgres", "mssql", "mysql", "sqlite", None):
                    assert len(split_sql_statements(q, d)) == 1, (dialect, d, text)

    def test_a_text_read_only_error_accepts_is_a_read_for_statement_kind(self) -> None:
        inputs: set[str] = set()
        for section in ("policyRegressions", "writeKinds", "confirmationEstimates"):
            inputs.update(v["input"] for v in VECTORS[section] if v.get("language") == "sql")
        inputs.update(v["input"] for v in VECTORS["sqlStatements"])
        accepted = 0
        for text in sorted(inputs):
            if read_only_error(L.SQL, text) is not None:
                continue
            accepted += 1
            assert statement_kind(L.SQL, text) == "read", text
            assert outside_access_error(L.SQL, text) is None, text
        assert accepted > 50

    def test_a_block_or_routine_in_one_piece_is_as_severe_as_the_worst_thing_in_it(self) -> None:
        piece = "IF 1=0 BEGIN SELECT 1; DELETE FROM b; END"
        for dialect in ("mssql", None):
            assert split_sql_statements(piece, dialect) == [piece]
        assert statement_kind(L.SQL, piece) == "delete"
        assert statement_kind(L.SQL, "IF 1=0 BEGIN SELECT 1; DELETE FROM b; DROP TABLE c; END") == "ddl"
        routine = "CREATE FUNCTION f() RETURNS int LANGUAGE sql AS 'select 1'; DELETE FROM audit"
        assert split_sql_statements(routine, "postgres") == [routine]
        assert statement_kind(L.SQL, routine) == "ddl"
        assert statement_kind(L.SQL, "IF 1=1 BEGIN SELECT 'DELETE FROM a' /* DROP TABLE b */; END") == "read"
        assert statement_kind(L.SQL, "SELECT 1; SELECT 2") == "read"

    def test_the_objects_of_a_write_include_its_target(self) -> None:
        o = opts(allowed_objects=["orders"])
        assert "secret" in query_objects(L.SQL, "DELETE TOP (10) secret")
        assert {"orders", "secret"} <= set(query_objects(L.SQL, "TRUNCATE TABLE orders, secret"))
        assert {"orders", "secret"} <= set(query_objects(L.SQL, "ALTER TABLE orders RENAME TO secret"))
        assert "secret" in query_objects(L.SQL, "GRANT SELECT ON secret TO x")
        assert query_objects(L.SQL, "DROP INDEX i") is None
        assert query_objects(L.SQL, "PRAGMA table_info(secret)") is None
        assert objects_error(o, "DROP INDEX i") == "This source only accepts queries that name the objects they read"
        assert objects_error(o, "DELETE secret WHERE 1=1") == "'secret' is not available on this source"

    def test_mongo_a_masked_field_read_under_another_name_is_refused(self) -> None:
        masked = opts(language=L.JSON, mask_columns=["email"])
        message = "Masked column 'email' can only be selected by its own name"
        assert masked_column_error(masked, "db.u.aggregate([{$project: {e: '$email'}}])") == message
        assert masked_column_error(masked, "db.u.distinct('email')") == message
        assert masked_column_error(masked, "db.u.aggregate([{$project: {e: '$user.email.address'}}])") == message
        assert "$$ROOT" in (masked_column_error(masked, "db.u.aggregate([{$group: {_id: null, d: {$push: '$$ROOT'}}}])") or "")
        assert "$replaceRoot" in (masked_column_error(masked, 'db.u.aggregate([{$replaceRoot: {newRoot: "$a"}}])') or "")
        assert "cannot be read" in (masked_column_error(masked, "db.u.find(") or "")
        assert masked_column_error(masked, "db.u.find({email: 'a'}, {email: 1})") is None
        assert masked_column_error(opts(language=L.JSON, allowed_objects=["u"]), "db.u.aggregate([{$project: {e: '$email'}}])") is None

    def test_elasticsearch_masks(self) -> None:
        es = opts(language=L.ELASTICSEARCH, mask_columns=["email"])
        message = "Masked column 'email' can only be selected by its own name"
        assert masked_column_error(es, 'GET /u/_search\n{"aggs":{"x":{"terms":{"field":"email"}}}}') == message
        assert masked_column_error(es, 'GET /u/_search\n{"sort":[{"email":"asc"}]}') == message
        assert masked_column_error(es, 'GET /u/_search\n{"script_fields":{"x":{"script":"1"}}}') == "This source masks columns: script_fields is not allowed"
        assert masked_column_error(es, 'GET /_sql?format=txt\n{"query":"select 1"}') == "This source masks columns: _sql is not allowed"
        assert masked_column_error(es, 'GET /u/_search\n{"query":') == "This source masks columns: a body that is not JSON is not allowed"
        assert masked_column_error(es, 'GET /u/_search\n{"query":{"term":{"email":"x"}}}') is None
        assert masked_column_error(es, 'GET /u/_search\n{"aggs":{"x":{"terms":{"field":"status"}}}}') is None

    def test_elasticsearch_the_index_part_is_decoded_up_to_3_times_and_split_at_the_comma(self) -> None:
        es = opts(language=L.ELASTICSEARCH, allowed_objects=["orders*"])
        assert query_objects(L.ELASTICSEARCH, "GET /orders%2Csecret/_search") == ["orders", "secret"]
        assert query_objects(L.ELASTICSEARCH, "GET /orders%252Csecret/_search") == ["orders", "secret"]
        assert query_objects(L.ELASTICSEARCH, "GET /orders%25252Csecret/_search") == ["orders", "secret"]
        assert query_objects(L.ELASTICSEARCH, "GET /orders%2525252Csecret/_search") is None
        assert query_objects(L.ELASTICSEARCH, "GET /orders%2F..%2Fsecret/_search") is None
        assert objects_error(es, "GET /orders%2Csecret/_search") == "'secret' is not available on this source"
        assert objects_error(es, "GET /orders*/_search") is None
        assert objects_error(es, "GET /_all/_search") == "This source only accepts queries that name the objects they read"
        assert "is not allowed" in (read_only_error(L.ELASTICSEARCH, "POST /logs/%5Fdoc/_search") or "")

    def test_names_match_case_sensitively_outside_sql_and_case_insensitively_in_sql(self) -> None:
        assert not is_object_allowed("ORDERS", ["orders"], L.JSON)
        assert is_object_allowed("ORDERS", ["orders"], L.SQL)
        assert is_object_allowed("ORDERS", ["orders"])
        assert not is_object_allowed("RATES:x", ["rates:*"], L.REDIS)

    def test_redis_a_pattern_with_a_bracket_or_a_backslash_and_the_commands_that_name_no_key_are_refused(self) -> None:
        redis = opts(language=L.REDIS, allowed_objects=["rates:*"])
        for q in ("KEYS rates:*[:x", "KEYS rates:\\*", "SCAN 0 MATCH rates:*[a", "FLUSHDB", "FLUSHALL", "RANDOMKEY", 'EVAL "x" 0'):
            assert objects_error(redis, q) == "This source only accepts queries that name the objects they read", q
        assert objects_error(redis, "KEYS rates:*") is None

    def test_mongo_query_collections_walks_the_parsed_pipeline(self) -> None:
        parsed = parse_mongo_query("db.a.aggregate([{$lookup: {from: 'b', pipeline: [{$unionWith: 'c'}]}}, {$out: 'd'}])")
        assert mongo_query_collections(parsed) == ["a", "b", "c", "d"]
        assert mongo_query_collections(parse_mongo_query("show collections")) == []
        assert "error" in mongo_query_collections(parse_mongo_query("db.a.aggregate([{$lookup: {from: 1}}])"))

    def test_the_schema_drops_a_column_by_table_dot_column_and_by_the_last_part(self) -> None:
        schema = DataExplorerSchemaResult(
            source="s",
            tables=[
                DataExplorerSchemaTable("public.users", "table", [DataExplorerSchemaColumn("id", "int"), DataExplorerSchemaColumn("ssn", "text")]),
                DataExplorerSchemaTable("public.orders", "table", [DataExplorerSchemaColumn("id", "int"), DataExplorerSchemaColumn("ssn", "text")]),
            ],
        )
        one = filter_schema(schema, opts(drop_columns=["users.ssn"]))
        assert [[c.name for c in t.columns] for t in one.tables] == [["id"], ["id", "ssn"]]
        anyone = filter_schema(schema, opts(drop_columns=["*.ssn"]))
        assert [[c.name for c in t.columns] for t in anyone.tables] == [["id"], ["id"]]

    def test_show_collections_lists_only_the_allowed_collections(self) -> None:
        result = DataExplorerResult(True, "m", L.JSON, "table", 1, None, [{"name": "orders"}, {"name": "secret"}], 2, False, None)  # type: ignore[arg-type]
        out = filter_listing(result, opts(language=L.JSON, allowed_objects=["orders"]), " show  collections ")
        assert out.rows == [{"name": "orders"}] and out.row_count == 1


def test_the_readme_and_the_policy_facade_state_what_the_checks_cannot_stop_in_the_same_words() -> None:
    """The README section and the facade docstring say the same (the markup differs: ``x`` against `x`)."""
    import re
    from pathlib import Path

    from qodalis_server_data_explorer import data_explorer_policy

    def words(text: str) -> str:
        return re.sub(r"\s+", " ", text.replace("`", "")).strip()

    doc = data_explorer_policy.__doc__ or ""
    stated = doc[doc.index("What these checks cannot stop"):].split("\n", 1)[1]
    readme = (Path(data_explorer_policy.__file__).parent.parent / "README.md").read_text(encoding="utf-8")
    start = readme.index("### What these checks cannot stop")
    section = readme[start:readme.index("\n## ", start)].split("\n", 1)[1]
    assert words(section) == words(stated)
    assert "db_datareader" in section and "How the SQL checks read a text" in section
