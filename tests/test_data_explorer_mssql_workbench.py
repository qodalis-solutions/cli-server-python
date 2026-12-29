"""The SQL Server provider of the data explorer workbench, with a fake ``pymssql`` connection.  No SQL Server instance was
available, so this is the only test of this provider: connection string, identifiers and catalog shaping, the row cap that
cancels the rest of a result, the transaction modes, batches, cancel (the driver's cancel and ``KILL`` from a second
connection), the count's fallback to the estimate, explain from the showplan XML, export and value types."""

from __future__ import annotations

import asyncio
import os
import sys
import threading
import time
from typing import Any

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "plugins", "data-explorer-mssql"))

import qodalis_server_data_explorer_mssql.mssql_provider as ms  # noqa: E402
from qodalis_server_data_explorer_mssql.mssql_catalog import (  # noqa: E402
    describe_parts,
    object_name_of,
    object_ref_of,
    qualified_name,
    quote_ident,
    schema_tables_of,
    type_text,
)
from qodalis_server_data_explorer_mssql.mssql_plan import plan_tree_of  # noqa: E402
from qodalis_server_abstractions import (  # noqa: E402
    DataExplorerBrowseRequest,
    DataExplorerExecutionContext,
    DataExplorerLanguage,
    DataExplorerObject,
    DataExplorerOperationContext,
    DataExplorerProviderOptions,
)


GUID = "6F9619FF-8B86-D011-B42D-00C04FC964FF"


def options(**changes: Any) -> DataExplorerProviderOptions:
    values: dict[str, Any] = {"name": "ms", "description": "d", "language": DataExplorerLanguage.SQL, "read_only": True}
    values.update(changes)
    return DataExplorerProviderOptions(**values)


def context(query: str = "SELECT 1", signal: Any = None, max_rows: int | None = 3, **changes: Any) -> DataExplorerExecutionContext:
    return DataExplorerExecutionContext(query=query, parameters={}, options=options(**changes), signal=signal, max_rows=max_rows)


def operation(signal: Any = None, **changes: Any) -> DataExplorerOperationContext:
    return DataExplorerOperationContext(options=options(**changes), max_rows=1000, signal=signal)


class Script:
    """What a fake server answers: ``(pattern, [recordsets])`` where a recordset is ``(columns, rows)``; a pattern that is an
    exception class or instance raises."""

    def __init__(self, *answers: tuple[str, Any]) -> None:
        self.answers = list(answers)

    def find(self, text: str) -> Any:
        for pattern, answer in self.answers:
            if pattern in text:
                return answer
        return []


class FakeCursor:
    def __init__(self, conn: "FakeConn") -> None:
        self.conn = conn
        self.description: Any = None
        self.rowcount = -1
        self._sets: list[tuple[list[str], list[Any]]] = []
        self._rows: list[Any] = []
        self._generation = 0

    def _stale(self) -> bool:
        """A real SQL Server connection (one session, no MARS) drops the rows a cursor still waits with when another statement runs on the
        connection: a read that asked the server something else before it fetched its rows got none (found on a real server)."""
        if self._generation != self.conn.generation:
            self._rows = []
            self._sets = []
            return True
        return False

    def execute(self, text: str, params: Any = None) -> None:
        self.conn.generation += 1
        self._generation = self.conn.generation
        self.conn.log.append(text if params is None else (text, params))
        if params is not None:
            # pymssql applies ``%`` formatting to the whole text when there are parameters
            text = text % params
        if self.conn.block is not None and "WAITFOR" in text:
            self.conn.entered.set()
            self.conn.block.wait(30)
            raise RuntimeError("Statement cancelled")
        answer = self.conn.script.find(text)
        if isinstance(answer, BaseException):
            raise answer
        if isinstance(answer, int):
            self._sets = []
            self.rowcount = answer
            return
        self._sets = list(answer)
        self._open()

    def _open(self) -> None:
        if self._sets:
            columns, rows = self._sets[0]
            self.description = [(c, 1) for c in columns]
            self._rows = list(rows)
        else:
            self.description = None
            self._rows = []

    def fetchmany(self, count: int) -> list[Any]:
        self.conn.fetches.append(count)
        self._stale()
        taken, self._rows = self._rows[:count], self._rows[count:]
        return taken

    def fetchall(self) -> list[Any]:
        self._stale()
        rows, self._rows = self._rows, []
        return rows

    def fetchone(self) -> Any:
        self._stale()
        return self._rows.pop(0) if self._rows else None

    def nextset(self) -> bool | None:
        self._stale()
        if len(self._sets) > 1:
            self._sets = self._sets[1:]
            self._open()
            return True
        return None


