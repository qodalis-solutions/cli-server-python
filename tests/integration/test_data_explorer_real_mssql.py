"""The data explorer against a real SQL Server, through the routes.  Runs only when ``DX_IT_MSSQL`` holds a connection URI
(for example ``mssql://sa:<password>@127.0.0.1:11433/it_py_mssql``; SQL Server or Azure SQL Edge in a container, the database
must exist).  It creates its own tables, all named ``it_py5_...`` (a bigint ``big`` above 2^53, a decimal ``balance``, a foreign
key, an index on ``status``, a name with a space, a binary column) and drops them at the end.  A port of the Node reference's
``data-explorer-real-mssql.test.ts``, case for case: the first test file that meets a real SQL Server, and what it found wrong in
the provider is fixed in the provider."""

from __future__ import annotations

import json
import os
import time
from typing import Any, Iterator
from urllib.parse import unquote, urlparse

import pymssql
import pytest

from qodalis_cli_data_explorer_mssql import MssqlDataExplorerProvider
from qodalis_cli_server_abstractions import DataExplorerLanguage

from .dx_real_helpers import (
    RealServer,
    execute_confirming,
    first_set,
    includes,
    matches,
    real_server,
    rid,
    start_server_with,
    text_of,
    wait_until,
)

URL = os.environ.get("DX_IT_MSSQL")
pytestmark = pytest.mark.skipif(not URL, reason="DX_IT_MSSQL is not set")

RESTRICTED = {
    "allowed_objects": ["it_py5_customers", "dbo.it_py5_customers", "it_py5_items", "dbo.it_py5_items"],
    "mask_columns": ["email"],
    "drop_columns": ["balance"],
}

DROP_ALL = (
    "DROP TABLE IF EXISTS it_py5_big; DROP TABLE IF EXISTS it_py5_items; DROP TABLE IF EXISTS [it_py5_order items]; "
    "DROP TABLE IF EXISTS it_py5_orders; DROP TABLE IF EXISTS it_py5_customers; DROP TABLE IF EXISTS it_py5_created"
)


def ado_of(uri: str, user: str | None = None, password: str | None = None) -> str:
    """The provider takes an ADO connection string; the test takes a URI (``mssql://user:password@host:port/database``)."""
    url = urlparse(uri)
    name = user if user is not None else unquote(url.username or "")
    secret = password if password is not None else unquote(url.password or "")
    return f"Server={url.hostname},{url.port or 1433};Database={url.path[1:]};User Id={name};Password={secret};Encrypt=false;TrustServerCertificate=true;"


def sql(text: str) -> list[dict[str, Any]]:
    """Runs SQL on the database directly (setup, read-back and inspection; never through the explorer)."""
    url = urlparse(URL or "")
    conn = pymssql.connect(
        server=url.hostname, port=url.port or 1433, user=unquote(url.username or ""), password=unquote(url.password or ""),
        database=url.path[1:], autocommit=True, login_timeout=15,
    )
    try:
        cursor = conn.cursor(as_dict=True)
        cursor.execute(text)
        return [dict(r) for r in cursor.fetchall()] if cursor.description else []
    finally:
        conn.close()


def count(table: str, where: str = "1=1") -> int:
    return int(sql(f"SELECT COUNT(*) AS n FROM {table} WHERE {where}")[0]["n"])


@pytest.fixture(scope="module")
def s(tmp_path_factory: pytest.TempPathFactory) -> Iterator[RealServer]:
    sql(DROP_ALL)
    sql("CREATE TABLE it_py5_customers (id int IDENTITY(1,1) PRIMARY KEY, name nvarchar(40), email varchar(60), balance decimal(18,2), big bigint, created_at datetime2)")
    sql(
        """WITH n AS (SELECT 1 AS i UNION ALL SELECT i + 1 FROM n WHERE i < 200)
            INSERT INTO it_py5_customers (name, email, balance, big, created_at)
            SELECT 'Customer ' + CAST(i AS varchar(10)), 'c' + CAST(i AS varchar(10)) + '@example.com', 13.37 + i - 1, 9007199254740993 + i, '2026-01-02T03:04:05' FROM n OPTION (MAXRECURSION 0)"""
    )
    sql("CREATE TABLE it_py5_orders (id int IDENTITY(1,1) PRIMARY KEY, customer_id int NOT NULL REFERENCES it_py5_customers (id), status varchar(20), total decimal(10,2), meta nvarchar(200))")
    sql("CREATE INDEX it_py5_orders_status_idx ON it_py5_orders (status)")
    sql(
        "INSERT INTO it_py5_orders (customer_id, status, total, meta) SELECT id, CASE WHEN id % 2 = 0 THEN 'paid' ELSE 'open' END, id * 1.5, "
        "'{\"n\":' + CAST(id AS varchar(10)) + '}' FROM it_py5_customers"
    )
    sql("CREATE TABLE [it_py5_order items] (id int PRIMARY KEY, order_id int, sku varchar(20), payload varbinary(16))")
    sql("INSERT INTO [it_py5_order items] VALUES (1, 1, 'sku-1', 0xDEADBEEF), (2, 1, 'sku-2', NULL)")
    sql("CREATE TABLE it_py5_items (id int IDENTITY(1,1) PRIMARY KEY, label varchar(40), qty int)")
    sql("INSERT INTO it_py5_items (label, qty) VALUES ('row 1', 1), ('row 2', 2), ('row 3', 3), ('row 4', 4), ('row 5', 5)")
    sql("CREATE TABLE it_py5_big (id int PRIMARY KEY, label varchar(40))")
    sql("WITH n AS (SELECT 1 AS i UNION ALL SELECT i + 1 FROM n WHERE i < 3500) INSERT INTO it_py5_big SELECT i, 'big ' + CAST(i AS varchar(10)) FROM n OPTION (MAXRECURSION 0)")
    try:
        yield from real_server(
            DataExplorerLanguage.SQL, lambda: MssqlDataExplorerProvider(ado_of(URL or "")), RESTRICTED,
            data_dir=str(tmp_path_factory.mktemp("dx-ms")), dialect="mssql",
        )
    finally:
        sql(DROP_ALL)


