"""The MySQL provider of the data explorer workbench, with fakes in place of the driver: one statement per request, the
unbuffered read that stops at the row cap, the transaction modes, ``KILL QUERY`` on a second connection, value types and the
plan reader.  The same behaviour against a real server is in ``tests/integration/test_data_explorer_real_mysql.py``."""

from __future__ import annotations

import asyncio
import datetime
import os
import sys
from types import SimpleNamespace
from typing import Any

import pytest

from .dx_driver_stubs import install_driver_stubs  # noqa: E402

install_driver_stubs()

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "plugins", "data-explorer-mysql"))

import qodalis_server_data_explorer_mysql.mysql_provider as my  # noqa: E402
from pymysql.constants import CLIENT  # noqa: E402
from qodalis_server_data_explorer_mysql.mysql_catalog import quote_ident, type_name_of  # noqa: E402
from qodalis_server_data_explorer_mysql.mysql_plan import plan_tree_of  # noqa: E402
from qodalis_server_abstractions import (  # noqa: E402
    DataExplorerExecutionContext,
    DataExplorerLanguage,
    DataExplorerProviderOptions,
)


def options(**changes: Any) -> DataExplorerProviderOptions:
    values: dict[str, Any] = {"name": "my", "description": "d", "language": DataExplorerLanguage.SQL, "read_only": True}
    values.update(changes)
    return DataExplorerProviderOptions(**values)


def context(query: str = "SELECT 1", signal: Any = None, max_rows: int | None = 3, **changes: Any) -> DataExplorerExecutionContext:
    return DataExplorerExecutionContext(query=query, parameters={}, options=options(**changes), signal=signal, max_rows=max_rows)


class FakeCursor:
    def __init__(self, conn: "FakeConn") -> None:
        self.conn = conn
        self.description: Any = None
        self.rowcount = 0
        self._rows: list[Any] = []
        self._result: Any = None

    async def execute(self, text: str, args: Any = None) -> None:
        self.conn.log.append(("execute", text, args))
        if args is not None:
            # pymysql applies ``%`` formatting to the whole text when there are arguments
            text = text % tuple(args)
        if self.conn.hang is not None and text.startswith("SELECT"):
            self.conn.hang.set()
            await asyncio.sleep(60)
        if text.startswith("SELECT") and self.conn.rows is not None:
            self.description = [("n", 3)]
            self._rows = list(self.conn.rows)
            self._result = SimpleNamespace(fields=[SimpleNamespace(name="n", type_code=3, charsetnr=63, flags=0)], has_next=False)

    async def fetchmany(self, count: int) -> list[Any]:
        self.conn.log.append(("fetchmany", count))
        taken, self._rows = self._rows[:count], self._rows[count:]
        return taken

    async def fetchall(self) -> list[Any]:
        rows, self._rows = self._rows, []
        return rows

    async def fetchone(self) -> Any:
        return (1,)

    async def close(self) -> None:
        self.conn.log.append(("cursor.close",))

    async def __aenter__(self) -> "FakeCursor":
        return self

    async def __aexit__(self, *_a: Any) -> None:
        return None

    def __await__(self) -> Any:
        async def me() -> "FakeCursor":
            return self

        return me().__await__()


class FakeConn:
    def __init__(self, rows: list[Any] | None = None) -> None:
        self.log: list[tuple[Any, ...]] = []
        self.rows = [(i,) for i in range(10)] if rows is None else rows
        self.hang: asyncio.Event | None = None
        self.hard_closed = False
        self.ended = False
        self.client_flag = CLIENT.MULTI_STATEMENTS | CLIENT.FOUND_ROWS
        self.connected = False

    def cursor(self, _cls: Any = None) -> FakeCursor:
        return FakeCursor(self)

    def thread_id(self) -> int:
        return 77

    def close(self) -> None:
        self.hard_closed = True

    async def ensure_closed(self) -> None:
        self.ended = True

    async def _connect(self) -> None:
        self.connected = True


@pytest.fixture
def conns(monkeypatch: pytest.MonkeyPatch) -> list[FakeConn]:
    made: list[FakeConn] = []

    def build(**kwargs: Any) -> FakeConn:
        conn = FakeConn()
        conn.kwargs = kwargs  # type: ignore[attr-defined]
        made.append(conn)
        return conn

    monkeypatch.setattr(my.aiomysql, "Connection", build)
    return made


def statements(conn: FakeConn) -> list[str]:
    return [e[1] for e in conn.log if e[0] == "execute"]