class FakeInner:
    def __init__(self, conn: "FakeConn") -> None:
        self.conn = conn

    def cancel(self) -> None:
        self.conn.cancelled = True
        if self.conn.block is not None:
            self.conn.block.set()


class FakeConn:
    def __init__(self, script: Script, spid: int = 55) -> None:
        self.script = script
        self.generation = 0
        self.log: list[Any] = []
        self.fetches: list[int] = []
        self.closed = False
        self.cancelled = False
        self.block: threading.Event | None = None
        self.entered = threading.Event()
        self._conn = FakeInner(self)
        script.answers.insert(0, ("SELECT @@SPID", [(["spid"], [(spid,)])]))

    def cursor(self) -> FakeCursor:
        return FakeCursor(self)

    def close(self) -> None:
        self.closed = True


class Server:
    """The provider's connections: every ``_connect`` call is one fake connection on the same script."""

    def __init__(self, script: Script) -> None:
        self.script = script
        self.conns: list[FakeConn] = []
        self.timeouts: list[int] = []
        self.block_first = False

    def connect(self, timeout_seconds: int = 0) -> FakeConn:
        conn = FakeConn(self.script)
        if self.block_first and not self.conns:
            conn.block = threading.Event()
        self.conns.append(conn)
        self.timeouts.append(timeout_seconds)
        return conn


def provider(script: Script, monkeypatch: pytest.MonkeyPatch) -> tuple[ms.MssqlDataExplorerProvider, Server]:
    server = Server(script)
    p = ms.MssqlDataExplorerProvider("Server=db.local,1444;Database=shop;User Id=sa;Password=p;TrustServerCertificate=true")
    monkeypatch.setattr(p, "_connect", server.connect)
    return p, server


class TestConnectionAndNames:
    def test_reads_the_ado_net_connection_string(self) -> None:
        p = ms.MssqlDataExplorerProvider("Server=db.local,1444;Database=shop;User Id=sa;Password=p=1;Trust Server Certificate=true")
        assert (p._host, p._port, p._database, p._user, p._password) == ("db.local", 1444, "shop", "sa", "p=1")
        assert ms.MssqlDataExplorerProvider("Server=db;uid=u;pwd=x")._port == 1433

    def test_quotes_each_part_with_brackets_and_doubles_a_closing_one(self) -> None:
        assert quote_ident("we]ird") == "[we]]ird]"
        assert qualified_name(object_ref_of("orders", "sales")) == "[sales].[orders]"
        assert object_name_of("dbo", "t") == "t" and object_name_of("sales", "t") == "sales.t"

    def test_type_text_writes_lengths_the_way_the_server_does(self) -> None:
        assert type_text({"type_name": "varchar", "max_length": 120}) == "varchar(120)"
        assert type_text({"type_name": "nvarchar", "max_length": 240}) == "nvarchar(120)"
        assert type_text({"type_name": "nvarchar", "max_length": -1}) == "nvarchar(max)"
        assert type_text({"type_name": "decimal", "precision": 10, "scale": 2}) == "decimal(10,2)"
        assert type_text({"type_name": "datetime2", "scale": 3}) == "datetime2(3)"
        assert type_text({"type_name": "int"}) == "int"

    def test_the_message_of_a_driver_error_is_the_servers(self) -> None:
        error = RuntimeError(208, b"Invalid object name 'nope'.DB-Lib error message 20018, severity 16:\nGeneral SQL Server error")
        assert ms._message_of(error) == "Invalid object name 'nope'."
        assert ms._message_of(ValueError("plain")) == "plain"

    def test_schema_and_describe_shaping(self) -> None:
        tables = schema_tables_of([
            {"schema_name": "dbo", "table_name": "c", "kind": "U ", "column_name": "id", "type_name": "int", "is_nullable": 0, "is_primary": 1},
            {"schema_name": "sales", "table_name": "v", "kind": "V ", "column_name": "x", "type_name": "varchar", "max_length": 20, "is_nullable": 1, "is_primary": 0},
        ])
        assert [(t.name, t.type) for t in tables] == [("c", "table"), ("sales.v", "view")]
        parts = describe_parts(
            [{"name": "id", "type_name": "int", "is_nullable": 0, "is_identity": 1}],
            [{"index_name": "PK_c", "is_unique": 1, "is_primary_key": 1, "type_desc": "CLUSTERED", "column_name": "id"}],
            [], {"kind": "U "}, {"row_count": 4, "reserved_pages": 3, "used_pages": 2},
        )
        assert [i.name for i in parts.indexes] == ["PK_c"] and parts.fields[0].key == "primary"


