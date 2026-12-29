"""The ``data_*`` MCP tools: one test per tool for the happy path, the input schema, an error code, the permission check
and (for the tools that can change data) the confirmation flow, plus a test that compares the listed tools with the shared
definition ``mcp-data-tools.json`` (the Node and .NET servers are held to the same file).  The server is the real
``create_qd_server`` with the users plugin, so the permissions are the ones of an API token's scopes."""

from __future__ import annotations

import json
import os
import sqlite3
from pathlib import Path
from typing import Any, Iterator

import pytest
from fastapi.testclient import TestClient

from .data_explorer_fakes import opts as base_opts
from .test_data_explorer_routes import MCP, ROOT_PASS, V1, FakeProvider, Server, includes, ok

from qodalis_server import QdServerOptions, create_qd_server
from qodalis_server_data_explorer.saved_queries.memory_store import MemorySavedQueryStore
from qodalis_server_data_explorer_sql import SqlDataExplorerProvider
from qodalis_server_abstractions import DataExplorerLanguage as L
from qodalis_server_abstractions import DataExplorerProviderOptions
from qodalis_server_users import QdUsersBuilder

SERVICE = "data-explorer.saved-queries"
FIXTURE = Path(__file__).parent / "fixtures" / "mcp-data-tools.json"
ALL_TOOLS = [
    "data_sources", "data_schema", "data_query", "data_objects", "data_describe", "data_browse", "data_count", "data_explain",
    "data_relations", "data_access", "data_cancel", "data_export",
    "data_saved_list", "data_saved_get", "data_saved_create", "data_saved_update", "data_saved_delete", "data_saved_run",
]


def opts(**extra: Any) -> DataExplorerProviderOptions:
    return base_opts(**extra)


LEAK = "connect failed postgres://admin:hunter2@db.local/x password=s3cret Server=db;User Id=sa;Password=P4ssw0rd!;Database=x"
SECRETS = ("hunter2", "s3cret", "P4ssw0rd")


class LeakyProvider(FakeProvider):
    """Every operation fails with an error that carries a connection string and passwords."""

    async def execute_async(self, ctx: Any) -> Any:
        raise RuntimeError(LEAK)

    async def get_schema_async(self, options: Any) -> Any:
        raise RuntimeError(LEAK)

    async def list_objects_async(self, request: Any, context: Any) -> Any:
        raise RuntimeError(LEAK)

    async def describe_object_async(self, obj: Any, context: Any) -> Any:
        raise RuntimeError(LEAK)

    async def browse_object_async(self, obj: Any, request: Any, fields: Any, ctx: Any) -> Any:
        raise RuntimeError(LEAK)

    async def count_object_async(self, obj: Any, context: Any) -> Any:
        raise RuntimeError(LEAK)

    async def explain_async(self, ctx: Any) -> Any:
        raise RuntimeError(LEAK)

    async def export_rows_async(self, ctx: Any, on_rows: Any) -> None:
        raise RuntimeError(LEAK)


@pytest.fixture(scope="module")
def server(tmp_path_factory: pytest.TempPathFactory) -> Iterator[Server]:
    directory = tmp_path_factory.mktemp("qd-dx-mcp")
    file = str(directory / "data.db")
    db = sqlite3.connect(file)
    db.executescript("CREATE TABLE notes (id INTEGER PRIMARY KEY, body TEXT); INSERT INTO notes (body) VALUES ('a'), ('b'), ('c');")
    db.commit()
    db.close()
    lite = SqlDataExplorerProvider(file)

    def configure(b: Any) -> None:
        b.add_data_explorer_provider(FakeProvider(), opts(name="full", export_permissions=["data:export"]))
        b.add_data_explorer_provider(FakeProvider(), opts(name="capped", export_max_rows=5))
        b.add_data_explorer_provider(FakeProvider(), opts(name="restricted", allowed_objects=["users"]))
        b.add_data_explorer_provider(FakeProvider(), opts(name="masked", mask_columns=["email"]))
        b.add_data_explorer_provider(FakeProvider(), opts(name="mask_q", mask_columns=["users.email"]))
        b.add_data_explorer_provider(FakeProvider(), opts(name="mask_w", mask_columns=["*.email"]))
        b.add_data_explorer_provider(FakeProvider(), opts(name="mask_c", mask_columns=["EMAIL"]))
        b.add_data_explorer_provider(LeakyProvider(), opts(name="leaky", read_only=False))
        b.add_data_explorer_provider(FakeProvider(), opts(name="billing", required_permissions=["data:billing"]))
        b.add_data_explorer_provider(lite, opts(name="lite", description="SQLite", read_only=False, dialect="sqlite"))
        b.plugin_services.set(SERVICE, MemorySavedQueryStore())

    result = create_qd_server(QdServerOptions(configure=configure, mcp=True, data_dir=str(directory / "data")))
    result.mount_plugin(QdUsersBuilder().set_default_admin_password(ROOT_PASS).set_rate_limit(10_000).set_protect_server(True).build())
    with TestClient(result.app) as client:
        def login(name: str, password: str) -> str:
            res = client.post(V1 + "/sessions", json={"username": name, "password": password})
            assert res.status_code == 201, res.text
            return str(res.json()["token"])

        root = {"Authorization": f"Bearer {login('root', ROOT_PASS)}"}
        for group, permissions in (
            ("queriers", ["data:query", "commands:execute"]),
            ("managers", ["data:query", "data:manage", "commands:execute"]),
            ("exporters", ["data:query", "data:export", "commands:execute"]),
            ("nodata", ["data:billing", "commands:execute"]),
        ):
            assert client.post(V1 + "/groups", headers=root, json={"name": group, "permissions": permissions}).status_code == 201
        tokens: dict[str, str] = {}
        for name, group in (("querier", "queriers"), ("other", "queriers"), ("manager", "managers"), ("exporter", "exporters"), ("nodata", "nodata")):
            res = client.post(V1 + "/users", headers=root, json={"name": name, "email": f"{name}@x.io", "password": f"{name}-pass1", "groups": [group]})
            assert res.status_code == 201, res.text
            tokens[name] = login(name, f"{name}-pass1")
        yield Server(client, tokens)
    lite.dispose()