def run(s: RealServer, source: str, query: str, **extra: Any) -> Any:
    """Runs a request.  A write is asked to be confirmed: the answer's token is sent back with the same request, as a client does
    (``ask=True`` stops at the question)."""
    return execute_confirming(s, {"source": source, "query": query, **extra})


class TestSourcesAndObjects:
    def test_declares_a_relational_source_with_its_capabilities(self, s: RealServer) -> None:
        res = s.get("/sources").json()
        ro = next(x for x in res if x["name"] == "ro")
        assert includes(ro, {"kind": "relational", "terms": {"object": "table", "field": "column"}, "readOnly": True, "maxRows": 1000})
        assert includes(ro["capabilities"], {
            "objects": True, "describe": True, "browse": "page", "browseSort": True, "count": True, "explain": True,
            "cancel": "database", "parameters": True, "multipleResults": True,
        })
        assert next(x for x in res if x["name"] == "rw")["readOnly"] is False

    def test_lists_objects_with_the_schema_as_namespace_pages_them_and_searches_by_q(self, s: RealServer) -> None:
        all_ = s.get("/objects?source=ro&q=it_py5_&size=100").json()
        assert sorted(o["name"] for o in all_["items"]) == ["it_py5_big", "it_py5_customers", "it_py5_items", "it_py5_order items", "it_py5_orders"]
        assert all(o["namespace"] == "dbo" and o["type"] == "table" for o in all_["items"])
        p1 = s.get("/objects?source=ro&q=it_py5_&size=2&page=1").json()
        p2 = s.get("/objects?source=ro&q=it_py5_&size=2&page=2").json()
        assert len(p1["items"]) == 2
        assert p2["items"][0]["name"] != p1["items"][0]["name"]
        assert p1["total"] == 5
        search = s.get("/objects?source=ro&q=order").json()
        assert sorted(o["name"] for o in search["items"]) == ["it_py5_order items", "it_py5_orders"]

    def test_describes_a_table_columns_keys_indexes_foreign_keys_properties_a_sample(self, s: RealServer) -> None:
        res = s.get("/objects/describe?source=ro&object=it_py5_orders").json()
        by_name = {f["name"]: f for f in res["fields"]}
        assert includes(by_name["id"], {"nullable": False, "key": "primary"})
        assert includes(by_name["customer_id"], {"key": "foreign", "nullable": False})
        assert len(res["references"]) == 1
        assert includes(res["references"][0], {"fields": ["customer_id"], "referencedFields": ["id"]})
        assert any(i["primary"] and ",".join(i["fields"]) == "id" for i in res["indexes"])
        assert any(i["name"] == "it_py5_orders_status_idx" and ",".join(i["fields"]) == "status" and not i["unique"] for i in res["indexes"])
        assert len(res["properties"]) > 0
        assert len(res["sample"]["rows"]) > 0

    def test_describes_a_table_whose_name_has_a_space(self, s: RealServer) -> None:
        from urllib.parse import quote

        res = s.get("/objects/describe?source=ro&object=" + quote("it_py5_order items")).json()
        assert [f["name"] for f in res["fields"]] == ["id", "order_id", "sku", "payload"]
        assert matches("varbinary", next(f for f in res["fields"] if f["name"] == "payload")["type"])

    def test_answers_404_unknown_object_for_an_object_that_does_not_exist_or_is_not_a_plain_name(self, s: RealServer) -> None:
        from urllib.parse import quote

        for name in ["nope", "dbo.nope", "it_py5_items]; DROP TABLE it_py5_items; --"]:
            res = s.get("/objects/describe?source=ro&object=" + quote(name))
            assert res.status_code == 404, name
            assert res.json()["errorCode"] == "unknown_object"
        assert count("it_py5_items") == 5