class TestExecute:
    async def test_reads_one_past_the_cap_and_cancels_the_rest_of_the_result_in_a_rolled_back_transaction(self, monkeypatch: pytest.MonkeyPatch) -> None:
        p, server = provider(Script(("FROM t", [(["n"], [(i,) for i in range(10)])])), monkeypatch)
        result = await p.execute_async(context("SELECT n FROM t", max_rows=3, timeout=1500))
        conn = server.conns[0]
        assert result.success and result.rows == [[0], [1], [2], [3]] and result.columns == ["n"]
        assert 4 in conn.fetches and conn.cancelled  # the cap is asked of the driver, the remainder cancelled
        assert conn.log[0] == "BEGIN TRANSACTION" and "IF @@TRANCOUNT > 0 ROLLBACK TRANSACTION" in conn.log
        assert server.timeouts == [2] and conn.closed  # 1500 ms is the query timeout, in whole seconds rounded up

    async def test_every_recordset_is_a_set_and_a_write_reports_the_rows_it_changed(self, monkeypatch: pytest.MonkeyPatch) -> None:
        p, _ = provider(Script(("SELECT", [(["a"], [(1,)]), (["b", "c"], [(2, 3)])]), ("UPDATE", 3)), monkeypatch)
        result = await p.execute_async(context("SELECT a; SELECT b, c"))
        assert [s.columns for s in result.results or []] == [["a"], ["b", "c"]]
        write = await p.execute_async(context("UPDATE t SET a = 1", read_only=False))
        assert write.success and write.affected_rows == 3 and write.columns == []

    async def test_two_columns_with_one_name_keep_both_values(self, monkeypatch: pytest.MonkeyPatch) -> None:
        p, _ = provider(Script(("JOIN", [(["id", "id"], [(1, 2)])])), monkeypatch)
        result = await p.execute_async(context("SELECT a.id, b.id FROM a JOIN b"))
        assert result.columns == ["id", "id"] and result.rows == [[1, 2]]

    async def test_writes_a_time_as_sql_server_does_and_a_uniqueidentifier_in_lower_case_with_dashes(self, monkeypatch: pytest.MonkeyPatch) -> None:
        import datetime
        import uuid

        rows = [(datetime.time(3, 4, 5, 123456), datetime.time(3, 4, 5, 500000), datetime.time(3, 4, 5), uuid.UUID("6F9619FF-8B86-D011-B42D-00C04FC964FF"), "ABC")]
        p, _ = provider(Script(("FROM t", [(["t7", "t3", "t0", "g", "n"], rows)])), monkeypatch)
        result = await p.execute_async(context("SELECT t7, t3, t0, g, n FROM t"))
        assert result.rows == [["03:04:05.123456", "03:04:05.5", "03:04:05", "6f9619ff-8b86-d011-b42d-00c04fc964ff", "ABC"]]
        assert ms.time_text(datetime.time(3, 4, 5, 10000)) == "03:04:05.01" and ms.time_text(datetime.time(23, 59, 59, 999000)) == "23:59:59.999"

    async def test_a_failure_is_the_error_of_the_result_and_still_rolls_back(self, monkeypatch: pytest.MonkeyPatch) -> None:
        p, server = provider(Script(("nope", RuntimeError(208, b"Invalid object name 'nope'."))), monkeypatch)
        result = await p.execute_async(context("SELECT * FROM nope"))
        assert result.success is False and result.error == "Invalid object name 'nope'."
        assert "IF @@TRANCOUNT > 0 ROLLBACK TRANSACTION" in server.conns[0].log

    async def test_binds_named_parameters_by_name(self, monkeypatch: pytest.MonkeyPatch) -> None:
        p, server = provider(Script(("FROM t", [(["n"], [(1,)])])), monkeypatch)
        ctx = context("SELECT n FROM t WHERE a = @a")
        ctx.parameters = {"a": 5}
        await p.execute_async(ctx)
        assert ("SELECT n FROM t WHERE a = %(a)s", {"a": 5}) in server.conns[0].log

    async def test_column_types_are_asked_of_the_server_for_a_statement_without_parameters(self, monkeypatch: pytest.MonkeyPatch) -> None:
        p, _ = provider(Script(("dm_exec_describe_first_result_set", [(["system_type_name"], [("int",), ("varchar(20)",)])]), ("FROM t", [(["a", "b"], [(1, "x")])])), monkeypatch)
        result = await p.execute_async(context("SELECT a, b FROM t"))
        assert result.column_types == ["int", "varchar(20)"]


