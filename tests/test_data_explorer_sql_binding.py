"""SQL data explorer sources bind ``@name`` parameters (drivers mocked, as in the other provider tests): Postgres
(``$1``), MySQL (``%s``), SQL Server (``%(name)s``) and SQLite (real), also through the executor and the
``data-explorer`` service."""

from __future__ import annotations

import datetime
import os
import sqlite3
import sys
from typing import Any
from unittest.mock import MagicMock

import pytest

for _mod in ("asyncpg", "aiomysql", "pymssql"):
    try:
        __import__(_mod)
    except ImportError:
        sys.modules[_mod] = MagicMock()

_PLUGINS_ROOT = os.path.join(os.path.dirname(__file__), "..", "plugins")
for _plugin in ("data-explorer", "data-explorer-sql", "data-explorer-postgres", "data-explorer-mysql", "data-explorer-mssql"):
    _path = os.path.join(_PLUGINS_ROOT, _plugin)
    if _path not in sys.path:
        sys.path.insert(0, _path)

from qodalis_cli_data_explorer import DataExplorerExecutor, DataExplorerRegistry, DataExplorerService  # noqa: E402
from qodalis_cli_data_explorer_mssql import mssql_provider as mssql_mod  # noqa: E402
from qodalis_cli_data_explorer_mysql import mysql_provider as mysql_mod  # noqa: E402
from qodalis_cli_data_explorer_postgres import postgres_provider as pg_mod  # noqa: E402
from qodalis_cli_data_explorer_sql import SqlDataExplorerProvider  # noqa: E402
from qodalis_cli_server_abstractions import (  # noqa: E402
    CliDataExplorerRequest,
    DataExplorerExecutionContext,
    DataExplorerLanguage as L,
    DataExplorerProviderOptions,
)


def context(query: str, parameters: Any, read_only: bool = False) -> DataExplorerExecutionContext:
    return DataExplorerExecutionContext(
        query=query, parameters=parameters,
        options=DataExplorerProviderOptions(name="test-db", description="", language=L.SQL, read_only=read_only),
    )


# --------------------------------------------------------------------------- Postgres (asyncpg)


class FakePgStatement:
    def __init__(self, log: list[Any]) -> None:
        self._log = log

    def get_attributes(self) -> list[Any]:
        attr = MagicMock()
        attr.name = "id"
        attr.type.oid = 23
        return [attr]

    def get_parameters(self) -> list[Any]:
        return []

    async def fetch(self, *values: Any) -> list[Any]:
        self._log.append(("fetch", values))
        return [{"id": 1}]


class FakePgTransaction:
    def __init__(self, log: list[Any], readonly: bool) -> None:
        self.log, self.readonly = log, readonly

    async def start(self) -> None:
        self.log.append(("execute", "BEGIN READ ONLY" if self.readonly else "BEGIN"))

    async def commit(self) -> None:
        self.log.append(("execute", "COMMIT"))

    async def rollback(self) -> None:
        self.log.append(("execute", "ROLLBACK"))


class FakePgConnection:
    def __init__(self, log: list[Any]) -> None:
        self.log = log

    def transaction(self, readonly: bool = False) -> FakePgTransaction:
        return FakePgTransaction(self.log, readonly)

    async def fetchval(self, text: str, *values: Any) -> None:
        self.log.append(("set_config", values[0]))

    async def prepare(self, text: str) -> FakePgStatement:
        self.log.append(("prepare", text))
        return FakePgStatement(self.log)

    async def close(self) -> None:
        self.log.append(("close",))


@pytest.fixture()
def pg(monkeypatch) -> list[Any]:
    log: list[Any] = []

    async def connect(_: str) -> FakePgConnection:
        return FakePgConnection(log)

    async def no_init(_conn: Any) -> None:
        return None

    monkeypatch.setattr(pg_mod, "asyncpg", MagicMock(connect=connect))
    monkeypatch.setattr(pg_mod, "_init_connection", no_init)
    return log


