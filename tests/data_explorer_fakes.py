"""Fake data explorer providers and a harness for the executor, shared by the data explorer workbench tests."""

from __future__ import annotations

import os
import sys
from typing import Any, Callable

for _plugin in ("data-explorer", "data-explorer-sql"):
    _path = os.path.join(os.path.dirname(__file__), "..", "plugins", _plugin)
    if _path not in sys.path:
        sys.path.insert(0, _path)

from qodalis_cli_data_explorer import (  # noqa: E402
    DataExplorerExecutor,
    DataExplorerRateLimiter,
    DataExplorerRegistry,
)
from qodalis_cli_server_abstractions import (  # noqa: E402
    DataExplorerAuditEntry,
    DataExplorerBrowseResult,
    DataExplorerCaller,
    DataExplorerExecutionContext,
    DataExplorerField,
    DataExplorerIndex,
    DataExplorerLanguage as L,
    DataExplorerObject,
    DataExplorerObjectsPage,
    DataExplorerPlan,
    DataExplorerProperty,
    DataExplorerProviderOptions,
    DataExplorerResult,
    DataExplorerResultSet,
    DataExplorerSchemaColumn,
    DataExplorerSchemaResult,
    DataExplorerSchemaTable,
    IDataExplorerProvider,
)

ALICE = DataExplorerCaller(user_id="alice", user_name="Alice")
BOB = DataExplorerCaller(user_id="bob", user_name="Bob")

USERS = DataExplorerObject(name="users", label="users", type="table")
ORDER_ITEMS = DataExplorerObject(name="order items", label="order items", type="table")
AUDIT = DataExplorerObject(name="audit", label="audit", type="table")
SALES_ORDERS = DataExplorerObject(name="sales.orders", namespace="sales", label="orders", type="table")
OBJECTS = [USERS, ORDER_ITEMS, AUDIT, SALES_ORDERS]


def opts(**extra: Any) -> DataExplorerProviderOptions:
    values: dict[str, Any] = {"name": "db", "description": "Test db", "language": L.SQL, "default_output_format": "table"}
    values.update(extra)
    return DataExplorerProviderOptions(**values)


def result_set(statement: str, rows: list[list[Any]] | None = None, **extra: Any) -> DataExplorerResultSet:
    rows = [[1]] if rows is None else rows
    values: dict[str, Any] = {"columns": ["n"], "rows": rows, "row_count": len(rows), "truncated": False, "execution_time": 1, "statement": statement}
    values.update(extra)
    return DataExplorerResultSet(**values)


def ok_result(**extra: Any) -> DataExplorerResult:
    values: dict[str, Any] = {
        "success": True, "source": "db", "language": L.SQL, "default_output_format": "table", "execution_time": 1,
        "columns": ["n"], "rows": [[1]], "row_count": 1, "truncated": False, "error": None,
    }
    values.update(extra)
    return DataExplorerResult(**values)