class TestBatches:
    async def test_runs_each_statement_in_one_rolled_back_transaction(self, monkeypatch: pytest.MonkeyPatch) -> None:
        p, server = provider(Script(("FROM a", [(["x"], [(1,)])]), ("FROM b", [(["y"], [(2,)])])), monkeypatch)
        sets = await p.execute_batch_async(context(), ["SELECT x FROM a", "SELECT y FROM b"])
        assert [(s.statement, s.rows) for s in sets] == [("SELECT x FROM a", [[1]]), ("SELECT y FROM b", [[2]])]
        assert len(server.conns) == 1 and server.conns[0].log[-1] == "IF @@TRANCOUNT > 0 ROLLBACK TRANSACTION"

    async def test_commits_a_writable_script_and_names_a_failing_statement(self, monkeypatch: pytest.MonkeyPatch) -> None:
        p, server = provider(Script(("bad", RuntimeError(102, b"Incorrect syntax near 'bad'.")), ("FROM a", [(["x"], [(1,)])])), monkeypatch)
        sets = await p.execute_batch_async(context(read_only=False), ["SELECT x FROM a"])
        assert "COMMIT TRANSACTION" in server.conns[0].log and len(sets) == 1
        with pytest.raises(ms.BatchError) as raised:
            await p.execute_batch_async(context(read_only=False), ["SELECT x FROM a", "bad", "SELECT 3"])
        assert str(raised.value) == "Statement 2 failed: Incorrect syntax near 'bad'."
        assert [s.statement for s in raised.value.results] == ["SELECT x FROM a"]
        assert "COMMIT TRANSACTION" not in server.conns[1].log and "IF @@TRANCOUNT > 0 ROLLBACK TRANSACTION" in server.conns[1].log


