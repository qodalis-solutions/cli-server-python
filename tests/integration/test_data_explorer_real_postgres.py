"""The data explorer against a real PostgreSQL, through the routes.  Runs only when ``DX_IT_POSTGRES`` holds a connection
string (for example ``postgres://postgres:<password>@127.0.0.1:15433/postgres``); needs the sample objects ``public.customers``
(a bigint ``big`` above 2^53, a numeric ``balance``), ``sales.orders`` (jsonb ``meta``, a foreign key to customers),
``public."order items"`` (bytea) and the view ``paid_orders``.  Everything it creates is named ``it_py_...`` and is dropped
at the end.  A port of the Node reference's ``data-explorer-real-postgres.test.ts``, case for case."""

from __future__ import annotations

import json
import os
import time
from typing import Any, Iterator
from urllib.parse import quote, urlsplit, urlunsplit

import asyncpg
import pytest

from qodalis_cli_data_explorer_postgres import PostgresDataExplorerProvider
from qodalis_cli_server_abstractions import DataExplorerLanguage

from .dx_real_helpers import execute_confirming, RealServer, first_set, includes, matches, real_server, rid, start_server_with, text_of, wait_until

URL = os.environ.get("DX_IT_POSTGRES")
pytestmark = pytest.mark.skipif(not URL, reason="DX_IT_POSTGRES is not set")

RESTRICTED = {"allowed_objects": ["customers", "public.customers", "it_py_items", "public.it_py_items"], "mask_columns": ["email"], "drop_columns": ["balance"]}


def sql(text: str, *values: Any) -> list[dict[str, Any]]:
    """Runs SQL on the database directly (setup, read-back and inspection; never through the explorer)."""
    import asyncio

    async def go() -> list[dict[str, Any]]:
        conn = await asyncpg.connect(URL)
        try:
            return [dict(r) for r in await conn.fetch(text, *values)]
        finally:
            await conn.close()

    return asyncio.run(go())


def script(*statements: str) -> None:
    import asyncio

    async def go() -> None:
        conn = await asyncpg.connect(URL)
        try:
            for statement in statements:
                await conn.execute(statement)
        finally:
            await conn.close()

    asyncio.run(go())


@pytest.fixture(scope="module")
def s(tmp_path_factory: pytest.TempPathFactory) -> Iterator[RealServer]:
    script(
        "DROP TABLE IF EXISTS public.it_py_items, public.it_py_big, public.it_py_log, public.it_py_created, public.it_pyf_log",
        "CREATE TABLE public.it_pyf_log (n int)",
        "CREATE TABLE public.it_py_items (id serial PRIMARY KEY, label text, qty int)",
        "INSERT INTO public.it_py_items (label, qty) SELECT 'row ' || g, g FROM generate_series(1, 5) g",
        "CREATE TABLE public.it_py_big (id int PRIMARY KEY, label text)",
        "INSERT INTO public.it_py_big SELECT g, 'big ' || g FROM generate_series(1, 3500) g",
        "ANALYZE public.it_py_big",
    )
    try:
        yield from real_server(
            DataExplorerLanguage.SQL, lambda: PostgresDataExplorerProvider(URL or ""), RESTRICTED,
            data_dir=str(tmp_path_factory.mktemp("dx-pg")), dialect="postgres", mcp=True,
        )
    finally:
        script("DROP TABLE IF EXISTS public.it_py_items, public.it_py_big, public.it_py_log, public.it_py_created, public.it_pyf_log")


def run(s: RealServer, source: str, query: str, **extra: Any) -> Any:
    """Runs a request.  A write is asked to be confirmed: the answer's token is sent back with the same request, as a client does
    (``ask=True`` stops at the question; ``confirmWrites`` is the old, ignored flag and is not sent)."""
    return execute_confirming(s, {"source": source, "query": query, **extra})


def count_items() -> int:
    return int(sql("SELECT count(*)::int AS n FROM public.it_py_items")[0]["n"])