class FullProvider(IDataExplorerProvider):
    """A provider that implements every optional member and records what it is asked."""

    capabilities = {"browse": "page", "browse_sort": True, "cancel": "database"}

    def __init__(self, calls: list[dict[str, Any]], on_execute: Callable[[DataExplorerExecutionContext], Any] | None = None) -> None:
        self.calls = calls
        self.on_execute = on_execute

    async def execute_async(self, ctx: DataExplorerExecutionContext) -> DataExplorerResult:
        self.calls.append({"op": "execute", "query": ctx.query, "read_only": ctx.options.read_only, "max_rows": ctx.max_rows, "option_max_rows": ctx.options.max_rows})
        if self.on_execute is not None:
            custom = self.on_execute(ctx)
            if hasattr(custom, "__await__"):
                custom = await custom
            if custom is not None:
                return custom  # type: ignore[no-any-return]
        if "count" in ctx.query.lower():
            return ok_result(rows=[[7]])
        return ok_result()

    async def list_objects_async(self, request: Any, context: Any) -> DataExplorerObjectsPage:
        self.calls.append({"op": "list", "q": request.q, "page": request.page, "size": request.size, "cursor": request.cursor, "namespace": request.namespace})
        q = (request.q or "").lower()
        items = [o for o in OBJECTS if q in o.name.lower()]
        return DataExplorerObjectsPage(source="", items=items, total=len(items))

    async def describe_object_async(self, obj: DataExplorerObject, context: Any) -> Any:
        from qodalis_cli_server_abstractions import DataExplorerObjectDetails

        self.calls.append({"op": "describe", "object": obj})
        return DataExplorerObjectDetails(
            source="", object=obj,
            fields=[DataExplorerField("id", "int", key="primary"), DataExplorerField("email", "text"), DataExplorerField("ssn", "text")],
            indexes=[DataExplorerIndex("pk", ["id"], True, True), DataExplorerIndex("ix_ssn", ["ssn"], False, False)],
            references=[],
            properties=[DataExplorerProperty("rows", "3")],
        )

    async def browse_object_async(self, obj: DataExplorerObject, request: Any, fields: Any, ctx: Any) -> DataExplorerBrowseResult:
        self.calls.append({"op": "browse", "object": obj, "request": request, "fields": fields, "max_rows": ctx.max_rows, "signal": ctx.signal})
        every = ["id", "email", "ssn"]
        columns = fields if fields is not None else every
        values = {"id": 1, "email": "a@x.test", "ssn": "111-22"}
        return DataExplorerBrowseResult(
            columns=list(columns), rows=[[values[c] for c in columns]], row_count=1, truncated=False, execution_time=1,
            page=request.page, size=request.size or 50, total=1,
        )

    async def count_object_async(self, obj: DataExplorerObject, context: Any) -> tuple[int, bool]:
        self.calls.append({"op": "count", "object": obj})
        return 3, False

    async def explain_async(self, ctx: DataExplorerExecutionContext) -> DataExplorerPlan:
        self.calls.append({"op": "explain", "query": ctx.query})
        return DataExplorerPlan(source="", format="text", text="Seq Scan", raw="Seq Scan")

    async def execute_batch_async(self, ctx: DataExplorerExecutionContext, statements: list[str]) -> list[DataExplorerResultSet]:
        self.calls.append({"op": "batch", "statements": statements, "max_rows": ctx.max_rows, "read_only": ctx.options.read_only is not False})
        done: list[DataExplorerResultSet] = []
        for s in statements:
            if "FAIL" in s:
                err = RuntimeError("boom")
                err.results = done  # type: ignore[attr-defined]
                raise err
            done.append(result_set(s, [[s]], columns=["s"]))
        return done

    async def export_rows_async(self, ctx: DataExplorerExecutionContext, on_rows: Any) -> None:
        self.calls.append({"op": "export", "query": ctx.query, "max_rows": ctx.max_rows})
        await on_rows(["n"], [[1], [2]])
        await on_rows(["n"], [[3], [4]])


class NoExportProvider(FullProvider):
    """A full provider that cannot stream an export."""

    export_rows_async = IDataExplorerProvider.export_rows_async  # type: ignore[assignment]


class SchemaProvider(IDataExplorerProvider):
    """A provider that has only a schema."""

    def __init__(self, calls: list[dict[str, Any]]) -> None:
        self.calls = calls

    async def execute_async(self, ctx: DataExplorerExecutionContext) -> DataExplorerResult:
        self.calls.append({"op": "execute", "query": ctx.query})
        return ok_result()

    async def get_schema_async(self, options: Any) -> DataExplorerSchemaResult:
        self.calls.append({"op": "schema"})
        col = DataExplorerSchemaColumn
        return DataExplorerSchemaResult(source="db", tables=[
            DataExplorerSchemaTable("users", "table", [col("id", "int", False, True), col("email", "text", True, False), col("ssn", "text", True, False)]),
            DataExplorerSchemaTable("audit", "table", [col("id", "int", False, True)]),
            DataExplorerSchemaTable("sales.orders", "table", [col("id", "int", False, True)], namespace="sales"),
            DataExplorerSchemaTable("v_users", "view", [col("id", "int", False, False)]),
        ])


class ExecuteOnlyProvider(IDataExplorerProvider):
    """A provider that can only execute a query."""

    def __init__(self, calls: list[dict[str, Any]]) -> None:
        self.calls = calls

    async def execute_async(self, ctx: DataExplorerExecutionContext) -> DataExplorerResult:
        self.calls.append({"op": "execute", "query": ctx.query})
        return ok_result()


class Harness:
    """A registry with one source called ``db``, an executor and the audit entries it wrote."""

    def __init__(self, provider: IDataExplorerProvider, rate_limiter: DataExplorerRateLimiter | None = None, **extra: Any) -> None:
        self.registry = DataExplorerRegistry()
        self.registry.register(provider, opts(**extra))
        self.audits: list[DataExplorerAuditEntry] = []

        async def sink(entry: DataExplorerAuditEntry) -> None:
            self.audits.append(entry)

        self.executor = DataExplorerExecutor(self.registry, audit=lambda: sink, rate_limiter=rate_limiter)


def only(calls: list[dict[str, Any]], op: str) -> list[dict[str, Any]]:
    return [c for c in calls if c["op"] == op]


async def execute_confirmed(executor: Any, request: dict[str, Any], caller: Any = None, **run: Any) -> Any:
    """Runs a request the way a client does: when the first answer asks for a confirmation, sends it again with that answer's
    token.  Any other answer is returned as it is."""
    first = await executor.execute_async(request, caller, *([run["run"]] if "run" in run else []))
    if first.error_code != "confirmation_required":
        return first
    return await executor.execute_async({**request, "confirmation_token": first.confirmation["token"]}, caller, *([run["run"]] if "run" in run else []))