class TestCancel:
    async def test_a_cancel_uses_the_drivers_cancel_then_kills_the_session_from_a_second_connection(self, monkeypatch: pytest.MonkeyPatch) -> None:
        p, server = provider(Script(("dm_exec_connections", [(["g"], [(GUID,)])])), monkeypatch)
        server.block_first = True
        signal = asyncio.Event()
        task = asyncio.ensure_future(p.execute_async(context("WAITFOR DELAY '00:01:00'", signal=signal)))
        while not server.conns or not server.conns[0].entered.is_set():
            await asyncio.sleep(0.01)
        started = time.monotonic()
        signal.set()
        with pytest.raises(ms.OperationCancelled):
            await task
        assert time.monotonic() - started < 15  # prompt, not instant: a busy machine may be slow, a wait for the 1-minute delay is not
        assert server.conns[0].cancelled
        # One batch that checks the session is still this connection's before it kills it
        kills = [e for c in server.conns[1:] for e in c.log if "KILL 55" in str(e)]
        assert len(kills) == 1 and f"c.connection_id = '{GUID}'" in kills[0] and kills[0].startswith("IF EXISTS")

    async def test_without_the_connection_guid_only_the_drivers_cancel_is_used(self, monkeypatch: pytest.MonkeyPatch) -> None:
        # No VIEW SERVER STATE: the guid cannot be read, so no KILL could be told to hit the right session
        p, server = provider(Script(("dm_exec_connections", PermissionError("denied"))), monkeypatch)
        server.block_first = True
        signal = asyncio.Event()
        task = asyncio.ensure_future(p.execute_async(context("WAITFOR DELAY '00:01:00'", signal=signal)))
        while not server.conns or not server.conns[0].entered.is_set():
            await asyncio.sleep(0.01)
        signal.set()
        with pytest.raises(ms.OperationCancelled):
            await task
        assert server.conns[0].cancelled and len(server.conns) == 1

    async def test_a_finished_job_no_longer_names_a_session_to_kill(self, monkeypatch: pytest.MonkeyPatch) -> None:
        # The id of a closed session may belong to another connection by now (PY-7)
        p, server = provider(Script(("dm_exec_connections", [(["g"], [(GUID,)])])), monkeypatch)
        made: list[ms.Handle] = []
        real = ms.Handle

        def capture() -> ms.Handle:
            made.append(real())
            return made[-1]

        monkeypatch.setattr(ms, "Handle", capture)
        assert (await p.execute_async(context("SELECT 1", signal=asyncio.Event()))).success
        assert made[0].spid is None and made[0].connection_guid is None and made[0].conn is None
        made[0].cancel()
        assert len(server.conns) == 1

    def test_kill_is_sent_only_for_a_real_session_id(self, monkeypatch: pytest.MonkeyPatch) -> None:
        p, server = provider(Script(), monkeypatch)
        for bad in (0, -1, True, "1; DROP TABLE t"):
            p._kill_session(bad, GUID)  # type: ignore[arg-type]
        for bad_guid in ("", "x'; KILL 1; --", None):
            p._kill_session(55, bad_guid)  # type: ignore[arg-type]
        assert server.conns == []


class TestObjects:
    async def test_describe_binds_the_schema_and_table_and_shapes_the_answers(self, monkeypatch: pytest.MonkeyPatch) -> None:
        p, server = provider(Script(
            ("FROM sys.objects o", [(["kind", "comment"], [("U ", "customers of the shop")])]),
            ("FROM sys.columns", [(["name", "type_name", "max_length", "precision", "scale", "is_nullable", "is_identity", "default_value", "comment", "is_computed"], [("id", "int", 4, 10, 0, 0, 1, None, None, 0)])]),
            ("FROM sys.indexes", [(["index_name", "is_unique", "is_primary_key", "type_desc", "column_name"], [("PK_c", 1, 1, "CLUSTERED", "id")])]),
        ), monkeypatch)
        details = await p.describe_object_async(DataExplorerObject(name="c", label="c", type="table", namespace="dbo"), operation())
        assert [f.name for f in details.fields] == ["id"]
        assert any(isinstance(e, tuple) and e[1] == ("dbo", "c") for e in server.conns[0].log)

    async def test_browse_pages_with_offset_fetch_and_quoted_parts(self, monkeypatch: pytest.MonkeyPatch) -> None:
        p, server = provider(Script(
            ("FROM sys.columns", [(["name", "pk_position"], [("id", 1), ("name", 0)])]),
            ("OFFSET", [(["id", "name"], [(1, "a"), (2, "b")])]),
            ("estimated_rows", [(["estimated_rows"], [(5,)])]),
            ("COUNT_BIG", [(["n"], [(2,)])]),
        ), monkeypatch)
        result = await p.browse_object_async(
            DataExplorerObject(name="c", label="c", type="table", namespace="sales"),
            DataExplorerBrowseRequest(object="c", page=3, size=2, sort={"field": "name", "descending": True}), ["id", "name"], operation(),
        )
        # The page bounds are integers written into the text (no parameters: the server can analyse the statement for its column types)
        entry = next(e for e in server.conns[0].log if "OFFSET" in (e[0] if isinstance(e, tuple) else e))
        assert entry == "SELECT [id], [name] FROM [sales].[c] ORDER BY [name] DESC, [id] ASC OFFSET 4 ROWS FETCH NEXT 2 ROWS ONLY"
        assert result.rows == [[1, "a"], [2, "b"]] and result.total == 2 and result.page == 3

    async def test_browse_refuses_a_sort_field_the_table_does_not_have(self, monkeypatch: pytest.MonkeyPatch) -> None:
        p, _ = provider(Script(("FROM sys.columns", [(["name", "pk_position"], [("id", 1)])])), monkeypatch)
        with pytest.raises(ValueError, match="Cannot sort by nope"):
            await p.browse_object_async(
                DataExplorerObject(name="c", label="c", type="table"), DataExplorerBrowseRequest(object="c", sort={"field": "nope"}), None, operation(),
            )

    async def test_a_big_table_takes_its_total_from_the_estimate_without_counting(self, monkeypatch: pytest.MonkeyPatch) -> None:
        p, server = provider(Script(
            ("FROM sys.columns", [(["name", "pk_position"], [("id", 1)])]),
            ("OFFSET", [(["id"], [(1,)])]),
            ("estimated_rows", [(["estimated_rows"], [(250000,)])]),
        ), monkeypatch)
        result = await p.browse_object_async(DataExplorerObject(name="c", label="c", type="table"), DataExplorerBrowseRequest(object="c"), None, operation())
        assert result.total == 250000 and not any("COUNT_BIG" in str(e) for e in server.conns[0].log)

    async def test_count_falls_back_to_the_estimate_when_the_count_times_out(self, monkeypatch: pytest.MonkeyPatch) -> None:
        p, server = provider(Script(
            ("FROM sys.columns", [(["name", "pk_position"], [("id", 1)])]),
            ("COUNT_BIG", RuntimeError("Adaptive Server connection timed out")),
            ("estimated_rows", [(["estimated_rows"], [(1234,)])]),
        ), monkeypatch)
        count = await p.count_object_async(DataExplorerObject(name="c", label="c", type="table"), operation(timeout=4000))
        assert count == (1234, True)
        assert server.timeouts[0] == 2  # the count gets half the time

    async def test_count_does_not_hide_other_failures(self, monkeypatch: pytest.MonkeyPatch) -> None:
        p, _ = provider(Script(("FROM sys.columns", [(["name", "pk_position"], [("id", 1)])]), ("COUNT_BIG", RuntimeError(229, b"permission denied"))), monkeypatch)
        with pytest.raises(RuntimeError):
            await p.count_object_async(DataExplorerObject(name="c", label="c", type="table"), operation())


