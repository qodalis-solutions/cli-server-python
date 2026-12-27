"""The ``data-explorer`` service plugins get from ``context.services`` (spec: web-cli
``docs/superpowers/specs/2026-12-19-reports-plugin-design.md``, section 15.1): sources with their dialect, the schema
and a read-only ``execute`` through the API's executor."""

from __future__ import annotations

import asyncio
import os
import sqlite3
import sys
from typing import Any
from unittest.mock import MagicMock

import pytest
from fastapi.testclient import TestClient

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

from qodalis_cli import CliServerOptions, create_cli_server  # noqa: E402
from qodalis_cli_data_explorer import (  # noqa: E402
    DataExplorerExecutor,
    DataExplorerRegistry,
    DataExplorerService,
    plugin as data_explorer_entry,
)
from qodalis_cli_data_explorer_mssql import plugin as mssql_entry  # noqa: E402
from qodalis_cli_data_explorer_mysql import plugin as mysql_entry  # noqa: E402
from qodalis_cli_data_explorer_postgres import plugin as postgres_entry  # noqa: E402
from qodalis_cli_data_explorer_sql import SqlDataExplorerProvider, plugin as sql_entry  # noqa: E402
from qodalis_cli_server_abstractions import (  # noqa: E402
    DATA_EXPLORER_SERVICE,
    CLI_PLUGIN_LOAD_ORDER,
    CliDataExplorerRequest,
    CliPluginEntryInfo,
    DataExplorerAuditEntry,
    DataExplorerCaller,
    DataExplorerExecutionContext,
    DataExplorerLanguage as L,
    DataExplorerOutputFormat,
    DataExplorerProviderOptions,
    DataExplorerResult,
    IDataExplorerProvider,
)

DE = "/api/qcli/data-explorer"


def seed(tmp_path: Any) -> str:
    """A SQLite file with a table ``sales`` of five rows."""
    file = str(tmp_path / "shop.db")
    db = sqlite3.connect(file)
    db.executescript(
        """CREATE TABLE sales (id INTEGER PRIMARY KEY, region TEXT, amount REAL, sold_at TEXT);
        INSERT INTO sales (region, amount, sold_at) VALUES ('north', 10, '2026-12-01'), ('north', 20, '2026-12-02'),
          ('south', 30, '2026-12-03'), ('east', 40, '2026-12-04'), ('west', 50, '2026-12-05')"""
    )
    db.commit()
    db.close()
    return file


def count_sales(file: str) -> int:
    db = sqlite3.connect(file)
    try:
        return db.execute("SELECT COUNT(*) FROM sales").fetchone()[0]
    finally:
        db.close()


def code_entry(name: str, fn: Any, order: int | None = None) -> Any:
    fn.plugin = CliPluginEntryInfo(id=name, package=f"acme-{name}")
    if order is not None:
        fn.order = order
    return fn


def server(tmp_path: Any, configure: Any) -> Any:
    return create_cli_server(CliServerOptions(data_dir=str(tmp_path / "data"), allow_anonymous_admin=True, configure=configure))


def req(**kw: Any) -> CliDataExplorerRequest:
    kw.setdefault("source", "shop")
    return CliDataExplorerRequest(**kw)


