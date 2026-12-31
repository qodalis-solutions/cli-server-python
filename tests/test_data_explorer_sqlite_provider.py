"""The SQLite data explorer provider against real database files (a temp directory): the workbench operations (objects,
describe, browse, count, explain, batches, export), awkward names, values JSON cannot carry, the row cap pushed down, and
the thread that runs the work (cancel with ``interrupt()``, a free event loop).  Then through the executor, the routes and
the plugin entry.  A port of the Node reference's data-explorer-sqlite-provider tests (spec: web-cli
docs/superpowers/specs/2026-12-26-data-explorer-workbench-design.md)."""

from __future__ import annotations

import asyncio
import re
import shutil
import sqlite3
import time
from pathlib import Path
from typing import Any, Iterator

import pytest
from fastapi.testclient import TestClient

from .data_explorer_fakes import execute_confirmed, opts

from qodalis_server import QdServerOptions, create_qd_server
from qodalis_server_data_explorer import (
    DataExplorerBrowseCall,
    DataExplorerExecutor,
    DataExplorerExplainRequest,
    DataExplorerRegistry,
)
from qodalis_server_data_explorer_sql import SqlDataExplorerProvider
from qodalis_server_data_explorer_sql import plugin as sql_entry
from qodalis_server_data_explorer_sql.sql_engine import Cancelled, quote_ident
from qodalis_server_abstractions import (
    DataExplorerBrowseRequest,
    DataExplorerExecutionContext,
    DataExplorerObject,
    DataExplorerObjectsRequest,
    DataExplorerOperationContext,
)

DE = "/api/qd/data-explorer"
AWKWARD = 'we"ird'
BIG = 9007199254740993

FOREVER = "WITH RECURSIVE c(n) AS (SELECT 1 UNION ALL SELECT n + 1 FROM c WHERE n < 100000000000) SELECT MAX(n) FROM c"

SEED = f"""
CREATE TABLE customers (id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL, email TEXT UNIQUE);
CREATE TABLE orders (id INTEGER PRIMARY KEY, customer_id INTEGER NOT NULL REFERENCES customers(id), total REAL DEFAULT 0, status TEXT);
CREATE INDEX orders_status ON orders (status) WHERE status IS NOT NULL;
CREATE TABLE "order items" (id INTEGER PRIMARY KEY, order_id INTEGER, sku TEXT);
CREATE TABLE {quote_ident(AWKWARD)} (k TEXT, v TEXT);
CREATE TABLE kv (k TEXT NOT NULL, v TEXT, PRIMARY KEY (k)) WITHOUT ROWID;
CREATE TABLE files (id INTEGER PRIMARY KEY, data BLOB);
CREATE TABLE nums (n INTEGER);
CREATE TABLE plain (a TEXT, b INTEGER);
CREATE TABLE big (id INTEGER PRIMARY KEY, label TEXT);
CREATE VIEW big_orders AS SELECT id, total FROM orders WHERE total > 10;
INSERT INTO customers (name, email) VALUES ('ann', 'ann@x.io'), ('bob', 'bob@x.io'), ('cyd', NULL);
INSERT INTO orders (customer_id, total, status) VALUES (1, 5, 'open'), (1, 20, 'paid'), (2, 30, NULL);
INSERT INTO "order items" (order_id, sku) VALUES (1, 'a-1'), (1, 'b-2');
INSERT INTO {quote_ident(AWKWARD)} VALUES ('x', 'y');
INSERT INTO kv VALUES ('b', '2'), ('a', '1');
INSERT INTO files VALUES (1, x'00ff10');
INSERT INTO plain VALUES ('z', 1), ('y', 2);
WITH RECURSIVE c(n) AS (SELECT 1 UNION ALL SELECT n + 1 FROM c WHERE n < 5000) INSERT INTO big SELECT n, 'row ' || n FROM c;
"""


@pytest.fixture(scope="module")
def folder(tmp_path_factory: pytest.TempPathFactory) -> Path:
    return tmp_path_factory.mktemp("qd-sqlite-provider")


@pytest.fixture(scope="module")
def file(folder: Path) -> str:
    path = str(folder / "data.db")
    db = sqlite3.connect(path)
    db.executescript(SEED)
    db.execute("INSERT INTO nums VALUES (?)", (BIG,))
    db.commit()
    db.close()
    return path


def options(**extra: Any) -> Any:
    values: dict[str, Any] = {"name": "lite", "description": "SQLite", "dialect": "sqlite", "read_only": True}
    values.update(extra)
    return opts(**values)


def ctx(query: str, read_only: bool = True, **extra: Any) -> DataExplorerExecutionContext:
    values: dict[str, Any] = {"query": query, "parameters": {}, "options": options(read_only=read_only), "max_rows": 1000}
    values.update(extra)
    return DataExplorerExecutionContext(**values)


def op(read_only: bool = True, max_rows: int = 1000, signal: Any = None) -> DataExplorerOperationContext:
    return DataExplorerOperationContext(options=options(read_only=read_only), max_rows=max_rows, signal=signal)