def call(server: Server, name: str, args: dict[str, Any], who: str = "querier") -> dict[str, Any]:
    """The ``result`` of a tool call (a protocol error fails the test)."""
    answer = server.tool(name, args, who)
    assert "result" in answer, answer
    return dict(answer["result"])


def listed(server: Server, who: str = "manager") -> list[dict[str, Any]]:
    res = server.rpc("tools/list", {}, who)
    assert res.status_code == 200, res.text
    return list(res.json()["result"]["tools"])


def error_of(result: dict[str, Any]) -> dict[str, Any]:
    assert result["isError"] is True, result
    return dict(result["structuredContent"])


# ── The list ────────────────────────────────────────────────────────


class TestToolList:
    def test_lists_every_tool_for_a_caller_with_data_query(self, server: Server) -> None:
        names = [t["name"] for t in listed(server) if t["name"].startswith("data_")]
        assert names == ALL_TOOLS

    def test_hides_every_tool_from_a_caller_without_data_query_and_refuses_the_call(self, server: Server) -> None:
        assert [t["name"] for t in listed(server, "nodata") if t["name"].startswith("data_")] == []
        for name in ALL_TOOLS:
            refused = server.tool(name, {"source": "full", "query": "SELECT 1", "object": "users", "id": "x", "requestId": "r", "name": "n", "version": 1}, "nodata")
            assert refused.get("error", {}).get("code") == -32602, name

    def test_annotations_mark_the_reads_and_the_tools_that_can_change_data(self, server: Server) -> None:
        by_name = {t["name"]: t for t in listed(server)}
        for name in ("data_sources", "data_schema", "data_objects", "data_describe", "data_browse", "data_count", "data_explain",
                     "data_relations", "data_access", "data_export", "data_saved_list", "data_saved_get"):
            assert by_name[name]["annotations"] == {"readOnlyHint": True}, name
        for name in ("data_query", "data_saved_run", "data_saved_update", "data_saved_delete"):
            assert by_name[name]["annotations"] == {"destructiveHint": True}, name
        assert by_name["data_cancel"]["annotations"] == {"readOnlyHint": False, "destructiveHint": False}

    def test_every_description_says_what_the_tool_does_and_every_property_is_described(self, server: Server) -> None:
        for tool in listed(server):
            if not tool["name"].startswith("data_"):
                continue
            assert len(tool["description"]) > 40, tool["name"]
            schema = tool["inputSchema"]
            assert schema["type"] == "object" and schema["additionalProperties"] is False
            for prop, spec in schema["properties"].items():
                assert len(spec.get("description", "")) > 20 or prop in ("field", "descending"), f"{tool['name']}.{prop}"

    def test_matches_the_shared_definition_mcp_data_tools_json(self, server: Server) -> None:
        tools = [t for t in listed(server) if t["name"].startswith("data_")]
        current = {
            "comment": "The data_* MCP tools of the data explorer: name, description, annotations and input schema. The Node, .NET and Python "
                       "servers list the same tools (the saved query tools only when the server keeps saved queries). Regenerated by "
                       "UPDATE_MCP_FIXTURE=1 pytest tests/test_data_explorer_mcp_tools.py in server-python.",
            "tools": [{"name": t["name"], "description": t["description"], "annotations": t.get("annotations"), "inputSchema": t["inputSchema"]} for t in tools],
        }
        if os.environ.get("UPDATE_MCP_FIXTURE"):
            text = json.dumps(current, indent=1, ensure_ascii=False) + "\n"
            FIXTURE.write_text(text, encoding="utf-8")
            shared = os.environ.get("MCP_FIXTURE_COPY")
            if shared:
                Path(shared).write_text(text, encoding="utf-8")
        # The comment is prose of the file shared byte for byte with the other servers (it still names the old repository): the tools are compared
        assert json.loads(FIXTURE.read_text(encoding="utf-8"))["tools"] == current["tools"]


# ── Sources and schema ──────────────────────────────────────────────