class TestConnection:
    async def test_a_second_statement_in_the_text_is_refused_by_the_connection(self, conns: list[FakeConn]) -> None:
        # The driver's default allows several statements in one text: a hidden ``COMMIT; ...`` could end the read-only transaction
        conn = await my.MysqlDataExplorerProvider("mysql://u:p%40ss@db:3307/shop")._connect()
        assert conn.connected and not conn.client_flag & CLIENT.MULTI_STATEMENTS
        assert conn.client_flag & CLIENT.FOUND_ROWS
        assert conns[0].kwargs["password"] == "p@ss" and conns[0].kwargs["port"] == 3307 and conns[0].kwargs["autocommit"] is True

    def test_quotes_names_in_backticks(self) -> None:
        assert quote_ident("we`ird") == "`we``ird`"


class TestExecute:
    async def test_reads_one_past_the_cap_unbuffered_in_a_read_only_transaction_and_drops_the_connection(self, conns: list[FakeConn]) -> None:
        result = await my.MysqlDataExplorerProvider("mysql://x").execute_async(context("SELECT n FROM t", max_rows=3, timeout=900))
        conn = conns[0]
        assert result.success and result.rows == [[0], [1], [2], [3]] and result.column_types == ["int"]
        assert ("fetchmany", 4) in conn.log
        texts = statements(conn)
        assert "SET time_zone = '+00:00'" in texts
        assert "SET SESSION MAX_EXECUTION_TIME = %s" in texts
        assert texts.index("START TRANSACTION READ ONLY") < texts.index("SELECT n FROM t")
        # the cut-short result is not drained: the connection is dropped, and no ROLLBACK is sent on it
        assert conn.hard_closed and not conn.ended and "ROLLBACK" not in texts

    async def test_a_result_inside_the_cap_ends_the_connection_cleanly_after_a_rollback(self, conns: list[FakeConn], monkeypatch: pytest.MonkeyPatch) -> None:
        original = my.aiomysql.Connection

        def small(**kwargs: Any) -> FakeConn:
            conn = original(**kwargs)
            conn.rows = [(1,), (2,)]
            return conn

        monkeypatch.setattr(my.aiomysql, "Connection", small)
        result = await my.MysqlDataExplorerProvider("mysql://x").execute_async(context("SELECT n FROM t", max_rows=5))
        assert result.rows == [[1], [2]]
        assert "ROLLBACK" in statements(conns[0]) and conns[0].ended and not conns[0].hard_closed

    async def test_the_message_of_the_database_is_the_error(self, conns: list[FakeConn], monkeypatch: pytest.MonkeyPatch) -> None:
        async def broken(self: FakeCursor, text: str, args: Any = None) -> None:
            if text.startswith("SELECT"):
                raise RuntimeError(1146, "Table 'shop.nope' doesn't exist")

        monkeypatch.setattr(FakeCursor, "execute", broken)
        result = await my.MysqlDataExplorerProvider("mysql://x").execute_async(context("SELECT * FROM nope"))
        assert result.success is False and "doesn't exist" in (result.error or "")


class TestCancel:
    async def test_a_cancel_sends_kill_query_for_the_thread_on_a_second_connection(self, conns: list[FakeConn], monkeypatch: pytest.MonkeyPatch) -> None:
        provider = my.MysqlDataExplorerProvider("mysql://x")
        signal = asyncio.Event()
        original = my.aiomysql.Connection
        first_hang = asyncio.Event()

        def build(**kwargs: Any) -> FakeConn:
            conn = original(**kwargs)
            if len(conns) == 1:
                conn.hang = first_hang
            return conn

        monkeypatch.setattr(my.aiomysql, "Connection", build)
        task = asyncio.ensure_future(provider.execute_async(context("SELECT SLEEP(60)", signal=signal)))
        await first_hang.wait()
        signal.set()
        with pytest.raises(my.OperationCancelled):
            await task
        assert "KILL QUERY 77" in statements(conns[1])
        assert conns[0].hard_closed and conns[1].ended


class TestExport:
    async def test_a_receiver_that_stops_the_export_drops_the_connection_without_draining(self, conns: list[FakeConn]) -> None:
        async def on_rows(_columns: Any, _rows: list[Any]) -> None:
            raise RuntimeError("limit reached")

        with pytest.raises(RuntimeError, match="limit reached"):
            await my.MysqlDataExplorerProvider("mysql://x").export_rows_async(context(max_rows=100), on_rows)
        assert conns[0].hard_closed and "ROLLBACK" not in statements(conns[0])


