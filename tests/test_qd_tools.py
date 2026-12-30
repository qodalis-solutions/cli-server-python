"""The tool service: the tools a caller may use, called in process (permissions, order, arguments, classes, previews, the audit origin).
Ported from the Node reference ``qd-tools.test.ts``."""

from __future__ import annotations

import sqlite3
from contextlib import contextmanager
from typing import Any, Iterator

import pytest
from fastapi.testclient import TestClient

from qodalis_server import QdServerOptions, create_qd_server, get_qd_caller
from qodalis_server.mcp import McpTool, McpToolResult, object_schema
from qodalis_server.tools import QD_TOOLS_SERVICE, QdToolNotFoundError, QdTools
from qodalis_server_abstractions import QdCaller, QdToolOrigin, get_qd_tool_origin, run_with_qd_tool_origin
from qodalis_server_abstractions.audit import AuditEntry
from qodalis_server_data_explorer_sql import SqlDataExplorerProvider
from qodalis_server_abstractions import DataExplorerProviderOptions
from qodalis_server_abstractions import DataExplorerLanguage as L
from qodalis_server_users import QdUsersBuilder
from qodalis_server_users.stores.in_memory_audit_store import InMemoryAuditStore

from .command_helpers import protect


def caller(permissions: list[str]) -> QdCaller:
    return QdCaller(user_id="u1", user_name="ann", permissions=permissions)


def tool(name: str, **init: Any) -> McpTool:
    async def call(arguments: dict[str, Any], context: Any) -> McpToolResult:
        return McpToolResult(text=f"{name} ran")

    values: dict[str, Any] = {
        "name": name, "description": f"tool {name}", "input_schema": object_schema({"n": {"type": "integer"}}, []), "call": call,
    }
    values.update(init)
    return McpTool(**values)


class Provider:
    def __init__(self, name: str, tools: list[McpTool]) -> None:
        self.name = name
        self.tools = tools

    def get_tools(self, context: Any) -> list[McpTool]:
        return self.tools


@contextmanager
def started(providers: list[Provider], *, protected: bool = False, mcp: bool = False, **options: Any) -> Iterator[tuple[Any, QdTools]]:
    result = create_qd_server(QdServerOptions(allow_anonymous_admin=True, **({"mcp": True} if mcp else {}), **options))
    for p in providers:
        result.mcp.add_provider(p)
    if protected:
        protect(result)
    with TestClient(result.app):
        yield result, result.builder.plugin_services.get(QD_TOOLS_SERVICE)


async def test_is_a_plugin_service_and_works_with_the_mcp_endpoint_off() -> None:
    with started([Provider("a", [tool("one")])]) as (_, tools):
        assert tools is not None
        listed = await tools.list(caller([]))
        info = next(t for t in listed if t.name == "one")
        assert (info.provider, info.has_preview, info.required_permissions) == ("a", False, [])


async def test_leaves_out_a_tool_whose_permissions_the_caller_lacks_get_and_call_too() -> None:
    with started([Provider("a", [tool("open"), tool("secret", required_permissions=["x:do"])])], protected=True) as (_, tools):
        ann = caller(["commands:execute"])
        names = [t.name for t in await tools.list(ann)]
        assert "open" in names and "secret" not in names
        assert await tools.get(ann, "secret") is None
        with pytest.raises(QdToolNotFoundError):
            await tools.call(ann, "secret", {})
        bob = caller(["x:do"])
        assert "secret" in [t.name for t in await tools.list(bob)]
        assert (await tools.call(bob, "secret", {})).text == "secret ran"


async def test_a_protected_server_shows_nothing_to_a_caller_who_is_not_signed_in() -> None:
    with started([Provider("a", [tool("open")])], protected=True) as (_, tools):
        assert await tools.list(None) == []


async def test_lets_the_first_provider_win_a_name_collision() -> None:
    with started([Provider("first", [tool("dup", description="from first")]), Provider("second", [tool("dup", description="from second")])]) as (_, tools):
        info = await tools.get(caller([]), "dup")
        assert (info.description, info.provider) == ("from first", "first")


async def test_filters_to_read_only_tools_on_request() -> None:
    with started([Provider("a", [tool("r", annotations={"readOnlyHint": True}), tool("w")])]) as (_, tools):
        names = [t.name for t in await tools.list(caller([]), read_only=True)]
        assert "r" in names and "w" not in names


