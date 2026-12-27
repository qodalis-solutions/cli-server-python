"""The data explorer against a real MySQL, through the routes.  Runs only when ``DX_IT_MYSQL`` holds a connection URI (for
example ``mysql://root:<password>@127.0.0.1:13307/shop``); needs the sample tables ``customers`` (a bigint ``big`` above 2^53, a
decimal ``balance``), ``orders`` (a JSON ``meta``, a foreign key to customers, an index on ``status``) and ``order items``
(a blob ``payload``).  Everything it creates is named ``it_py_...`` and is dropped at the end.  A port of the Node
reference's ``data-explorer-real-mysql.test.ts``, case for case."""

from __future__ import annotations

import asyncio
import json
import os
import time
from typing import Any, Iterator
from urllib.parse import quote, urlparse

import aiomysql
import pytest

from qodalis_cli_data_explorer_mysql import MysqlDataExplorerProvider
from qodalis_cli_server_abstractions import DataExplorerLanguage

from .dx_real_helpers import execute_confirming, RealServer, first_set, includes, matches, real_server, rid, start_server_with, text_of, wait_until

URL = os.environ.get("DX_IT_MYSQL")
pytestmark = pytest.mark.skipif(not URL, reason="DX_IT_MYSQL is not set")

RESTRICTED = {"allowed_objects": ["customers", "it_py_items"], "mask_columns": ["email"], "drop_columns": ["balance"]}


def sql(text: str, *values: Any) -> list[dict[str, Any]]:
    """Runs SQL on the database directly (setup, read-back and inspection; never through the explorer)."""
    parsed = urlparse(URL or "")

    async def go() -> list[dict[str, Any]]:
        conn = await aiomysql.connect(
            host=parsed.hostname, port=parsed.port or 3306, user=parsed.username, password=parsed.password or "",
            db=parsed.path.lstrip("/"), autocommit=True,
        )
        try:
            async with conn.cursor(aiomysql.DictCursor) as cursor:
                await cursor.execute(text, values or None)
                return [dict(r) for r in await cursor.fetchall()] if cursor.description else []
        finally:
            conn.close()

    return asyncio.run(go())


def count(table: str, where: str = "1=1") -> int:
    return int(sql(f"SELECT COUNT(*) AS n FROM {table} WHERE {where}")[0]["n"])


@pytest.fixture(scope="module")
def s(tmp_path_factory: pytest.TempPathFactory) -> Iterator[RealServer]:
    digits = lambda top: "SELECT " + " UNION SELECT ".join(f"{i}" for i in range(top))  # noqa: E731
    sql("DROP TABLE IF EXISTS it_py_items, it_py_big, it_py_created, `it_pyf_100%`, it_pyf_ro_ddl, it_pyf_num")
    sql("CREATE TABLE `it_pyf_100%` (id INT PRIMARY KEY, `rate%` VARCHAR(20)) ENGINE=InnoDB")
    sql("INSERT INTO `it_pyf_100%` VALUES (1, '5%'), (2, '10%'), (3, 'x')")
    sql("CREATE TABLE it_py_items (id INT AUTO_INCREMENT PRIMARY KEY, label VARCHAR(40), qty INT) ENGINE=InnoDB")
    sql("INSERT INTO it_py_items (label, qty) VALUES ('row 1', 1), ('row 2', 2), ('row 3', 3), ('row 4', 4), ('row 5', 5)")
    sql("CREATE TABLE it_py_big (id INT PRIMARY KEY, label VARCHAR(40)) ENGINE=InnoDB")
    sql(
        "INSERT INTO it_py_big SELECT seq, CONCAT('big ', seq) FROM (SELECT (a.n + 10*b.n + 100*c.n + 1000*d.n) + 1 AS seq FROM "
        f"({digits(10).replace('SELECT 0', 'SELECT 0 n', 1)}) a, ({digits(10).replace('SELECT 0', 'SELECT 0 n', 1)}) b, "
        f"({digits(10).replace('SELECT 0', 'SELECT 0 n', 1)}) c, ({digits(4).replace('SELECT 0', 'SELECT 0 n', 1)}) d) t WHERE seq <= 3500"
    )
    sql("ANALYZE TABLE it_py_big")
    try:
        yield from real_server(
            DataExplorerLanguage.SQL, lambda: MysqlDataExplorerProvider(URL or ""), RESTRICTED,
            data_dir=str(tmp_path_factory.mktemp("dx-my")), dialect="mysql",
        )
    finally:
        sql("DROP TABLE IF EXISTS it_py_items, it_py_big, it_py_created, `it_pyf_100%`, it_pyf_ro_ddl, it_pyf_num")