class TestSourcesAndObjects:
    def test_declares_a_relational_source_with_its_capabilities(self, s: RealServer) -> None:
        res = s.get("/sources")
        assert res.status_code == 200
        ro = next(x for x in res.json() if x["name"] == "ro")
        assert includes(ro, {"kind": "relational", "terms": {"object": "table", "field": "column", "namespace": "schema"}, "readOnly": True, "maxRows": 1000})
        assert includes(ro["capabilities"], {
            "objects": True, "describe": True, "browse": "page", "browseSort": True, "count": True, "explain": True,
            "cancel": "database", "parameters": True, "multipleResults": True,
        })
        assert next(x for x in res.json() if x["name"] == "rw")["readOnly"] is False

    def test_lists_objects_with_namespaces_pages_them_and_searches_by_q(self, s: RealServer) -> None:
        all_ = s.get("/objects?source=ro&size=100").json()
        names = [f"{o['namespace']}.{o['name']}" for o in all_["items"]]
        assert {"public.customers", "public.order items", "public.paid_orders"} <= set(names)
        assert next(o for o in all_["items"] if o["name"] == "paid_orders")["type"] == "view"
        assert any(o["label"] == "orders" and o["namespace"] == "sales" for o in all_["items"])
        assert all_["total"] >= 5
        p1 = s.get("/objects?source=ro&size=2&page=1").json()
        p2 = s.get("/objects?source=ro&size=2&page=2").json()
        assert len(p1["items"]) == 2
        assert len(p2["items"]) == 2
        assert p1["items"][0]["name"] != p2["items"][0]["name"]
        assert p1["total"] == all_["total"]
        search = s.get("/objects?source=ro&q=order").json()
        assert all("order" in o["name"].lower() for o in search["items"])
        assert len(search["items"]) >= 3
        sales = s.get("/objects?source=ro&namespace=sales").json()
        assert len(sales["items"]) >= 1
        assert all(o["namespace"] == "sales" for o in sales["items"])

    def test_describes_a_table_columns_keys_indexes_properties(self, s: RealServer) -> None:
        res = s.get("/objects/describe?source=ro&object=customers")
        assert res.status_code == 200
        by_name = {f["name"]: f for f in res.json()["fields"]}
        assert includes(by_name["id"], {"type": "integer", "nullable": False, "key": "primary"})
        assert by_name["big"]["type"] == "bigint"
        assert matches("numeric", by_name["balance"]["type"])
        assert any(i["primary"] and ",".join(i["fields"]) == "id" for i in res.json()["indexes"])
        assert len(res.json()["sample"]["rows"]) > 0

    def test_describes_a_schema_qualified_table_with_its_foreign_key_and_index(self, s: RealServer) -> None:
        body = s.get("/objects/describe?source=ro&object=sales.orders").json()
        assert includes(body["object"], {"name": "sales.orders", "namespace": "sales"})
        assert next(f for f in body["fields"] if f["name"] == "meta")["type"] == "jsonb"
        assert includes(next(f for f in body["fields"] if f["name"] == "customer_id"), {"key": "foreign"})
        assert len(body["references"]) == 1
        assert includes(body["references"][0], {"fields": ["customer_id"], "referencedFields": ["id"]})
        assert matches("customers", body["references"][0]["object"])
        assert len(body["indexes"]) >= 2

    def test_describes_a_table_whose_name_has_a_space(self, s: RealServer) -> None:
        body = s.get("/objects/describe?source=ro&object=" + quote("order items")).json()
        assert [f["name"] for f in body["fields"]] == ["id", "order_id", "sku", "qty", "payload"]
        assert next(f for f in body["fields"] if f["name"] == "payload")["type"] == "bytea"

    def test_describes_a_view(self, s: RealServer) -> None:
        assert s.get("/objects/describe?source=ro&object=paid_orders").json()["object"]["type"] == "view"

    def test_answers_404_unknown_object_for_an_object_that_does_not_exist_or_is_not_a_plain_name(self, s: RealServer) -> None:
        for name in ["nope", "public.nope", 'customers"; DROP TABLE x; --']:
            res = s.get("/objects/describe?source=ro&object=" + quote(name))
            assert res.status_code == 404, name
            assert res.json()["errorCode"] == "unknown_object"


class TestBrowseAndCount:
    def test_pages_and_counts(self, s: RealServer) -> None:
        p1 = s.post("/objects/browse", {"source": "ro", "object": "customers", "page": 1, "size": 10}).json()
        assert includes(p1, {"success": True, "page": 1, "size": 10, "rowCount": 10, "total": 250})
        assert p1["columns"] == ["id", "name", "email", "created_at", "balance", "big"]
        p3 = s.post("/objects/browse", {"source": "ro", "object": "customers", "page": 3, "size": 100}).json()
        assert p3["rowCount"] == 50
        count = s.post("/objects/count", {"source": "ro", "object": "customers"}).json()
        assert includes(count, {"object": "customers", "count": 250, "estimated": False})

    def test_sorts_ascending_and_descending_on_a_described_field_only(self, s: RealServer) -> None:
        asc = s.post("/objects/browse", {"source": "ro", "object": "customers", "size": 3, "sort": {"field": "id"}}).json()
        desc = s.post("/objects/browse", {"source": "ro", "object": "customers", "size": 3, "sort": {"field": "id", "descending": True}}).json()
        assert [r[0] for r in asc["rows"]] == [1, 2, 3]
        assert [r[0] for r in desc["rows"]] == [250, 249, 248]
        bad = s.post("/objects/browse", {"source": "ro", "object": "customers", "sort": {"field": "id; DROP TABLE x"}})
        assert bad.status_code == 200
        assert bad.json()["success"] is False

    def test_returns_only_the_fields_the_source_does_not_drop(self, s: RealServer) -> None:
        res = s.post("/objects/browse", {"source": "restricted", "object": "customers", "size": 2}).json()
        assert res["columns"] == ["id", "name", "email", "created_at", "big"]
        assert len(res["rows"][0]) == 5
        described = s.get("/objects/describe?source=restricted&object=customers").json()
        assert "balance" not in [f["name"] for f in described["fields"]]
        # a dropped column is removed from results, not refused
        executed = first_set(run(s, "restricted", "SELECT id, balance FROM customers ORDER BY id LIMIT 1"))
        assert executed["columns"] == ["id"]
        assert executed["rows"] == [[1]]

    def test_browses_a_name_with_a_space_and_a_schema_qualified_one(self, s: RealServer) -> None:
        items = s.post("/objects/browse", {"source": "ro", "object": "order items", "size": 5}).json()
        assert items["success"] is True
        assert "payload" in items["columns"]
        payload = items["rows"][0][items["columns"].index("payload")]
        assert isinstance(payload["$binary"], str) and isinstance(payload["size"], int)
        orders = s.post("/objects/browse", {"source": "ro", "object": "sales.orders", "size": 3}).json()
        assert len(orders["rows"]) == 3
        assert isinstance(orders["rows"][0][orders["columns"].index("meta")], dict)

    def test_answers_unknown_object_for_an_object_that_is_not_listed(self, s: RealServer) -> None:
        res = s.post("/objects/browse", {"source": "ro", "object": "nope", "size": 3})
        assert res.status_code == 404
        assert res.json()["errorCode"] == "unknown_object"