class TestServiceInTheServer:
    def test_is_there_for_a_plugin_of_default_order_before_the_sources_are_added_and_sees_them_later(self, tmp_path) -> None:
        file = seed(tmp_path)
        seen: dict[str, Any] = {}

        def probe(context: Any) -> None:
            seen["service"] = context.services.get(DATA_EXPLORER_SERVICE)
            seen["sources"] = seen["service"].sources()

        def configure(b: Any) -> None:
            b.add_plugin(sql_entry, {"name": "shop", "filename": file, "readOnly": False})
            b.add_plugin(code_entry("probe", probe, 50))
            b.add_plugin(data_explorer_entry)

        result = server(tmp_path, configure)
        with TestClient(result.app) as client:
            service = seen["service"]
            assert service is not None and seen["sources"] == []
            assert result.builder.plugin_services.get(DATA_EXPLORER_SERVICE) is service
            sources = service.sources()
            assert [(s.name, s.language, s.dialect, s.read_only) for s in sources] == [("shop", L.SQL, "sqlite", True)]

            # The API lists the dialect too
            listed = client.get(DE + "/sources").json()
            assert [(s["name"], s["dialect"]) for s in listed] == [("shop", "sqlite")]

            # A query, through the same executor as the API
            res = asyncio.run(service.execute(req(query="SELECT region, SUM(amount) AS total FROM sales GROUP BY region ORDER BY region")))
            assert res.success and res.columns == ["region", "total"] and res.rows[0] == ["east", 40.0]

            schema = asyncio.run(service.schema("shop"))
            assert [t.name for t in schema.tables] == ["sales"]
            with pytest.raises(ValueError, match="Unknown data source"):
                asyncio.run(service.schema("nope"))

    def test_exists_on_a_server_with_no_data_explorer_source_at_all(self, tmp_path) -> None:
        result = server(tmp_path, None)
        with TestClient(result.app):
            service = result.builder.plugin_services.get(DATA_EXPLORER_SERVICE)
            assert service.sources() == []
            res = asyncio.run(service.execute(req(source="x", query="SELECT 1")))
            assert (res.success, res.error_code) == (False, "unknown_source")
            assert service.can_query(DataExplorerCaller(), "x") is False

    def test_refuses_writes_even_when_the_source_allows_them(self, tmp_path) -> None:
        file = seed(tmp_path)

        def configure(b: Any) -> None:
            b.add_plugin(data_explorer_entry)
            b.add_plugin(sql_entry, {"name": "shop", "filename": file, "readOnly": False})

        result = server(tmp_path, configure)
        with TestClient(result.app) as client:
            service = result.builder.plugin_services.get(DATA_EXPLORER_SERVICE)
            write = asyncio.run(service.execute(req(query="INSERT INTO sales (region, amount) VALUES ('x', 1)")))
            assert (write.success, write.error_code) == (False, "read_only")
            assert count_sales(file) == 5
            # The API still writes on that source (the service's read-only is its own)
            body = {"source": "shop", "query": "INSERT INTO sales (region, amount) VALUES ('x', 1)"}
            asked = client.post(DE + "/execute", json=body)
            assert asked.status_code == 200 and asked.json()["errorCode"] == "confirmation_required"
            assert count_sales(file) == 5
            api = client.post(DE + "/execute", json={**body, "confirmationToken": asked.json()["confirmation"]["token"]})
            assert api.status_code == 200 and api.json()["success"] is True
            assert count_sales(file) == 6

    def test_the_dialects_of_the_official_sources(self) -> None:
        assert [e.ENTRY.dialect for e in (sql_entry, postgres_entry, mysql_entry, mssql_entry)] == ["sqlite", "postgres", "mysql", "mssql"]


class SlowProvider(IDataExplorerProvider):
    """Never answers."""

    async def execute_async(self, context: DataExplorerExecutionContext) -> DataExplorerResult:
        await asyncio.sleep(3600)
        raise AssertionError("unreachable")


def make_service(tmp_path: Any, *, audit: list[DataExplorerAuditEntry] | None = None, **source_options: Any) -> Any:
    file = seed(tmp_path)
    registry = DataExplorerRegistry()
    options = dict(name="shop", description="Shop", language=L.SQL, dialect="sqlite",
                   default_output_format=DataExplorerOutputFormat.TABLE, read_only=False)
    options.update(source_options)
    registry.register(SqlDataExplorerProvider(file), DataExplorerProviderOptions(**options))

    async def sink(entry: DataExplorerAuditEntry) -> None:
        if audit is not None:
            audit.append(entry)

    executor = DataExplorerExecutor(registry, audit=lambda: sink)
    return DataExplorerService(lambda: (registry, executor)), executor, registry, file