def obj(name: str, kind: str = "table") -> DataExplorerObject:
    return DataExplorerObject(name=name, label=name, type=kind)


def writable_copy(file: str, folder: Path, name: str) -> str:
    target = str(folder / name)
    shutil.copyfile(file, target)
    return target


def scalar(path: str, sql: str) -> Any:
    db = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    try:
        return db.execute(sql).fetchone()[0]
    finally:
        db.close()


def names_of(plan_node: Any) -> list[str]:
    labels = [plan_node.label]
    for child in plan_node.children:
        labels.extend(names_of(child))
    return labels


class TestCapabilitiesAndSchema:
    def test_declares_browse_by_page_with_sort_parameters_and_database_cancel(self, file: str) -> None:
        # Node cancels by request (a worker is ended); Python stops the statement on the database with interrupt()
        assert SqlDataExplorerProvider(file).capabilities == {"browse": "page", "browse_sort": True, "cancel": "database", "parameters": True}

    async def test_lists_tables_and_views_in_lower_case_without_sqlite_internals_with_columns_and_primary_keys(self, file: str) -> None:
        schema = await SqlDataExplorerProvider(file).get_schema_async(options())
        names = [t.name for t in schema.tables]
        for expected in ("customers", "orders", "order items", AWKWARD, "kv", "big_orders"):
            assert expected in names
        assert not any(n.startswith("sqlite_") for n in names)
        assert next(t for t in schema.tables if t.name == "big_orders").type == "view"
        assert next(t for t in schema.tables if t.name == "customers").type == "table"
        orders = next(t for t in schema.tables if t.name == "orders")
        assert [(c.name, c.type, c.nullable, c.primary_key) for c in orders.columns] == [
            ("id", "INTEGER", True, True),
            ("customer_id", "INTEGER", False, False),
            ("total", "REAL", True, False),
            ("status", "TEXT", True, False),
        ]


class TestDescribe:
    async def test_reads_fields_keys_references_indexes_and_properties(self, file: str) -> None:
        details = await SqlDataExplorerProvider(file).describe_object_async(obj("orders"), op())
        fields = [(f.name, f.type, f.nullable, f.key, f.default) for f in details.fields]
        assert fields == [
            ("id", "INTEGER", False, "primary", None),
            ("customer_id", "INTEGER", False, "foreign", None),
            ("total", "REAL", True, None, "0"),
            ("status", "TEXT", True, None, None),
        ]
        assert details.fields[1].references == {"object": "customers", "field": "id"}
        assert [(r.fields, r.object, r.referenced_fields) for r in details.references] == [(["customer_id"], "customers", ["id"])]
        partial = next(i for i in details.indexes if i.name == "orders_status")
        assert (partial.fields, partial.unique, partial.primary, partial.type) == (["status"], False, False, "partial")
        # An INTEGER PRIMARY KEY has no index of its own: listed as the table's key
        key = next(i for i in details.indexes if i.name == "PRIMARY KEY")
        assert (key.fields, key.unique, key.primary, key.type) == (["id"], True, True, None)
        assert {"name": "rows", "value": "3"} in [{"name": p.name, "value": p.value} for p in details.properties]
        assert re.match(r"^CREATE TABLE orders", next(p for p in details.properties if p.name == "sql").value)

    async def test_lists_a_unique_index_and_a_primary_key_index(self, file: str) -> None:
        provider = SqlDataExplorerProvider(file)
        customers = await provider.describe_object_async(obj("customers"), op())
        email = next(f for f in customers.fields if f.name == "email")
        assert email.key == "unique" and email.nullable is True
        assert any(i.unique and not i.primary and i.fields[0] == "email" for i in customers.indexes)
        kv = await provider.describe_object_async(obj("kv"), op())
        assert any(i.fields == ["k"] and i.primary and i.unique for i in kv.indexes)
        assert kv.fields[0].name == "k" and kv.fields[0].key == "primary" and kv.fields[0].nullable is False

    async def test_describes_names_that_are_not_plain_identifiers_a_view_and_refuses_an_unknown_object(self, file: str) -> None:
        provider = SqlDataExplorerProvider(file)
        assert [f.name for f in (await provider.describe_object_async(obj("order items"), op())).fields] == ["id", "order_id", "sku"]
        assert [f.name for f in (await provider.describe_object_async(obj(AWKWARD), op())).fields] == ["k", "v"]
        view = await provider.describe_object_async(obj("big_orders", "view"), op())
        assert [f.name for f in view.fields] == ["id", "total"]
        assert re.match(r"^CREATE VIEW big_orders", next(p for p in view.properties if p.name == "definition").value)
        assert not any(p.name == "rows" for p in view.properties)
        for name in ("nope", 'x"; DROP TABLE customers; --', "customers' OR '1'='1", "sqlite_master;"):
            with pytest.raises(Exception, match="Unknown object"):
                await provider.describe_object_async(obj(name), op())
        assert (await provider.execute_async(ctx("SELECT COUNT(*) AS n FROM customers"))).rows == [[3]]