XML = (
    '<?xml version="1.0"?><ShowPlanXML xmlns="http://schemas.microsoft.com/sqlserver/2004/07/showplan" Version="1.5"><BatchSequence><Batch><Statements>'
    '<StmtSimple StatementText="SELECT * FROM c JOIN o ON o.CustomerId = c.Id WHERE c.Id &gt; 1"><QueryPlan>'
    '<RelOp NodeId="0" PhysicalOp="Nested Loops" LogicalOp="Inner Join" EstimateRows="12" EstimateIO="0" EstimateCPU="0.00004" AvgRowSize="40" EstimatedTotalSubtreeCost="0.0173" Parallel="0"><OutputList/><NestedLoops Optimized="0">'
    '<RelOp NodeId="1" PhysicalOp="Clustered Index Scan" LogicalOp="Clustered Index Scan" EstimateRows="4" EstimatedTotalSubtreeCost="0.0033" TableCardinality="4"><IndexScan Ordered="0"><Object Database="[demo]" Schema="[dbo]" Table="[Customers]" Index="[PK_Customers]" IndexKind="Clustered"/></IndexScan></RelOp>'
    '<RelOp NodeId="2" PhysicalOp="Index Seek" LogicalOp="Index Seek" EstimateRows="3" EstimatedTotalSubtreeCost="0.0032"><IndexScan><Object Database="[demo]" Schema="[dbo]" Table="[Orders]" Index="[IX_Orders_Customer]"/></IndexScan></RelOp>'
    "</NestedLoops></RelOp></QueryPlan></StmtSimple></Statements></Batch></BatchSequence></ShowPlanXML>"
)