async def test_returns_an_error_result_for_bad_arguments_without_running_the_tool_and_for_a_tool_that_throws() -> None:
    ran: list[str] = []

    async def run(arguments: dict[str, Any], context: Any) -> McpToolResult:
        ran.append("t")
        return McpToolResult(text="ran")

    async def boom(arguments: dict[str, Any], context: Any) -> McpToolResult:
        raise RuntimeError("kaput")

    with started([Provider("a", [tool("t", call=run), tool("boom", call=boom)])]) as (_, tools):
        bad = await tools.call(caller([]), "t", {"n": "not a number"})
        assert bad.is_error is True and ran == []
        failed = await tools.call(caller([]), "boom", {})
        assert failed.is_error is True and "kaput" in failed.text


async def test_validate_gives_the_reason_the_arguments_do_not_fit_and_nothing_when_they_do() -> None:
    with started([Provider("a", [tool("t")])]) as (_, tools):
        assert await tools.validate(caller([]), "t", {"n": 3}) is None
        assert "'n'" in (await tools.validate(caller([]), "t", {"n": "x"}) or "")
        assert "other" in (await tools.validate(caller([]), "t", {"other": 1}) or "")
        with pytest.raises(QdToolNotFoundError):
            await tools.validate(caller([]), "missing", {})


async def test_classifies_from_the_annotations_and_a_tools_own_classify_wins_it_may_be_async_and_read_the_arguments() -> None:
    async def by_args(arguments: dict[str, Any], context: Any) -> str:
        return "destructive" if arguments.get("n") == 1 else "read"

    with started([Provider("a", [
        tool("d", annotations={"destructiveHint": True}),
        tool("r", annotations={"readOnlyHint": True}),
        tool("c"),
        tool("own", annotations={"readOnlyHint": True}, classify=lambda arguments, context: "destructive"),
        tool("late", classify=by_args),
    ])]) as (_, tools):
        ann = caller([])
        assert [await tools.classify(ann, n, {}) for n in ("d", "r", "c", "own")] == ["destructive", "read", "change", "destructive"]
        assert await tools.classify(ann, "late", {"n": 1}) == "destructive"
        assert await tools.classify(ann, "late", {"n": 2}) == "read"


async def test_previews_without_calling_the_tool_and_answers_none_without_a_preview() -> None:
    ran: list[str] = []
    blocks = [{"type": "text", "text": "would change 2 rows"}]

    async def run(arguments: dict[str, Any], context: Any) -> McpToolResult:
        ran.append("x")
        return McpToolResult(text="ran")

    async def preview(arguments: dict[str, Any], context: Any) -> dict[str, Any]:
        return {"blocks": blocks}

    with started([Provider("a", [tool("p", call=run, preview=preview), tool("np", call=run)])]) as (_, tools):
        ann = caller([])
        assert (await tools.get(ann, "p")).has_preview is True
        assert await tools.preview(ann, "p", {}) == {"blocks": blocks}
        assert await tools.preview(ann, "np", {}) is None
        assert ran == []


async def test_runs_the_tool_as_the_caller_passed_in_with_its_origin() -> None:
    seen: list[Any] = []

    async def who(arguments: dict[str, Any], context: Any) -> McpToolResult:
        seen.append((get_qd_caller(), get_qd_tool_origin()))
        return McpToolResult(text="ok")

    with started([Provider("a", [tool("who", call=who)])], protected=True) as (_, tools):
        ann = caller(["commands:execute"])
        await tools.call(ann, "who", {}, origin=QdToolOrigin("ai", "c1"))
        await tools.call(ann, "who", {})
    (with_origin, origin), (without, none) = seen
    assert (with_origin.user_id, with_origin.permissions, with_origin.origin) == ("u1", ["commands:execute"], QdToolOrigin("ai", "c1"))
    assert origin == QdToolOrigin("ai", "c1")
    assert (without.user_id, without.origin, none) == ("u1", None, None)
    assert get_qd_tool_origin() is None


