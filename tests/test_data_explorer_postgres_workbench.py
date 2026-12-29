"""The PostgreSQL provider of the data explorer workbench, with fakes in place of the driver: identifiers, value types,
the row cap that is pushed to the database, the transaction modes, the cancel on a second connection and the plan reader.
The same behaviour against a real server is in ``tests/integration/test_data_explorer_real_postgres.py``."""

from __future__ import annotations

import asyncio
import datetime
import decimal
import os
import sys
import uuid
from types import SimpleNamespace
from typing import Any

import pytest

from .dx_driver_stubs import install_driver_stubs  # noqa: E402

install_driver_stubs()
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "plugins", "data-explorer-postgres"))

import qodalis_server_data_explorer_postgres.postgres_provider as pg  # noqa: E402
from qodalis_server_data_explorer_postgres.postgres_catalog import (  # noqa: E402
    object_name_of,
    object_ref_of,
    qualified_name,
    quote_ident,
    schema_tables_of,
)
from qodalis_server_data_explorer_postgres.postgres_plan import plan_tree_of  # noqa: E402
from qodalis_server_abstractions import (  # noqa: E402
    DataExplorerExecutionContext,
    DataExplorerLanguage,
    DataExplorerObject,
    DataExplorerOperationContext,
    DataExplorerProviderOptions,
)


def options(**changes: Any) -> DataExplorerProviderOptions:
    values: dict[str, Any] = {"name": "pg", "description": "d", "language": DataExplorerLanguage.SQL, "read_only": True}
    values.update(changes)
    return DataExplorerProviderOptions(**values)


def context(query: str = "SELECT 1", signal: Any = None, max_rows: int | None = 3, **changes: Any) -> DataExplorerExecutionContext:
    return DataExplorerExecutionContext(query=query, parameters={}, options=options(**changes), signal=signal, max_rows=max_rows)


class Endless:
    """A result of a million rows: reading all of them (``fetch``) is the failure the row cap exists to prevent."""

    def __init__(self, limit: int = 1_000_000) -> None:
        self.limit = limit

    def __len__(self) -> int:
        return self.limit

    def __getitem__(self, index: Any) -> Any:
        if isinstance(index, slice):
            return [[i] for i in range(*index.indices(self.limit))]
        return [index]

    def __iter__(self) -> Any:
        raise AssertionError("the whole result was read")


class FakeStatement:
    def __init__(self, conn: "FakeConn", text: str, columns: list[tuple[str, int]], rows: list[list[Any]], parameter_oids: list[int]) -> None:
        self.conn, self.text, self.rows, self._columns, self._oids = conn, text, rows, columns, parameter_oids

    def get_attributes(self) -> list[Any]:
        return [SimpleNamespace(name=n, type=SimpleNamespace(oid=o)) for n, o in self._columns]

    def get_parameters(self) -> list[Any]:
        return [SimpleNamespace(oid=o) for o in self._oids]

    def get_statusmsg(self) -> str:
        return "UPDATE 2"

    async def fetch(self, *values: Any) -> list[dict[str, Any]]:
        self.conn.log.append(("fetch", self.text, values))
        if isinstance(self.rows, Endless):
            raise AssertionError("the whole result was read")
        return [dict(zip([c[0] for c in self._columns], r)) for r in self.rows]

    async def cursor(self, *values: Any) -> Any:
        stmt, conn = self, self.conn

        class Cursor:
            async def fetch(self, count: int) -> list[dict[str, Any]]:
                conn.log.append(("cursor.fetch", stmt.text, count))
                return [dict(zip([c[0] for c in stmt._columns], r)) for r in stmt.rows[:count]]

        return Cursor()


class FakeTransaction:
    def __init__(self, conn: "FakeConn", readonly: bool) -> None:
        self.conn, self.readonly = conn, readonly

    async def start(self) -> None:
        self.conn.log.append(("begin", "readonly" if self.readonly else "readwrite"))
        self.conn.open_transactions += 1

    async def commit(self) -> None:
        self.conn.log.append(("commit",))
        self.conn.open_transactions -= 1

    async def rollback(self) -> None:
        self.conn.log.append(("rollback",))
        self.conn.open_transactions -= 1

    async def __aenter__(self) -> "FakeTransaction":
        await self.start()
        return self

    async def __aexit__(self, exc_type: Any, *_a: Any) -> None:
        await (self.rollback() if exc_type else self.commit())