class TestSourcesAndSchema:
    def test_data_sources_lists_kind_terms_and_capabilities_of_the_sources_the_caller_may_use(self, server: Server) -> None:
        result = call(server, "data_sources", {})
        sources = {s["name"]: s for s in result["structuredContent"]["sources"]}
        assert set(sources) == {"full", "capped", "restricted", "lite", "masked", "mask_q", "mask_w", "mask_c", "leaky"}
        assert sources["full"]["kind"] == "relational"
        assert sources["full"]["terms"]["object"] and sources["full"]["capabilities"]["browse"] == "page"
        assert sources["full"]["capabilities"]["savedQueries"] is True
        assert sources["lite"]["readOnly"] is False and sources["full"]["readOnly"] is True
        # The masking mode is reported only for a source that has mask or drop rules
        assert sources["masked"]["masking"] == "strict" and "masking" not in sources["full"]

    def test_data_sources_marks_manage_saved_queries_only_for_a_manager(self, server: Server) -> None:
        for who, expected in (("querier", False), ("manager", True)):
            sources = {s["name"]: s for s in call(server, "data_sources", {}, who)["structuredContent"]["sources"]}
            assert sources["full"]["capabilities"]["manageSavedQueries"] is expected, who

    def test_data_schema_lists_the_tables_and_refuses_an_unknown_source_with_a_code(self, server: Server) -> None:
        schema = call(server, "data_schema", {"source": "restricted"})
        assert [t["name"] for t in schema["structuredContent"]["tables"]] == ["users"]
        failed = error_of(call(server, "data_schema", {"source": "zzz"}))
        assert failed["errorCode"] == "unknown_source" and "zzz" in failed["error"]
        assert error_of(call(server, "data_schema", {"source": "billing"}))["errorCode"] == "forbidden"


# ── data_query and the confirmation flow ────────────────────────────


class TestQuery:
    def test_runs_a_read_and_answers_the_rest_answer_as_structured_content(self, server: Server) -> None:
        result = call(server, "data_query", {"source": "lite", "query": "SELECT id, body FROM notes ORDER BY id", "parameters": {}})
        assert result["isError"] is False
        data = result["structuredContent"]
        assert includes(data, {"success": True, "source": "lite", "columns": ["id", "body"], "rowCount": 3, "truncated": False})
        assert data["rows"][0] == [1, "a"]
        assert "id | body" in result["content"][0]["text"] and "(3 rows)" in result["content"][0]["text"]

    def test_binds_named_parameters(self, server: Server) -> None:
        data = call(server, "data_query", {"source": "lite", "query": "SELECT body FROM notes WHERE id = @id", "parameters": {"id": 2}})["structuredContent"]
        assert data["rows"] == [["b"]]

    def test_a_failure_is_a_tool_error_with_the_code(self, server: Server) -> None:
        failed = error_of(call(server, "data_query", {"source": "zzz", "query": "SELECT 1"}))
        assert failed["errorCode"] == "unknown_source" and failed["success"] is False
        denied = error_of(call(server, "data_query", {"source": "billing", "query": "SELECT 1"}))
        assert denied["errorCode"] == "forbidden"
        read_only = error_of(call(server, "data_query", {"source": "full", "query": "DELETE FROM users"}))
        assert read_only["errorCode"] == "read_only"
        missing = error_of(call(server, "data_query", {"source": "lite", "query": "SELECT @nope", "parameters": {"other": 1}}))
        assert missing["errorCode"] == "missing_parameter"

    def test_a_write_is_not_run_without_confirmed_true_and_the_first_call_says_what_it_would_change(self, server: Server) -> None:
        first = call(server, "data_query", {"source": "lite", "query": "DELETE FROM notes WHERE id = 3"})
        assert first["isError"] is False
        data = first["structuredContent"]
        assert data["success"] is False and data["errorCode"] == "confirmation_required"
        statement = data["confirmation"]["statements"][0]
        assert statement["object"] == "notes" and statement["estimatedRows"] == 1
        assert first["content"][0]["text"].startswith("NOT EXECUTED")
        # nothing ran
        assert call(server, "data_query", {"source": "lite", "query": "SELECT count(*) FROM notes"})["structuredContent"]["rows"] == [[3]]

    def test_a_token_runs_it_once_confirmed_true_does_nothing_and_a_non_boolean_is_refused(self, server: Server) -> None:
        insert = {"source": "lite", "query": "INSERT INTO notes (body) VALUES ('d')"}
        refused = server.tool("data_query", {**insert, "confirmed": "yes"})
        assert refused["error"]["code"] == -32602
        # confirmed: true alone is not a confirmation: the answer is a fresh request with a token
        alone = call(server, "data_query", {**insert, "confirmed": True})
        assert alone["structuredContent"]["errorCode"] == "confirmation_required"
        token = alone["structuredContent"]["confirmation"]["token"]
        assert token in alone["content"][0]["text"]
        done = call(server, "data_query", {**insert, "confirmationToken": token})
        assert done["isError"] is False and done["structuredContent"]["success"] is True and done["structuredContent"]["affectedRows"] == 1
        # single use, and bound to the exact text
        reused = call(server, "data_query", {**insert, "confirmationToken": token})
        assert reused["structuredContent"]["errorCode"] == "confirmation_required"
        delete = {"source": "lite", "query": "DELETE FROM notes WHERE body = 'd'"}
        other = call(server, "data_query", {**delete, "confirmationToken": reused["structuredContent"]["confirmation"]["token"]})
        assert other["structuredContent"]["errorCode"] == "confirmation_required"
        asked = call(server, "data_query", delete)["structuredContent"]["confirmation"]["token"]
        removed = call(server, "data_query", {**delete, "confirmationToken": asked})
        assert removed["structuredContent"]["affectedRows"] == 1

    def test_a_script_runs_one_statement_or_all_with_several_result_sets(self, server: Server) -> None:
        script = "SELECT 1 AS a; SELECT 2 AS b"
        both = call(server, "data_query", {"source": "lite", "query": script})["structuredContent"]
        assert [r["columns"] for r in both["results"]] == [["a"], ["b"]]
        second = call(server, "data_query", {"source": "lite", "query": script, "statement": 1})["structuredContent"]
        assert second["columns"] == ["b"]
        bad = error_of(call(server, "data_query", {"source": "lite", "query": script, "statement": 5}))
        assert bad["errorCode"] == "not_supported"

    def test_the_row_cap_marks_the_answer_truncated(self, server: Server) -> None:
        capped = call(server, "data_query", {"source": "lite", "query": "WITH RECURSIVE n(x) AS (SELECT 1 UNION ALL SELECT x + 1 FROM n WHERE x < 5000) SELECT x FROM n"})
        data = capped["structuredContent"]
        assert data["truncated"] is True and data["rowCount"] == len(data["rows"]) <= 1000

    def test_rejects_a_bad_input_before_it_runs(self, server: Server) -> None:
        for args in ({"source": "lite"}, {"query": "SELECT 1"}, {"source": "lite", "query": "SELECT 1", "extra": 1}, {"source": 3, "query": "SELECT 1"}):
            answer = server.tool("data_query", args)
            assert answer.get("error", {}).get("code") == -32602, args
        assert server.tool("data_query", {"source": "lite", "query": "SELECT 1", "confirmed": "yes"})["error"]["code"] == -32602
        assert error_of(call(server, "data_query", {"source": "lite", "query": "SELECT 1", "requestId": "x" * 129}))["errorCode"] == "invalid_argument"