class TestPostgres:
    async def test_sends_dollar_placeholders_with_the_values(self, pg) -> None:
        provider = pg_mod.PostgresDataExplorerProvider("postgresql://x")
        frm = datetime.datetime(2026, 12, 1, tzinfo=datetime.timezone.utc)
        result = await provider.execute_async(context(
            "SELECT id FROM t WHERE a = @a AND id IN (@ids) AND d >= @d AND b = @a", {"a": "x", "ids": [1, 2], "d": frm}, True,
        ))
        assert result.success and result.rows == [[1]]
        assert pg == [
            ("execute", "BEGIN READ ONLY"),
            ("set_config", "statement_timeout"),
            ("prepare", "SELECT id FROM t WHERE a = $1 AND id IN ($2, $3) AND d >= $4 AND b = $1"),
            ("fetch", ("x", 1, 2, frm)),
            ("execute", "ROLLBACK"),
            ("close",),
        ]

    async def test_an_injection_attempt_stays_a_value(self, pg) -> None:
        provider = pg_mod.PostgresDataExplorerProvider("postgresql://x")
        await provider.execute_async(context("SELECT 1 WHERE n = @n", {"n": "'; DROP TABLE x; --"}))
        assert ("prepare", "SELECT 1 WHERE n = $1") in pg
        assert ("fetch", ("'; DROP TABLE x; --",)) in pg

    async def test_a_missing_parameter_answers_its_code_without_connecting(self, pg) -> None:
        provider = pg_mod.PostgresDataExplorerProvider("postgresql://x")
        result = await provider.execute_async(context("SELECT @a, @b", {"a": 1}))
        assert (result.success, result.error_code) == (False, "missing_parameter")
        assert "@b" in (result.error or "")
        assert pg == []

    async def test_a_query_without_parameters_and_a_positional_list_run_as_before(self, pg) -> None:
        provider = pg_mod.PostgresDataExplorerProvider("postgresql://x")
        await provider.execute_async(context("SELECT @@x, $1", {}))
        await provider.execute_async(context("SELECT $1, $2", [7, 8]))
        assert ("prepare", "SELECT @@x, $1") in pg and ("fetch", ()) in pg
        assert ("prepare", "SELECT $1, $2") in pg and ("fetch", (7, 8)) in pg


# --------------------------------------------------------------------------- MySQL (aiomysql)


class FakeMysqlCursor:
    def __init__(self, log: list[Any]) -> None:
        self.log = log
        self.description = [("id", 3)]
        self.rowcount = 1
        self._result = None

    async def __aenter__(self) -> "FakeMysqlCursor":
        return self

    async def __aexit__(self, *_: Any) -> None:
        return None

    def __await__(self) -> Any:
        async def me() -> "FakeMysqlCursor":
            return self

        return me().__await__()

    async def execute(self, query: str, args: Any = None) -> None:
        self.log.append(("execute", query, args))

    async def fetchall(self) -> list[Any]:
        return [(1,)]

    async def fetchmany(self, count: int) -> list[Any]:
        return [(1,)]


class FakeMysqlConnection:
    def __init__(self, log: list[Any]) -> None:
        self.log = log
        self.client_flag = 0

    def cursor(self, _cls: Any = None) -> FakeMysqlCursor:
        return FakeMysqlCursor(self.log)

    async def _connect(self) -> None:
        return None

    async def ensure_closed(self) -> None:
        self.log.append(("close",))

    def close(self) -> None:
        self.log.append(("drop",))


@pytest.fixture()
def mysql(monkeypatch) -> list[Any]:
    log: list[Any] = []
    monkeypatch.setattr(mysql_mod.aiomysql, "Connection", lambda **_: FakeMysqlConnection(log))
    return log