class FakeConn:
    def __init__(self, columns: list[tuple[str, int]] | None = None, rows: list[list[Any]] | None = None, parameter_oids: list[int] | None = None) -> None:
        self.log: list[tuple[Any, ...]] = []
        self.columns = [("n", 23)] if columns is None else columns
        self.rows = [[i] for i in range(10)] if rows is None else rows
        self.parameter_oids = parameter_oids or []
        self.closed = False
        self.terminated = False
        self.open_transactions = 0

    def is_in_transaction(self) -> bool:
        return self.open_transactions > 0

    async def prepare(self, text: str) -> FakeStatement:
        self.log.append(("prepare", text))
        return FakeStatement(self, text, self.columns, self.rows, self.parameter_oids)

    def transaction(self, readonly: bool = False) -> FakeTransaction:
        return FakeTransaction(self, readonly)

    async def fetchval(self, text: str, *values: Any) -> Any:
        self.log.append(("fetchval", text, values))
        return None

    def get_server_pid(self) -> int:
        return 4242

    async def close(self) -> None:
        self.closed = True

    def terminate(self) -> None:
        self.terminated = True


@pytest.fixture
def conns(monkeypatch: pytest.MonkeyPatch) -> list[FakeConn]:
    """Every connection the provider opens, in order; the first is the one the work runs on."""
    made: list[FakeConn] = []

    async def connect(*_args: Any, **_kwargs: Any) -> FakeConn:
        conn = FakeConn()
        made.append(conn)
        return conn

    async def init(_conn: Any) -> None:
        return None

    monkeypatch.setattr(pg.asyncpg, "connect", connect)
    monkeypatch.setattr(pg, "_init_connection", init)
    return made


class TestIdentifiers:
    def test_quotes_each_part_and_doubles_embedded_quotes(self) -> None:
        assert quote_ident('we"ird') == '"we""ird"'
        assert qualified_name(object_ref_of("orders", "sales")) == '"sales"."orders"'

    def test_the_default_schema_object_is_unqualified_others_are_schema_dot_table(self) -> None:
        assert object_name_of("public", "customers") == "customers"
        assert object_name_of("sales", "orders") == "sales.orders"
        ref = object_ref_of("orders", "sales")
        assert (ref.schema, ref.table) == ("sales", "orders")
        assert object_ref_of("customers", None).schema == "public"

    def test_schema_listing_groups_columns_by_table(self) -> None:
        rows = [
            {"schema_name": "public", "table_name": "a", "kind": "r", "column_name": "id", "data_type": "integer", "nullable": False, "is_primary": True},
            {"schema_name": "public", "table_name": "a", "kind": "r", "column_name": "x", "data_type": "text", "nullable": True, "is_primary": False},
        ]
        tables = schema_tables_of(rows)
        assert [t.name for t in tables] == ["a"]
        assert [c.name for c in tables[0].columns] == ["id", "x"]