class TestBrowseAndCount:
    async def test_pages_with_a_total_column_types_and_arrays(self, file: str) -> None:
        provider = SqlDataExplorerProvider(file)
        first = await provider.browse_object_async(obj("big"), DataExplorerBrowseRequest(object="big", page=1, size=10), None, op())
        assert first.columns == ["id", "label"]
        assert first.column_types == ["integer", "text"]
        assert (first.row_count, first.page, first.size, first.total) == (10, 1, 10, 5000)
        assert first.rows[0] == [1, "row 1"]
        third = await provider.browse_object_async(obj("big"), DataExplorerBrowseRequest(object="big", page=3, size=10), None, op())
        assert third.rows[0][0] == 21

    async def test_sorts_by_a_field_ascending_or_descending_with_a_stable_order(self, file: str) -> None:
        provider = SqlDataExplorerProvider(file)
        desc = await provider.browse_object_async(
            obj("orders"), DataExplorerBrowseRequest(object="orders", size=10, sort={"field": "total", "descending": True}), None, op(),
        )
        assert [r[2] for r in desc.rows] == [30, 20, 5]
        asc = await provider.browse_object_async(
            obj("customers"), DataExplorerBrowseRequest(object="customers", sort={"field": "name"}), ["name", "id"], op(),
        )
        assert asc.columns == ["name", "id"]
        assert [r[0] for r in asc.rows] == ["ann", "bob", "cyd"]

    async def test_refuses_a_sort_field_or_a_field_that_is_not_a_column_however_it_is_spelled(self, file: str) -> None:
        provider = SqlDataExplorerProvider(file)
        for field in ("nope", "name; DROP TABLE customers", 'name"', "rowid", "1"):
            with pytest.raises(Exception, match="not a column"):
                await provider.browse_object_async(
                    obj("customers"), DataExplorerBrowseRequest(object="customers", sort={"field": field}), None, op(),
                )
        with pytest.raises(Exception, match="Unknown column"):
            await provider.browse_object_async(obj("customers"), DataExplorerBrowseRequest(object="customers"), ["name, (SELECT 1)"], op())
        assert (await provider.execute_async(ctx("SELECT COUNT(*) AS n FROM customers"))).rows == [[3]]

    async def test_quotes_awkward_names_in_browse_and_count_and_reads_a_without_rowid_table_and_a_view(self, file: str) -> None:
        provider = SqlDataExplorerProvider(file)

        async def browse(name: str, kind: str = "table", **extra: Any) -> Any:
            return await provider.browse_object_async(obj(name, kind), DataExplorerBrowseRequest(object=name, **extra), None, op())

        assert (await browse("order items")).rows == [[1, 1, "a-1"], [2, 1, "b-2"]]
        assert (await browse(AWKWARD)).rows == [["x", "y"]]
        assert [r[0] for r in (await browse("kv")).rows] == ["a", "b"]
        assert [r[1] for r in (await browse("plain", sort={"field": "b", "descending": True})).rows] == [2, 1]
        assert (await browse("big_orders", "view")).total == 2
        assert await provider.count_object_async(obj("order items"), op()) == (2, False)
        assert await provider.count_object_async(obj(AWKWARD), op()) == (1, False)
        assert await provider.count_object_async(obj("big"), op()) == (5000, False)
        with pytest.raises(Exception, match="Unknown object"):
            await provider.count_object_async(obj('x"; DROP TABLE customers; --'), op())
        with pytest.raises(Exception, match="Unknown object"):
            await browse("nope")