class TestMysql:
    async def test_sends_percent_s_with_the_values_repeated_per_occurrence_and_literal_percents_doubled(self, mysql) -> None:
        provider = mysql_mod.MysqlDataExplorerProvider("mysql://u:p@h:3306/d")
        result = await provider.execute_async(context(
            "SELECT id FROM t WHERE a = @a AND b IN (@ids) OR c = @a AND e = 'x@y.z' AND n LIKE 'a%'", {"a": "x", "ids": [1, 2]}, True,
        ))
        assert result.success
        assert ("execute", "SELECT id FROM t WHERE a = %s AND b IN (%s, %s) OR c = %s AND e = 'x@y.z' AND n LIKE 'a%%'", ["x", 1, 2, "x"]) in mysql

    async def test_a_missing_parameter_answers_its_code(self, mysql) -> None:
        provider = mysql_mod.MysqlDataExplorerProvider("mysql://u:p@h:3306/d")
        result = await provider.execute_async(context("SELECT @a", {"b": 1}))
        assert result.error_code == "missing_parameter"
        assert mysql == []

    async def test_a_query_without_parameters_runs_as_it_is(self, mysql) -> None:
        provider = mysql_mod.MysqlDataExplorerProvider("mysql://u:p@h:3306/d")
        await provider.execute_async(context("SELECT @x := 1, @@version LIKE '5%'", {}))
        assert ("execute", "SELECT @x := 1, @@version LIKE '5%'", None) in mysql


# --------------------------------------------------------------------------- SQL Server (pymssql)


class FakeMssqlCursor:
    def __init__(self, log: list[Any]) -> None:
        self.log = log
        self.description = [("id",)]
        self.rowcount = 1
        self._describe = False

    def execute(self, query: str, args: Any = None) -> None:
        self._describe = "dm_exec_describe_first_result_set" in query
        self.log.append(("execute", query, () if args is None else args))

    def fetchall(self) -> list[Any]:
        return [("int",)] if self._describe else [(1,)]

    def nextset(self) -> None:
        return None


class FakeMssqlConnection:
    def __init__(self, log: list[Any]) -> None:
        self.log = log

    def cursor(self) -> FakeMssqlCursor:
        return FakeMssqlCursor(self.log)

    def close(self) -> None:
        self.log.append(("close",))


@pytest.fixture()
def mssql(monkeypatch) -> list[Any]:
    log: list[Any] = []
    monkeypatch.setattr(mssql_mod.MssqlDataExplorerProvider, "_connect", lambda self, timeout_seconds=0: FakeMssqlConnection(log))
    return log


class TestMssql:
    def make(self) -> Any:
        return mssql_mod.MssqlDataExplorerProvider("Server=h;Database=d;User Id=u;Password=p")

    async def test_passes_the_values_by_name_in_the_read_only_run_too(self, mssql) -> None:
        result = await self.make().execute_async(context(
            "SELECT @@ROWCOUNT, id FROM t WHERE a = @a AND id IN (@ids) AND n LIKE 'x%'", {"a": "x", "ids": [1, 2]}, True,
        ))
        assert result.success
        assert ("execute", "SELECT @@ROWCOUNT, id FROM t WHERE a = %(a)s AND id IN (%(ids_0)s, %(ids_1)s) AND n LIKE 'x%%'",
                {"a": "x", "ids_0": 1, "ids_1": 2}) in mssql
        assert ("execute", "IF @@TRANCOUNT > 0 ROLLBACK TRANSACTION", ()) in mssql

    async def test_a_missing_parameter_answers_its_code_without_connecting(self, mssql) -> None:
        result = await self.make().execute_async(context("SELECT @a", {"b": 1}))
        assert result.error_code == "missing_parameter"
        assert mssql == []

    async def test_a_query_without_parameters_runs_as_it_is(self, mssql) -> None:
        await self.make().execute_async(context("SELECT @@version", {}))
        assert ("execute", "SELECT @@version", ()) in mssql


# --------------------------------------------------------------------------- SQLite (real)


@pytest.fixture()
def shop(tmp_path) -> str:
    file = str(tmp_path / "shop.db")
    db = sqlite3.connect(file)
    db.executescript(
        """CREATE TABLE sales (id INTEGER PRIMARY KEY, region TEXT, amount REAL, sold_at TEXT, paid INTEGER);
        INSERT INTO sales (region, amount, sold_at, paid) VALUES ('north', 10, '2026-12-01', 1), ('north', 20, '2026-12-02', 0),
          ('south', 30, '2026-12-03', 1), ('east', 40, '2026-12-04', 1), ('west', 50, '2026-12-05', 0)"""
    )
    db.commit()
    db.close()
    return file