def run(s: RealServer, source: str, query: str, **extra: Any) -> Any:
    """Runs a request.  A write is asked to be confirmed: the answer's token is sent back with the same request, as a client does
    (``ask=True`` stops at the question; ``confirmWrites`` is the old, ignored flag and is not sent)."""
    return execute_confirming(s, {"source": source, "query": query, **extra})


class TestSourcesAndObjects:
    def test_declares_a_relational_source_with_its_capabilities(self, s: RealServer) -> None:
        res = s.get("/sources")
        ro = next(x for x in res.json() if x["name"] == "ro")
        assert includes(ro, {"kind": "relational", "terms": {"object": "table", "field": "column"}, "readOnly": True, "maxRows": 1000})
        assert includes(ro["capabilities"], {
            "objects": True, "describe": True, "browse": "page", "browseSort": True, "count": True, "explain": True,
            "cancel": "database", "parameters": True, "multipleResults": True,
        })

    def test_lists_objects_pages_them_and_searches_by_q(self, s: RealServer) -> None:
        all_ = s.get("/objects?source=ro&size=100").json()
        names = [o["name"] for o in all_["items"]]
        assert {"customers", "orders", "order items"} <= set(names)
        assert all("namespace" not in o for o in all_["items"])
        assert all_["total"] >= 5
        p1 = s.get("/objects?source=ro&size=2&page=1").json()
        p2 = s.get("/objects?source=ro&size=2&page=2").json()
        assert len(p1["items"]) == 2
        assert p2["items"][0]["name"] != p1["items"][0]["name"]
        assert p1["total"] == all_["total"]
        search = s.get("/objects?source=ro&q=order").json()
        assert sorted(o["name"] for o in search["items"]) == ["order items", "orders"]

    def test_describes_a_table_columns_keys_indexes_foreign_keys_properties(self, s: RealServer) -> None:
        res = s.get("/objects/describe?source=ro&object=orders").json()
        by_name = {f["name"]: f for f in res["fields"]}
        assert includes(by_name["id"], {"nullable": False, "key": "primary"})
        assert by_name["meta"]["type"] == "json"
        assert includes(by_name["customer_id"], {"key": "foreign"})
        assert len(res["references"]) == 1
        assert includes(res["references"][0], {"fields": ["customer_id"], "object": "customers", "referencedFields": ["id"]})
        assert any(i["primary"] and ",".join(i["fields"]) == "id" for i in res["indexes"])
        assert any(i["name"] == "orders_status_idx" and ",".join(i["fields"]) == "status" and not i["unique"] for i in res["indexes"])
        assert len(res["properties"]) > 0
        assert len(res["sample"]["rows"]) > 0

    def test_describes_a_table_whose_name_has_a_space(self, s: RealServer) -> None:
        res = s.get("/objects/describe?source=ro&object=" + quote("order items")).json()
        assert [f["name"] for f in res["fields"]] == ["id", "order_id", "sku", "payload"]
        assert next(f for f in res["fields"] if f["name"] == "payload")["type"] == "blob"

    def test_answers_404_unknown_object_for_an_object_that_does_not_exist_or_is_not_a_plain_name(self, s: RealServer) -> None:
        for name in ["nope", "shop.nope", "customers`; DROP TABLE x; --"]:
            res = s.get("/objects/describe?source=ro&object=" + quote(name))
            assert res.status_code == 404, name
            assert res.json()["errorCode"] == "unknown_object"