class TestExecute:
    def test_runs_a_read_and_names_the_column_types(self, s: RealServer) -> None:
        res = run(s, "ro", "SELECT id, name, balance, big, created_at FROM customers ORDER BY id LIMIT 2")
        assert res["success"] is True
        item = first_set(res)
        assert item["columns"] == ["id", "name", "balance", "big", "created_at"]
        assert item["columnTypes"] == ["int4", "text", "numeric", "int8", "timestamptz"]
        assert item["rowCount"] == 2

    def test_carries_values_json_cannot_64_bit_integers_decimals_binary_dates_jsonb_null(self, s: RealServer) -> None:
        big = first_set(run(s, "ro", "SELECT big, balance, created_at FROM customers ORDER BY id LIMIT 1"))
        assert big["rows"][0][0] == "9007199254740994"
        assert big["rows"][0][1] == "13.37"
        assert matches(r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{3}Z$", big["rows"][0][2])
        mixed = first_set(run(
            s, "ro",
            "SELECT 9007199254740993::bigint AS a, 12345678901234567890.123456789::numeric AS b, '\\xdeadbeef'::bytea AS c, "
            "'{\"a\":[1,{\"b\":null}]}'::jsonb AS d, NULL::text AS e, 42::bigint AS f, '2026-01-02'::date AS g, 1.5::float8 AS h",
        ))
        assert mixed["rows"][0] == ["9007199254740993", "12345678901234567890.123456789", {"$binary": "3q2+7w==", "size": 4}, {"a": [1, {"b": None}]}, None, 42, "2026-01-02", 1.5]
        assert mixed["columnTypes"] == ["int8", "numeric", "bytea", "jsonb", "text", "int8", "date", "float8"]

    def test_keeps_two_columns_with_the_same_name(self, s: RealServer) -> None:
        item = first_set(run(s, "ro", "SELECT c.id, o.id FROM customers c JOIN sales.orders o ON o.customer_id = c.id ORDER BY o.id LIMIT 2"))
        assert item["columns"] == ["id", "id"]
        assert len(item["rows"][0]) == 2
        assert isinstance(item["rows"][0], list)

    def test_binds_named_parameters(self, s: RealServer) -> None:
        res = run(s, "ro", "SELECT id, name FROM customers WHERE id = @id OR name = @name ORDER BY id", parameters={"id": 2, "name": "Customer 5"})
        assert first_set(res)["rows"] == [[2, "Customer 2"], [5, "Customer 5"]]

    def test_binds_parameters_that_arrive_as_text(self, s: RealServer) -> None:
        res = run(s, "ro", "SELECT id FROM customers WHERE id = @id AND created_at < @when", parameters={"id": "2", "when": "2100-01-01T00:00:00Z"})
        assert first_set(res)["rows"] == [[2]]

    def test_returns_every_statement_of_a_batch_as_its_own_set(self, s: RealServer) -> None:
        res = run(s, "ro", "SELECT 1 AS a; SELECT 2 AS b, 3 AS c")
        assert len(res["results"]) == 2
        assert includes(res["results"][1], {"columns": ["b", "c"], "rows": [[2, 3]]})

    def test_returns_the_sets_that_completed_and_rolls_everything_back_when_a_statement_in_the_middle_fails(self, s: RealServer) -> None:
        before = count_items()
        res = run(s, "rw", "INSERT INTO public.it_py_items (label, qty) VALUES ('batch', 1); SELECT 1 AS ok; SELECT 1/0; INSERT INTO public.it_py_items (label, qty) VALUES ('batch2', 2)")
        assert res["success"] is False
        assert matches("(?i)division by zero", res["error"])
        # the failing statement carries the error; the one after it is reported as not run
        assert len(res["results"]) == 4
        assert res["results"][2]["error"] and res["results"][3]["error"] and res["results"][3]["rowCount"] == 0
        assert includes(res["results"][1], {"columns": ["ok"], "rows": [[1]]})
        assert count_items() == before

    def test_stops_reading_at_max_rows_and_does_not_ask_the_database_for_the_rest(self, s: RealServer) -> None:
        started = time.monotonic()
        item = first_set(run(s, "ro", "SELECT g FROM generate_series(1, 50000000) g"))
        assert item["rowCount"] == 1000
        assert item["truncated"] is True
        assert time.monotonic() - started < 5

    def test_refuses_a_sleep_on_a_read_only_source(self, s: RealServer) -> None:
        assert run(s, "ro", "SELECT pg_sleep(1)")["success"] is False

    def test_keeps_a_time_without_zone_and_a_date_as_the_database_wrote_them(self, s: RealServer) -> None:
        item = first_set(run(s, "ro", "SELECT TIMESTAMP '2026-01-02 03:04:05.678' AS t, DATE '2026-01-02' AS d, 'infinity'::date IS NOT NULL AS ok"))
        assert item["rows"][0][0] == "2026-01-02T03:04:05.678Z"
        assert item["rows"][0][1] == "2026-01-02"


class TestWrites:
    def test_inserts_updates_and_deletes_with_affected_counts(self, s: RealServer) -> None:
        ins = run(s, "rw", "INSERT INTO public.it_py_items (label, qty) VALUES ('w1', 10), ('w2', 10), ('w3', 11)")
        assert includes(ins, {"success": True, "affectedRows": 3})
        assert run(s, "rw", "UPDATE public.it_py_items SET qty = 99 WHERE qty = 10")["affectedRows"] == 2
        assert sql("SELECT count(*)::int AS n FROM public.it_py_items WHERE qty = 99")[0]["n"] == 2
        assert run(s, "rw", "DELETE FROM public.it_py_items WHERE label LIKE 'w%'")["affectedRows"] == 3

    def test_asks_for_confirmation_with_an_estimate_from_the_database_then_runs_the_confirmed_request(self, s: RealServer) -> None:
        query = "UPDATE public.it_py_items SET qty = qty + 100 WHERE qty <= 5"
        first = run(s, "rw", query, ask=True)
        assert includes(first, {"success": False, "errorCode": "confirmation_required"})
        statement = first["confirmation"]["statements"][0]
        assert isinstance(statement["kind"], str) and matches("it_py_items", statement["object"]) and statement["estimatedRows"] == 5
        assert sql("SELECT count(*)::int AS n FROM public.it_py_items WHERE qty > 100")[0]["n"] == 0
        second = run(s, "rw", query)
        assert includes(second, {"success": True, "affectedRows": 5})
        script("UPDATE public.it_py_items SET qty = qty - 100 WHERE qty > 100")

    def test_creates_and_drops_an_object_through_the_explorer(self, s: RealServer) -> None:
        assert run(s, "rw", "CREATE TABLE public.it_py_created (id int)")["success"] is True
        assert sql("SELECT to_regclass('public.it_py_created')::text AS t")[0]["t"] == "it_py_created"
        assert run(s, "rw", "DROP TABLE public.it_py_created")["success"] is True

    def test_refuses_a_write_on_the_read_only_source_and_leaves_the_data_alone(self, s: RealServer) -> None:
        before = sql("SELECT count(*)::int AS n, sum(qty)::int AS q FROM public.it_py_items")
        for query in ["INSERT INTO public.it_py_items (label, qty) VALUES ('x', 1)", "UPDATE public.it_py_items SET qty = 0", "DELETE FROM public.it_py_items", "DROP TABLE public.it_py_items", "TRUNCATE public.it_py_items"]:
            assert includes(run(s, "ro", query), {"success": False, "errorCode": "read_only"}), query
        assert sql("SELECT count(*)::int AS n, sum(qty)::int AS q FROM public.it_py_items") == before

    def test_refuses_a_write_that_hides_in_a_read_only_transaction_a_data_changing_cte(self, s: RealServer) -> None:
        before = count_items()
        res = run(s, "ro", "WITH d AS (DELETE FROM public.it_py_items RETURNING *) SELECT count(*) FROM d")
        assert res["success"] is False
        assert count_items() == before


class TestPolicyOnTheRestrictedSource:
    def test_lists_and_describes_only_the_allowed_objects(self, s: RealServer) -> None:
        listing = s.get("/objects?source=restricted&size=100").json()
        assert sorted(o["name"] for o in listing["items"]) == ["customers", "it_py_items"]
        assert s.get("/objects/describe?source=restricted&object=" + quote("order items")).status_code == 404
        assert s.post("/objects/browse", {"source": "restricted", "object": "sales.orders"}).status_code == 404

    def test_refuses_a_query_on_a_table_outside_allowed_objects(self, s: RealServer) -> None:
        for query in ["SELECT * FROM sales.orders", 'SELECT * FROM "order items"', "SELECT * FROM customers c JOIN sales.orders o ON o.customer_id = c.id"]:
            assert includes(run(s, "restricted", query), {"success": False, "errorCode": "object_not_allowed"}), query

    def test_masks_the_column_in_browse_execute_and_describe(self, s: RealServer) -> None:
        browse = s.post("/objects/browse", {"source": "restricted", "object": "customers", "size": 2}).json()
        assert [r[browse["columns"].index("email")] for r in browse["rows"]] == ["***", "***"]
        assert browse["rows"][0][browse["columns"].index("name")] == "Customer 1"
        exec_ = first_set(run(s, "restricted", "SELECT id, email FROM customers ORDER BY id LIMIT 2"))
        assert exec_["rows"] == [[1, "***"], [2, "***"]]
        aliased = run(s, "restricted", "SELECT email AS contact FROM customers LIMIT 1")
        assert "@example.com" not in json.dumps(aliased)
        star = first_set(run(s, "restricted", "SELECT * FROM customers LIMIT 1"))
        assert star["rows"][0][star["columns"].index("email")] == "***"
        described = s.get("/objects/describe?source=restricted&object=customers").json()
        assert next(f for f in described["fields"] if f["name"] == "email")["masked"] is True
        assert "@example.com" not in json.dumps(described["sample"])

    def test_refuses_a_function_that_runs_query_text(self, s: RealServer) -> None:
        res = run(s, "restricted", "SELECT query_to_xml('select * from sales.orders', true, true, '')")
        assert res["success"] is False


class TestExplain:
    def test_answers_a_plan_tree_for_an_indexed_query_and_for_a_full_scan(self, s: RealServer) -> None:
        indexed = s.post("/explain", {"source": "ro", "query": "SELECT * FROM it_py_big WHERE id = 5"}).json()
        assert indexed["format"] == "tree"
        assert "Index Scan" in json.dumps(indexed["plan"])
        plain = s.post("/explain", {"source": "ro", "query": "SELECT * FROM it_py_big WHERE label = 'big 5'"}).json()
        assert "Seq Scan" in json.dumps(plain["plan"])
        assert plain["raw"]

    def test_does_not_run_the_statement(self, s: RealServer) -> None:
        before = count_items()
        res = s.post("/explain", {"source": "rw", "query": "DELETE FROM public.it_py_items"})
        assert res.status_code == 200
        assert count_items() == before


class TestCancelAndTimeout:
    @staticmethod
    def active() -> int:
        # a capped read runs inside a cursor, so the sleeping statement is a FETCH and its text has no marker: count the sleepers
        return int(sql("SELECT count(*)::int AS n FROM pg_stat_activity WHERE wait_event = 'PgSleep' AND pid <> pg_backend_pid()")[0]["n"])

    def test_stops_a_slow_statement_on_cancel_and_the_database_stops_running_it(self, s: RealServer) -> None:
        request_id = rid("pg")
        pending = s.background(lambda: execute_confirming(s, {"source": "rw", "query": "SELECT pg_sleep(20)", "requestId": request_id}))
        assert wait_until(lambda: self.active() == 1, 4)
        started = time.monotonic()
        assert s.post("/cancel", {"requestId": request_id}).status_code == 204
        res = pending.result(timeout=10)
        assert time.monotonic() - started < 3
        assert includes(res, {"success": False, "errorCode": "cancelled"})
        assert wait_until(lambda: self.active() == 0, 4)

    def test_answers_404_for_a_request_id_that_is_not_running(self, s: RealServer) -> None:
        assert s.post("/cancel", {"requestId": rid("none")}).status_code == 404

    def test_answers_timeout_after_the_source_timeout_and_the_database_stopped_too(self, s: RealServer) -> None:
        started = time.monotonic()
        res = run(s, "short", "SELECT pg_sleep(20)")
        assert time.monotonic() - started < 4
        assert includes(res, {"success": False, "errorCode": "timeout"})
        assert wait_until(lambda: self.active() == 0, 4)

    def test_leaves_no_session_behind(self, s: RealServer) -> None:
        def busy() -> int:
            return int(sql("SELECT count(*)::int AS n FROM pg_stat_activity WHERE datname = current_database() AND pid <> pg_backend_pid() AND state <> 'idle'")[0]["n"])

        time.sleep(0.3)
        assert busy() == 0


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
            DataExplorerLanguage.SQL, lambda: PostgresDataExplorerProvider(URL or ""), {},
            data_dir=str(tmp_path_factory.mktemp("dx-pg-cap")), dialect="postgres", common={"export_max_rows": 1200},
        )
        capped = next(servers)
        try:
            res = capped.download({"source": "ro", "query": "SELECT id FROM it_py_big ORDER BY id", "format": "ndjson"})
            assert res.status_code == 200
            assert res.headers["x-qcli-export-max-rows"] == "1200"
            assert len(text_of(res).strip().split("\n")) == 1200
        finally:
            servers.close()

    def test_exports_a_with_read_and_a_text_with_into_on_the_writable_source_through_a_portal(self, s: RealServer) -> None:
        for query in (
            "WITH t AS (SELECT id, label FROM it_py_big) SELECT * FROM t ORDER BY id",
            "SELECT id, 'into' AS w FROM it_py_big ORDER BY id",
        ):
            res = s.download({"source": "rw", "query": query, "format": "ndjson"})
            assert res.status_code == 200
            assert len(text_of(res).strip().split("\n")) == 3500

    def test_refuses_to_export_a_statement_that_is_not_a_read_on_the_writable_source_too(self, s: RealServer) -> None:
        before = count_items()
        res = s.download({"source": "rw", "query": "DELETE FROM public.it_py_items", "format": "csv"})
        assert res.status_code == 200
        assert "json" in res.headers["content-type"]
        assert includes(json.loads(text_of(res)), {"success": False, "errorCode": "not_supported"})
        assert count_items() == before