class TestBrowseAndCount:
    def test_pages_and_counts(self, s: RealServer) -> None:
        p1 = s.post("/objects/browse", {"source": "ro", "object": "it_py5_customers", "page": 1, "size": 10}).json()
        assert includes(p1, {"success": True, "page": 1, "size": 10, "rowCount": 10, "total": 200})
        assert p1["columns"] == ["id", "name", "email", "balance", "big", "created_at"]
        p2 = s.post("/objects/browse", {"source": "ro", "object": "it_py5_customers", "page": 2, "size": 100}).json()
        assert p2["rowCount"] == 100
        assert p2["rows"][0][0] == 101
        count_ = s.post("/objects/count", {"source": "ro", "object": "it_py5_customers"}).json()
        assert includes(count_, {"object": "it_py5_customers", "count": 200, "estimated": False})

    def test_browses_a_decimal_and_a_bigint_column_exactly(self, s: RealServer) -> None:
        res = s.post("/objects/browse", {"source": "ro", "object": "it_py5_customers", "size": 2, "sort": {"field": "id"}}).json()
        row = res["rows"][0]
        assert row[res["columns"].index("big")] == "9007199254740994"
        assert row[res["columns"].index("balance")] == "13.37"
        assert matches(r"decimal\(18,\s*2\)", res["columnTypes"][res["columns"].index("balance")])

    def test_sorts_ascending_and_descending_on_a_described_field_only(self, s: RealServer) -> None:
        asc = s.post("/objects/browse", {"source": "ro", "object": "it_py5_customers", "size": 3, "sort": {"field": "id"}}).json()
        desc = s.post("/objects/browse", {"source": "ro", "object": "it_py5_customers", "size": 3, "sort": {"field": "id", "descending": True}}).json()
        assert [r[0] for r in asc["rows"]] == [1, 2, 3]
        assert [r[0] for r in desc["rows"]] == [200, 199, 198]
        by_decimal = s.post("/objects/browse", {"source": "ro", "object": "it_py5_customers", "size": 2, "sort": {"field": "balance", "descending": True}}).json()
        assert [r[0] for r in by_decimal["rows"]] == [200, 199]
        bad = s.post("/objects/browse", {"source": "ro", "object": "it_py5_customers", "sort": {"field": "id]; DROP TABLE it_py5_items"}}).json()
        assert bad["success"] is False
        assert count("it_py5_items") == 5

    def test_returns_only_the_fields_the_source_does_not_drop(self, s: RealServer) -> None:
        from urllib.parse import quote

        res = s.post("/objects/browse", {"source": "restricted", "object": "it_py5_customers", "size": 2}).json()
        assert res["columns"] == ["id", "name", "email", "big", "created_at"]
        assert len(res["rows"][0]) == 5
        described = s.get("/objects/describe?source=restricted&object=" + quote("it_py5_customers")).json()
        assert "balance" not in [f["name"] for f in described["fields"]]
        executed = first_set(run(s, "restricted", "SELECT TOP 1 id, balance FROM it_py5_customers ORDER BY id"))
        assert executed["columns"] == ["id"]
        assert executed["rows"] == [[1]]

    def test_browses_a_name_with_a_space_and_a_binary_column(self, s: RealServer) -> None:
        items = s.post("/objects/browse", {"source": "ro", "object": "it_py5_order items", "size": 5}).json()
        assert "payload" in items["columns"]
        assert items["rows"][0][items["columns"].index("payload")] == {"$binary": "3q2+7w==", "size": 4}
        assert items["rows"][1][items["columns"].index("payload")] is None

    def test_answers_unknown_object_for_an_object_that_is_not_listed(self, s: RealServer) -> None:
        res = s.post("/objects/browse", {"source": "ro", "object": "dbo.nope", "size": 3})
        assert res.status_code == 404
        assert res.json()["errorCode"] == "unknown_object"