class TestValues:
    def test_type_names_are_the_databases_with_oid_for_the_rest(self) -> None:
        assert pg.type_name_of(20) == "int8"
        assert pg.type_name_of(1114) == "timestamp"
        assert pg.type_name_of(999999) == "oid:999999"
        # a type the table does not know is named as the driver names it (`inet`), a known one by its database name
        assert pg.type_name_of(869, "inet") == "inet"
        assert pg.type_name_of(23, "int4") == "int4" and pg.type_name_of(1700, "numeric") == "numeric"
        assert pg.type_name_of(None) is None

    def test_dates_and_timestamps_keep_infinity_as_text_and_a_real_last_day_as_a_date(self) -> None:
        import datetime

        assert pg._decode_date("infinity") == "infinity" and pg._decode_date("-infinity") == "-infinity"
        assert pg._decode_date("9999-12-31") == datetime.date(9999, 12, 31)
        assert pg._decode_date("0044-03-15 BC") == "0044-03-15 BC"
        assert pg._decode_timestamp("infinity") == "infinity" and pg._decode_timestamp("-infinity") == "-infinity"
        assert pg._decode_timestamp("2026-01-02 03:04:05.123456") == datetime.datetime(2026, 1, 2, 3, 4, 5, 123456)
        assert pg._decode_timestamp("2026-01-02 03:04:05+02") == datetime.datetime(2026, 1, 2, 3, 4, 5, tzinfo=datetime.timezone(datetime.timedelta(hours=2)))
        assert pg._encode_temporal(datetime.date(2026, 1, 2)) == "2026-01-02"

    def test_coerces_parameters_that_arrive_as_text(self) -> None:
        assert pg._coerce("42", 23) == 42
        assert pg._coerce("1.5", 701) == 1.5
        assert pg._coerce("12.30", 1700) == decimal.Decimal("12.30")
        assert pg._coerce("true", 16) is True
        assert pg._coerce("2026-01-02", 1082) == datetime.date(2026, 1, 2)
        assert pg._coerce("2026-01-02T03:04:05Z", 1114) == datetime.datetime(2026, 1, 2, 3, 4, 5)
        assert pg._coerce("2026-01-02T03:04:05", 1184) == datetime.datetime(2026, 1, 2, 3, 4, 5, tzinfo=datetime.timezone.utc)
        assert pg._coerce("11111111-2222-4333-8444-555555555555", 2950) == uuid.UUID("11111111-2222-4333-8444-555555555555")
        assert pg._coerce("abc", 17) == b"abc"
        assert pg._coerce("not a number", 23) == "not a number"
        assert pg._coerce(None, 23) is None

    def test_only_a_query_goes_behind_a_cursor(self) -> None:
        assert pg.cursorable("  -- c\nSELECT 1", True)
        assert pg.cursorable("WITH x AS (SELECT 1) SELECT * FROM x", True)
        assert not pg.cursorable("WITH x AS (SELECT 1) SELECT * FROM x", False)
        assert not pg.cursorable("SELECT * INTO t FROM s", False)
        assert not pg.cursorable("UPDATE t SET a = 1", True)
        assert not pg.cursorable("selection()", True)

    def test_binds_named_parameters_as_dollar_placeholders(self) -> None:
        prepared = pg.prepare("SELECT * FROM t WHERE a = @a AND b = @b", {"a": 1, "b": "x"})
        assert prepared.text == "SELECT * FROM t WHERE a = $1 AND b = $2"
        assert prepared.values == [1, "x"]

    def test_the_read_cap_is_one_past_the_servers(self) -> None:
        assert pg.limit_of(SimpleNamespace(max_rows=1000)) == 1001
        assert pg.limit_of(SimpleNamespace(max_rows=None)) is None
        assert pg.timeout_of(SimpleNamespace(timeout=500)) == 500
        assert pg.timeout_of(SimpleNamespace(timeout=0)) is None


class TestExecute:
    async def test_reads_only_the_capped_rows_through_a_cursor_in_a_read_only_transaction(self, conns: list[FakeConn]) -> None:
        provider = pg.PostgresDataExplorerProvider("postgres://x")
        result = await provider.execute_async(context("SELECT n FROM t", max_rows=3, timeout=700))
        conn = conns[0]
        assert result.success and result.rows == [[0], [1], [2], [3]] and result.columns == ["n"] and result.column_types == ["int4"]
        # the cap (3 + 1) is asked of the database, not read and cut here
        assert ("cursor.fetch", "SELECT n FROM t", 4) in conn.log
        assert conn.log[0] == ("begin", "readonly")
        # the database's own timeout is set for the transaction
        assert ("fetchval", "SELECT set_config($1, $2, $3)", ("statement_timeout", "700", True)) in conn.log
        assert ("rollback",) in conn.log and ("commit",) not in conn.log
        assert conn.closed

    async def test_a_writable_source_commits_and_reports_the_rows_a_write_changed(self, conns: list[FakeConn]) -> None:
        provider = pg.PostgresDataExplorerProvider("postgres://x")

        async def connect(*_a: Any, **_k: Any) -> FakeConn:
            conn = FakeConn(columns=[])
            conns.append(conn)
            return conn

        pg.asyncpg.connect = connect  # type: ignore[assignment]
        result = await provider.execute_async(context("UPDATE t SET a = 1", read_only=False))
        assert result.success and result.affected_rows == 2
        assert ("commit",) not in conns[0].log  # a statement of its own, run as one: no wrapping transaction without a timeout or cursor

    async def test_the_error_of_the_database_is_the_error_of_the_result(self, monkeypatch: pytest.MonkeyPatch, conns: list[FakeConn]) -> None:
        async def broken(*_a: Any, **_k: Any) -> Any:
            raise RuntimeError('relation "nope" does not exist')

        monkeypatch.setattr(FakeConn, "prepare", broken)
        result = await pg.PostgresDataExplorerProvider("postgres://x").execute_async(context("SELECT * FROM nope"))
        assert result.success is False and result.error == 'relation "nope" does not exist'

    async def test_a_batch_runs_in_one_transaction_and_names_the_failing_statement(self, monkeypatch: pytest.MonkeyPatch, conns: list[FakeConn]) -> None:
        real = FakeConn.prepare

        async def prepare(self: FakeConn, text: str) -> Any:
            if "bad" in text:
                raise RuntimeError("syntax error")
            return await real(self, text)

        monkeypatch.setattr(FakeConn, "prepare", prepare)
        provider = pg.PostgresDataExplorerProvider("postgres://x")
        with pytest.raises(pg.BatchError) as raised:
            await provider.execute_batch_async(context(read_only=False), ["SELECT 1", "bad statement", "SELECT 3"])
        assert str(raised.value) == "Statement 2 failed: syntax error"
        assert [s.statement for s in raised.value.results] == ["SELECT 1"]
        assert ("rollback",) in conns[0].log and ("commit",) not in conns[0].log