# ── Objects, describe, browse, count, explain ───────────────────────


class TestStructuredReads:
    def test_objects_describe_browse_count_and_explain_answer_the_rest_answers(self, server: Server) -> None:
        objects = call(server, "data_objects", {"source": "full", "size": 2})["structuredContent"]
        assert includes(objects, {"source": "full", "total": 3}) and len(objects["items"]) == 2
        assert [o["name"] for o in call(server, "data_objects", {"source": "full", "q": "aud"})["structuredContent"]["items"]] == ["audit"]
        assert len(call(server, "data_describe", {"source": "full", "object": "users"})["structuredContent"]["fields"]) == 2
        assert includes(call(server, "data_browse", {"source": "full", "object": "users", "sort": {"field": "id", "descending": True}, "page": 1, "size": 10})["structuredContent"], {"rowCount": 2})
        assert call(server, "data_count", {"source": "full", "object": "users"})["structuredContent"] == {"source": "full", "object": "users", "count": 2, "estimated": False}
        assert includes(call(server, "data_explain", {"source": "full", "query": "SELECT 1"})["structuredContent"], {"format": "tree", "plan": {"label": "Seq Scan"}})

    def test_each_failure_carries_its_code(self, server: Server) -> None:
        assert error_of(call(server, "data_objects", {"source": "zzz"}))["errorCode"] == "unknown_source"
        assert error_of(call(server, "data_objects", {"source": "billing"}))["errorCode"] == "forbidden"
        assert error_of(call(server, "data_describe", {"source": "restricted", "object": "audit"}))["errorCode"] in ("unknown_object", "not_found", "forbidden")
        assert error_of(call(server, "data_browse", {"source": "full", "object": "nope"}))["errorCode"] in ("unknown_object", "not_found")
        assert error_of(call(server, "data_count", {"source": "full", "object": "a b"}))["error"]
        assert error_of(call(server, "data_explain", {"source": "full", "query": "DELETE FROM users"}))["errorCode"] == "read_only"

    def test_page_and_size_outside_the_range_are_refused(self, server: Server) -> None:
        assert error_of(call(server, "data_objects", {"source": "full", "size": 1000}))["errorCode"] == "invalid_argument"
        assert error_of(call(server, "data_browse", {"source": "full", "object": "users", "page": 0}))["errorCode"] == "invalid_argument"
        assert error_of(call(server, "data_browse", {"source": "full", "object": "users", "sort": {"field": ""}}))["errorCode"] == "invalid_argument"


# ── Relations and access ────────────────────────────────────────────