class TestExecute:
    def test_runs_a_read_and_names_the_column_types(self, s: RealServer) -> None:
        item = first_set(run(s, "ro", "SELECT TOP 2 id, name, balance, big, created_at FROM it_py5_customers ORDER BY id"))
        assert item["columns"] == ["id", "name", "balance", "big", "created_at"]
        assert item["columnTypes"][0] == "int"
        assert matches(r"nvarchar\(40\)", item["columnTypes"][1])
        assert matches(r"decimal\(18,\s*2\)", item["columnTypes"][2])
        assert item["columnTypes"][3] == "bigint"
        assert matches("datetime2", item["columnTypes"][4])
        assert item["rowCount"] == 2
        assert item["rows"][0][3] == "9007199254740994"
        assert item["rows"][0][2] == "13.37"
        assert matches(r"^2026-01-02T03:04:05(\.\d{3,7})?Z$", item["rows"][0][4])

    def test_carries_values_json_cannot_64_bit_integers_decimals_binary_dates_null(self, s: RealServer) -> None:
        mixed = first_set(run(
            s, "ro",
            "SELECT CAST(9007199254740993 AS bigint) AS a, CAST('1234567890123.45' AS decimal(15,2)) AS b, 0xDEADBEEF AS c, NULL AS e, CAST(42 AS int) AS f, "
            "CAST('2026-01-02' AS date) AS g, CAST(1.5 AS float) AS h, CAST('2026-01-02T03:04:05' AS datetime2) AS j, CAST(1234.5678 AS money) AS m, "
            "CAST(0 AS bit) AS bt, CAST('4F1B2D3C-0000-0000-0000-000000000001' AS uniqueidentifier) AS u",
        ))
        assert not mixed.get("error")
        assert mixed["rows"][0][:6] == ["9007199254740993", "1234567890123.45", {"$binary": "3q2+7w==", "size": 4}, None, 42, "2026-01-02"]
        assert mixed["rows"][0][6] == 1.5
        assert matches(r"^2026-01-02T03:04:05(\.\d+)?Z$", mixed["rows"][0][7])
        assert mixed["rows"][0][8] == "1234.5678"
        assert mixed["rows"][0][9] is False
        assert str(mixed["rows"][0][10]).lower() == "4f1b2d3c-0000-0000-0000-000000000001"

    def test_a_wide_decimal_stays_exact_or_says_so_and_a_cast_gives_the_exact_text(self, s: RealServer) -> None:
        wide = run(s, "ro", "SELECT CAST('12345678901234567890.123456789' AS decimal(38,9)) AS w, CAST(CAST('12345678901234567890.123456789' AS decimal(38,9)) AS varchar(64)) AS exact")
        item = first_set(wide)
        assert item["rows"][0][1] == "12345678901234567890.123456789"
        # the Python driver reads a decimal exactly (no notice of lost digits); the Node driver reads it as a number and says so
        assert item["rows"][0][0] == "12345678901234567890.123456789" or matches(r"decimal\(38,\s*9\) may have lost digits", " ".join(wide.get("messages") or []))

    def test_keeps_two_columns_with_the_same_name(self, s: RealServer) -> None:
        item = first_set(run(s, "ro", "SELECT TOP 2 c.id, o.id FROM it_py5_customers c JOIN it_py5_orders o ON o.customer_id = c.id ORDER BY o.id"))
        assert item["columns"] == ["id", "id"]
        assert isinstance(item["rows"][0], list)
        assert len(item["rows"][0]) == 2

    def test_binds_named_parameters_a_bigint_and_a_decimal_exactly(self, s: RealServer) -> None:
        res = run(s, "ro", "SELECT id, name FROM it_py5_customers WHERE id = @id OR name = @name ORDER BY id", parameters={"id": 2, "name": "Customer 5"})
        assert first_set(res)["rows"] == [[2, "Customer 2"], [5, "Customer 5"]]
        big = run(s, "ro", "SELECT id FROM it_py5_customers WHERE big = @big", parameters={"big": "9007199254740994"}, parameterTypes={"big": "integer"})
        assert first_set(big)["rows"] == [[1]]
        dec = run(s, "ro", "SELECT id FROM it_py5_customers WHERE balance = @b", parameters={"b": "14.37"}, parameterTypes={"b": "decimal"})
        assert first_set(dec)["rows"] == [[2]]

    def test_binds_a_string_with_quotes_and_brackets_and_a_number_as_data(self, s: RealServer) -> None:
        text = "it's a ] back\\slash '; DROP TABLE it_py5_items;--"
        res = run(s, "ro", "SELECT @s AS s, @n AS n", parameters={"s": text, "n": 5})
        assert first_set(res)["rows"] == [[text, 5]]
        assert count("it_py5_items") == 5

    def test_binds_a_percent_sign_in_the_query_and_in_a_value(self, s: RealServer) -> None:
        res = run(s, "ro", "SELECT name FROM it_py5_customers WHERE name LIKE 'Customer 1%' AND name = @n", parameters={"n": "Customer 10"})
        assert first_set(res)["rows"] == [["Customer 10"]]

    def test_returns_every_recordset_of_a_batch_as_its_own_set(self, s: RealServer) -> None:
        res = run(s, "ro", "SELECT 1 AS a; SELECT 2 AS b, 3 AS c")
        assert len(res["results"]) == 2
        assert includes(res["results"][1], {"columns": ["b", "c"], "rows": [[2, 3]]})

    def test_returns_the_sets_that_completed_and_rolls_everything_back_when_a_statement_in_the_middle_fails(self, s: RealServer) -> None:
        before = count("it_py5_items")
        res = run(s, "rw", "INSERT INTO it_py5_items (label, qty) VALUES ('batch', 1); SELECT 1 AS ok; SELECT CAST('x' AS int); INSERT INTO it_py5_items (label, qty) VALUES ('batch2', 2)")
        assert res["success"] is False
        assert matches("(?i)convert|conversion", res["error"])
        assert len(res["results"]) == 4
        assert matches("(?i)not run", res["results"][3]["error"])
        assert includes(res["results"][1], {"columns": ["ok"], "rows": [[1]]})
        assert count("it_py5_items") == before

    def test_stops_reading_at_max_rows_and_the_statement_after_a_capped_select_still_runs(self, s: RealServer) -> None:
        started = time.monotonic()
        res = run(s, "ro", "SELECT a.id, b.id AS b, c.id AS c FROM it_py5_customers a, it_py5_customers b, it_py5_customers c")
        item = first_set(res)
        assert item["rowCount"] == 1000
        assert item["truncated"] is True
        assert time.monotonic() - started < 8
        batch = run(s, "ro", "SELECT a.id FROM it_py5_customers a, it_py5_customers b, it_py5_customers c; SELECT 7 AS later")
        assert len(batch["results"]) == 2
        assert includes(batch["results"][0], {"rowCount": 1000, "truncated": True})
        assert includes(batch["results"][1], {"columns": ["later"], "rows": [[7]]})

    def test_refuses_a_wait_on_a_read_only_source(self, s: RealServer) -> None:
        assert run(s, "ro", "WAITFOR DELAY '00:00:01'")["success"] is False