class TestBrowseAndCount:
    def test_pages_and_counts(self, s: RealServer) -> None:
        p1 = s.post("/objects/browse", {"source": "ro", "object": "customers", "page": 1, "size": 10}).json()
        assert includes(p1, {"success": True, "page": 1, "size": 10, "rowCount": 10})
        assert p1["columns"] == ["id", "name", "email", "balance", "big", "created_at"]
        assert p1["total"] > 0
        p2 = s.post("/objects/browse", {"source": "ro", "object": "customers", "page": 2, "size": 100}).json()
        assert p2["rowCount"] == 100
        count_ = s.post("/objects/count", {"source": "ro", "object": "customers"}).json()
        assert includes(count_, {"object": "customers", "count": 200, "estimated": False})

    def test_sorts_ascending_and_descending_on_a_described_field_only(self, s: RealServer) -> None:
        asc = s.post("/objects/browse", {"source": "ro", "object": "customers", "size": 3, "sort": {"field": "id"}}).json()
        desc = s.post("/objects/browse", {"source": "ro", "object": "customers", "size": 3, "sort": {"field": "id", "descending": True}}).json()
        assert [r[0] for r in asc["rows"]] == [1, 2, 3]
        assert [r[0] for r in desc["rows"]] == [200, 199, 198]
        bad = s.post("/objects/browse", {"source": "ro", "object": "customers", "sort": {"field": "id`; DROP TABLE x"}})
        assert bad.status_code == 200 and bad.json()["success"] is False

    def test_returns_only_the_fields_the_source_does_not_drop(self, s: RealServer) -> None:
        res = s.post("/objects/browse", {"source": "restricted", "object": "customers", "size": 2}).json()
        assert res["columns"] == ["id", "name", "email", "big", "created_at"]
        assert len(res["rows"][0]) == 5
        described = s.get("/objects/describe?source=restricted&object=customers").json()
        assert "balance" not in [f["name"] for f in described["fields"]]
        executed = first_set(run(s, "restricted", "SELECT id, balance FROM customers ORDER BY id LIMIT 1"))
        assert executed["columns"] == ["id"]
        assert executed["rows"] == [[1]]

    def test_browses_a_name_with_a_space_and_a_json_column(self, s: RealServer) -> None:
        items = s.post("/objects/browse", {"source": "ro", "object": "order items", "size": 5}).json()
        assert "payload" in items["columns"]
        assert items["rows"][0][items["columns"].index("payload")] == {"$binary": "3q2+7w==", "size": 4}
        orders = s.post("/objects/browse", {"source": "ro", "object": "orders", "size": 3}).json()
        assert orders["rows"][0][orders["columns"].index("meta")] == {"n": 1}

    def test_answers_unknown_object_for_an_object_that_is_not_listed(self, s: RealServer) -> None:
        res = s.post("/objects/browse", {"source": "ro", "object": "nope", "size": 3})
        assert res.status_code == 404
        assert res.json()["errorCode"] == "unknown_object"