class TestRelationsAndAccess:
    def test_relations_of_a_sqlite_source_answers_the_tables_and_their_foreign_keys(self, server: Server) -> None:
        data = call(server, "data_relations", {"source": "lite", "q": "notes", "limit": 10})["structuredContent"]
        assert includes(data, {"source": "lite", "truncated": False, "total": 1, "relations": []})
        assert [o["name"] for o in data["objects"]] == ["notes"]

    def test_relations_and_access_fail_with_a_code_where_the_source_cannot(self, server: Server) -> None:
        assert error_of(call(server, "data_relations", {"source": "full"}))["errorCode"] == "not_supported"
        assert error_of(call(server, "data_access", {"source": "full"}))["errorCode"] == "not_supported"
        assert error_of(call(server, "data_relations", {"source": "lite", "limit": 501}))["errorCode"] == "invalid_argument"
        assert error_of(call(server, "data_relations", {"source": "billing"}))["errorCode"] == "forbidden"

    def test_access_shows_grants_and_roles_only_to_a_caller_with_data_manage(self, server: Server) -> None:
        plain = call(server, "data_access", {"source": "lite", "refresh": True})["structuredContent"]
        assert includes(plain, {"source": "lite", "summary": {"read": "all"}})
        assert "grants" not in plain and "roles" not in plain and "grantsHidden" not in plain  # SQLite has no grants or roles
        manager = call(server, "data_access", {"source": "lite", "refresh": True}, "manager")["structuredContent"]
        assert manager["objects"]["total"] >= 1


# ── Cancel ──────────────────────────────────────────────────────────


class TestCancel:
    def test_stops_a_running_request_by_its_id(self, server: Server) -> None:
        from .test_data_explorer_routes import SLOW

        SLOW.arm()
        running = server.background(lambda: server.tool("data_query", {"source": "full", "query": "SELECT 'slow'", "requestId": "mcp-run-1"}))
        SLOW.wait_started()
        stopped = call(server, "data_cancel", {"requestId": "mcp-run-1"})
        assert stopped["isError"] is False and stopped["structuredContent"] == {"cancelled": True, "requestId": "mcp-run-1"}
        finished = running.result(5)["result"]
        assert finished["isError"] is True and finished["structuredContent"]["errorCode"] == "cancelled"

    def test_an_unknown_id_and_another_callers_id_are_not_found(self, server: Server) -> None:
        assert error_of(call(server, "data_cancel", {"requestId": "nothing"}))["errorCode"] == "not_found"
        from .test_data_explorer_routes import SLOW

        SLOW.arm()
        running = server.background(lambda: server.tool("data_query", {"source": "full", "query": "SELECT 'slow'", "requestId": "mcp-run-2"}, "other"))
        signal = SLOW.wait_started()
        assert error_of(call(server, "data_cancel", {"requestId": "mcp-run-2"}))["errorCode"] == "not_found"
        assert call(server, "data_cancel", {"requestId": "mcp-run-2"}, "other")["isError"] is False
        running.result(5)
        assert signal.is_set()


# ── Export ──────────────────────────────────────────────────────────


class TestExport:
    def test_returns_the_rows_as_text_in_each_format(self, server: Server) -> None:
        csv = call(server, "data_export", {"source": "lite", "query": "SELECT id, body FROM notes ORDER BY id"}, "exporter")
        # the export permission of "lite" is none, so any caller with data:query may export
        assert csv["content"][0]["text"] == "id,body\r\n1,a\r\n2,b\r\n3,c\r\n"
        assert includes(csv["structuredContent"], {"source": "lite", "format": "csv", "rows": 3, "truncated": False, "maxRows": 1000})
        as_json = call(server, "data_export", {"source": "lite", "query": "SELECT id FROM notes ORDER BY id", "format": "json"})
        assert json.loads(as_json["content"][0]["text"]) == [{"id": 1}, {"id": 2}, {"id": 3}]
        nd = call(server, "data_export", {"source": "lite", "object": "notes", "format": "ndjson"})
        assert [json.loads(line)["body"] for line in nd["content"][0]["text"].splitlines()] == ["a", "b", "c"]

    def test_stops_at_max_rows_and_says_so(self, server: Server) -> None:
        cut = call(server, "data_export", {"source": "lite", "query": "SELECT id FROM notes ORDER BY id", "maxRows": 2, "format": "ndjson"})
        assert cut["content"][0]["text"] == '{"id":1}\n{"id":2}\n'
        assert includes(cut["structuredContent"], {"rows": 2, "truncated": True, "maxRows": 2})
        exact = call(server, "data_export", {"source": "lite", "query": "SELECT id FROM notes", "maxRows": 3})
        assert exact["structuredContent"]["truncated"] is False

    def test_the_source_export_limit_applies(self, server: Server) -> None:
        capped = call(server, "data_export", {"source": "capped", "query": "SELECT 'many'", "format": "ndjson"})
        assert capped["structuredContent"]["rows"] == 5 and capped["structuredContent"]["truncated"] is True

    def test_needs_the_source_export_permission_and_a_query_that_reads(self, server: Server) -> None:
        assert error_of(call(server, "data_export", {"source": "full", "query": "SELECT 1"}))["errorCode"] == "forbidden"
        assert call(server, "data_export", {"source": "full", "query": "SELECT 1"}, "exporter")["isError"] is False
        assert error_of(call(server, "data_export", {"source": "lite", "query": "DELETE FROM notes"}))["errorCode"] == "not_supported"

    def test_refuses_a_bad_input_with_a_code(self, server: Server) -> None:
        assert error_of(call(server, "data_export", {"source": "lite"}))["errorCode"] == "invalid_argument"
        assert error_of(call(server, "data_export", {"source": "lite", "query": "SELECT 1", "object": "notes"}))["errorCode"] == "invalid_argument"
        assert error_of(call(server, "data_export", {"source": "lite", "query": "SELECT 1", "maxRows": 0}))["errorCode"] == "invalid_argument"
        assert server.tool("data_export", {"source": "lite", "query": "SELECT 1", "format": "xml"}).get("error", {}).get("code") == -32602
        assert error_of(call(server, "data_export", {"source": "zzz", "query": "SELECT 1"}))["errorCode"] == "unknown_source"