class TestReadOnly:
    def test_refuses_every_way_to_write_or_end_the_transaction_that_the_text_checks_know_and_leaves_the_data_alone(self, s: RealServer) -> None:
        before = sql("SELECT COUNT(*) AS n, SUM(qty) AS q FROM it_py5_items")
        for query in [
            "INSERT INTO it_py5_items (label, qty) VALUES ('x', 1)",
            "UPDATE it_py5_items SET qty = 0",
            "DELETE FROM it_py5_items",
            "DROP TABLE it_py5_items",
            "TRUNCATE TABLE it_py5_items",
            "SELECT 1 x COMMIT",
            "SELECT 1 ilike DROP TABLE it_py5_items",
            "SELECT 1 DELETE ..it_py5_items",
            "SELECT 1 EXEC sp_who",
            "SELECT 1 SHUTDOWN",
            "SELECT 1eDROP TABLE it_py5_items",
            "SELECT 1 Aſ DROP TABLE it_py5_items",
            "SELECT * INTO it_py5_created FROM it_py5_items",
            "SELECT 1 FROM it_py5_items SET NOCOUNT ON",
        ]:
            assert includes(run(s, "ro", query), {"success": False, "errorCode": "read_only"}), query
        assert sql("SELECT COUNT(*) AS n, SUM(qty) AS q FROM it_py5_items") == before
        assert sql("SELECT OBJECT_ID('it_py5_created') AS id") == [{"id": None}]

    def test_rolls_the_read_only_transaction_back_a_select_that_the_checks_pass_cannot_leave_a_change(self, s: RealServer) -> None:
        before = count("it_py5_items")
        res = run(s, "ro", "SELECT COUNT(*) AS n FROM it_py5_items")
        assert first_set(res)["rows"] == [[before]]

    def test_runs_the_reads_the_grammar_allows_offset_fetch_case_merge_hints_bracketed_reserved_words(self, s: RealServer) -> None:
        for query in [
            "SELECT id FROM it_py5_items ORDER BY id OFFSET 1 ROWS FETCH NEXT 2 ROWS ONLY",
            "SELECT CASE WHEN qty > 2 THEN 1 ELSE 0 END AS big FROM it_py5_items",
            "SELECT a.id FROM it_py5_items a INNER MERGE JOIN it_py5_items b ON a.id = b.id",
            "SELECT 1 UNION SELECT 2 OPTION (MERGE UNION)",
            "SELECT TOP 1 id AS [open], qty AS [close] FROM it_py5_items",
            "(SELECT 1 AS a) UNION (SELECT 2)",
            "SELECT 1e AS a, 1.5e+ AS b",
        ]:
            assert includes(run(s, "ro", query), {"success": True}), query


class TestWrites:
    def test_inserts_updates_and_deletes_with_affected_counts(self, s: RealServer) -> None:
        ins = run(s, "rw", "INSERT INTO it_py5_items (label, qty) VALUES ('w1', 10), ('w2', 10), ('w3', 11)")
        assert includes(ins, {"success": True, "affectedRows": 3})
        assert run(s, "rw", "UPDATE it_py5_items SET qty = 99 WHERE qty = 10")["affectedRows"] == 2
        assert count("it_py5_items", "qty = 99") == 2
        assert run(s, "rw", "DELETE FROM it_py5_items WHERE label LIKE 'w%'")["affectedRows"] == 3

    def test_asks_for_confirmation_with_an_estimate_from_the_database_then_runs_the_confirmed_request(self, s: RealServer) -> None:
        query = "UPDATE it_py5_items SET qty = qty + 100 WHERE qty <= 5"
        first = run(s, "rw", query, ask=True)
        assert includes(first, {"success": False, "errorCode": "confirmation_required"})
        statement = first["confirmation"]["statements"][0]
        assert isinstance(statement["kind"], str) and matches("it_py5_items", statement["object"]) and statement["estimatedRows"] == 5
        assert count("it_py5_items", "qty > 100") == 0
        second = run(s, "rw", query)
        assert includes(second, {"success": True, "affectedRows": 5})
        sql("UPDATE it_py5_items SET qty = qty - 100 WHERE qty > 100")

    def test_a_statement_that_runs_after_a_capped_read_in_the_same_script_still_writes(self, s: RealServer) -> None:
        before = count("it_py5_items")
        res = run(
            s, "rw",
            "SELECT a.id FROM it_py5_customers a, it_py5_customers b, it_py5_customers c; UPDATE it_py5_items SET qty = qty WHERE label = 'row 1'; "
            "INSERT INTO it_py5_items (label, qty) VALUES ('after', 1)",
        )
        assert res["success"] is True
        assert count("it_py5_items") == before + 1
        sql("DELETE FROM it_py5_items WHERE label = 'after'")

    def test_runs_a_script_of_a_variable_and_a_select_and_asks_for_a_write_behind_it(self, s: RealServer) -> None:
        res = run(s, "rw", "DECLARE @x int = 2; SELECT @x + 1 AS y", ask=True)
        assert res["success"] is True
        sets = res.get("results") or [res]
        assert sets[-1]["rows"][0][0] == 3
        first = run(s, "rw", "DECLARE @x int = 2; DELETE FROM it_py5_items WHERE qty = -1", ask=True)
        assert includes(first, {"success": False, "errorCode": "confirmation_required"})

    def test_creates_and_drops_an_object_through_the_explorer(self, s: RealServer) -> None:
        assert run(s, "rw", "CREATE TABLE it_py5_created (id int)")["success"] is True
        assert sql("SELECT OBJECT_ID('it_py5_created') AS id") != [{"id": None}]
        assert run(s, "rw", "DROP TABLE it_py5_created")["success"] is True

    def test_a_hidden_write_behind_a_read_is_asked_about_not_run_as_a_read(self, s: RealServer) -> None:
        first = run(s, "rw", "SELECT 1 x DELETE FROM it_py5_items WHERE qty = -1", ask=True)
        assert includes(first, {"success": False, "errorCode": "confirmation_required"})
        silent = run(s, "rw", "SELECT 1 ilike DELETE FROM it_py5_items WHERE qty = -1", ask=True)
        assert includes(silent, {"success": False, "errorCode": "confirmation_required"})