async def test_an_open_server_calls_the_tool_with_no_caller_and_the_origin_still_travels() -> None:
    seen: list[Any] = []

    async def who(arguments: dict[str, Any], context: Any) -> McpToolResult:
        seen.append((get_qd_caller(), context.auth, get_qd_tool_origin()))
        return McpToolResult(text="ok")

    with started([Provider("a", [tool("who", call=who)])]) as (_, tools):
        assert [t.name for t in await tools.list(None)].count("who") == 1
        await tools.call(None, "who", {}, origin=QdToolOrigin("ai", "c9"))
    assert seen == [(None, None, QdToolOrigin("ai", "c9"))]


async def test_run_with_qd_tool_origin_sets_the_origin_for_a_function_or_a_coroutine_function() -> None:
    async def read_async() -> Any:
        return get_qd_tool_origin()

    assert await run_with_qd_tool_origin(QdToolOrigin("ai", "c2"), lambda: get_qd_tool_origin()) == QdToolOrigin("ai", "c2")
    assert await run_with_qd_tool_origin(QdToolOrigin("ai", "c3"), read_async) == QdToolOrigin("ai", "c3")
    assert get_qd_tool_origin() is None


async def test_stamps_the_audit_entries_written_during_a_call_with_the_origin_and_only_those() -> None:
    entries: list[AuditEntry] = []

    class Store:
        async def log(self, entry: AuditEntry) -> None:
            entries.append(entry)

    holder: list[Any] = []

    async def writer(arguments: dict[str, Any], context: Any) -> McpToolResult:
        await holder[0].builder.audit_sink(AuditEntry(event="x.inside", username="ann", metadata={"sessionId": "s"}))
        return McpToolResult(text="ok")

    with started([Provider("a", [tool("writer", call=writer)])]) as (result, tools):
        holder.append(result)
        result.builder.set_config_audit_store(Store())
        await tools.call(caller([]), "writer", {}, origin=QdToolOrigin("ai", "c1"))
        await result.builder.audit_sink(AuditEntry(event="x.outside", username="ann"))
    inside = next(e for e in entries if e.event == "x.inside")
    assert inside.metadata == {"sessionId": "s", "via": "ai", "viaId": "c1"}
    outside = next(e for e in entries if e.event == "x.outside")
    assert not outside.metadata or ("via" not in outside.metadata and "viaId" not in outside.metadata)


async def test_serves_the_built_in_tools_while_the_mcp_endpoint_is_off_and_the_endpoint_stays_off() -> None:
    with started([]) as (result, tools):
        names = [t.name for t in await tools.list(caller([]))]
        assert "server_info" in names
        assert any(n.startswith("config_") for n in names)
        client = TestClient(result.app)
        res = client.post("/api/qd/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "ping"})
        assert res.status_code in (404, 405)


async def test_stamps_the_data_explorer_audit_entries_too(tmp_path: Any) -> None:
    file = str(tmp_path / "d.db")
    db = sqlite3.connect(file)
    db.executescript("CREATE TABLE t (n INTEGER); INSERT INTO t VALUES (1);")
    db.commit()
    db.close()
    audit = InMemoryAuditStore()

    def configure(b: Any) -> None:
        b.add_data_explorer_provider(SqlDataExplorerProvider(file), DataExplorerProviderOptions(
            name="db", description="db", language=L.SQL, default_output_format="table", dialect="sqlite"))

    result = create_qd_server(QdServerOptions(allow_anonymous_admin=True, mcp=True, configure=configure, data_dir=str(tmp_path / "data")))
    result.mount_plugin(QdUsersBuilder().set_default_admin_password("rootpass1").set_rate_limit(10_000).set_protect_server(True).set_audit_store(audit).build())
    with TestClient(result.app):
        tools = result.builder.plugin_services.get(QD_TOOLS_SERVICE)
        ann = caller(["data:query", "commands:execute"])
        assert (await tools.call(ann, "data_query", {"source": "db", "query": "SELECT 1"}, origin=QdToolOrigin("ai", "c1"))).is_error is False
        assert (await tools.call(ann, "data_query", {"source": "db", "query": "SELECT 2"})).is_error is False
        entries = [e for e in await audit.get_entries() if e.event == "data_query"]
    with_origin = next(e for e in entries if (e.metadata or {}).get("query") == "SELECT 1")
    without = next(e for e in entries if (e.metadata or {}).get("query") == "SELECT 2")
    assert (with_origin.metadata["via"], with_origin.metadata["viaId"]) == ("ai", "c1")
    assert "via" not in without.metadata and "viaId" not in without.metadata