class TestCancel:
    async def test_a_cancel_runs_pg_cancel_backend_on_a_second_connection_and_drops_the_first(self, monkeypatch: pytest.MonkeyPatch, conns: list[FakeConn]) -> None:
        provider = pg.PostgresDataExplorerProvider("postgres://x")
        signal = asyncio.Event()
        started = asyncio.Event()

        async def hang(self: FakeConn, text: str) -> Any:
            started.set()
            await asyncio.sleep(60)

        monkeypatch.setattr(FakeConn, "prepare", hang)
        task = asyncio.ensure_future(provider.execute_async(context("SELECT pg_sleep(60)", signal=signal)))
        await started.wait()
        signal.set()
        with pytest.raises(pg.OperationCancelled):
            await task
        first, second = conns[0], conns[1]
        assert ("fetchval", "SELECT pg_cancel_backend($1)", (4242,)) in second.log
        assert first.terminated and second.closed

    async def test_an_already_set_signal_opens_no_connection(self, conns: list[FakeConn]) -> None:
        signal = asyncio.Event()
        signal.set()
        with pytest.raises(pg.OperationCancelled):
            await pg.PostgresDataExplorerProvider("postgres://x").execute_async(context(signal=signal))
        assert conns == []


class TestExport:
    async def test_streams_in_chunks_and_stops_at_the_limit(self, conns: list[FakeConn], monkeypatch: pytest.MonkeyPatch) -> None:
        async def connect(*_a: Any, **_k: Any) -> FakeConn:
            conn = FakeConn(rows=[[i] for i in range(1300)])
            conns.append(conn)
            return conn

        monkeypatch.setattr(pg.asyncpg, "connect", connect)
        chunks: list[int] = []

        async def on_rows(_columns: Any, rows: list[Any]) -> None:
            chunks.append(len(rows))

        await pg.PostgresDataExplorerProvider("postgres://x").export_rows_async(context(max_rows=1200), on_rows)
        # 500 rows at a time from the cursor; the fake cursor answers its first rows each time, so the limit (1201) ends it
        assert chunks and all(c <= 500 for c in chunks)
        assert ("cursor.fetch", "SELECT 1", 500) in conns[0].log


class TestPlan:
    def test_reads_the_json_plan_as_a_tree(self) -> None:
        raw = [{"Plan": {"Node Type": "Nested Loop", "Total Cost": 12.5, "Plan Rows": 3, "Plans": [
            {"Node Type": "Seq Scan", "Relation Name": "a", "Alias": "a", "Total Cost": 1.0, "Plan Rows": 3, "Filter": "(x > 1)"},
            {"Node Type": "Index Scan", "Relation Name": "b", "Index Name": "b_pkey", "Total Cost": 2.0, "Plan Rows": 1, "Index Cond": "(id = a.id)"},
        ]}}]
        tree = plan_tree_of(raw)
        assert tree is not None and tree.label == "Nested Loop" and tree.cost == 12.5 and tree.rows == 3
        assert [c.label for c in tree.children] == ["Seq Scan on a", "Index Scan using b_pkey on b"]
        assert plan_tree_of({"nothing": 1}) is None