# ── Saved queries ───────────────────────────────────────────────────


class TestSavedQueries:
    def create(self, server: Server, who: str = "querier", **over: Any) -> dict[str, Any]:
        body = {"name": "all notes", "source": "lite", "query": "SELECT body FROM notes WHERE id > @min ORDER BY id", "parameters": {"min": 1}}
        body.update(over)
        result = call(server, "data_saved_create", body, who)
        assert result["isError"] is False, result
        return dict(result["structuredContent"])

    def test_creates_gets_lists_and_deletes_a_query(self, server: Server) -> None:
        made = self.create(server)
        assert includes(made, {"name": "all notes", "source": "lite", "language": "sql", "shared": False, "version": 1})
        assert call(server, "data_saved_get", {"id": made["id"]})["structuredContent"] == made
        listed_ = call(server, "data_saved_list", {"scope": "mine", "q": "notes"})["structuredContent"]
        assert listed_["total"] >= 1 and made["id"] in [q["id"] for q in listed_["items"]]
        assert call(server, "data_saved_delete", {"id": made["id"]})["structuredContent"] == {"deleted": True, "id": made["id"]}
        assert error_of(call(server, "data_saved_get", {"id": made["id"]}))["status"] == 404

    def test_a_private_query_is_not_seen_by_another_caller_and_a_shared_one_needs_data_manage(self, server: Server) -> None:
        private = self.create(server, name="mine only")
        assert error_of(call(server, "data_saved_get", {"id": private["id"]}, "other"))["error"] == "Unknown saved query."
        assert private["id"] not in [q["id"] for q in call(server, "data_saved_list", {}, "other")["structuredContent"]["items"]]
        refused = error_of(call(server, "data_saved_create", {"name": "team", "source": "lite", "query": "SELECT 1", "shared": True}))
        assert refused["errorCode"] == "forbidden"
        shared = self.create(server, "manager", name="team", shared=True)
        assert shared["shared"] is True
        assert call(server, "data_saved_get", {"id": shared["id"]}, "other")["isError"] is False
        assert error_of(call(server, "data_saved_delete", {"id": shared["id"]}, "other"))["errorCode"] == "forbidden"
        assert error_of(call(server, "data_saved_update", {"id": shared["id"], "version": 1, "name": "x", "query": "SELECT 1", "source": "lite"}, "other"))["errorCode"] == "forbidden"
        call(server, "data_saved_delete", {"id": shared["id"]}, "manager")
        call(server, "data_saved_delete", {"id": private["id"]})

    def test_update_checks_the_version_and_answers_the_current_query_on_a_conflict(self, server: Server) -> None:
        made = self.create(server, name="versioned")
        updated = call(server, "data_saved_update", {**{k: made[k] for k in ("id", "name", "query", "source")}, "version": 1, "description": "now with a description"})
        assert includes(updated["structuredContent"], {"version": 2, "description": "now with a description"})
        conflict = error_of(call(server, "data_saved_update", {"id": made["id"], "version": 1, "name": "stale", "query": "SELECT 1", "source": "lite"}))
        assert conflict["errorCode"] == "version_conflict" and conflict["current"]["version"] == 2
        call(server, "data_saved_delete", {"id": made["id"]})

    def test_refuses_a_bad_input_and_a_source_the_caller_may_not_use(self, server: Server) -> None:
        assert error_of(call(server, "data_saved_create", {"name": "x", "query": "SELECT 1", "source": "billing"}))["status"] == 400
        assert error_of(call(server, "data_saved_create", {"name": "x", "query": "SELECT 1", "source": None}))["status"] == 400
        assert server.tool("data_saved_list", {"scope": "everything"}).get("error", {}).get("code") == -32602
        assert error_of(call(server, "data_saved_list", {"size": 500}))["errorCode"] == "invalid_argument"

    def test_runs_a_query_by_id_or_by_name_with_parameter_values(self, server: Server) -> None:
        made = self.create(server, name="run me")
        by_id = call(server, "data_saved_run", {"id": made["id"]})["structuredContent"]
        assert by_id["rows"] == [["b"], ["c"]]
        by_name = call(server, "data_saved_run", {"name": "RUN ME", "parameters": {"min": 2}})["structuredContent"]
        assert by_name["rows"] == [["c"]]
        assert error_of(call(server, "data_saved_run", {"name": "no such query"}))["status"] == 404
        assert error_of(call(server, "data_saved_run", {}))["errorCode"] == "invalid_argument"
        assert error_of(call(server, "data_saved_run", {"id": made["id"], "name": "run me"}))["errorCode"] == "invalid_argument"
        call(server, "data_saved_delete", {"id": made["id"]})

    def test_a_name_two_queries_share_is_ambiguous_unless_one_is_yours(self, server: Server) -> None:
        mine = self.create(server, "other", name="twin")
        theirs = self.create(server, "manager", name="twin", shared=True, query="SELECT 'shared'", parameters=None)
        # the caller's own query wins over a shared one with the same name; a caller with no own one runs the shared one
        assert call(server, "data_saved_run", {"name": "twin"}, "other")["structuredContent"]["rows"] == [["b"], ["c"]]
        assert call(server, "data_saved_run", {"name": "twin"}, "querier")["structuredContent"]["rows"] == [["shared"]]
        again = self.create(server, "other", name="twin")
        assert error_of(call(server, "data_saved_run", {"name": "twin"}, "other"))["errorCode"] == "ambiguous_name"
        for made, who in ((mine, "other"), (again, "other"), (theirs, "manager")):
            call(server, "data_saved_delete", {"id": made["id"]}, who)

    def test_a_saved_write_is_not_run_without_confirmed_true(self, server: Server) -> None:
        made = self.create(server, name="remove one", query="DELETE FROM notes WHERE id = @id", parameters={"id": 3})
        first = call(server, "data_saved_run", {"id": made["id"]})
        assert first["isError"] is False and first["structuredContent"]["errorCode"] == "confirmation_required"
        assert first["structuredContent"]["confirmation"]["token"]
        assert call(server, "data_query", {"source": "lite", "query": "SELECT count(*) FROM notes"})["structuredContent"]["rows"] == [[3]]
        call(server, "data_saved_delete", {"id": made["id"]})

    def test_a_query_with_no_source_needs_one_to_run_and_runs_under_the_callers_permissions(self, server: Server) -> None:
        anywhere = self.create(server, name="anywhere", source=None, language="sql", query="SELECT 1 AS one", parameters=None)
        assert error_of(call(server, "data_saved_run", {"id": anywhere["id"]}))["errorCode"] == "invalid_argument"
        assert call(server, "data_saved_run", {"id": anywhere["id"], "source": "lite"})["structuredContent"]["rows"] == [[1]]
        assert error_of(call(server, "data_saved_run", {"id": anywhere["id"], "source": "billing"}))["errorCode"] == "forbidden"
        call(server, "data_saved_delete", {"id": anywhere["id"]})