class TestExplain:
    async def test_turns_showplan_on_in_a_batch_of_its_own_and_builds_the_tree(self, monkeypatch: pytest.MonkeyPatch) -> None:
        p, server = provider(Script(("FROM c JOIN o", [(["plan"], [(XML,)])])), monkeypatch)
        result = await p.explain_async(context("SELECT * FROM c JOIN o ON o.CustomerId = c.Id WHERE c.Id > 1"))
        assert server.conns[0].log == [
            "BEGIN TRANSACTION", "SET SHOWPLAN_XML ON", "SELECT * FROM c JOIN o ON o.CustomerId = c.Id WHERE c.Id > 1",
            "SET SHOWPLAN_XML OFF", "IF @@TRANCOUNT > 0 ROLLBACK TRANSACTION",
        ]
        assert result.format == "tree" and result.raw == XML
        assert result.plan is not None and (result.plan.label, result.plan.cost, result.plan.rows) == ("Nested Loops (Inner Join)", 0.0173, 12)
        assert [(c.label, c.cost, c.rows, c.detail) for c in result.plan.children] == [
            ("Clustered Index Scan", 0.0033, 4, "dbo.Customers (PK_Customers)"),
            ("Index Seek", 0.0032, 3, "dbo.Orders (IX_Orders_Customer)"),
        ]
        assert [(x.name, x.value) for x in result.plan.properties or []] == [("EstimateIO", "0"), ("EstimateCPU", "0.00004"), ("AvgRowSize", "40"), ("Parallel", "0")]

    async def test_turns_showplan_off_even_when_the_statement_fails(self, monkeypatch: pytest.MonkeyPatch) -> None:
        p, server = provider(Script(("FROM t", RuntimeError("Incorrect syntax"))), monkeypatch)
        with pytest.raises(RuntimeError):
            await p.explain_async(context("SELECT * FROM t"))
        assert "SET SHOWPLAN_XML OFF" in server.conns[0].log

    def test_answers_several_top_operators_under_one_node_and_the_xml_as_text_without_operators(self) -> None:
        two = '<ShowPlanXML><RelOp PhysicalOp="Table Scan" LogicalOp="Table Scan" EstimateRows="1" EstimatedTotalSubtreeCost="1"/><RelOp PhysicalOp="Index Seek" LogicalOp="Index Seek" EstimateRows="2" EstimatedTotalSubtreeCost="2"/></ShowPlanXML>'
        tree = plan_tree_of(two)
        assert tree is not None and tree.label == "Query plan" and [c.label for c in tree.children] == ["Table Scan", "Index Seek"]
        assert plan_tree_of("<ShowPlanXML><BatchSequence/></ShowPlanXML>") is None


class TestExport:
    async def test_hands_over_chunks_of_500_and_stops_one_past_the_cap(self, monkeypatch: pytest.MonkeyPatch) -> None:
        p, server = provider(Script(("FROM t", [(["n"], [(i,) for i in range(1300)])])), monkeypatch)
        chunks: list[int] = []

        async def on_rows(_columns: Any, rows: list[Any]) -> None:
            chunks.append(len(rows))

        await p.export_rows_async(context("SELECT n FROM t", max_rows=1200), on_rows)
        assert chunks == [500, 500, 201] and server.conns[0].cancelled

    async def test_refuses_a_statement_that_returns_no_rows(self, monkeypatch: pytest.MonkeyPatch) -> None:
        p, _ = provider(Script(("UPDATE", 1)), monkeypatch)

        async def on_rows(_columns: Any, _rows: list[Any]) -> None:
            raise AssertionError("no rows expected")

        with pytest.raises(ValueError, match="returns rows"):
            await p.export_rows_async(context("UPDATE t SET a = 1", read_only=False), on_rows)


class TestPercentInNames:
    """A ``%`` in a table or column name must not reach the driver's ``%`` formatting (PY-1)."""

    async def test_browse_of_a_table_and_columns_with_a_percent_runs(self, monkeypatch: pytest.MonkeyPatch) -> None:
        p, server = provider(Script(
            ("FROM sys.columns", [(["name", "pk_position"], [("rate%", 1), ("a%sb", 0)])]),
            ("OFFSET", [(["rate%"], [(1,)])]),
            ("estimated_rows", [(["estimated_rows"], [(5,)])]),
            ("COUNT_BIG", [(["n"], [(2,)])]),
        ), monkeypatch)
        result = await p.browse_object_async(
            DataExplorerObject(name="it_pyf_100%", label="x", type="table"),
            DataExplorerBrowseRequest(object="it_pyf_100%", page=1, size=2, sort={"field": "a%sb"}), ["rate%", "a%sb"], operation(),
        )
        assert result.rows == [[1]]
        # No parameters, so the driver applies no ``%`` formatting: a ``%`` in a name is written as it is
        text = next(e for e in server.conns[0].log if "OFFSET" in (e[0] if isinstance(e, tuple) else e))
        assert isinstance(text, str) and "[it_pyf_100%]" in text and "[rate%]" in text and text.endswith("OFFSET 0 ROWS FETCH NEXT 2 ROWS ONLY")

    def test_a_query_of_the_user_with_a_percent_is_bound_with_and_without_parameters(self) -> None:
        plain = ms.prepare("SELECT * FROM t WHERE a LIKE 'a%'", {})
        assert plain.text == "SELECT * FROM t WHERE a LIKE 'a%'" and not plain.values
        bound = ms.prepare("SELECT * FROM t WHERE a LIKE 'a%' AND b = @b", {"b": 1})
        assert bound.text % bound.values == "SELECT * FROM t WHERE a LIKE 'a%' AND b = 1"