class TestTheRowCapBoundsEveryRead:
    """A statement a cursor cannot wrap is read through a portal that answers the cap and no more (never ``fetch`` of all rows)."""

    @pytest.mark.parametrize("query,read_only", [
        ("INSERT INTO t SELECT generate_series(1, 5000) RETURNING *", False),
        ("WITH ins AS (INSERT INTO t SELECT 1 RETURNING *) SELECT * FROM ins", False),
        ("WITH ins AS (INSERT INTO t SELECT 1 RETURNING *) SELECT * FROM ins", True),
        ("EXPLAIN SELECT 1", True),
        ("SHOW ALL", True),
        ("EXPLAIN SELECT 1", False),
        ("SELECT * FROM big", False),
        ("SELECT * FROM big", True),
    ])
    async def test_a_million_row_answer_is_cut_at_the_cap_and_never_read_whole(self, monkeypatch: pytest.MonkeyPatch, query: str, read_only: bool) -> None:
        made: list[FakeConn] = []

        async def connect(*_a: Any, **_k: Any) -> FakeConn:
            conn = FakeConn(rows=Endless())  # type: ignore[arg-type]
            made.append(conn)
            return conn

        async def init(_c: Any) -> None:
            return None

        monkeypatch.setattr(pg.asyncpg, "connect", connect)
        monkeypatch.setattr(pg, "_init_connection", init)
        result = await pg.PostgresDataExplorerProvider("postgres://u:p@h/d").execute_async(context(query, max_rows=100, read_only=read_only))
        assert result.success, result.error
        reads = [e for e in made[0].log if e[0] in ("fetch", "cursor.fetch")]
        assert reads == [("cursor.fetch", query, 101)]
        # one transaction around the portal, committed or rolled back, never left open
        assert made[0].open_transactions == 0

    @pytest.mark.parametrize("query,read_only", [
        ("WITH t AS (SELECT * FROM big) SELECT * FROM t", False),
        ("WITH t AS (SELECT * FROM big) SELECT * FROM t", True),
        ("SELECT 'into' AS w FROM big", False),
        ("SELECT * FROM big", False),
        ("EXPLAIN SELECT 1", False),
    ])
    async def test_an_export_never_reads_more_than_the_cap_plus_one(self, monkeypatch: pytest.MonkeyPatch, query: str, read_only: bool) -> None:
        made: list[FakeConn] = []

        async def connect(*_a: Any, **_k: Any) -> FakeConn:
            conn = FakeConn(rows=Endless())  # type: ignore[arg-type]
            made.append(conn)
            return conn

        async def init(_c: Any) -> None:
            return None

        monkeypatch.setattr(pg.asyncpg, "connect", connect)
        monkeypatch.setattr(pg, "_init_connection", init)
        seen: list[int] = []

        async def on_rows(_columns: Any, rows: list[Any]) -> None:
            seen.append(len(rows))

        await pg.PostgresDataExplorerProvider("postgres://u:p@h/d").export_rows_async(context(query, max_rows=100, read_only=read_only), on_rows)
        assert not [e for e in made[0].log if e[0] == "fetch"]
        assert sum(seen) <= 101 and all(e[2] <= 101 for e in made[0].log if e[0] == "cursor.fetch")
        assert made[0].open_transactions == 0

    async def test_a_statement_without_rows_runs_outside_a_transaction_as_before(self, monkeypatch: pytest.MonkeyPatch) -> None:
        made: list[FakeConn] = []

        async def connect(*_a: Any, **_k: Any) -> FakeConn:
            conn = FakeConn(columns=[], rows=[])
            made.append(conn)
            return conn

        async def init(_c: Any) -> None:
            return None

        monkeypatch.setattr(pg.asyncpg, "connect", connect)
        monkeypatch.setattr(pg, "_init_connection", init)
        result = await pg.PostgresDataExplorerProvider("postgres://u:p@h/d").execute_async(context("VACUUM t", max_rows=100, read_only=False))
        assert result.success and not [e for e in made[0].log if e[0] == "begin"]