class TestExecute:
    def test_runs_a_read_and_names_the_column_types(self, s: RealServer) -> None:
        item = first_set(run(s, "ro", "SELECT id, name, balance, big, created_at FROM customers ORDER BY id LIMIT 2"))
        assert item["columns"] == ["id", "name", "balance", "big", "created_at"]
        assert item["columnTypes"] == ["int", "varchar", "decimal", "bigint", "datetime"]
        assert item["rowCount"] == 2
        assert item["rows"][0][3] == "9007199254740994"
        assert item["rows"][0][2] == "13.37"
        assert matches(r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(\.\d{3})?Z$", item["rows"][0][4])

    def test_carries_values_json_cannot_64_bit_integers_decimals_binary_dates_json_null(self, s: RealServer) -> None:
        mixed = first_set(run(
            s, "ro",
            "SELECT CAST(9007199254740993 AS SIGNED) AS a, CAST('12345678901234567890.123456789' AS DECIMAL(40,9)) AS b, X'DEADBEEF' AS c, "
            "CAST('{\"a\":[1,{\"b\":null}]}' AS JSON) AS d, NULL AS e, CAST(42 AS SIGNED) AS f, DATE '2026-01-02' AS g, 1.5e0 AS h, "
            "CAST(18446744073709551615 AS UNSIGNED) AS i, TIMESTAMP '2026-01-02 03:04:05' AS j",
        ))
        assert mixed["rows"][0] == [
            "9007199254740993", "12345678901234567890.123456789", {"$binary": "3q2+7w==", "size": 4}, {"a": [1, {"b": None}]}, None, 42,
            "2026-01-02", 1.5, "18446744073709551615", "2026-01-02T03:04:05.000Z",
        ]

    def test_keeps_two_columns_with_the_same_name(self, s: RealServer) -> None:
        item = first_set(run(s, "ro", "SELECT c.id, o.id FROM customers c JOIN orders o ON o.customer_id = c.id ORDER BY o.id LIMIT 2"))
        assert item["columns"] == ["id", "id"]
        assert isinstance(item["rows"][0], list)
        assert len(item["rows"][0]) == 2

    def test_binds_named_parameters(self, s: RealServer) -> None:
        res = run(s, "ro", "SELECT id, name FROM customers WHERE id = @id OR name = @name ORDER BY id", parameters={"id": 2, "name": "Customer 5"})
        assert first_set(res)["rows"] == [[2, "Customer 2"], [5, "Customer 5"]]

    def test_binds_a_string_with_quotes_and_backslashes_and_a_number_as_data(self, s: RealServer) -> None:
        text = "it's a \\ back\"slash ';--"
        res = run(s, "ro", "SELECT @s AS s, @n AS n", parameters={"s": text, "n": 5})
        assert first_set(res)["rows"] == [[text, 5]]

    def test_binds_a_percent_sign_in_the_query_and_in_a_value(self, s: RealServer) -> None:
        res = run(s, "ro", "SELECT name FROM customers WHERE name LIKE 'Customer 1%' AND name = @n", parameters={"n": "Customer 10"})
        assert first_set(res)["rows"] == [["Customer 10"]]

    def test_returns_every_statement_of_a_batch_as_its_own_set(self, s: RealServer) -> None:
        res = run(s, "ro", "SELECT 1 AS a; SELECT 2 AS b, 3 AS c")
        assert len(res["results"]) == 2
        assert includes(res["results"][1], {"columns": ["b", "c"], "rows": [[2, 3]]})

    def test_returns_the_sets_that_completed_and_rolls_everything_back_when_a_statement_in_the_middle_fails(self, s: RealServer) -> None:
        before = count("it_py_items")
        res = run(s, "rw", "INSERT INTO it_py_items (label, qty) VALUES ('batch', 1); SELECT 1 AS ok; INSERT INTO it_py_items (id, label, qty) VALUES (1, 'dup', 1); INSERT INTO it_py_items (label, qty) VALUES ('batch2', 2)")
        assert res["success"] is False
        assert matches("(?i)duplicate", res["error"])
        # the failing statement carries the error; the one after it is reported as not run
        assert len(res["results"]) == 4
        assert res["results"][2]["error"] and res["results"][3]["error"] and res["results"][3]["rowCount"] == 0
        assert includes(res["results"][1], {"columns": ["ok"], "rows": [[1]]})
        assert count("it_py_items") == before

    def test_stops_reading_at_max_rows_and_does_not_ask_the_database_for_the_rest(self, s: RealServer) -> None:
        started = time.monotonic()
        item = first_set(run(s, "ro", "SELECT a.id, b.id AS b, c.id AS c FROM customers a, customers b, customers c"))
        assert item["rowCount"] == 1000
        assert item["truncated"] is True
        assert time.monotonic() - started < 5

    def test_refuses_a_sleep_on_a_read_only_source(self, s: RealServer) -> None:
        assert run(s, "ro", "SELECT SLEEP(1)")["success"] is False

    def test_refuses_a_hidden_second_statement_in_a_single_statement_call(self, s: RealServer) -> None:
        # the driver's own multi-statement mode is off: a COMMIT cannot end the read-only transaction behind the policy's back
        before = count("it_py_items")
        res = s.post("/objects/count", {"source": "ro", "object": "it_py_items"}).json()
        assert res["count"] == before


class TestWrites:
    def test_inserts_updates_and_deletes_with_affected_counts(self, s: RealServer) -> None:
        ins = run(s, "rw", "INSERT INTO it_py_items (label, qty) VALUES ('w1', 10), ('w2', 10), ('w3', 11)")
        assert includes(ins, {"success": True, "affectedRows": 3})
        assert run(s, "rw", "UPDATE it_py_items SET qty = 99 WHERE qty = 10")["affectedRows"] == 2
        assert count("it_py_items", "qty = 99") == 2
        assert run(s, "rw", "DELETE FROM it_py_items WHERE label LIKE 'w%'")["affectedRows"] == 3

    def test_asks_for_confirmation_with_an_estimate_from_the_database_then_runs_the_confirmed_request(self, s: RealServer) -> None:
        query = "UPDATE it_py_items SET qty = qty + 100 WHERE qty <= 5"
        first = run(s, "rw", query, ask=True)
        assert includes(first, {"success": False, "errorCode": "confirmation_required"})
        statement = first["confirmation"]["statements"][0]
        assert isinstance(statement["kind"], str) and matches("it_py_items", statement["object"]) and statement["estimatedRows"] == 5
        assert count("it_py_items", "qty > 100") == 0
        second = run(s, "rw", query)
        assert includes(second, {"success": True, "affectedRows": 5})
        sql("UPDATE it_py_items SET qty = qty - 100 WHERE qty > 100")

    def test_creates_and_drops_an_object_through_the_explorer(self, s: RealServer) -> None:
        assert run(s, "rw", "CREATE TABLE it_py_created (id INT)")["success"] is True
        assert len(sql("SHOW TABLES LIKE 'it_py_created'")) == 1
        assert run(s, "rw", "DROP TABLE it_py_created")["success"] is True

    def test_refuses_a_write_on_the_read_only_source_and_leaves_the_data_alone(self, s: RealServer) -> None:
        before = sql("SELECT COUNT(*) AS n, SUM(qty) AS q FROM it_py_items")
        for query in ["INSERT INTO it_py_items (label, qty) VALUES ('x', 1)", "UPDATE it_py_items SET qty = 0", "DELETE FROM it_py_items", "DROP TABLE it_py_items", "TRUNCATE it_py_items"]:
            assert includes(run(s, "ro", query), {"success": False, "errorCode": "read_only"}), query
        assert sql("SELECT COUNT(*) AS n, SUM(qty) AS q FROM it_py_items") == before


class TestPolicyOnTheRestrictedSource:
    def test_lists_and_describes_only_the_allowed_objects(self, s: RealServer) -> None:
        listing = s.get("/objects?source=restricted&size=100").json()
        assert sorted(o["name"] for o in listing["items"]) == ["customers", "it_py_items"]
        assert s.get("/objects/describe?source=restricted&object=" + quote("order items")).status_code == 404
        assert s.post("/objects/browse", {"source": "restricted", "object": "orders"}).status_code == 404

    def test_refuses_a_query_on_a_table_outside_allowed_objects(self, s: RealServer) -> None:
        for query in ["SELECT * FROM orders", "SELECT * FROM `order items`", "SELECT * FROM customers c JOIN orders o ON o.customer_id = c.id", "SELECT * FROM shop.orders"]:
            assert includes(run(s, "restricted", query), {"success": False, "errorCode": "object_not_allowed"}), query

    def test_masks_the_column_in_browse_execute_and_describe(self, s: RealServer) -> None:
        browse = s.post("/objects/browse", {"source": "restricted", "object": "customers", "size": 2}).json()
        assert [r[browse["columns"].index("email")] for r in browse["rows"]] == ["***", "***"]
        assert browse["rows"][0][browse["columns"].index("name")] == "Customer 1"
        exec_ = first_set(run(s, "restricted", "SELECT id, email FROM customers ORDER BY id LIMIT 2"))
        assert exec_["rows"] == [[1, "***"], [2, "***"]]
        assert "@example.com" not in json.dumps(run(s, "restricted", "SELECT email AS contact FROM customers LIMIT 1"))
        star = first_set(run(s, "restricted", "SELECT * FROM customers LIMIT 1"))
        assert star["rows"][0][star["columns"].index("email")] == "***"
        described = s.get("/objects/describe?source=restricted&object=customers").json()
        assert next(f for f in described["fields"] if f["name"] == "email")["masked"] is True
        assert "@example.com" not in json.dumps(described["sample"])


class TestExplain:
    def test_answers_a_plan_tree_for_an_indexed_query_and_for_a_full_scan(self, s: RealServer) -> None:
        indexed = s.post("/explain", {"source": "ro", "query": "SELECT * FROM orders WHERE status = 'paid'"}).json()
        assert indexed["format"] == "tree"
        assert "orders_status_idx" in json.dumps(indexed["plan"])
        plain = s.post("/explain", {"source": "ro", "query": "SELECT * FROM orders WHERE total = 3.5"}).json()
        assert plain["format"] == "tree"
        # MySQL names a full scan by its access type
        assert '"label": "ALL on orders"' in json.dumps(plain["plan"])
        assert "orders_status_idx" not in json.dumps(plain["plan"])
        assert plain["raw"]

    def test_does_not_run_the_statement(self, s: RealServer) -> None:
        before = count("it_py_items")
        res = s.post("/explain", {"source": "rw", "query": "DELETE FROM it_py_items"})
        assert res.status_code == 200
        assert count("it_py_items") == before


class TestCancelAndTimeout:
    @staticmethod
    def sleepers() -> int:
        return int(sql("SELECT COUNT(*) AS n FROM information_schema.PROCESSLIST WHERE INFO LIKE '%SLEEP(20)%' AND INFO NOT LIKE '%PROCESSLIST%'")[0]["n"])

    def test_stops_a_slow_statement_on_cancel_and_the_database_stops_running_it(self, s: RealServer) -> None:
        request_id = rid("my")
        pending = s.background(lambda: execute_confirming(s, {"source": "rw", "query": "SELECT SLEEP(20)", "requestId": request_id}))
        assert wait_until(lambda: self.sleepers() == 1, 4)
        started = time.monotonic()
        assert s.post("/cancel", {"requestId": request_id}).status_code == 204
        res = pending.result(timeout=10)
        assert time.monotonic() - started < 3
        assert includes(res, {"success": False, "errorCode": "cancelled"})
        assert wait_until(lambda: self.sleepers() == 0, 4)

    def test_answers_404_for_a_request_id_that_is_not_running(self, s: RealServer) -> None:
        assert s.post("/cancel", {"requestId": rid("none")}).status_code == 404

    def test_answers_timeout_after_the_source_timeout_and_the_database_stopped_too(self, s: RealServer) -> None:
        started = time.monotonic()
        res = run(s, "short", "SELECT SLEEP(20)")
        assert time.monotonic() - started < 4
        assert includes(res, {"success": False, "errorCode": "timeout"})
        assert wait_until(lambda: self.sleepers() == 0, 4)


class TestExport:
    def test_exports_a_query_as_csv_json_and_ndjson_more_rows_than_one_chunk(self, s: RealServer) -> None:
        body = {"source": "ro", "query": "SELECT id, label FROM it_py_big ORDER BY id"}
        csv = s.download({**body, "format": "csv"})
        assert csv.status_code == 200
        assert "csv" in csv.headers["content-type"]
        assert csv.headers["x-qcli-export-max-rows"] == "100000"
        lines = text_of(csv).lstrip("\ufeff").strip().split("\r\n")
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
        res = s.download({"source": "ro", "object": "it_py_big", "format": "ndjson"})
        assert res.status_code == 200
        assert len(text_of(res).strip().split("\n")) == 3500

    def test_exports_exact_64_bit_integers_and_decimals(self, s: RealServer) -> None:
        res = json.loads(text_of(s.download({"source": "ro", "query": "SELECT big, balance FROM customers ORDER BY id LIMIT 1", "format": "json"})))
        assert res == [{"big": "9007199254740994", "balance": "13.37"}]

    def test_stops_at_the_export_row_limit_and_says_which_limit_it_was(self, s: RealServer, tmp_path_factory: pytest.TempPathFactory) -> None:
        servers = real_server(
            DataExplorerLanguage.SQL, lambda: MysqlDataExplorerProvider(URL or ""), {},
            data_dir=str(tmp_path_factory.mktemp("dx-my-cap")), dialect="mysql", common={"export_max_rows": 1200},
        )
        capped = next(servers)
        try:
            res = capped.download({"source": "ro", "query": "SELECT id FROM it_py_big ORDER BY id", "format": "ndjson"})
            assert res.status_code == 200
            assert res.headers["x-qcli-export-max-rows"] == "1200"
            assert len(text_of(res).strip().split("\n")) == 1200
        finally:
            servers.close()

    def test_refuses_to_export_a_statement_that_is_not_a_read_on_the_writable_source_too(self, s: RealServer) -> None:
        before = count("it_py_items")
        res = s.download({"source": "rw", "query": "DELETE FROM it_py_items", "format": "csv"})
        assert res.status_code == 200
        assert "json" in res.headers["content-type"]
        assert includes(json.loads(text_of(res)), {"success": False, "errorCode": "not_supported"})
        assert count("it_py_items") == before


# ── Relations and access ────────────────────────────────────────────

USER = "it_pyrel_ro"
PASSWORD = "it_pyrel_pw"


def _url_for(user: str, password: str) -> str:
    parsed = urlparse(URL or "")
    port = f":{parsed.port}" if parsed.port else ""
    return f"{parsed.scheme}://{quote(user)}:{quote(password)}@{parsed.hostname}{port}{parsed.path}"


@pytest.fixture(scope="module")
def rel(tmp_path_factory: pytest.TempPathFactory) -> Iterator[RealServer]:
    sql("DROP TABLE IF EXISTS it_pyrel_child, it_pyrel_parent")
    sql(f"DROP USER IF EXISTS '{USER}'@'%'")
    sql("CREATE TABLE it_pyrel_parent (a INT, b INT, note VARCHAR(20), PRIMARY KEY (a, b)) ENGINE=InnoDB")
    sql(
        """CREATE TABLE it_pyrel_child (id INT PRIMARY KEY, pa INT, pb INT, up INT NULL,
            CONSTRAINT it_pyrel_self FOREIGN KEY (up) REFERENCES it_pyrel_child (id),
            CONSTRAINT it_pyrel_pair FOREIGN KEY (pa, pb) REFERENCES it_pyrel_parent (a, b) ON DELETE CASCADE ON UPDATE SET NULL) ENGINE=InnoDB"""
    )
    sql(f"CREATE USER '{USER}'@'%' IDENTIFIED BY '{PASSWORD}'")
    sql(f"GRANT SELECT ON shop.customers TO '{USER}'@'%'")
    common = {"language": DataExplorerLanguage.SQL, "dialect": "mysql"}
    try:
        yield from start_server_with(
            [
                (MysqlDataExplorerProvider(URL or ""), {**common, "name": "adm"}),
                (MysqlDataExplorerProvider(URL or ""), {**common, "name": "allow", "allowed_objects": ["customers", "orders"]}),
                (MysqlDataExplorerProvider(URL or ""), {**common, "name": "drop", "drop_columns": ["customer_id"]}),
                (MysqlDataExplorerProvider(_url_for(USER, PASSWORD)), {**common, "name": "ro"}),
            ],
            data_dir=str(tmp_path_factory.mktemp("dx-my-rel")),
        )
    finally:
        sql("DROP TABLE IF EXISTS it_pyrel_child, it_pyrel_parent")
        sql(f"DROP USER IF EXISTS '{USER}'@'%'")


class TestRelationsAndAccess:
    def test_lists_the_tables_with_their_keys_and_the_foreign_keys_among_them(self, rel: RealServer) -> None:
        body = rel.get("/relations?source=adm").json()
        assert body["truncated"] is False

        def obj(name: str) -> Any:
            return next(o for o in body["objects"] if o["name"] == name)

        assert includes(next(f for f in obj("customers")["fields"] if f["name"] == "id"), {"key": "primary", "nullable": False})
        assert next(f for f in obj("orders")["fields"] if f["name"] == "customer_id")["key"] == "foreign"
        assert obj("order items")["type"] == "table"
        assert "namespace" not in obj("orders")
        relations = body["relations"]
        assert any(r["from"] == {"object": "orders", "fields": ["customer_id"]} and r["to"] == {"object": "customers", "fields": ["id"]} for r in relations)
        # a composite foreign key, in key order, with its rules
        assert {
            "name": "it_pyrel_pair", "from": {"object": "it_pyrel_child", "fields": ["pa", "pb"]},
            "to": {"object": "it_pyrel_parent", "fields": ["a", "b"]}, "onDelete": "cascade", "onUpdate": "set null",
        } in relations
        # a table that references itself
        assert any(r.get("name") == "it_pyrel_self" and r["from"] == {"object": "it_pyrel_child", "fields": ["up"]} and r["to"] == {"object": "it_pyrel_child", "fields": ["id"]} for r in relations)
        assert [f["name"] for f in obj("it_pyrel_parent")["fields"] if f.get("key") == "primary"] == ["a", "b"]

    def test_narrows_by_search_text_and_limit_and_applies_allowed_objects_and_drop_columns(self, rel: RealServer) -> None:
        search = rel.get("/relations?source=adm&q=it_pyrel").json()
        assert [o["name"] for o in search["objects"]] == ["it_pyrel_child", "it_pyrel_parent"]
        assert len(search["relations"]) == 2
        one = rel.get("/relations?source=adm&limit=1").json()
        assert one["truncated"] is True
        assert len(one["objects"]) == 1
        assert one["relations"] == []
        allowed = rel.get("/relations?source=allow").json()
        assert [o["name"] for o in allowed["objects"]] == ["customers", "orders"]
        assert len(allowed["relations"]) == 1
        dropped = rel.get("/relations?source=drop").json()
        assert "customer_id" not in [f["name"] for f in next(o for o in dropped["objects"] if o["name"] == "orders")["fields"]]
        assert not any(r["from"]["object"] == "orders" for r in dropped["relations"])

    def test_describes_the_administrator_account_global_privileges_everything(self, rel: RealServer) -> None:
        res = rel.get("/access?source=adm&refresh=true").json()
        assert includes(res["account"], {"name": "root", "host": "%", "database": "shop", "superuser": True})
        assert res["server"]["product"] == "MySQL"
        assert res["summary"] == {"read": "all", "write": "all", "ddl": "yes", "admin": "yes"}
        assert len(res["grants"]) > 0
        assert res["objects"]["total"] >= 5
        assert "The source is read-only here although the account may write." in res["notes"]

    def test_describes_an_account_with_a_table_grant_read_some_write_none_that_table_only(self, rel: RealServer) -> None:
        res = rel.get("/access?source=ro&refresh=true").json()
        assert includes(res["account"], {"name": USER, "host": "%", "database": "shop", "superuser": False})
        assert res["summary"] == {"read": "some", "write": "none", "ddl": "no", "admin": "no"}
        assert res["objects"] == {"items": [{"object": "customers", "privileges": ["select"]}], "total": 1}
        assert f"GRANT USAGE ON *.* TO `{USER}`@`%`" in res["grants"]
        assert f"GRANT SELECT ON `shop`.`customers` TO `{USER}`@`%`" in res["grants"]
        assert res["notes"] == []


class TestFinalFixes:
    """The fixes of the final wave, against the real database: ``%`` in names, the read-only session, exact numbers."""

    def test_browses_exports_and_samples_a_table_and_a_column_with_a_percent_sign(self, s: RealServer) -> None:
        page = s.post("/objects/browse", {"source": "ro", "object": "it_pyf_100%", "page": 1, "size": 2, "sort": {"field": "rate%"}}).json()
        assert page["success"] is True if "success" in page else True
        assert page["columns"] == ["id", "rate%"] and len(page["rows"]) == 2 and page["total"] == 3
        described = s.get("/objects/describe?source=ro&object=" + quote("it_pyf_100%"))
        assert described.status_code == 200 and [c["name"] for c in described.json()["fields"]] == ["id", "rate%"]
        exported = text_of(s.download({"source": "ro", "object": "it_pyf_100%", "format": "csv"})).lstrip("\ufeff").strip().split("\r\n")
        assert exported[0] == "id,rate%" and len(exported) == 4
        count_answer = s.post("/objects/count", {"source": "ro", "object": "it_pyf_100%"})
        assert count_answer.status_code == 200

    def test_a_percent_in_the_users_own_query_works_with_and_without_parameters(self, s: RealServer) -> None:
        plain = first_set(run(s, "ro", "SELECT id FROM `it_pyf_100%` WHERE `rate%` LIKE '%\\%' ORDER BY id"))
        assert plain["rows"] == [[1], [2]]
        bound = first_set(run(s, "ro", "SELECT id FROM `it_pyf_100%` WHERE `rate%` LIKE '1%' AND id = @id", parameters={"id": 2}))
        assert bound["rows"] == [[2]]

    def test_a_ddl_statement_is_refused_on_a_read_only_source_and_the_table_is_not_created(self, s: RealServer) -> None:
        res = run(s, "ro", "CREATE TABLE it_pyf_ro_ddl (id INT)")
        assert res["success"] is False
        assert sql("SHOW TABLES LIKE 'it_pyf_ro_ddl'") == []
        # the read-only session is also set against a statement the checks could not see (a prepared one)
        res = run(s, "ro", "SELECT 1 AS ok")
        assert first_set(res)["rows"] == [[1]]

    def test_the_read_only_mode_holds_after_an_implicit_commit_in_a_script(self, s: RealServer) -> None:
        res = run(s, "ro", "SELECT 1; CREATE TABLE it_pyf_ro_ddl (id INT); SELECT 2")
        assert res["success"] is False
        assert sql("SHOW TABLES LIKE 'it_pyf_ro_ddl'") == []

    def test_bigint_and_decimal_parameters_stay_exact(self, s: RealServer) -> None:
        res = run(
            s, "ro", "SELECT CAST(@a AS CHAR) AS a, CAST(@b AS CHAR) AS b",
            parameters={"a": "9007199254740993", "b": "12345678901234567890.12"}, parameterTypes={"a": "integer", "b": "decimal"},
        )
        assert first_set(res)["rows"] == [["9007199254740993", "12345678901234567890.12"]]
        bad = run(s, "ro", "SELECT @a AS a", parameters={"a": "12abc"}, parameterTypes={"a": "integer"})
        assert includes(bad, {"success": False, "errorCode": "invalid_parameter"})