class TestTheCapDoesNotSkipTheRestOfABatch:
    @pytest.mark.parametrize("text,single", [
        ("SELECT * FROM t", True), ("  -- c\nSELECT TOP 5 * FROM t", True), ("WITH x AS (SELECT 1) SELECT * FROM x", False),
        ("SELECT 1; SELECT 2", False), ("SELECT * FROM t INSERT INTO u VALUES (1)", False), ("SELECT * INTO u FROM t", False),
        ("DECLARE @a int = 1 SELECT 1", False), ("EXEC p", False), ("INSERT INTO t SELECT 1", False),
        ("SELECT * FROM big\nDISABLE TRIGGER trg ON t", False), ("SELECT 1 DISABLE TRIGGER trg ON t", False),
        ("SELECT * FROM big RECEIVE TOP (1) * FROM q", False), ("SELECT * FROM big\nUPDATETEXT t.c @p 0 0 'x'", False),
        ("SELECT * FROM big SAVE TRANSACTION s", False), ("SELECT * FROM big WRITETEXT t.c @p 'x'", False),
        ("SELECT * FROM big COMMIT", False), ("SELECT * FROM big SEND ON CONVERSATION @h", False), ("SELECT * FROM big GO", False),
        ("SELECT * FROM big UNION ALL SELECT * FROM big2", False), ("SELECT * FROM big -- ; DROP", True),
        ("SELECT 'a; b' AS [update] FROM t", True), ("SELECT * FROM t ORDER BY a OFFSET 5 ROWS FETCH NEXT 5 ROWS ONLY", True),
        ("SELECT (SELECT 1) AS x FROM t;", True), ("SELECT * FROM t; ", True),
    ])
    def test_only_a_lone_select_may_be_cancelled(self, text: str, single: bool) -> None:
        assert ms.is_single_select(text) is single

    async def test_a_batch_past_the_cap_is_read_and_dropped_not_cancelled(self, monkeypatch: pytest.MonkeyPatch) -> None:
        p, server = provider(Script(("SELECT 1; INSERT", [(["n"], [(i,) for i in range(10)])])), monkeypatch)
        result = await p.execute_async(context("SELECT 1; INSERT INTO t VALUES (1)", max_rows=3))
        assert result.success and len(result.rows) == 4
        assert not server.conns[0].cancelled

    async def test_a_lone_select_past_the_cap_is_cancelled(self, monkeypatch: pytest.MonkeyPatch) -> None:
        p, server = provider(Script(("SELECT n FROM t", [(["n"], [(i,) for i in range(10)])])), monkeypatch)
        result = await p.execute_async(context("SELECT n FROM t", max_rows=3))
        assert result.success and len(result.rows) == 4 and server.conns[0].cancelled


class TestDecimalsStayExact:
    def test_a_decimal_of_38_digits_and_a_money_value_keep_every_digit_and_their_scale(self) -> None:
        import decimal

        from qodalis_server_abstractions import normalize_value

        row = ms._row_values([decimal.Decimal("12345678901234567890123456789012345.678"), decimal.Decimal("19.9900"), decimal.Decimal("-0.10")])
        assert [normalize_value(v).value for v in row] == ["12345678901234567890123456789012345.678", "19.9900", "-0.10"]
        assert {normalize_value(v).type for v in row} == {"decimal"}