class TestExecute:
    async def test_keeps_both_columns_of_one_name_and_both_values(self, file: str) -> None:
        res = await SqlDataExplorerProvider(file).execute_async(
            ctx("SELECT c.id, o.id FROM customers c JOIN orders o ON o.customer_id = c.id ORDER BY o.id"),
        )
        assert res.success is True
        assert res.columns == ["id", "id"]
        assert res.rows == [[1, 1], [1, 2], [2, 3]]

    async def test_answers_the_columns_of_an_empty_result_and_the_declared_types(self, file: str) -> None:
        res = await SqlDataExplorerProvider(file).execute_async(ctx("SELECT id, name, 1 + 1 AS two FROM customers WHERE 0"))
        assert res.columns == ["id", "name", "two"]
        assert res.column_types == ["integer", "text", None]
        assert res.rows == []

    async def test_returns_an_integer_beyond_2_53_as_an_int_and_a_string_through_the_executor(self, file: str) -> None:
        provider = SqlDataExplorerProvider(file)
        res = await provider.execute_async(ctx("SELECT n FROM nums"))
        assert res.rows == [[BIG]]
        registry = DataExplorerRegistry()
        registry.register(provider, options())
        via_executor = await DataExplorerExecutor(registry).execute_async({"source": "lite", "query": "SELECT n, 5 AS five FROM nums"})
        assert via_executor.rows == [["9007199254740993", 5]]
        assert via_executor.column_types == ["integer", "number"]

    async def test_returns_a_blob_as_bytes_and_as_binary_with_size_through_the_executor(self, file: str) -> None:
        provider = SqlDataExplorerProvider(file)
        res = await provider.execute_async(ctx("SELECT data FROM files"))
        cell = res.rows[0][0]
        assert isinstance(cell, bytes)
        assert list(cell) == [0, 255, 16]
        registry = DataExplorerRegistry()
        registry.register(provider, options())
        via_executor = await DataExplorerExecutor(registry).execute_async({"source": "lite", "query": "SELECT data FROM files"})
        assert via_executor.rows == [[{"$binary": "AP8Q", "size": 3}]]

    async def test_stops_reading_at_max_rows_plus_one_the_rest_is_never_read(self, file: str) -> None:
        provider = SqlDataExplorerProvider(file)
        table = await provider.execute_async(ctx("SELECT id FROM big", max_rows=10))
        assert len(table.rows) == 11
        # A query that never ends if it were read whole: only a reader that stops can answer
        endless = await provider.execute_async(
            ctx("WITH RECURSIVE c(n) AS (SELECT 1 UNION ALL SELECT n + 1 FROM c WHERE n < 1000000000000) SELECT n FROM c", max_rows=10),
        )
        assert len(endless.rows) == 11
        # Without a limit the whole table comes back
        assert len((await provider.execute_async(ctx("SELECT id FROM big", max_rows=None))).rows) == 5000

    async def test_answers_a_write_with_affected_rows_and_no_rows_a_read_only_source_refuses_it(self, file: str, folder: Path) -> None:
        writable = writable_copy(file, folder, "writable.db")
        provider = SqlDataExplorerProvider(writable)
        update = await provider.execute_async(ctx("UPDATE orders SET status = 'x' WHERE total > 10", read_only=False))
        assert (update.success, update.columns, update.rows, update.row_count, update.affected_rows) == (True, [], [], 0, 2)
        ddl = await provider.execute_async(ctx("CREATE TABLE made (a)", read_only=False))
        assert (ddl.success, ddl.affected_rows, ddl.rows) == (True, 0, [])
        refused = await provider.execute_async(ctx("UPDATE orders SET status = 'y'", read_only=True))
        assert refused.success is False
        assert re.search(r"readonly|read-only|query_only", refused.error or "", re.I)
        assert scalar(writable, "SELECT COUNT(*) AS n FROM orders WHERE status = 'x'") == 2

    async def test_binds_named_parameters_expands_arrays_and_reports_a_missing_one(self, file: str) -> None:
        provider = SqlDataExplorerProvider(file)
        res = await provider.execute_async(
            ctx("SELECT name FROM customers WHERE id IN (@ids) AND name != :skip ORDER BY id", parameters={"ids": [1, 2, 3], "skip": "bob"}),
        )
        assert res.rows == [["ann"], ["cyd"]]
        attack = await provider.execute_async(
            ctx("SELECT COUNT(*) AS n FROM customers WHERE name = @n", parameters={"n": "'; DROP TABLE customers; --"}),
        )
        assert attack.rows == [[0]]
        missing = await provider.execute_async(ctx("SELECT @a, @b", parameters={"a": 1}))
        assert (missing.success, missing.error_code) == (False, "missing_parameter")

    async def test_answers_a_sql_error_in_the_result(self, file: str) -> None:
        res = await SqlDataExplorerProvider(file).execute_async(ctx("SELECT * FROM nope"))
        assert (res.success, res.columns, res.rows) == (False, None, [])
        assert re.search(r"no such table", res.error or "")