# ── Relations and access ────────────────────────────────────────────

ROLE = "it_pyrel_ro"
PASSWORD = "it_pyrel_pw"


def _url_for(user: str, password: str) -> str:
    parts = urlsplit(URL or "")
    host = parts.hostname or ""
    port = f":{parts.port}" if parts.port else ""
    return urlunsplit((parts.scheme, f"{quote(user)}:{quote(password)}@{host}{port}", parts.path, parts.query, parts.fragment))


def _drop_role() -> None:
    if sql(f"SELECT 1 FROM pg_roles WHERE rolname = '{ROLE}'"):
        script(f"DROP OWNED BY {ROLE}", f"DROP ROLE {ROLE}")


@pytest.fixture(scope="module")
def rel(tmp_path_factory: pytest.TempPathFactory) -> Iterator[RealServer]:
    script("DROP TABLE IF EXISTS public.it_pyrel_child, public.it_pyrel_parent")
    _drop_role()
    script(
        "CREATE TABLE public.it_pyrel_parent (a int, b int, note text, PRIMARY KEY (a, b))",
        """CREATE TABLE public.it_pyrel_child (id int PRIMARY KEY, pa int, pb int, up int REFERENCES public.it_pyrel_child (id),
            FOREIGN KEY (pa, pb) REFERENCES public.it_pyrel_parent (a, b) ON DELETE CASCADE ON UPDATE SET NULL)""",
        f"CREATE ROLE {ROLE} LOGIN PASSWORD '{PASSWORD}'",
        f"GRANT USAGE ON SCHEMA public TO {ROLE}",
        f"GRANT SELECT ON public.customers TO {ROLE}",
    )
    common = {"language": DataExplorerLanguage.SQL, "dialect": "postgres"}
    # every source lists only the objects this fixture owns, so another schema in the database cannot change an exact list
    owned = ["customers", "public.customers", "order items", "public.order items", "paid_orders", "public.paid_orders", "sales.orders", "it_pyrel_child", "public.it_pyrel_child", "it_pyrel_parent", "public.it_pyrel_parent"]
    try:
        yield from start_server_with(
            [
                (PostgresDataExplorerProvider(URL or ""), {**common, "name": "adm", "allowed_objects": owned}),
                (PostgresDataExplorerProvider(URL or ""), {**common, "name": "allow", "allowed_objects": ["customers", "public.customers", "sales.orders"]}),
                (PostgresDataExplorerProvider(URL or ""), {**common, "name": "drop", "drop_columns": ["customer_id"], "allowed_objects": owned}),
                (PostgresDataExplorerProvider(_url_for(ROLE, PASSWORD)), {**common, "name": "ro", "allowed_objects": owned}),
            ],
            data_dir=str(tmp_path_factory.mktemp("dx-pg-rel")),
        )
    finally:
        script("DROP TABLE IF EXISTS public.it_pyrel_child, public.it_pyrel_parent")
        _drop_role()