class TestFinalFixes:
    def test_data_browse_refuses_a_sort_on_a_masked_field_and_never_asks_the_provider(self, server: Server) -> None:
        error = error_of(call(server, "data_browse", {"source": "masked", "object": "users", "sort": {"field": "email"}}))
        assert error["errorCode"] == "masked_column"
        assert call(server, "data_browse", {"source": "masked", "object": "users", "sort": {"field": "id"}})["structuredContent"]["rowCount"] == 2

    def test_a_body_over_one_mebibyte_is_refused_with_413(self, server: Server) -> None:
        body = '{"jsonrpc":"2.0","id":1,"method":"tools/call","params":{"name":"data_query","arguments":{"source":"full","query":"' + "x" * (1024 * 1024 + 10) + '"}}}'
        res = server.client.post(MCP, headers={**server.auth("querier"), "Content-Type": "application/json", "Accept": "application/json, text/event-stream"}, content=body)
        assert res.status_code == 413 and res.json() == {"error": "request body too large"}

    async def test_the_signal_of_a_call_is_set_when_the_client_goes_away(self) -> None:
        import asyncio

        from qodalis_server.mcp.endpoint import _watch_disconnect

        class Gone:
            def __init__(self) -> None:
                self.gate = asyncio.Event()

            async def receive(self) -> dict[str, str]:
                await self.gate.wait()
                return {"type": "http.disconnect"}

        request = Gone()
        signal = asyncio.Event()
        task = asyncio.ensure_future(_watch_disconnect(request, signal))  # type: ignore[arg-type]
        await asyncio.sleep(0.05)
        assert not signal.is_set()
        request.gate.set()
        await asyncio.wait_for(task, 5)
        assert signal.is_set()