class TestBatches:
    async def test_runs_three_statements_on_a_read_only_source_in_one_transaction_and_returns_three_sets(self, file: str) -> None:
        provider = SqlDataExplorerProvider(file)
        statements = ["SELECT COUNT(*) AS n FROM customers", "SELECT name FROM customers ORDER BY id", "SELECT 1 + 1 AS two"]
        sets = await provider.execute_batch_async(ctx("script"), statements)
        assert len(sets) == 3
        assert [s.statement for s in sets] == statements
        assert sets[0].rows == [[3]]
        assert sets[1].columns == ["name"] and sets[1].row_count == 3
        assert sets[2].rows == [[2]]
        assert isinstance(sets[0].execution_time, int)
        # One transaction: a statement that begins another one fails and says which
        with pytest.raises(Exception, match=r"Statement 2 failed.*within a transaction"):
            await provider.execute_batch_async(ctx("script"), ["SELECT 1", "BEGIN", "SELECT 3"])

    async def test_applies_the_row_cap_to_every_set_and_binds_a_parameter_only_to_the_statements_that_use_it(self, file: str) -> None:
        sets = await SqlDataExplorerProvider(file).execute_batch_async(
            ctx("script", max_rows=2, parameters={"lo": 4990}), ["SELECT id FROM big WHERE id > @lo", "SELECT id FROM big"],
        )
        assert [len(s.rows) for s in sets] == [3, 3]

    async def test_returns_the_sets_that_completed_with_the_error_of_a_failing_statement_and_rolls_a_writable_source_back(
        self, file: str, folder: Path,
    ) -> None:
        writable = writable_copy(file, folder, "batch-fail.db")
        provider = SqlDataExplorerProvider(writable)
        with pytest.raises(Exception) as caught:
            await provider.execute_batch_async(
                ctx("script", read_only=False),
                ["INSERT INTO customers (name) VALUES ('new')", "SELECT * FROM nope", "INSERT INTO customers (name) VALUES ('never')"],
            )
        error = caught.value
        assert re.match(r"^Statement 2 failed: .*no such table", str(error))
        assert len(error.results) == 1  # type: ignore[attr-defined]
        assert (error.results[0].affected_rows, error.results[0].rows) == (1, [])  # type: ignore[attr-defined]
        assert scalar(writable, "SELECT COUNT(*) AS n FROM customers") == 3

    async def test_commits_the_writes_of_a_writable_source_and_rolls_back_a_read_only_one_that_is_somehow_written(
        self, file: str, folder: Path,
    ) -> None:
        writable = writable_copy(file, folder, "batch-ok.db")
        provider = SqlDataExplorerProvider(writable)
        sets = await provider.execute_batch_async(
            ctx("script", read_only=False),
            ["INSERT INTO customers (name) VALUES ('d')", "INSERT INTO customers (name) VALUES ('e')", "SELECT COUNT(*) FROM customers"],
        )
        assert [s.affected_rows for s in sets] == [1, 1, None]
        assert sets[2].rows == [[5]]
        assert scalar(writable, "SELECT COUNT(*) AS n FROM customers") == 5
        with pytest.raises(Exception, match="Statement 1 failed"):
            await provider.execute_batch_async(ctx("script", read_only=True), ["INSERT INTO customers (name) VALUES ('f')"])


class TestExplain:
    async def test_answers_a_tree_from_explain_query_plan_under_a_root_labelled_query_plan(self, file: str) -> None:
        plan = await SqlDataExplorerProvider(file).explain_async(
            ctx("SELECT * FROM orders o JOIN customers c ON c.id = o.customer_id WHERE o.total > 1 ORDER BY c.name"),
        )
        assert plan.format == "tree"
        assert plan.plan.label == "Query plan"
        labels = names_of(plan.plan)
        for expected in ("SCAN", "SEARCH", "USE TEMP B-TREE"):
            assert expected in labels
        scan = next(c for c in plan.plan.children if c.label == "SCAN")
        assert re.match(r"^(o|orders|c|customers)\b", scan.detail or "")
        assert isinstance(plan.raw, list)
        assert isinstance(plan.raw[0]["id"], int) and isinstance(plan.raw[0]["parent"], int) and isinstance(plan.raw[0]["detail"], str)

    async def test_nests_a_subquery_under_its_parent_and_binds_the_parameters(self, file: str) -> None:
        plan = await SqlDataExplorerProvider(file).explain_async(
            ctx("SELECT * FROM customers WHERE id IN (SELECT customer_id FROM orders WHERE total > @t)", parameters={"t": 3}),
        )
        listed = next((c for c in plan.plan.children if c.label == "LIST SUBQUERY"), None)
        assert listed is not None
        assert len(listed.children) > 0
        assert plan.plan.children[0].children is not None

    async def test_never_runs_the_statement_a_write_on_a_writable_source_leaves_the_data_as_it_was(self, file: str, folder: Path) -> None:
        writable = writable_copy(file, folder, "explain.db")
        provider = SqlDataExplorerProvider(writable)
        # Node asserts a plan for a bare DELETE; SQLite 3.55 plans a delete without a filter as a truncate (no plan row), so the
        # delete here has a filter
        plan = await provider.explain_async(ctx("DELETE FROM customers WHERE name != ''", read_only=False))
        assert len(plan.plan.children) > 0
        await provider.explain_async(ctx("INSERT INTO customers (name) VALUES ('ghost')", read_only=False))
        await provider.explain_async(ctx("DROP TABLE orders", read_only=False))
        assert scalar(writable, "SELECT COUNT(*) AS n FROM customers") == 3
        assert scalar(writable, "SELECT COUNT(*) AS n FROM orders") == 3