class TestRelationsAndAccess:
    def test_lists_the_objects_named_as_objects_names_them_with_keys_and_the_foreign_keys_among_them(self, rel: RealServer) -> None:
        res = rel.get("/relations?source=adm")
        assert res.status_code == 200
        body = res.json()
        assert body["truncated"] is False

        def obj(name: str) -> Any:
            return next(o for o in body["objects"] if o["name"] == name)

        assert includes(obj("customers"), {"namespace": "public", "label": "customers", "type": "table"})
        assert includes(next(f for f in obj("customers")["fields"] if f["name"] == "id"), {"key": "primary", "nullable": False})
        assert next(f for f in obj("customers")["fields"] if f["name"] == "email")["key"] == "unique"
        assert includes(obj("sales.orders"), {"namespace": "sales", "label": "orders"})
        assert next(f for f in obj("sales.orders")["fields"] if f["name"] == "customer_id")["key"] == "foreign"
        assert obj("paid_orders")["type"] == "view"
        relations = body["relations"]

        def has(frm: dict[str, Any], to: dict[str, Any], **rules: str) -> bool:
            return any(r["from"] == frm and r["to"] == to and all(r.get(k) == v for k, v in rules.items()) for r in relations)

        assert has({"object": "order items", "fields": ["order_id"]}, {"object": "sales.orders", "fields": ["id"]}, onDelete="no action", onUpdate="no action")
        assert has({"object": "sales.orders", "fields": ["customer_id"]}, {"object": "customers", "fields": ["id"]})
        # a composite foreign key, in constraint order, with its rules
        assert has({"object": "it_pyrel_child", "fields": ["pa", "pb"]}, {"object": "it_pyrel_parent", "fields": ["a", "b"]}, onDelete="cascade", onUpdate="set null")
        # a table that references itself
        assert has({"object": "it_pyrel_child", "fields": ["up"]}, {"object": "it_pyrel_child", "fields": ["id"]})
        assert [f["name"] for f in obj("it_pyrel_parent")["fields"] if f.get("key") == "primary"] == ["a", "b"]

    def test_narrows_by_namespace_and_limit_leaving_out_relations_whose_other_end_is_not_listed(self, rel: RealServer) -> None:
        sales = rel.get("/relations?source=adm&namespace=sales").json()
        assert [o["name"] for o in sales["objects"]] == ["sales.orders"]
        assert sales["relations"] == []
        one = rel.get("/relations?source=adm&limit=1").json()
        assert len(one["objects"]) == 1
        assert one["truncated"] is True
        search = rel.get("/relations?source=adm&q=it_pyrel").json()
        assert [o["name"] for o in search["objects"]] == ["it_pyrel_child", "it_pyrel_parent"]
        assert len(search["relations"]) == 2

    def test_applies_allowed_objects_and_drop_columns(self, rel: RealServer) -> None:
        allowed = rel.get("/relations?source=allow").json()
        assert [o["name"] for o in allowed["objects"]] == ["customers", "sales.orders"]
        assert len(allowed["relations"]) == 1
        assert allowed["relations"][0]["from"]["object"] == "sales.orders"
        dropped = rel.get("/relations?source=drop").json()
        assert "customer_id" not in [f["name"] for f in next(o for o in dropped["objects"] if o["name"] == "sales.orders")["fields"]]
        assert not any(r["from"]["object"] == "sales.orders" for r in dropped["relations"])
        assert any(r["from"]["object"] == "order items" for r in dropped["relations"])

    def test_describes_a_superuser_everything_with_the_roles_the_grants_and_the_read_only_note(self, rel: RealServer) -> None:
        res = rel.get("/access?source=adm&refresh=true").json()
        assert includes(res, {"source": "adm", "account": {"name": "postgres", "database": "postgres", "superuser": True}, "readOnlySource": True})
        assert res["server"]["product"] == "PostgreSQL"
        assert res["summary"] == {"read": "all", "write": "all", "ddl": "yes", "admin": "yes"}
        assert isinstance(res["roles"], list)
        assert isinstance(res["grants"], list)
        assert res["objects"]["total"] >= 5
        privileges = next(o for o in res["objects"]["items"] if o["object"] == "sales.orders")["privileges"]
        assert {"select", "insert", "update", "delete"} <= set(privileges)
        assert "The source is read-only here although the account may write." in res["notes"]

    def test_describes_an_account_that_may_read_one_table_read_some_write_none_that_table_only(self, rel: RealServer) -> None:
        res = rel.get("/access?source=ro&refresh=true").json()
        assert includes(res["account"], {"name": ROLE, "database": "postgres", "superuser": False})
        assert res["summary"] == {"read": "some", "write": "none", "ddl": "no", "admin": "no"}
        assert res["objects"] == {"items": [{"object": "customers", "namespace": "public", "privileges": ["select"]}], "total": 1}
        assert f'GRANT SELECT ON "public"."customers" TO "{ROLE}"' in res["grants"]
        assert res["notes"] == []
        # the account sees only what it may read, so a diagram of it holds that table alone
        diagram = rel.get("/relations?source=ro").json()
        assert [o["name"] for o in diagram["objects"]] == ["customers"]
        assert diagram["relations"] == []

    def test_narrows_the_summary_to_allowed_objects(self, rel: RealServer) -> None:
        res = rel.get("/access?source=allow&refresh=true").json()
        assert sorted(o["object"] for o in res["objects"]["items"]) == ["customers", "sales.orders"]
        assert res["objects"]["total"] == 2