class TestPolicyOnTheRestrictedSource:
    def test_lists_and_describes_only_the_allowed_objects(self, s: RealServer) -> None:
        from urllib.parse import quote

        listing = s.get("/objects?source=restricted&size=100&q=it_py5_").json()
        assert sorted(o["name"] for o in listing["items"]) == ["it_py5_customers", "it_py5_items"]
        assert s.get("/objects/describe?source=restricted&object=" + quote("it_py5_order items")).status_code == 404
        assert s.post("/objects/browse", {"source": "restricted", "object": "it_py5_orders"}).status_code == 404

    def test_refuses_a_query_on_a_table_outside_allowed_objects_in_the_spellings_sql_server_reads(self, s: RealServer) -> None:
        for query in [
            "SELECT * FROM it_py5_orders",
            "SELECT * FROM [it_py5_order items]",
            "SELECT * FROM it_py5_customers c JOIN it_py5_orders o ON o.customer_id = c.id",
            "SELECT * FROM dbo.it_py5_orders",
            "SELECT * FROM ..it_py5_orders",
            "SELECT * FROM it_py5_customers limit, it_py5_orders",
            "SELECT * FROM ##anything",
            "SELECT * FROM it_py5_customers JOIN #t ON 1=1",
            "SELECT * FROM @tv",
            "SELECT 1eFROM it_py5_orders",
        ]:
            assert includes(run(s, "restricted", query), {"success": False, "errorCode": "object_not_allowed"}), query

    def test_masks_the_column_in_browse_execute_and_describe_and_a_look_alike_spelling_too(self, s: RealServer) -> None:
        from urllib.parse import quote

        browse = s.post("/objects/browse", {"source": "restricted", "object": "it_py5_customers", "size": 2}).json()
        assert [r[browse["columns"].index("email")] for r in browse["rows"]] == ["***", "***"]
        assert browse["rows"][0][browse["columns"].index("name")] == "Customer 1"
        exec_ = first_set(run(s, "restricted", "SELECT TOP 2 id, email FROM it_py5_customers ORDER BY id"))
        assert exec_["rows"] == [[1, "***"], [2, "***"]]
        assert "@example.com" not in json.dumps(run(s, "restricted", "SELECT TOP 1 email AS contact FROM it_py5_customers"))
        star = first_set(run(s, "restricted", "SELECT TOP 1 * FROM it_py5_customers"))
        assert star["rows"][0][star["columns"].index("email")] == "***"
        # SQL Server resolves a fullwidth spelling to the column; the text is refused
        fullwidth = run(s, "restricted", "SELECT TOP 1 ｅｍａｉｌ FROM it_py5_customers")
        assert fullwidth["success"] is False
        assert matches(r"U\+FF45", fullwidth["error"])
        assert includes(run(s, "restricted", "SELECT TOP 1 email + 1 FROM it_py5_customers"), {"success": False, "errorCode": "masked_column"})
        described = s.get("/objects/describe?source=restricted&object=" + quote("it_py5_customers")).json()
        assert next(f for f in described["fields"] if f["name"] == "email")["masked"] is True
        assert "@example.com" not in json.dumps(described["sample"])


class TestExplain:
    def test_answers_a_plan_tree_for_an_indexed_query_and_for_a_scan(self, s: RealServer) -> None:
        indexed = s.post("/explain", {"source": "ro", "query": "SELECT id, status FROM it_py5_orders WHERE status = 'paid'"}).json()
        assert indexed["format"] == "tree"
        assert "it_py5_orders_status_idx" in json.dumps(indexed["plan"])
        plain = s.post("/explain", {"source": "ro", "query": "SELECT * FROM it_py5_orders WHERE total = 3.5"}).json()
        assert plain["format"] == "tree"
        assert "it_py5_orders_status_idx" not in json.dumps(plain["plan"])
        assert "ShowPlanXML" in plain["raw"]

    def test_explains_a_statement_that_binds_parameters(self, s: RealServer) -> None:
        res = s.post("/explain", {"source": "ro", "query": "SELECT id FROM it_py5_orders WHERE status = @st", "parameters": {"st": "paid"}}).json()
        assert res["format"] == "tree"
        assert "ShowPlanXML" in res["raw"]

    def test_does_not_run_the_statement(self, s: RealServer) -> None:
        before = count("it_py5_items")
        res = s.post("/explain", {"source": "rw", "query": "DELETE FROM it_py5_items"})
        assert res.status_code == 200
        assert count("it_py5_items") == before
        # and the session is back to normal: the next statement runs
        assert run(s, "rw", "SELECT 1 AS ok")["success"] is True