class TestExport:
    async def test_hands_over_chunks_of_500_rows_with_the_columns_one_at_a_time(self, file: str) -> None:
        chunks: list[dict[str, Any]] = []
        state = {"busy": False, "overlapped": False}

        async def on_rows(columns: Any, rows: Any) -> None:
            if state["busy"]:
                state["overlapped"] = True
            state["busy"] = True
            chunks.append({"columns": columns, "rows": len(rows), "first": rows[0][0]})
            await asyncio.sleep(0.005)
            state["busy"] = False

        await SqlDataExplorerProvider(file).export_rows_async(ctx("SELECT id, label FROM big ORDER BY id", max_rows=10_000), on_rows)
        assert [c["rows"] for c in chunks] == [500] * 10
        assert chunks[0]["columns"] == ["id", "label"]
        assert [c["first"] for c in chunks] == [1, 501, 1001, 1501, 2001, 2501, 3001, 3501, 4001, 4501]
        assert state["overlapped"] is False

    async def test_reads_one_row_past_the_limit_and_keeps_duplicate_column_names(self, file: str) -> None:
        seen: dict[str, Any] = {"total": 0, "columns": None}

        async def on_rows(columns: Any, rows: Any) -> None:
            seen["columns"] = columns
            seen["total"] += len(rows)

        await SqlDataExplorerProvider(file).export_rows_async(
            ctx("SELECT a.id, b.id FROM big a JOIN big b ON a.id = b.id", max_rows=1200), on_rows,
        )
        assert seen["total"] == 1201
        assert seen["columns"] == ["id", "id"]

    async def test_stops_when_the_signal_is_set_and_leaves_the_provider_usable(self, file: str) -> None:
        provider = SqlDataExplorerProvider(file)
        signal = asyncio.Event()
        calls = {"n": 0}

        async def on_rows(columns: Any, rows: Any) -> None:
            calls["n"] += 1
            signal.set()

        with pytest.raises(Cancelled):
            await provider.export_rows_async(ctx("SELECT id FROM big", signal=signal, max_rows=10_000), on_rows)
        await asyncio.sleep(0.05)
        assert calls["n"] == 1
        assert (await provider.execute_async(ctx("SELECT 1 AS one"))).rows == [[1]]

    async def test_fails_when_the_receiver_fails(self, file: str) -> None:
        provider = SqlDataExplorerProvider(file)

        async def on_rows(columns: Any, rows: Any) -> None:
            raise RuntimeError("disk full")

        with pytest.raises(RuntimeError, match="disk full"):
            await provider.export_rows_async(ctx("SELECT id FROM big"), on_rows)
        assert (await provider.execute_async(ctx("SELECT 1 AS one"))).success is True


class TestTheThread:
    async def test_stops_a_cancelled_long_statement_promptly_keeps_the_event_loop_free_and_serves_the_next_request(self, file: str) -> None:
        provider = SqlDataExplorerProvider(file)
        assert (await provider.execute_async(ctx("SELECT 1"))).success is True

        signal = asyncio.Event()
        ticks = {"n": 0}

        async def ticker() -> None:
            while True:
                await asyncio.sleep(0.01)
                ticks["n"] += 1

        timer = asyncio.ensure_future(ticker())
        started = time.monotonic()

        async def run() -> str:
            try:
                await provider.execute_async(ctx(FOREVER, signal=signal))
                return "done"
            except Exception as error:  # noqa: BLE001
                return type(error).__name__

        running = asyncio.ensure_future(run())
        await asyncio.sleep(0.3)
        ticked_while_running = ticks["n"]
        signal.set()
        outcome = await running
        rejected_after = time.monotonic() - started - 0.3
        timer.cancel()

        assert outcome == "Cancelled"
        # Generous bounds for a loaded machine: what is checked is that the statement ends at the cancel and the loop never blocked
        assert rejected_after < 3
        # The loop kept ticking while the statement ran (a blocked loop would have ticked once or twice in 0.3 s)
        assert ticked_while_running > 3
        assert (await provider.execute_async(ctx("SELECT 2 AS two"))).rows == [[2]]

    async def test_cancels_a_request_whose_signal_is_set_before_it_starts_without_touching_the_running_one(self, file: str) -> None:
        provider = SqlDataExplorerProvider(file)
        first = asyncio.ensure_future(provider.execute_async(ctx("SELECT COUNT(*) FROM big a JOIN big b")))
        signal = asyncio.Event()
        signal.set()
        with pytest.raises(Cancelled):
            await provider.execute_async(ctx("SELECT 2", signal=signal))
        assert (await first).success is True

    async def test_a_signal_set_before_the_start_never_runs_the_work_however_fast_it_would_have_finished(self) -> None:
        # The work would finish at once in its thread; the cancel must still win (it was set first), so the work is not even started
        from qodalis_server_data_explorer_sql.sql_runner import run_in_thread

        ran: list[int] = []
        signal = asyncio.Event()
        signal.set()
        with pytest.raises(Cancelled):
            await run_in_thread(lambda handle: ran.append(1), signal)
        assert ran == []

    async def test_answers_concurrent_requests_each_with_its_own_answer(self, file: str) -> None:
        provider = SqlDataExplorerProvider(file)
        answers = await asyncio.gather(*[provider.execute_async(ctx(f"SELECT {n} AS n")) for n in (1, 2, 3, 4, 5)])
        assert [a.rows[0][0] for a in answers] == [1, 2, 3, 4, 5]

    async def test_interrupts_the_statement_when_the_awaiting_task_is_cancelled_and_stays_usable(self, file: str) -> None:
        # Node ends its worker on dispose; Python keeps no worker, so the equivalent is the task that waits being cancelled
        provider = SqlDataExplorerProvider(file)
        task = asyncio.ensure_future(provider.execute_async(ctx(FOREVER)))
        await asyncio.sleep(0.05)
        started = time.monotonic()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert time.monotonic() - started < 15  # prompt, not instant: the statement would run for ever
        provider.dispose()
        assert (await provider.execute_async(ctx("SELECT 3 AS three"))).rows == [[3]]
        provider.dispose()

    async def test_does_not_cancel_a_statement_that_finished_before_the_signal(self, file: str) -> None:
        provider = SqlDataExplorerProvider(file)
        signal = asyncio.Event()
        res = await provider.execute_async(ctx("SELECT 1 AS one", signal=signal))
        signal.set()
        assert res.success is True
        assert (await provider.execute_async(ctx("SELECT 2 AS two"))).success is True