class TestParameterTypes:
    """``parameterTypes`` on the four tools that run a query: an exact number reaches the database whole (SQLite binds a 64-bit
    integer; a decimal stays text)."""

    BIG = "9007199254740993"

    def test_data_query_binds_an_exact_integer_only_when_typed(self, server: Server) -> None:
        typed = call(server, "data_query", {"source": "lite", "query": "SELECT @a AS a", "parameters": {"a": self.BIG}, "parameterTypes": {"a": "integer"}})
        assert typed["structuredContent"]["rows"] == [[self.BIG]] or typed["structuredContent"]["rows"] == [[int(self.BIG)]]
        untyped = call(server, "data_query", {"source": "lite", "query": "SELECT @a AS a", "parameters": {"a": self.BIG}})["structuredContent"]
        assert untyped["rows"] == [[self.BIG]] and untyped["columnTypes"] != typed["structuredContent"]["columnTypes"]

    def test_a_bad_literal_or_type_is_refused_and_nothing_runs(self, server: Server) -> None:
        bad = error_of(call(server, "data_query", {"source": "lite", "query": "SELECT @a AS a", "parameters": {"a": "12abc"}, "parameterTypes": {"a": "integer"}}))
        assert bad["errorCode"] == "invalid_parameter" and "@a" in bad["error"]
        assert error_of(call(server, "data_query", {"source": "lite", "query": "SELECT @a", "parameters": {"a": 1}, "parameterTypes": {"a": "money"}}))["errorCode"] == "invalid_argument"
        answer = server.tool("data_query", {"source": "lite", "query": "SELECT @a", "parameters": {"a": 1}, "parameterTypes": "integer"})
        assert "error" in answer or answer["result"]["isError"] is True

    def test_explain_export_and_saved_run_take_the_types_too(self, server: Server) -> None:
        explained = call(server, "data_explain", {"source": "lite", "query": "SELECT @a", "parameters": {"a": self.BIG}, "parameterTypes": {"a": "integer"}})
        assert explained.get("isError") is not True
        exported = call(server, "data_export", {"source": "lite", "query": "SELECT @a AS a", "parameters": {"a": self.BIG}, "parameterTypes": {"a": "integer"}, "format": "csv"})
        assert self.BIG in exported["content"][0]["text"]
        assert error_of(call(server, "data_export", {"source": "lite", "query": "SELECT @a AS a", "parameters": {"a": "x"}, "parameterTypes": {"a": "integer"}}))["errorCode"] == "invalid_parameter"
        made = call(server, "data_saved_create", {"name": "typed", "source": "lite", "query": "SELECT @a AS a", "parameters": {"a": "1"}}, who="manager")["structuredContent"]
        try:
            ran = call(server, "data_saved_run", {"id": made["id"], "parameters": {"a": self.BIG}, "parameterTypes": {"a": "integer"}}, who="manager")
            assert ran["structuredContent"]["rows"] in ([[self.BIG]], [[int(self.BIG)]])
            assert error_of(call(server, "data_saved_run", {"id": made["id"], "parameters": {"a": "x"}, "parameterTypes": {"a": "integer"}}, who="manager"))["errorCode"] == "invalid_parameter"
        finally:
            call(server, "data_saved_delete", {"id": made["id"]}, who="manager")


MASK_SOURCES = ["masked", "mask_q", "mask_w", "mask_c"]


class TestVerificationFixes:
    @pytest.mark.parametrize("source", MASK_SOURCES)
    def test_data_browse_refuses_a_sort_on_a_masked_field_for_every_rule_form(self, server: Server, source: str) -> None:
        error = error_of(call(server, "data_browse", {"source": source, "object": "users", "sort": {"field": "email"}}))
        assert error["errorCode"] == "masked_column"
        described = call(server, "data_describe", {"source": source, "object": "users"})["structuredContent"]
        assert [f["name"] for f in described["fields"] if f.get("masked")] == ["email"]

    @pytest.mark.parametrize("source", MASK_SOURCES)
    def test_rest_browse_refuses_a_sort_on_a_masked_field_for_every_rule_form(self, server: Server, source: str) -> None:
        res = server.post("/objects/browse", {"source": source, "object": "users", "sort": {"field": "email"}})
        assert res.status_code == 200 and res.json()["errorCode"] == "masked_column", res.text

    def test_no_route_and_no_tool_answers_with_a_credential(self, server: Server) -> None:
        body = {"source": "leaky", "object": "users", "query": "DELETE FROM users WHERE id = 1"}
        responses = [
            server.get("/schema?source=leaky"),
            server.get("/schema?source=leaky&page=1&size=5"),
            server.get("/objects?source=leaky"),
            server.get("/objects/describe?source=leaky&object=users"),
            server.get("/relations?source=leaky"),
            server.get("/access?source=leaky"),
            server.post("/objects/browse", body),
            server.post("/objects/count", body),
            server.post("/execute", body),
            server.post("/execute", {**body, "query": "SELECT 1"}),
            server.post("/execute", {**body, "query": "SELECT 1; SELECT 2"}),
            server.post("/explain", {**body, "query": "SELECT 1"}),
            server.post("/export", {**body, "query": "SELECT 1", "format": "csv"}, "exporter"),
            server.post("/export", {"source": "leaky", "object": "users", "format": "ndjson"}, "exporter"),
        ]
        for res in responses:
            for secret in SECRETS:
                assert secret not in res.text, (res.request.url, res.text)
        # the routes really failed with the scrubbed text (the test would pass for an empty answer otherwise)
        assert "db.local" in responses[0].text

    @pytest.mark.parametrize("name", [n for n in ALL_TOOLS if not n.startswith("data_saved") and n not in ("data_sources", "data_cancel")])
    def test_no_data_tool_answers_with_a_credential(self, server: Server, name: str) -> None:
        schema = next(t for t in listed(server, "exporter") if t["name"] == name)["inputSchema"]["properties"]
        wanted = {"source": "leaky", "object": "users", "query": "SELECT 1", "format": "csv", "requestId": "r1"}
        answer = server.tool(name, {k: v for k, v in wanted.items() if k in schema}, "exporter")
        assert "result" in answer, answer
        for secret in SECRETS:
            assert secret not in json.dumps(answer), (name, answer)