class TestValues:
    def test_type_names_come_from_the_protocol_code_charset_and_flags(self) -> None:
        assert type_name_of(3) == "int" and type_name_of(3, None, 32) == "int unsigned"
        assert type_name_of(253, 63) == "varbinary" and type_name_of(253, 45) == "varchar"
        assert type_name_of(252, 63) == "blob" and type_name_of(252, 45) == "text"
        assert type_name_of(245) == "json" and type_name_of(246) == "decimal"
        assert type_name_of(999) == "type:999" and type_name_of(None) is None

    def test_time_is_text_and_json_is_parsed(self) -> None:
        assert my._clock(datetime.timedelta(hours=1, minutes=2, seconds=3)) == "01:02:03"
        assert my._clock(-datetime.timedelta(hours=838, minutes=59, seconds=59)) == "-838:59:59"
        assert my._clock(datetime.timedelta(seconds=1, microseconds=500000)) == "00:00:01.500000"
        assert my._convert('{"a": [1, 2]}', 245) == {"a": [1, 2]}
        assert my._convert(b'{"a": 1}', 245) == {"a": 1}
        assert my._convert(datetime.timedelta(seconds=5), 11) == "00:00:05"
        assert my._convert(None, 245) is None

    def test_binds_named_parameters_as_format_placeholders_and_documents_as_json(self) -> None:
        prepared = my.prepare("SELECT * FROM t WHERE a = @a AND b = @b", {"a": 1, "b": {"k": 1}})
        assert prepared.text == "SELECT * FROM t WHERE a = %s AND b = %s"
        assert prepared.args == [1, '{"k": 1}']

    def test_a_percent_sign_in_a_statement_without_parameters_is_left_alone(self) -> None:
        prepared = my.prepare("SELECT '100%' AS p", {})
        assert prepared.text == "SELECT '100%' AS p" and prepared.args is None


class TestPlan:
    def test_reads_the_json_plan_as_a_tree(self) -> None:
        raw = {"query_block": {"select_id": 1, "cost_info": {"query_cost": "1.10"}, "table": {"table_name": "customers", "access_type": "ALL", "rows_examined_per_scan": 120}}}
        tree = plan_tree_of(raw)
        assert tree is not None and tree.children and "customers" in tree.children[0].label
        assert plan_tree_of({"other": 1}) is None
        assert plan_tree_of("not json") is None


class TestPercentInNames:
    """A ``%`` in a table or column name must not reach the driver's ``%`` formatting (PY-1)."""

    async def test_browse_of_a_table_and_columns_with_a_percent_runs(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from qodalis_server_abstractions import DataExplorerBrowseRequest, DataExplorerObject, DataExplorerOperationContext

        conn = FakeConn()
        monkeypatch.setattr(my.aiomysql, "Connection", lambda **kw: conn)
        columns = [{"name": "rate%", "pk_position": 1}, {"name": "a%sb", "pk_position": 0}]

        async def catalog(self: Any, session: Any, text: str, values: Any = None) -> list[Any]:
            return columns if "COLUMNS" in text.upper() and "pk_position" in text else [{"table_rows": 1}]

        monkeypatch.setattr(my.MysqlDataExplorerProvider, "_catalog", catalog)
        p = my.MysqlDataExplorerProvider("mysql://u:p@db/shop")
        ctx = DataExplorerOperationContext(options=options(), max_rows=1000, signal=None)
        result = await p.browse_object_async(
            DataExplorerObject(name="it_pyf_100%", label="x", type="table"),
            DataExplorerBrowseRequest(object="it_pyf_100%", page=2, size=5, sort={"field": "a%sb"}), ["rate%", "a%sb"], ctx,
        )
        assert result.page == 2
        sent = [e for e in conn.log if e[0] == "execute" and "LIMIT" in e[1]]
        assert sent and "`it_pyf_100%%`" in sent[0][1] and "`rate%%`" in sent[0][1] and sent[0][2] == [5, 5]

    def test_a_query_of_the_user_with_a_percent_is_bound_with_and_without_parameters(self) -> None:
        plain = my.prepare("SELECT * FROM t WHERE a LIKE 'a%'", {})
        assert plain.text == "SELECT * FROM t WHERE a LIKE 'a%'" and plain.args is None
        bound = my.prepare("SELECT * FROM t WHERE a LIKE 'a%' AND b = @b", {"b": 1})
        assert bound.text % tuple(bound.args or []) == "SELECT * FROM t WHERE a LIKE 'a%' AND b = 1"