class TestServiceOnItsOwn:
    async def test_lowers_the_row_cap_with_max_rows_and_never_raises_it(self, tmp_path) -> None:
        service, *_ = make_service(tmp_path, max_rows=3)
        lower = await service.execute(req(query="SELECT id FROM sales ORDER BY id", max_rows=2))
        assert len(lower.rows) == 2 and lower.truncated
        higher = await service.execute(req(query="SELECT id FROM sales ORDER BY id", max_rows=100))
        assert len(higher.rows) == 3 and higher.truncated

    async def test_writes_the_origin_and_the_caller_into_the_audit_entry(self, tmp_path) -> None:
        audit: list[DataExplorerAuditEntry] = []
        service, *_ = make_service(tmp_path, audit=audit)
        await service.execute(req(query="SELECT 1", origin="reports", caller=DataExplorerCaller(user_id="u1", user_name="ann")))
        await service.execute(req(query="DELETE FROM sales", origin="reports"))
        assert len(audit) == 2
        assert (audit[0].event, audit[0].user_id, audit[0].user_name) == ("data_query", "u1", "ann")
        assert audit[0].metadata["source"] == "shop" and audit[0].metadata["origin"] == "reports" and audit[0].metadata["success"] is True
        assert audit[1].metadata["origin"] == "reports" and audit[1].metadata["success"] is False

    async def test_no_origin_leaves_the_metadata_as_before(self, tmp_path) -> None:
        audit: list[DataExplorerAuditEntry] = []
        service, *_ = make_service(tmp_path, audit=audit)
        await service.execute(req(query="SELECT 1"))
        assert "origin" not in audit[0].metadata

    async def test_gives_up_after_timeout_ms_and_when_the_signal_is_set(self) -> None:
        registry = DataExplorerRegistry()
        registry.register(SlowProvider(), DataExplorerProviderOptions(name="slow", description=""))
        service = DataExplorerService(lambda: (registry, DataExplorerExecutor(registry)))

        timed_out = await service.execute(req(source="slow", query="SELECT 1", timeout_ms=30))
        assert timed_out.success is False and "timed out after 30ms" in (timed_out.error or "")

        signal = asyncio.Event()
        pending = asyncio.ensure_future(service.execute(req(source="slow", query="SELECT 1", signal=signal)))
        await asyncio.sleep(0.02)
        signal.set()
        assert (await pending).error == "Query cancelled"
        done = asyncio.Event()
        done.set()
        assert (await service.execute(req(source="slow", query="SELECT 1", signal=done))).error == "Query cancelled"

    async def test_a_call_without_a_caller_is_not_rate_limited_a_caller_keeps_its_bucket(self, tmp_path) -> None:
        from qodalis_cli_server_abstractions import DataExplorerRateLimit

        service, executor, *_ = make_service(tmp_path, rate_limit=DataExplorerRateLimit(max_queries=2, window_seconds=60))
        for _ in range(6):
            assert (await service.execute(req(query="SELECT 1"))).success
        ann = DataExplorerCaller(user_id="ann", user_name="ann")
        assert (await service.execute(req(query="SELECT 1", caller=ann))).success
        assert (await service.execute(req(query="SELECT 1", caller=ann))).success
        limited = await service.execute(req(query="SELECT 1", caller=ann))
        assert (limited.success, limited.error_code) == (False, "rate_limited")
        # The API path (no run options) and no caller: the anonymous bucket, still limited, untouched by the service
        assert (await executor.execute_async({"source": "shop", "query": "SELECT 1"})).success
        assert (await executor.execute_async({"source": "shop", "query": "SELECT 1"})).success
        again = await executor.execute_async({"source": "shop", "query": "SELECT 1"})
        assert (again.success, again.error_code) == (False, "rate_limited")

    def test_can_query_follows_the_source_permissions_and_data_query(self, tmp_path) -> None:
        service, *_ = make_service(tmp_path, required_permissions=["reports:data"])

        def holder(*held: str) -> DataExplorerCaller:
            return DataExplorerCaller(has_permission=lambda p: p in held)

        assert service.can_query(holder("data:query", "reports:data"), "shop") is True
        assert service.can_query(holder("data:query"), "shop") is False
        assert service.can_query(holder("reports:data"), "shop") is False
        assert service.can_query(DataExplorerCaller(), "shop") is True  # an open server: nothing to check
        assert service.can_query(holder("data:query", "reports:data"), "nope") is False

    async def test_a_source_with_a_required_permission_refuses_a_caller_without_it(self, tmp_path) -> None:
        service, *_ = make_service(tmp_path, required_permissions=["reports:data"])
        caller = DataExplorerCaller(user_id="u", user_name="u", has_permission=lambda p: p == "data:query")
        res = await service.execute(req(query="SELECT 1", caller=caller))
        assert (res.success, res.error_code) == (False, "forbidden")

    async def test_the_source_keeps_its_own_limits_when_the_run_asks_for_more(self, tmp_path) -> None:
        service, *_ = make_service(tmp_path, timeout=5000)
        res = await service.execute(req(query="SELECT 1", timeout_ms=60000))
        assert res.success

    async def test_schema_follows_allowed_objects_and_dropped_columns(self, tmp_path) -> None:
        service, *_ = make_service(tmp_path, drop_columns=["amount"])
        schema = await service.schema("shop")
        assert [c.name for c in schema.tables[0].columns] == ["id", "region", "sold_at"]