class TestCancelAndTimeout:
    @staticmethod
    def waiting() -> int:
        return int(sql(
            "SELECT COUNT(*) AS n FROM sys.dm_exec_requests r CROSS APPLY sys.dm_exec_sql_text(r.sql_handle) t "
            "WHERE t.text LIKE '%WAITFOR DELAY ''00:00:20''%' AND t.text NOT LIKE '%dm_exec_requests%'"
        )[0]["n"])

    def test_stops_a_slow_statement_on_cancel_and_the_database_stops_running_it(self, s: RealServer) -> None:
        request_id = rid("ms")
        pending = s.background(lambda: execute_confirming(s, {"source": "rw", "query": "WAITFOR DELAY '00:00:20'", "requestId": request_id}))
        assert wait_until(lambda: self.waiting() == 1, 5)
        started = time.monotonic()
        assert s.post("/cancel", {"requestId": request_id}).status_code == 204
        res = pending.result(timeout=10)
        assert time.monotonic() - started < 5
        assert includes(res, {"success": False, "errorCode": "cancelled"})
        assert wait_until(lambda: self.waiting() == 0, 3)

    def test_answers_404_for_a_request_id_that_is_not_running(self, s: RealServer) -> None:
        assert s.post("/cancel", {"requestId": rid("none")}).status_code == 404

    def test_answers_timeout_after_the_source_timeout_and_the_database_stopped_too(self, s: RealServer) -> None:
        started = time.monotonic()
        res = run(s, "short", "WAITFOR DELAY '00:00:20'")
        assert time.monotonic() - started < 6
        assert includes(res, {"success": False, "errorCode": "timeout"})
        assert wait_until(lambda: self.waiting() == 0, 3)


class TestExport:
    def test_exports_a_query_as_csv_json_and_ndjson_more_rows_than_one_chunk(self, s: RealServer) -> None:
        body = {"source": "ro", "query": "SELECT id, label FROM it_py5_big ORDER BY id"}
        csv = s.download({**body, "format": "csv"})
        assert csv.status_code == 200
        assert "csv" in csv.headers["content-type"]
        lines = text_of(csv).lstrip("﻿").strip().split("\r\n")
        assert lines[0] == "id,label"
        assert len(lines) == 3501
        assert lines[3500] == "3500,big 3500"
        parsed = json.loads(text_of(s.download({**body, "format": "json"})))
        assert len(parsed) == 3500
        assert parsed[3499] == {"id": 3500, "label": "big 3500"}
        nd = text_of(s.download({**body, "format": "ndjson"})).strip().split("\n")
        assert len(nd) == 3500
        assert json.loads(nd[0]) == {"id": 1, "label": "big 1"}

    def test_exports_a_whole_object(self, s: RealServer) -> None:
        res = s.download({"source": "ro", "object": "it_py5_big", "format": "ndjson"})
        assert res.status_code == 200
        assert len(text_of(res).strip().split("\n")) == 3500

    def test_exports_exact_64_bit_integers_and_decimals(self, s: RealServer) -> None:
        res = json.loads(text_of(s.download({"source": "ro", "query": "SELECT TOP 1 big, balance FROM it_py5_customers ORDER BY id", "format": "json"})))
        assert res == [{"big": "9007199254740994", "balance": "13.37"}]

    def test_stops_at_the_export_row_limit_and_says_which_limit_it_was(self, s: RealServer, tmp_path_factory: pytest.TempPathFactory) -> None:
        servers = real_server(
            DataExplorerLanguage.SQL, lambda: MssqlDataExplorerProvider(ado_of(URL or "")), {},
            data_dir=str(tmp_path_factory.mktemp("dx-ms-cap")), dialect="mssql", common={"export_max_rows": 1200},
        )
        capped = next(servers)
        try:
            res = capped.download({"source": "ro", "query": "SELECT id FROM it_py5_big ORDER BY id", "format": "ndjson"})
            assert res.status_code == 200
            assert res.headers["x-qcli-export-max-rows"] == "1200"
            assert len(text_of(res).strip().split("\n")) == 1200
        finally:
            servers.close()

    def test_refuses_to_export_a_statement_that_is_not_a_read_on_the_writable_source_too(self, s: RealServer) -> None:
        before = count("it_py5_items")
        res = s.download({"source": "rw", "query": "DELETE FROM it_py5_items", "format": "csv"})
        assert res.status_code == 200
        assert "json" in res.headers["content-type"]
        assert includes(json.loads(text_of(res)), {"success": False, "errorCode": "not_supported"})
        assert count("it_py5_items") == before


# ── Relations and access ────────────────────────────────────────────

LOGIN = "it_py5_rel_ro"
PASSWORD = "It_py5_rel_pw1!"
DROP_REL = "DROP TABLE IF EXISTS it_py5_rel_child; DROP TABLE IF EXISTS it_py5_rel_parent"


def drop_login() -> None:
    sql(f"IF EXISTS (SELECT 1 FROM sys.database_principals WHERE name = '{LOGIN}') DROP USER {LOGIN}")
    sql(f"IF EXISTS (SELECT 1 FROM sys.server_principals WHERE name = '{LOGIN}') DROP LOGIN {LOGIN}")