class TestFinalFixes:
    """The row cap holds for statements a cursor cannot wrap, and parameters of the typed kinds stay exact."""

    INSERTING = "WITH ins AS (INSERT INTO public.it_pyf_log SELECT g FROM generate_series(1, 5000) g RETURNING n) SELECT n FROM ins"

    def test_a_data_modifying_with_of_5000_rows_answers_the_cap_and_still_inserts_them_all(self, s: RealServer) -> None:
        sql("TRUNCATE public.it_pyf_log")
        item = first_set(run(s, "rw", self.INSERTING))
        assert item["rowCount"] == 1000 and item["truncated"] is True
        assert int(sql("SELECT count(*)::int AS n FROM public.it_pyf_log")[0]["n"]) == 5000

    def test_the_provider_reads_at_most_the_cap_plus_one_of_a_returning_statement(self) -> None:
        import asyncio

        from qodalis_cli_server_abstractions import DataExplorerExecutionContext, DataExplorerProviderOptions

        sql("TRUNCATE public.it_pyf_log")
        options = DataExplorerProviderOptions(name="rw", description="d", language=DataExplorerLanguage.SQL, read_only=False)
        for text in (self.INSERTING, "INSERT INTO public.it_pyf_log SELECT g FROM generate_series(1, 5000) g RETURNING n"):
            sql("TRUNCATE public.it_pyf_log")
            context = DataExplorerExecutionContext(query=text, parameters={}, options=options, signal=None, max_rows=100)
            result = asyncio.run(PostgresDataExplorerProvider(URL or "").execute_async(context))
            assert result.success, result.error
            assert result.row_count == 100 or result.row_count == 101
            assert int(sql("SELECT count(*)::int AS n FROM public.it_pyf_log")[0]["n"]) == 5000

    def test_explain_and_show_are_read_through_the_same_bound(self, s: RealServer) -> None:
        assert run(s, "ro", "SHOW server_version")["success"] is True
        assert first_set(run(s, "ro", "EXPLAIN SELECT 1"))["rowCount"] >= 1

    def test_a_bigint_and_a_numeric_parameter_stay_exact(self, s: RealServer) -> None:
        res = run(
            s, "ro", "SELECT @a::text AS a, @b::text AS b", parameters={"a": "9007199254740993", "b": "12345678901234567890.123456789"},
            parameterTypes={"a": "integer", "b": "decimal"},
        )
        assert first_set(res)["rows"] == [["9007199254740993", "12345678901234567890.123456789"]]