class TestSqlite:
    async def run(self, file: str, query: str, parameters: Any) -> Any:
        return await SqlDataExplorerProvider(file).execute_async(context(query, parameters))

    async def test_binds_arrays_and_named_values(self, shop) -> None:
        result = await self.run(
            shop,
            "SELECT region, SUM(amount) AS total FROM sales WHERE region IN (@regions) AND sold_at >= @from GROUP BY region ORDER BY region",
            {"regions": ["north", "south"], "from": "2026-12-02"},
        )
        assert result.success, result.error
        assert result.columns == ["region", "total"] and result.rows == [["north", 20.0], ["south", 30.0]]

    async def test_dates_become_iso_strings_and_booleans_0_or_1(self, shop) -> None:
        result = await self.run(
            shop, "SELECT COUNT(*) FROM sales WHERE sold_at >= @d AND paid = @p", {"d": datetime.date(2026, 12, 3), "p": True},
        )
        assert result.rows == [[2]]

    async def test_colon_and_dollar_names_still_work(self, shop) -> None:
        assert (await self.run(shop, "SELECT COUNT(*) FROM sales WHERE region = :r", {"r": "north"})).rows == [[2]]
        assert (await self.run(shop, "SELECT COUNT(*) FROM sales WHERE region = $r", {"r": "north"})).rows == [[2]]

    async def test_an_empty_array_matches_nothing(self, shop) -> None:
        assert (await self.run(shop, "SELECT COUNT(*) FROM sales WHERE region IN (@r)", {"r": []})).rows == [[0]]

    async def test_a_missing_parameter_answers_its_code(self, shop) -> None:
        result = await self.run(shop, "SELECT @a, @b", {"a": 1})
        assert (result.success, result.error_code) == (False, "missing_parameter")
        assert "@b" in (result.error or "")

    async def test_an_injection_attempt_stays_a_value(self, shop) -> None:
        result = await self.run(shop, "SELECT COUNT(*) AS n FROM sales WHERE region = @r", {"r": "'; DROP TABLE sales; --"})
        assert result.success and result.rows == [[0]]
        db = sqlite3.connect(shop)
        assert db.execute("SELECT COUNT(*) FROM sales").fetchone()[0] == 5
        db.close()


class TestThroughTheService:
    def make(self, file: str) -> DataExplorerService:
        registry = DataExplorerRegistry()
        registry.register(SqlDataExplorerProvider(file), DataExplorerProviderOptions(name="shop", description="", language=L.SQL, dialect="sqlite"))
        executor = DataExplorerExecutor(registry)
        return DataExplorerService(lambda: (registry, executor))

    async def test_parameters_reach_the_source_through_the_same_executor(self, shop) -> None:
        service = self.make(shop)
        result = await service.execute(CliDataExplorerRequest(
            source="shop",
            query="SELECT region, SUM(amount) AS total FROM sales WHERE region IN (@regions) AND sold_at >= @from GROUP BY region ORDER BY region",
            parameters={"regions": ["north", "south"], "from": "2026-12-02"},
        ))
        assert result.success and result.rows == [["north", 20.0], ["south", 30.0]]

    async def test_missing_parameter_is_in_the_result_not_raised(self, shop) -> None:
        missing = await self.make(shop).execute(CliDataExplorerRequest(source="shop", query="SELECT @a, @b", parameters={"a": 1}))
        assert (missing.success, missing.error_code) == (False, "missing_parameter")
        assert "@b" in (missing.error or "")

    async def test_the_executor_maps_a_raised_missing_parameter_error(self) -> None:
        from qodalis_cli_server_abstractions import IDataExplorerProvider, MissingParameterError

        class Raising(IDataExplorerProvider):
            async def execute_async(self, ctx: Any) -> Any:
                raise MissingParameterError("zed")

        registry = DataExplorerRegistry()
        registry.register(Raising(), DataExplorerProviderOptions(name="r", description=""))
        res = await DataExplorerExecutor(registry).execute_async({"source": "r", "query": "SELECT @zed", "parameters": {}})
        assert (res.success, res.error_code) == (False, "missing_parameter")
        assert "@zed" in (res.error or "")