class TestThroughTheExecutor:
    def executor(self, file: str, read_only: bool = True) -> DataExplorerExecutor:
        registry = DataExplorerRegistry()
        registry.register(SqlDataExplorerProvider(file), options(read_only=read_only))
        return DataExplorerExecutor(registry)

    async def test_lists_describes_browses_counts_and_explains_with_the_object_only_ever_one_the_source_lists(self, file: str) -> None:
        ex = self.executor(file)
        objects = await ex.list_objects("lite", DataExplorerObjectsRequest(q="order"))
        assert sorted(o.name for o in objects.items) == ["big_orders", "order items", "orders"]
        described = await ex.describe_object("lite", "order items")
        assert isinstance(described.fields, list)
        assert described.sample.row_count == 2
        browsed = await ex.browse_object("lite", DataExplorerBrowseCall(object="big", page=2, size=5, sort={"field": "id", "descending": True}))
        assert (browsed.page, browsed.size, browsed.total, browsed.columns) == (2, 5, 5000, ["id", "label"])
        assert browsed.rows[0] == [4995, "row 4995"]
        counted = await ex.count_object("lite", AWKWARD)
        assert (counted.count, counted.estimated) == (1, False)
        explained = await ex.explain(DataExplorerExplainRequest(source="lite", query="SELECT * FROM big WHERE id = 3"))
        assert explained.format == "tree"
        missing = await ex.browse_object("lite", DataExplorerBrowseCall(object='x"; DROP TABLE customers; --'))
        assert (missing.success, missing.error_code) == (False, "unknown_object")
        bad_sort = await ex.browse_object("lite", DataExplorerBrowseCall(object="big", sort={"field": 'label"; --'}))
        assert bad_sort.success is False

    async def test_runs_two_statements_as_two_sets_and_a_failing_second_one_answers_the_first(self, file: str) -> None:
        ex = self.executor(file)
        res = await ex.execute_async({"source": "lite", "query": "SELECT COUNT(*) AS n FROM customers; SELECT name FROM customers ORDER BY id"})
        assert res.success is True
        assert len(res.results) == 2
        assert res.results[0].rows == [[3]]
        assert res.results[1].rows == [["ann"], ["bob"], ["cyd"]]
        failing = await ex.execute_async({"source": "lite", "query": "SELECT 1 AS a; SELECT * FROM nope"})
        assert failing.success is False
        assert re.search(r"Statement 2 failed", failing.error or "")
        assert [(s.statement, s.error is None) for s in failing.results] == [("SELECT 1 AS a", True), ("SELECT * FROM nope", False)]

    async def test_answers_a_write_with_affected_rows_and_no_changes_row(self, file: str, folder: Path) -> None:
        writable = writable_copy(file, folder, "executor-write.db")
        res = await execute_confirmed(
            self.executor(writable, read_only=False), {"source": "lite", "query": "UPDATE customers SET name = upper(name) WHERE id < 3"},
        )
        assert (res.success, res.rows, res.row_count, res.affected_rows) == (True, [], 0, 2)


@pytest.fixture(scope="module")
def client(file: str, folder: Path) -> Iterator[TestClient]:
    lite = SqlDataExplorerProvider(file)

    def configure(builder: Any) -> None:
        builder.add_data_explorer_provider(lite, options(name="lite"))

    result = create_qd_server(QdServerOptions(configure=configure, data_dir=str(folder / "server")))
    with TestClient(result.app) as test_client:
        yield test_client
    lite.dispose()