class TestMcpParameterTypes:
    """The MCP tools bind a typed number exactly against the real database (objects ``it_pyf_``, dropped with the module)."""

    BIG, DEC = "9007199254740993", "12345678901234567890.123456789"

    @staticmethod
    def tool(s: RealServer, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        res = s.client.post(
            "/api/qcli/mcp", headers={"Accept": "application/json, text/event-stream"},
            json={"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": name, "arguments": arguments}},
        )
        assert res.status_code == 200, res.text
        return dict(res.json()["result"])

    def test_data_query_and_data_export_bind_exact_numbers_and_a_bad_literal_runs_nothing(self, s: RealServer) -> None:
        query = "SELECT @a::text AS a, @b::text AS b"
        args = {"source": "ro", "query": query, "parameters": {"a": self.BIG, "b": self.DEC}, "parameterTypes": {"a": "integer", "b": "decimal"}}
        result = self.tool(s, "data_query", args)
        assert result["isError"] is False and result["structuredContent"]["rows"] == [[self.BIG, self.DEC]]
        exported = self.tool(s, "data_export", {**args, "format": "csv"})
        assert self.BIG in exported["content"][0]["text"] and self.DEC in exported["content"][0]["text"]
        bad = self.tool(s, "data_query", {**args, "parameters": {"a": "12abc", "b": "1"}})
        assert bad["isError"] is True and bad["structuredContent"]["errorCode"] == "invalid_parameter"

    def test_a_write_through_the_mcp_path_is_confirmed_with_the_token_and_binds_the_exact_number(self, s: RealServer) -> None:
        sql("TRUNCATE public.it_pyf_log")
        args = {"source": "rw", "query": "INSERT INTO public.it_pyf_log (n) VALUES ((@n::int8 % 1000)::int)", "parameters": {"n": self.BIG}, "parameterTypes": {"n": "integer"}}
        asked = self.tool(s, "data_query", args)
        assert asked["structuredContent"]["errorCode"] == "confirmation_required"
        done = self.tool(s, "data_query", {**args, "confirmationToken": asked["structuredContent"]["confirmation"]["token"]})
        assert done["isError"] is False
        assert int(sql("SELECT n FROM public.it_pyf_log")[0]["n"]) == 9007199254740993 % 1000