@pytest.fixture(scope="module")
def rel(tmp_path_factory: pytest.TempPathFactory) -> Iterator[RealServer]:
    sql(DROP_REL)
    drop_login()
    sql("CREATE TABLE it_py5_rel_parent (a int NOT NULL, b int NOT NULL, note varchar(20), PRIMARY KEY (a, b))")
    sql(
        """CREATE TABLE it_py5_rel_child (id int PRIMARY KEY, pa int, pb int, up int NULL,
            CONSTRAINT it_py5_rel_self FOREIGN KEY (up) REFERENCES it_py5_rel_child (id),
            CONSTRAINT it_py5_rel_pair FOREIGN KEY (pa, pb) REFERENCES it_py5_rel_parent (a, b) ON DELETE CASCADE ON UPDATE SET NULL)"""
    )
    sql(f"CREATE LOGIN {LOGIN} WITH PASSWORD = '{PASSWORD}', CHECK_POLICY = OFF")
    sql(f"CREATE USER {LOGIN} FOR LOGIN {LOGIN}")
    sql(f"GRANT SELECT ON dbo.it_py5_rel_parent TO {LOGIN}")
    common = {"language": DataExplorerLanguage.SQL, "dialect": "mssql"}
    try:
        yield from start_server_with(
            [
                (MssqlDataExplorerProvider(ado_of(URL or "")), {**common, "name": "adm"}),
                (MssqlDataExplorerProvider(ado_of(URL or "")), {**common, "name": "allow", "allowed_objects": ["it_py5_rel_parent", "dbo.it_py5_rel_parent"]}),
                (MssqlDataExplorerProvider(ado_of(URL or "")), {**common, "name": "drop", "drop_columns": ["pa"]}),
                (MssqlDataExplorerProvider(ado_of(URL or "", LOGIN, PASSWORD)), {**common, "name": "ro"}),
            ],
            data_dir=str(tmp_path_factory.mktemp("dx-ms-rel")),
        )
    finally:
        sql(DROP_REL)
        drop_login()


class TestRelationsAndAccess:
    def test_lists_the_tables_with_their_keys_and_the_foreign_keys_among_them(self, rel: RealServer) -> None:
        res = rel.get("/relations?source=adm&q=it_py5_rel").json()
        assert res["truncated"] is False

        def obj(name: str) -> Any:
            return next(o for o in res["objects"] if o["name"] == name)

        assert [f["name"] for f in obj("it_py5_rel_parent")["fields"] if f.get("key") == "primary"] == ["a", "b"]
        # a composite foreign key, in key order, with its rules
        assert any(
            r.get("name") == "it_py5_rel_pair" and r["from"] == {"object": "it_py5_rel_child", "fields": ["pa", "pb"]}
            and r["to"] == {"object": "it_py5_rel_parent", "fields": ["a", "b"]} and r.get("onDelete") == "cascade" and r.get("onUpdate") == "set null"
            for r in res["relations"]
        )
        # a table that references itself
        assert any(
            r.get("name") == "it_py5_rel_self" and r["from"] == {"object": "it_py5_rel_child", "fields": ["up"]}
            and r["to"] == {"object": "it_py5_rel_child", "fields": ["id"]}
            for r in res["relations"]
        )

    def test_narrows_by_search_text_and_limit_and_applies_allowed_objects_and_drop_columns(self, rel: RealServer) -> None:
        one = rel.get("/relations?source=adm&q=it_py5_rel&limit=1").json()
        assert one["truncated"] is True
        assert len(one["objects"]) == 1
        allowed = rel.get("/relations?source=allow&q=it_py5_rel").json()
        assert [o["name"] for o in allowed["objects"]] == ["it_py5_rel_parent"]
        assert allowed["relations"] == []
        dropped = rel.get("/relations?source=drop&q=it_py5_rel").json()
        assert "pa" not in [f["name"] for f in next(o for o in dropped["objects"] if o["name"] == "it_py5_rel_child")["fields"]]
        assert not any(r.get("name") == "it_py5_rel_pair" for r in dropped["relations"])

    def test_describes_the_administrator_account_everything(self, rel: RealServer) -> None:
        res = rel.get("/access?source=adm&refresh=true").json()
        assert includes(res["account"], {"name": "sa", "superuser": True})
        assert matches("(?i)SQL", res["server"]["product"])
        assert includes(res["summary"], {"read": "all", "write": "all", "admin": "yes"})
        assert "The source is read-only here although the account may write." in res["notes"]

    def test_describes_an_account_with_a_table_grant_it_sees_and_reads_that_table_writes_none(self, rel: RealServer) -> None:
        res = rel.get("/access?source=ro&refresh=true").json()
        assert includes(res["account"], {"name": LOGIN, "superuser": False})
        # SQL Server hides what an account cannot see: the catalog lists the one table it has a grant on, so it reads "all" of what it sees
        assert includes(res["summary"], {"read": "all", "write": "none", "ddl": "no", "admin": "no"})
        assert f"GRANT SELECT ON [dbo].[it_py5_rel_parent] TO [{LOGIN}]" in res["grants"]
        assert all("OBJECT_OR_COLUMN" not in g for g in res["grants"])
        assert [o["object"] for o in res["objects"]["items"]] == ["it_py5_rel_parent"]
        assert "select" in res["objects"]["items"][0]["privileges"]

    def test_a_login_that_is_only_a_reader_is_the_boundary_a_read_it_has_no_grant_for_fails_in_the_database(self, rel: RealServer) -> None:
        res = run(rel, "ro", "SELECT * FROM it_py5_rel_parent")
        assert res["success"] is True
        denied = run(rel, "ro", "SELECT * FROM it_py5_rel_child")
        assert denied["success"] is False
        assert matches("(?i)permission", denied["error"])