class TestThroughTheRoutes:
    def test_lists_the_sources_with_their_capabilities(self, client: TestClient) -> None:
        res = client.get(f"{DE}/sources")
        assert res.status_code == 200
        source = res.json()[0]
        assert source["name"] == "lite" and source["kind"] == "relational"
        assert source["terms"] == {"object": "table", "field": "column"}
        expected = {"browse": "page", "browseSort": True, "count": True, "explain": True, "multipleResults": True, "parameters": True}
        # Python cancels on the database (interrupt()), Node by request
        assert {**expected, "cancel": "database"}.items() <= source["capabilities"].items()

    def test_serves_objects_describe_browse_with_paging_and_sort_count_and_explain(self, client: TestClient) -> None:
        objects = client.get(f"{DE}/objects", params={"source": "lite", "q": "order"})
        assert objects.status_code == 200
        assert sorted(o["name"] for o in objects.json()["items"]) == ["big_orders", "order items", "orders"]
        spaced = client.get(f"{DE}/objects/describe", params={"source": "lite", "object": "order items"})
        assert spaced.status_code == 200
        assert [f["name"] for f in spaced.json()["fields"]] == ["id", "order_id", "sku"]
        assert len(spaced.json()["sample"]["rows"]) == 2
        page = client.post(f"{DE}/objects/browse", json={"source": "lite", "object": "big", "page": 2, "size": 3, "sort": {"field": "id", "descending": True}})
        assert page.status_code == 200
        body = page.json()
        assert (body["success"], body["columns"], body["page"], body["size"], body["total"]) == (True, ["id", "label"], 2, 3, 5000)
        assert body["rows"] == [[4997, "row 4997"], [4996, "row 4996"], [4995, "row 4995"]]
        awkward = client.post(f"{DE}/objects/browse", json={"source": "lite", "object": AWKWARD})
        assert awkward.json()["rows"] == [["x", "y"]]
        counted = client.post(f"{DE}/objects/count", json={"source": "lite", "object": "order items"})
        assert counted.status_code == 200
        assert counted.json() == {"source": "lite", "object": "order items", "count": 2, "estimated": False}
        assert client.post(f"{DE}/objects/browse", json={"source": "lite", "object": 'x"; DROP TABLE customers; --'}).status_code == 404
        explained = client.post(f"{DE}/explain", json={"source": "lite", "query": "SELECT * FROM big WHERE id = 3"})
        assert explained.status_code == 200
        plan = explained.json()
        assert plan["source"] == "lite" and plan["format"] == "tree" and plan["plan"]["label"] == "Query plan"
        assert plan["plan"]["children"][0]["label"] == "SEARCH"

    def test_executes_two_statements(self, client: TestClient) -> None:
        res = client.post(f"{DE}/execute", json={"source": "lite", "query": "SELECT 1 AS a; SELECT 2 AS b, 3 AS c"})
        assert res.status_code == 200
        body = res.json()
        assert body["success"] is True
        assert len(body["results"]) == 2
        second = body["results"][1]
        assert (second["columns"], second["rows"], second["rowCount"]) == (["b", "c"], [[2, 3]], 1)
        assert body["messages"] == ["1 rows", "1 rows"]

    def test_exports_a_join_with_two_columns_of_one_name_as_csv(self, client: TestClient) -> None:
        res = client.post(
            f"{DE}/export",
            json={"source": "lite", "query": "SELECT c.id, o.id FROM customers c JOIN orders o ON o.customer_id = c.id ORDER BY o.id", "format": "csv"},
        )
        assert res.status_code == 200
        lines = res.content.decode("utf-8").lstrip("﻿").split("\r\n")
        assert lines[:4] == ["id,id", "1,1", "1,2", "2,3"]


class FakeContext:
    """What a source plugin's entry reads: settings, the builder, the data directory."""

    def __init__(self, values: dict[str, Any], data_dir: str) -> None:
        self.values = values
        self.data_dir = data_dir
        self.added: list[tuple[Any, Any]] = []
        context = self

        class Builder:
            def add_data_explorer_provider(self, provider: Any, provider_options: Any) -> None:
                context.added.append((provider, provider_options))

        class Settings:
            def missing_required(self) -> list[str]:
                return []

            def value(self, scope: str, key: str) -> Any:
                return context.values.get(key)

        self.builder = Builder()
        self._settings = Settings()

    async def settings(self, **_: Any) -> Any:
        return self._settings

    def needs_configuration(self, missing: Any) -> str:
        return "needs"


class TestThePluginEntry:
    async def test_adds_a_sqlite_source_over_the_file(self, file: str, folder: Path) -> None:
        context = FakeContext({"name": "mine", "filename": file, "readOnly": True}, str(folder))
        assert await sql_entry.create_plugin(context) is None
        assert len(context.added) == 1
        provider, added = context.added[0]
        assert (added.name, added.dialect, added.read_only) == ("mine", "sqlite", True)
        assert isinstance(provider, SqlDataExplorerProvider)
        assert (await provider.execute_async(ctx("SELECT 1"))).rows == [[1]]
        provider.dispose()

    def test_offers_only_a_file_as_connection_no_type_setting(self) -> None:
        assert [s.key for s in sql_entry.legacy_settings()][:3] == ["name", "description", "filename"]
