"""The ``data`` server command: every sub-command through the real ``POST /api/v1/qcli/execute`` route, on a protected
server (the users plugin) with the real SQLite provider and a fake provider.  Held to the REST routes (``--json`` equals
the REST answer; the same refusals), to the confirmation flow, to exact numeric parameters and to the MCP tool list
(``fixtures/mcp-data-tools.json``: every tool has a sub-command and every sub-command a tool).  A port of the Node
reference's data-command tests, and the ``/execute`` route's cancellation (a client that goes away, and only then)."""

from __future__ import annotations

import asyncio
import json
import sqlite3
from pathlib import Path
from typing import Any, Iterator

import pytest
from fastapi.testclient import TestClient

from .command_helpers import ROOT_PASS, V1, CommandResult, run_command
from .data_explorer_fakes import opts as base_opts
from .test_data_explorer_routes import RawCall, Server, until

from qodalis_cli import CliServerOptions, create_cli_server
from qodalis_cli_data_explorer import plugin as data_explorer_entry
from qodalis_cli_data_explorer.data_command import DATA_COMMAND_TOOLS, json_text, parse_parameters, safe_text
from qodalis_cli_data_explorer_sql import SqlDataExplorerProvider
from qodalis_cli_server_abstractions import (
    CliCollectingOutput,
    CliProcessCommand,
    DataExplorerAccessAccount,
    DataExplorerAccessObject,
    DataExplorerAccessResult,
    DataExplorerAccessServer,
    DataExplorerAccessSummary,
    DataExplorerObject,
    DataExplorerObjectsPage,
    DataExplorerResult,
    IDataExplorerProvider,
    command_matches,
    split_shell_words,
)
from qodalis_cli_server_abstractions import DataExplorerLanguage as L
from qodalis_cli_users import CliUsersBuilder

DE = "/api/qcli/data-explorer"
BIG = "9007199254740993"
DECIMAL = "12345678901234567890.25"
ESC = chr(27)
FIXTURES = Path(__file__).parent / "fixtures"


def opts(**extra: Any) -> Any:
    values: dict[str, Any] = {"name": "x", "description": "Test", "default_output_format": "table"}
    values.update(extra)
    return base_opts(**values)


class Slow:
    """Armed by a test before a slow request: hands it the signal the provider was given."""

    def __init__(self) -> None:
        import threading

        self.started = threading.Event()
        self.signal: Any = None

    def arm(self) -> None:
        import threading

        self.started = threading.Event()
        self.signal = None

    async def wait(self, signal: Any) -> None:
        self.signal = signal
        self.started.set()
        await signal.wait()
        raise RuntimeError("driver aborted")

    def wait_started(self) -> Any:
        assert self.started.wait(5), "the provider never started"
        return self.signal


SLOW = Slow()


class FakeProvider(IDataExplorerProvider):
    capabilities = {"cancel": "database"}

    async def execute_async(self, ctx: Any) -> DataExplorerResult:
        if "slow" in ctx.query:
            await SLOW.wait(ctx.signal)
        return DataExplorerResult(
            success=True, source="fake", language=L.SQL, default_output_format="table", execution_time=1,
            columns=["n"], rows=[[1]], row_count=1, truncated=False, error=None,
        )

    async def list_objects_async(self, request: Any, context: Any) -> DataExplorerObjectsPage:
        return DataExplorerObjectsPage(source="", items=[DataExplorerObject(name="notes", label="notes", type="table")], total=1)

    async def describe_access_async(self, request: Any, context: Any) -> DataExplorerAccessResult:
        return DataExplorerAccessResult(
            account=DataExplorerAccessAccount(name="app", host="h", database="d", superuser=False),
            roles=["reader"],
            server=DataExplorerAccessServer(product="Fake", version="1"),
            summary=DataExplorerAccessSummary(read="all", write="none", ddl="no", admin="no"),
            objects=[DataExplorerAccessObject(object="notes", privileges=["select"])],
            grants=["GRANT SELECT ON notes TO app"],
            notes=["a note"],
        )


class BrokenProvider(IDataExplorerProvider):
    async def execute_async(self, ctx: Any) -> DataExplorerResult:
        raise RuntimeError("connect failed: postgres://app:hunter2@db.internal:5432/main password=hunter2")


class Harness:
    def __init__(self, result: Any, client: TestClient, tokens: dict[str, str]) -> None:
        self.result = result
        self.client = client
        self.tokens = tokens
        self.server = Server(client, tokens)

    def run(self, line: str, who: str = "querier") -> CommandResult:
        return run_command(self.client, self.result, line, self.tokens[who], 2)

    def run_v1(self, line: str, who: str = "querier") -> CommandResult:
        """The command's answer as a v1 client gets it (text blocks are the strings)."""
        return run_command(self.client, self.result, line, self.tokens[who])

    def rest(self, method: str, url: str, body: Any = None, who: str = "querier") -> Any:
        if method == "get":
            return self.server.get(url, who)
        return self.server.post(url, body, who)


@pytest.fixture(scope="module")
def h(tmp_path_factory: pytest.TempPathFactory) -> Iterator[Harness]:
    directory = tmp_path_factory.mktemp("qcli-data-command")
    file = str(directory / "data.db")
    db = sqlite3.connect(file)
    db.executescript(
        """CREATE TABLE notes (id INTEGER PRIMARY KEY, body TEXT, owner TEXT);
        INSERT INTO notes (body, owner) VALUES ('a', 'x'), ('b', 'y'), ('c', 'z');
        CREATE TABLE other (id INTEGER);
        CREATE TABLE refs (id INTEGER PRIMARY KEY, note_id INTEGER REFERENCES notes(id));
        CREATE TABLE big (n INTEGER);"""
    )
    db.execute("INSERT INTO big VALUES (?)", (int(BIG),))
    db.execute("INSERT INTO notes (body, owner) VALUES (?, ?)", (f"{ESC}[31mred{ESC}[0m", "esc"))
    db.commit()
    db.close()
    providers = [SqlDataExplorerProvider(file) for _ in range(4)]

    def configure(b: Any) -> None:
        b.add_plugin(data_explorer_entry, {"savedQueries": "memory"})
        b.add_data_explorer_provider(providers[0], opts(name="lite", description="SQLite", dialect="sqlite", read_only=False))
        b.add_data_explorer_provider(providers[1], opts(name="ro", description="Read-only SQLite", dialect="sqlite"))
        b.add_data_explorer_provider(providers[2], opts(name="masked", dialect="sqlite", mask_columns=["body"]))
        b.add_data_explorer_provider(providers[3], opts(name="restricted", dialect="sqlite", allowed_objects=["notes"]))
        b.add_data_explorer_provider(FakeProvider(), opts(name="fake"))

    result = create_cli_server(CliServerOptions(configure=configure, data_dir=str(directory / "data")))
    result.mount_plugin(CliUsersBuilder().set_default_admin_password(ROOT_PASS).set_rate_limit(10_000).set_protect_server(True).build())
    with TestClient(result.app) as client:
        def login(name: str, password: str) -> str:
            res = client.post(f"{V1}/sessions", json={"username": name, "password": password})
            assert res.status_code == 201, res.text
            return str(res.json()["token"])

        root = {"Authorization": f"Bearer {login('root', ROOT_PASS)}"}
        for group, permissions in (
            ("queriers", ["data:query", "commands:execute"]),
            ("managers", ["data:query", "data:manage", "commands:execute"]),
            ("nodata", ["commands:execute"]),
        ):
            assert client.post(f"{V1}/groups", headers=root, json={"name": group, "permissions": permissions}).status_code == 201
        tokens: dict[str, str] = {}
        for name, group in (("querier", "queriers"), ("other", "queriers"), ("manager", "managers"), ("nodata", "nodata")):
            res = client.post(f"{V1}/users", headers=root, json={"name": name, "email": f"{name}@x.io", "password": f"{name}-pass1", "groups": [group]})
            assert res.status_code == 201, res.text
            tokens[name] = login(name, f"{name}-pass1")
        yield Harness(result, client, tokens)
    for provider in providers:
        provider.dispose()


def json_of(r: CommandResult) -> Any:
    return json.loads(r.text)


def stable(value: Any) -> Any:
    """The REST answer of a request without the volatile timing."""
    if isinstance(value, dict):
        return {k: stable(v) for k, v in value.items() if k != "executionTime"}
    if isinstance(value, list):
        return [stable(v) for v in value]
    return value


def tables_of(r: CommandResult) -> list[dict[str, Any]]:
    return [o for o in r.body["outputs"] if o["type"] == "table"]


def all_text(r: CommandResult) -> str:
    return json.dumps(r.body["outputs"])


def entry(r: CommandResult, key: str) -> Any:
    return next(e for o in r.body["outputs"] if o["type"] == "key-value" for e in o["entries"] if e["key"] == key)["value"]


# ── The tree and its help ───────────────────────────────────────────


class TestTheCommandTree:
    def test_is_registered_as_data_with_a_sub_command_for_every_operation_and_help_with_examples(self, h: Harness) -> None:
        data = h.result.registry.find_processor("data")
        assert data is not None
        assert data.required_permissions == ["data:query"]
        assert [p.command for p in data.processors] == ["sources", "schema", "objects", "describe", "count", "browse", "query", "explain", "cancel", "export", "relations", "access", "saved"]
        saved = next(p for p in data.processors if p.command == "saved")
        assert [p.command for p in saved.processors] == ["list", "show", "create", "update", "delete", "run"]
        assert "--json" in data.documentation
        assert len(data.examples) > 0
        for path, tool in DATA_COMMAND_TOOLS.items():
            leaf = h.result.registry.find_processor("data", path.split(" "))
            assert leaf is not None, tool
            assert len(leaf.description) > 10, path
            assert len(leaf.examples) > 0, path
            assert f"data {path}" in leaf.documentation, path
            assert any(p.name == "json" for p in leaf.parameters), path
        assert h.result.registry.find_processor("data-explorer") is None

    def test_covers_every_mcp_data_tool_and_no_more(self, h: Harness) -> None:
        shared = json.loads((FIXTURES / "mcp-data-tools.json").read_text("utf-8"))
        tools = sorted(t["name"] for t in shared["tools"])
        assert len(tools) == 18
        assert sorted(DATA_COMMAND_TOOLS.values()) == tools
        # every tool's name is a sub-command path ("data_saved_get" is `data saved get`, an alias of `show`)
        for tool in tools:
            processor = h.result.registry.find_processor("data")
            for word in tool.removeprefix("data_").split("_"):
                nxt = next((p for p in processor.processors or [] if command_matches(p, word)), None)
                assert nxt is not None, f"{tool}: {word}"
                processor = nxt

    def test_data_alone_lists_the_sub_commands(self, h: Harness) -> None:
        r = h.run_v1("data")
        assert r.exit_code == 0
        assert "sources" in r.text
        assert "saved" in r.text


# ── Every sub-command ───────────────────────────────────────────────


class TestSourcesSchemaObjectsDescribeCount:
    def test_sources_a_table_of_the_sources_the_caller_may_use(self, h: Harness) -> None:
        r = h.run("data sources")
        assert r.exit_code == 0
        table = tables_of(r)[0]
        assert sorted(row[0] for row in table["rows"]) == ["fake", "lite", "masked", "restricted", "ro"]
        assert "Capabilities" in table["headers"]

    def test_schema_objects_describe_and_count_answer_tables_and_key_value_blocks(self, h: Harness) -> None:
        schema = tables_of(h.run("data schema lite"))[0]["rows"]
        assert {"notes", "other"} <= {row[0] for row in schema}
        objects = h.run("data objects lite --search not --size 5")
        assert objects.exit_code == 0
        assert [row[0] for row in tables_of(objects)[0]["rows"]] == ["notes"]
        assert tables_of(h.run("data objects lite --kind view"))[0]["rows"] == []
        described = h.run("data describe lite notes")
        assert described.exit_code == 0
        assert [row[0] for row in tables_of(described)[0]["rows"]] == ["id", "body", "owner"]
        counted = h.run("data count lite notes")
        assert counted.exit_code == 0
        assert entry(counted, "Count") == 4

    def test_browse_a_page_of_rows_sorted_with_only_some_fields_and_fields_with_json_is_a_usage_error(self, h: Harness) -> None:
        r = h.run("data browse lite notes --sort id --desc --size 2 --fields id,body")
        assert r.exit_code == 0
        table = tables_of(r)[0]
        assert [header.split(" ")[0] for header in table["headers"]] == ["id", "body"]
        assert [row[0] for row in table["rows"]] == [4, 3]
        assert h.run("data browse lite notes --fields nope").exit_code == 2
        assert h.run("data browse lite notes --fields id --json").exit_code == 2

    def test_relations_lists_the_objects_and_the_foreign_keys_and_access_answers_the_account(self, h: Harness) -> None:
        rel = h.run("data relations lite")
        assert rel.exit_code == 0
        assert "refs" in all_text(rel)
        acc = h.run("data access fake")
        assert acc.exit_code == 0
        assert "app" in all_text(acc)

    def test_a_missing_argument_is_a_usage_error(self, h: Harness) -> None:
        for line in ["data schema", "data describe lite", "data count lite", "data query lite", "data cancel"]:
            assert h.run(line).exit_code == 2, line


class TestQueryExplainExport:
    def test_query_the_result_set_as_a_table_with_the_column_types_and_the_row_count(self, h: Harness) -> None:
        r = h.run('data query lite "select id, body from notes where id <= 2 order by id"')
        assert r.exit_code == 0
        table = tables_of(r)[0]
        assert len(table["headers"]) == 2
        assert [c["type"] for c in table["columns"]] == ["number", "text"]
        assert table["rows"] == [[1, "a"], [2, "b"]]
        assert "2 rows" in all_text(r)

    def test_query_the_text_may_be_several_words_and_several_statements_give_several_result_sets(self, h: Harness) -> None:
        assert h.run("data query lite select 1 as n").exit_code == 0
        script = h.run('data query lite "select 1 as a; select 2 as b"')
        assert script.exit_code == 0
        assert len(tables_of(script)) == 2
        assert "Result 1 of 2" in all_text(script)

    def test_query_max_rows_lowers_the_cap_and_the_answer_says_it_was_truncated(self, h: Harness) -> None:
        r = h.run('data query lite "select id from notes order by id" --max-rows 2')
        assert r.exit_code == 0
        assert len(tables_of(r)[0]["rows"]) == 2
        assert "Truncated" in all_text(r)

    def test_explain_answers_the_plan(self, h: Harness) -> None:
        r = h.run('data explain lite "select * from notes where id = 1"')
        assert r.exit_code == 0
        assert any(o["type"] in ("tree", "code", "json") for o in r.body["outputs"])

    def test_export_csv_json_and_ndjson_as_the_output_cut_at_max_rows_and_said_so(self, h: Harness) -> None:
        csv = h.run('data export lite "select id, owner from notes order by id" --format csv --max-rows 2')
        assert csv.exit_code == 0
        code = next(o for o in csv.body["outputs"] if o["type"] == "code")
        assert code["value"].strip().split("\n") == ["id,owner", "1,x", "2,y"]
        assert "Cut" in all_text(csv)
        assert h.run("data export lite --object other --format json").exit_code == 0
        nd = h.run('data export lite "select id from notes order by id limit 2" --format ndjson')
        assert nd.exit_code == 0
        lines = next(o for o in nd.body["outputs"] if o["type"] == "code")["value"].strip().split("\n")
        assert [json.loads(line) for line in lines] == [{"id": 1}, {"id": 2}]
        assert h.run('data export lite "select 1" --format xml').exit_code == 2
        assert h.run("data export lite").exit_code == 2


# ── --json equals the REST answer ───────────────────────────────────


class TestJsonIsTheRestAnswer:
    def same(self, h: Harness, line: str, response: Any, exit_code: int = 0) -> None:
        r = h.run_v1(line)
        assert r.exit_code == exit_code, line
        assert stable(json_of(r)) == stable(response.json()), line

    def test_sources_schema_objects_describe_relations_access(self, h: Harness) -> None:
        self.same(h, "data sources --json", h.rest("get", "/sources"))
        self.same(h, "data schema lite --json", h.rest("get", "/schema?source=lite"))
        self.same(h, "data objects lite --json", h.rest("get", "/objects?source=lite"))
        self.same(h, "data objects lite --search not --size 1 --namespace main --json", h.rest("get", "/objects?source=lite&q=not&size=1&namespace=main"))
        self.same(h, "data describe lite notes --json", h.rest("get", "/objects/describe?source=lite&object=notes"))
        self.same(h, "data relations lite --json", h.rest("get", "/relations?source=lite"))
        self.same(h, "data access fake --json", h.rest("get", "/access?source=fake"))

    def test_count_browse_query_a_bigint_beyond_2_53_stays_its_digits_explain(self, h: Harness) -> None:
        self.same(h, "data count lite notes --json", h.rest("post", "/objects/count", {"source": "lite", "object": "notes"}))
        self.same(h, "data browse lite notes --sort id --size 2 --json", h.rest("post", "/objects/browse", {"source": "lite", "object": "notes", "size": 2, "sort": {"field": "id"}}))
        self.same(h, 'data query lite "select n from big" --json', h.rest("post", "/execute", {"source": "lite", "query": "select n from big"}))
        big = json_of(h.run_v1('data query lite "select n from big" --json'))
        assert big["rows"] == [[BIG]]
        self.same(h, 'data explain lite "select 1" --json', h.rest("post", "/explain", {"source": "lite", "query": "select 1"}))

    def test_failures_the_rest_body_and_the_exit_code_1(self, h: Harness) -> None:
        self.same(h, "data describe lite nope --json", h.rest("get", "/objects/describe?source=lite&object=nope"), 1)
        self.same(h, "data schema zzz --json", h.rest("get", "/schema?source=zzz"), 1)
        # The same body and errorCode as the Node server on the route and in the command: an unknown source, an unknown request id
        assert h.rest("get", "/schema?source=zzz").json() == {"error": "Unknown data source: 'zzz'", "errorCode": "unknown_source"}
        assert json_of(h.run_v1("data schema zzz --json")) == {"error": "Unknown data source: 'zzz'", "errorCode": "unknown_source"}
        self.same(h, "data cancel never-ran --json", h.rest("post", "/cancel", {"requestId": "never-ran"}), 1)
        assert h.rest("post", "/cancel", {"requestId": "never-ran"}).json() == {"error": "No running request has that id.", "errorCode": "not_found"}
        assert json_of(h.run_v1("data cancel never-ran --json")) == {"error": "No running request has that id.", "errorCode": "not_found"}
        self.same(h, 'data query ro "delete from notes" --json', h.rest("post", "/execute", {"source": "ro", "query": "delete from notes"}), 1)

    def test_saved_queries_list_and_show(self, h: Harness) -> None:
        created = h.client.post(f"{DE}/saved-queries", headers={"Authorization": f"Bearer {h.tokens['querier']}"}, json={"name": "json compare", "source": "lite", "query": "select 1"})
        assert created.status_code == 201
        query_id = created.json()["id"]
        self.same(h, "data saved list --scope mine --json", h.rest("get", "/saved-queries?scope=mine"))
        self.same(h, f"data saved show {query_id} --json", h.rest("get", f"/saved-queries/{query_id}"))
        assert h.client.delete(f"{DE}/saved-queries/{query_id}", headers={"Authorization": f"Bearer {h.tokens['querier']}"}).status_code == 204

    def test_export_the_content_is_what_post_export_sends(self, h: Harness) -> None:
        r = h.run_v1('data export lite "select id from notes order by id limit 3" --format csv --json')
        exported = h.client.post(f"{DE}/export", headers={"Authorization": f"Bearer {h.tokens['querier']}"}, json={"source": "lite", "query": "select id from notes order by id limit 3", "format": "csv"})
        assert exported.status_code == 200
        assert json_of(r)["content"] == exported.text.lstrip("﻿")
        got = json_of(r)
        assert (got["rows"], got["truncated"], got["format"]) == (3, False, "csv")


# ── Permissions ─────────────────────────────────────────────────────


class TestPermissions:
    def test_without_data_query_the_command_is_refused_as_the_rest_routes_refuse(self, h: Harness) -> None:
        via_command = h.run_v1("data sources", "nodata")
        via_rest = h.rest("get", "/sources", None, "nodata")
        assert via_rest.status_code == 403
        assert via_command.status == 403
        assert via_command.body == via_rest.json()

    def test_grants_and_roles_are_in_data_access_json_only_for_a_caller_with_data_manage(self, h: Harness) -> None:
        querier = json_of(h.run_v1("data access fake --json"))
        manager = json_of(h.run_v1("data access fake --json", "manager"))
        assert "grants" not in querier
        assert "roles" not in querier
        assert manager["grants"] == ["GRANT SELECT ON notes TO app"]
        assert manager["roles"] == ["reader"]
        assert "GRANT SELECT" not in all_text(h.run("data access fake"))
        assert "GRANT SELECT" in all_text(h.run("data access fake", "manager"))

    def test_an_unprotected_server_lets_the_command_run(self, tmp_path: Path) -> None:
        def configure(b: Any) -> None:
            b.add_plugin(data_explorer_entry)
            b.add_data_explorer_provider(FakeProvider(), opts(name="fake"))

        result = create_cli_server(CliServerOptions(configure=configure, data_dir=str(tmp_path / "data")))
        with TestClient(result.app) as client:
            r = run_command(client, result, "data sources")
            assert r.exit_code == 0
            assert "fake" in r.text


# ── Writes and confirmation ─────────────────────────────────────────


DELETE = "delete from notes where owner = 'z'"


class TestWrites:
    def test_a_write_is_not_run_exit_2_the_statements_and_a_token_and_confirm_with_the_same_text_runs_it_once(self, h: Harness) -> None:
        first = h.run_v1(f'data query lite "{DELETE}" --json')
        assert first.exit_code == 2
        body = json_of(first)
        assert body["errorCode"] == "confirmation_required"
        assert body["confirmation"]["statements"][0]["kind"] == "delete"
        assert body["confirmation"]["statements"][0]["object"] == "notes"
        token = body["confirmation"]["token"]
        # As a person reads it: the statements, the token and the command line that confirms
        shown = h.run(f'data query lite "{DELETE}"')
        assert shown.exit_code == 2
        assert "Not executed" in all_text(shown)
        assert "--confirm" in all_text(shown)

        def count() -> Any:
            return entry(h.run("data count lite notes"), "Count")

        assert count() == 4
        # Other text: refused
        other = h.run_v1(f'data query lite "delete from notes" --confirm {token}')
        assert other.exit_code != 0
        assert count() == 4
        # The same text, with a fresh token (the refused try used up nothing it should not have)
        second = json_of(h.run_v1(f'data query lite "{DELETE}" --json'))
        ran = h.run(f'data query lite "{DELETE}" --confirm {second["confirmation"]["token"]}')
        assert ran.exit_code == 0
        assert "1 row affected" in all_text(ran)
        assert count() == 3
        # Reuse: refused
        reused = h.run_v1(f'data query lite "{DELETE}" --confirm {second["confirmation"]["token"]}')
        assert reused.exit_code != 0

    def test_a_confirmed_write_answers_no_columns_and_the_empty_list_of_their_types_as_the_node_server_does(self, h: Harness) -> None:
        text = "update notes set body = body where owner = 'y'"
        first = json_of(h.run_v1(f'data query lite "{text}" --json'))
        written = json_of(h.run_v1(f'data query lite "{text}" --confirm {first["confirmation"]["token"]} --json'))
        assert written["success"] is True and written["affectedRows"] == 1
        assert written["columns"] == [] and written["columnTypes"] == []

    def test_a_boolean_and_a_list_are_written_in_a_table_cell_as_text_as_the_node_server_writes_them(self, h: Harness) -> None:
        r = h.run("data describe lite notes")
        cells = [c for t in tables_of(r) for row in t["rows"] for c in row]
        assert all(not isinstance(c, (bool, list)) for c in cells), cells
        listing = h.run("data saved list")
        assert listing.exit_code == 0
        access = h.run("data access fake")
        flat = [c for t in tables_of(access) for row in t["rows"] for c in row]
        assert any(c == '["select"]' for c in flat), flat
        assert all(not isinstance(c, (bool, list)) for c in flat), flat

    def test_yes_does_not_exist_on_the_server(self, h: Harness) -> None:
        r = h.run(f'data query lite "{DELETE}" --yes')
        assert r.exit_code == 2
        assert "--confirm" in all_text(r)
        assert h.run_v1('data query lite "select 1" -y').exit_code == 2

    def test_a_read_only_source_refuses_a_write_exit_1_read_only(self, h: Harness) -> None:
        r = h.run('data query ro "delete from notes"')
        assert r.exit_code == 1
        assert "read_only" in all_text(r)

    def test_a_masked_column_is_refused_in_strict_mode_and_an_object_outside_allowed_objects_too(self, h: Harness) -> None:
        masked = h.run('data query masked "select body as b from notes"')
        assert masked.exit_code == 1
        assert "masked_column" in all_text(masked)
        plain = h.run('data query masked "select id, body from notes where id = 1"')
        assert plain.exit_code == 0
        assert tables_of(plain)[0]["rows"] == [[1, "***"]]
        assert h.run("data describe restricted other").exit_code == 1
        assert h.run('data query restricted "select * from other"').exit_code == 1


# ── Parameters ──────────────────────────────────────────────────────


class TestParameters:
    def test_a_typed_integer_beyond_2_53_and_a_20_digit_decimal_are_exact(self, h: Harness) -> None:
        big = h.run_v1(f'data query lite "select n from big where n = @n" --param n:integer={BIG} --json')
        assert big.exit_code == 0
        assert json_of(big)["rows"] == [[BIG]]
        dec = h.run_v1(f'data query lite "select @d as d" --param d:decimal={DECIMAL} --json')
        assert dec.exit_code == 0
        assert json_of(dec)["rows"] == [[DECIMAL]]
        # untyped: text
        text = h.run_v1('data query lite "select @t as t" --param t=hello --param u=1 --json')
        assert json_of(text)["rows"] == [["hello"]]

    def test_reports_invalid_parameter_with_exit_code_1_and_a_malformed_param_with_2(self, h: Harness) -> None:
        invalid = h.run('data query lite "select @n as n" --param n:integer=abc')
        assert invalid.exit_code == 1
        assert "invalid_parameter" in all_text(invalid)
        assert h.run('data query lite "select 1" --param oops').exit_code == 2
        assert h.run('data query lite "select 1" --param n:nope=1').exit_code == 2
        assert h.run('data query lite "select 1" --param n=1 --param n=2').exit_code == 2
        assert h.run('data query lite "select @missing as m"').exit_code == 1

    def test_parse_parameters_types_become_values_and_several_param_are_all_kept(self) -> None:
        line = 'data query s "q" --param a=1 --param b:boolean=true --param c:null= --param d:json=[1,2] --param e:integer=7'
        command, *words = split_shell_words(line)
        parsed = parse_parameters(CliProcessCommand(command=command, chain_commands=["query"], raw_command=line, args={"param": "e:integer=7"}, positionals=words))
        assert parsed["parameters"] == {"a": "1", "b": True, "c": None, "d": [1, 2], "e": "7"}
        assert parsed["parameterTypes"] == {"b": "boolean", "c": "null", "d": "json", "e": "integer"}


# ── Saved queries ───────────────────────────────────────────────────


class TestSavedQueries:
    def test_create_show_update_run_by_id_and_by_name_and_delete_as_the_owner(self, h: Harness) -> None:
        created = h.run('data saved create "count notes" "select count(*) as n from notes where id >= @min" --source lite --param min=1')
        assert created.exit_code == 0
        listed = json_of(h.run_v1("data saved list --scope mine --json"))
        mine = next(q for q in listed["items"] if q["name"] == "count notes")
        assert (mine["source"], mine["shared"], mine["version"], mine["parameters"]) == ("lite", False, 1, {"min": "1"})
        shown = h.run(f"data saved show {mine['id']}")
        assert shown.exit_code == 0
        assert "select count(*)" in all_text(shown)
        assert h.run_v1(f"data saved get {mine['id']} --json").exit_code == 0

        by_id = h.run(f"data saved run {mine['id']}")
        assert by_id.exit_code == 0
        assert tables_of(by_id)[0]["rows"] == [[3]]
        by_name = h.run('data saved run --name "count notes" --param min=3')
        assert by_name.exit_code == 0
        assert tables_of(by_name)[0]["rows"] == [[1]]
        assert h.run("data saved run").exit_code == 2

        updated = h.run(f'data saved update {mine["id"]} --description "now described" --expected-version 1')
        assert updated.exit_code == 0
        # `--version` is kept as an alias of `--expected-version`
        stale = h.run(f'data saved update {mine["id"]} --description "x" --version 1')
        assert stale.exit_code == 1
        assert "version_conflict" in all_text(stale)
        stale_json = h.run_v1(f'data saved update {mine["id"]} --description "x" --expected-version 1 --json')
        assert stale_json.exit_code == 1
        assert json_of(stale_json)["errorCode"] == "version_conflict"
        again = h.run(f'data saved update {mine["id"]} --description "back" --version 2')
        assert again.exit_code == 0

        assert h.run(f"data saved delete {mine['id']}").exit_code == 0
        gone = h.run(f"data saved show {mine['id']}")
        assert gone.exit_code == 1
        # Every failure carries the code of the REST answer: an unknown saved query is not_found
        assert "not_found" in all_text(gone)
        assert json_of(h.run_v1(f"data saved show {mine['id']} --json")) == {"error": "Unknown saved query.", "errorCode": "not_found"}
        update = h.result.registry.find_processor("data", ["saved", "update"])
        expected = next(x for x in update.parameters if x.name == "expected-version")
        assert expected.aliases == ["version"] and "--expected-version" in update.documentation and update.examples[0].command.endswith("--expected-version 4")

    def test_a_saved_write_is_asked_about_too_ownership_sharing_and_data_manage_are_the_routes(self, h: Harness) -> None:
        made = json_of(h.run_v1('data saved create "wipe" "delete from other" --source lite --json'))
        first = h.run_v1(f"data saved run {made['id']} --json")
        assert first.exit_code == 2
        assert json_of(first)["confirmation"]["token"]
        # Another user does not see it; only a manager may share
        assert h.run(f"data saved show {made['id']}", "other").exit_code == 1
        shared = h.run('data saved create "shared one" "select 1" --source lite --shared', "querier")
        assert shared.exit_code == 1
        assert "data:manage" in all_text(shared)
        managed = json_of(h.run_v1('data saved create "shared one" "select 1" --source lite --shared --json', "manager"))
        assert managed["shared"] is True
        assert managed["id"] in [q["id"] for q in json_of(h.run_v1("data saved list --scope shared --json", "other"))["items"]]
        # A shared query is changed and deleted only with data:manage
        assert h.run(f"data saved delete {managed['id']}", "other").exit_code == 1
        assert h.run(f"data saved delete {managed['id']}", "manager").exit_code == 0
        assert h.run(f"data saved delete {made['id']}").exit_code == 0


# ── Terminal safety and secrets ─────────────────────────────────────


class TestOutputSafety:
    def test_safe_text_spells_out_control_sequences_and_keeps_ordinary_text(self) -> None:
        assert safe_text(f"a{ESC}[31mb\u009b2J‮x") == "a\\x1b[31mb\\x9b2J\\u202ex"
        assert safe_text("tab\there\nline") == "tab\there\nline"
        assert json_text({"v": "\u009bx "}) == '{\n  "v": "\\u009bx\\u2028"\n}'
        assert json.loads(json_text({"v": "\u009bx "})) == {"v": "\u009bx "}

    def test_a_cell_with_an_escape_sequence_never_reaches_the_output_as_one(self, h: Harness) -> None:
        table = h.run("data query lite \"select id, body from notes where owner = 'esc'\"")
        assert table.exit_code == 0
        assert ESC not in all_text(table)
        assert "\\\\x1b[31mred" in all_text(table)
        as_json = h.run_v1("data query lite \"select body from notes where owner = 'esc'\" --json")
        assert ESC not in as_json.text
        assert json_of(as_json)["rows"] == [[f"{ESC}[31mred{ESC}[0m"]]
        plain = h.run_v1("data query lite \"select body from notes where owner = 'esc'\"")
        assert ESC not in plain.text
        assert ESC not in plain.plain

    def test_an_error_never_carries_a_connection_string(self, tmp_path: Path) -> None:
        def configure(b: Any) -> None:
            b.add_plugin(data_explorer_entry)
            b.add_data_explorer_provider(BrokenProvider(), opts(name="broken"))

        result = create_cli_server(CliServerOptions(configure=configure, data_dir=str(tmp_path / "data")))
        with TestClient(result.app) as client:
            for line in ['data query broken "select 1"', 'data query broken "select 1" --json']:
                r = run_command(client, result, line, None, 2)
                assert r.exit_code == 1, line
                assert "hunter2" not in json.dumps(r.body), line


# ── Cancel and abort ────────────────────────────────────────────────


class TestCancelAndTimeouts:
    def test_data_cancel_id_stops_the_running_request_with_that_request_id(self, h: Harness) -> None:
        SLOW.arm()
        running = h.server.background(lambda: h.run('data query fake "select slow" --request-id job-1'))
        signal = SLOW.wait_started()
        assert signal.is_set() is False
        cancelled = h.run("data cancel job-1")
        assert cancelled.exit_code == 0
        result = running.result(5)
        assert result.exit_code == 1
        assert signal.is_set() is True
        # Nothing left to cancel
        assert h.run("data cancel job-1").exit_code == 1

    def test_another_user_cannot_cancel_it(self, h: Harness) -> None:
        SLOW.arm()
        running = h.server.background(lambda: h.run('data query fake "select slow" --request-id job-2'))
        signal = SLOW.wait_started()
        assert h.run("data cancel job-2", "other").exit_code == 1
        assert signal.is_set() is False
        assert h.run("data cancel job-2").exit_code == 0
        running.result(5)

    def test_the_abort_signal_of_the_command_cancels_the_running_data_request(self, h: Harness) -> None:
        data = h.result.registry.find_processor("data", ["query"])
        assert data is not None
        out = CliCollectingOutput(version=2)
        command = CliProcessCommand(
            command="data", chain_commands=["query"], raw_command='data query fake "select slow"', positionals=["fake", "select slow"], args={},
        )
        SLOW.arm()
        seen: dict[str, Any] = {}

        async def drive() -> Any:
            event = asyncio.Event()
            running = asyncio.ensure_future(data.handle_output(command, out, event))
            await until(SLOW.started.is_set)
            seen["before"] = SLOW.signal.is_set()
            event.set()
            seen["exit"] = await asyncio.wait_for(running, 5)
            seen["after"] = SLOW.signal.is_set()

        h.client.portal.call(drive)  # type: ignore[union-attr]
        assert seen == {"before": False, "exit": 1, "after": True}


class TestTheExecuteRouteCancelsOnlyWhenTheClientGoesAway:
    """The Node server aborted the signal of ``/execute`` as soon as the request body had been read, which cancelled every
    command that awaited a real database.  This server gave its commands no cancellation at all: a client that went away
    left the query running.  The route sets the command's cancellation event when the client disconnects, and not before."""

    BODY = {"command": "data", "chainCommands": ["query"], "rawCommand": 'data query fake "select slow"', "positionals": ["fake", "select slow"], "args": {}, "outputVersion": 2}

    def call(self, h: Harness, drive: Any) -> RawCall:
        call = RawCall(h.client.app, f"{V1}/execute", self.BODY, h.tokens["querier"])
        h.client.portal.call(call.run, drive)  # type: ignore[union-attr]
        return call

    def test_a_command_that_awaits_the_database_runs_to_the_end_while_the_client_waits(self, h: Harness) -> None:
        SLOW.arm()
        seen: dict[str, Any] = {}

        async def drive(call: RawCall) -> None:
            await until(SLOW.started.is_set)
            await asyncio.sleep(0.2)
            seen["aborted_while_waiting"] = SLOW.signal.is_set()
            call.dropped.set()
            await until(SLOW.signal.is_set)
            seen["aborted_after_disconnect"] = SLOW.signal.is_set()

        self.call(h, drive)
        assert seen == {"aborted_while_waiting": False, "aborted_after_disconnect": True}

    def test_a_command_that_answers_is_not_cancelled(self, h: Harness) -> None:
        r = h.run('data query fake "select 1"')
        assert r.exit_code == 0
        assert tables_of(r)[0]["rows"] == [[1]]


# ── Unknown options are an error (meeting point M6) ─────────────────


class TestUnknownOptions:
    LINES = [
        "data sources --bogus", "data schema lite --bogus", "data objects lite --bogus", "data describe lite notes --bogus", "data count lite notes --bogus",
        "data browse lite notes --bogus", 'data query lite "select 1" --bogus', 'data explain lite "select 1" --bogus', "data cancel abc --bogus",
        "data export lite --object notes --bogus", "data relations lite --bogus", "data access lite --bogus", "data saved list --bogus", "data saved show q1 --bogus",
        'data saved create nm "select 1" --source lite --bogus', 'data saved update q1 --name x --bogus', "data saved delete q1 --bogus", "data saved run q1 --bogus",
    ]

    def test_every_sub_command_refuses_an_option_it_does_not_declare_with_exit_code_2_and_runs_nothing(self, h: Harness) -> None:
        for line in self.LINES:
            r = h.run(line)
            assert r.exit_code == 2, (line, r.exit_code, r.text)
            assert "unknown option --bogus" in r.text, (line, r.text)
        for group in ("data --bogus", "data saved --bogus"):
            assert h.run(group).exit_code == 2 and "unknown option --bogus" in h.run(group).text
        assert h.run("data saved").exit_code == 0 and h.run("data").exit_code == 0
        assert h.run('data query lite --query "select 1 as n"').exit_code == 0
        as_json = json_of(h.run('data query lite "select 1" --bogus --json'))
        assert as_json == {"error": "unknown option --bogus", "errorCode": "usage"}
        assert h.run("data saved list --scope mine --json").text.count('"name": "nm"') == 0

    def test_a_typo_of_a_known_option_is_the_error_and_the_exact_name_works(self, h: Harness) -> None:
        wrong = h.run('data query lite "select id from notes order by id" --max-row 2')
        assert wrong.exit_code == 2 and "unknown option --max-row" in wrong.text and "Usage: data query" in wrong.text
        right = h.run('data query lite "select id from notes order by id" --max-rows 2')
        assert right.exit_code == 0, right.text
        assert h.run('data query lite "select 1 as n" --maxRows=2 --request-id r1 --param x=1').exit_code != 2
        several = h.run("data schema lite --foo --bar=1 --foo")
        assert several.exit_code == 2 and "unknown option --foo, --bar" in several.text

    def test_a_double_dash_ends_the_options_and_a_value_that_looks_like_an_option_is_a_value(self, h: Harness) -> None:
        assert "unknown option --before" in h.run("data schema lite --before -- --after").text
        after = h.run("data schema lite -- --not-an-option")
        assert "unknown option" not in after.text
        inline = h.run('data query lite "select 1 as n" --request-id=--not-a-flag')
        assert "unknown option" not in inline.text

    def test_a_structured_caller_without_a_raw_line_is_held_to_the_same_rule(self, h: Harness) -> None:
        from qodalis_cli_data_explorer.data_command import unknown_options

        assert unknown_options(CliProcessCommand(command="query", raw_command="", args={"max-rows": "2", "bogus": True}), {"max-rows"}) == ["--bogus"]


# ── The options of the data command, the same on the three servers ───

DECLARED_OPTIONS = {
    "sources": "json",
    "sources add": "connection,description,json,max-rows,read-only,read-write,timeout,type",
    "sources list": "json,page,q,size",
    "sources rm": "json",
    "sources set": "connection,description,json,max-rows,read-only,read-write,timeout,type",
    "sources types": "json",
    "schema": "json",
    "objects": "cursor,json,kind,namespace,page,search(q),size",
    "describe": "json",
    "count": "json",
    "browse": "cursor,desc,fields,json,page,request-id,size,sort",
    "query": "confirm,json,max-rows,param,query,request-id,statement",
    "explain": "json,param,query,request-id",
    "cancel": "json",
    "export": "format,json,max-rows,object,param,query,request-id",
    "relations": "json,limit,namespace,search(q)",
    "access": "json,page,refresh,search(q),size",
    "saved list": "json,page,scope,search(q),size,source",
    "saved show": "json",
    "saved create": "description,json,language,param,query,shared,source",
    "saved update": "clear-source,description,expected-version(version),json,language,name,param,query,shared,source",
    "saved delete": "json",
    "saved run": "confirm,json,max-rows,name,param,request-id,source,statement",
}


def _non_table_outputs(r: CommandResult) -> list[str]:
    return [o["type"] for o in r.body["outputs"]]


class TestOptionParityWithTheOtherServers:
    def test_the_declared_options_of_the_18_sub_commands_are_the_same_list_on_every_server(self, h: Harness) -> None:
        commands = h.client.get(f"{V1}/commands", headers={"Authorization": f"Bearer {h.tokens['querier']}"}).json()
        data = next(c for c in commands if c["command"] == "data")

        def options(p: dict[str, Any]) -> str:
            return ",".join(sorted(f"{x['name']}({'|'.join(sorted(x['aliases']))})" if x.get("aliases") else x["name"] for x in p.get("parameters") or []))

        declared: dict[str, str] = {}
        for p in data["processors"]:
            if p.get("processors"):
                for s in p["processors"]:
                    declared[f"{p['command']} {s['command']}"] = options(s)
            # ``data sources`` lists the usable sources itself and also holds the administration sub-commands (data:admin)
            if not p.get("processors") or p["command"] == "sources":
                declared[p["command"]] = options(p)
        assert declared == DECLARED_OPTIONS

    def test_the_group_commands_refuse_an_unknown_option_and_know_only_json(self, h: Harness) -> None:
        for group, usage in (("data", "Usage: data <sub-command>"), ("data saved", "Usage: data saved <sub-command>")):
            r = h.run(f"{group} --bogus")
            assert r.exit_code == 2 and "unknown option --bogus" in r.plain and usage in r.plain
            assert h.run(f"{group} --json").exit_code == 0 and h.run(group).exit_code == 0
            for other in ("--yes", "--query x", "--max-rows 2", "-z"):
                assert h.run(f"{group} {other}").exit_code == 2, (group, other)
            assert json_of(h.run(f"{group} --bogus --json")) == {"error": "unknown option --bogus", "errorCode": "usage"}
        assert "unknown option --aa, --bb" in h.run("data --aa --bb").plain

    def test_query_is_read_declared_and_not_refused(self, h: Harness) -> None:
        assert tables_of(h.run('data query lite --query "select 1 as n"'))[0]["rows"] == [[1]]
        assert h.run('data explain lite --query "select 1 as n"').exit_code == 0
        exported = h.run('data export lite --query "select id from notes order by id" --format csv')
        assert exported.exit_code == 0 and "id" in exported.plain
        created = h.run('data saved create q-opt --query "select 2 as n" --source lite')
        assert created.exit_code == 0 and "unknown option" not in created.plain
        twice = h.run('data query lite "select 1" --query "select 2"')
        assert twice.exit_code == 2 and "Give the text as arguments or with --query, not both." in twice.plain
        bare = h.run("data query lite --query")
        assert bare.exit_code == 2 and "--query needs a value." in bare.plain
        for line in ("data sources --query x", "data schema lite --query x", "data count lite notes --query x"):
            r = h.run(line)
            assert r.exit_code == 2 and "unknown option --query" in r.plain, line

    def test_an_unknown_option_is_printed_the_way_it_was_typed(self, h: Harness) -> None:
        assert "unknown option -z" in h.run("data sources -z").plain
        assert "unknown option --zz" in h.run("data sources --zz").plain
        assert "unknown option --zz, -z" in h.run("data sources --zz -z --zz").plain
        assert json_of(h.run("data sources -z --json")) == {"error": "unknown option -z", "errorCode": "usage"}
        assert "unknown option --Bad-Name" in h.run("data sources --Bad-Name").plain
        assert "unknown option -q" in h.run("data sources -q note").plain

    def test_names_are_compared_without_case_and_dashes_and_read_the_same_way(self, h: Harness) -> None:
        for spelling in ("--max-rows", "--maxRows", "--MAX-ROWS", "--maxrows", "--Max-Rows"):
            r = h.run(f'data query lite "select id from notes order by id" {spelling} 1')
            assert r.exit_code == 0, (spelling, r.plain)
            assert len(tables_of(r)[0]["rows"]) == 1, spelling
        assert "unknown option --max_rows" in h.run('data query lite "select id from notes" --max_rows 1').plain
        assert h.run('data query lite "select 1" --requestId r1').exit_code == 0
        desc = h.run("data browse lite notes --sort id --Desc")
        assert 4 in tables_of(desc)[0]["rows"][0] or 3 in tables_of(desc)[0]["rows"][0]
        assert len(tables_of(h.run("data objects lite --SEARCH nothing-like-it"))[0]["rows"]) == 0

    def test_param_and_value_are_options_only_where_they_are_declared(self, h: Harness) -> None:
        for line in ("data sources", "data schema lite", "data objects lite", "data describe lite notes", "data count lite notes", "data browse lite notes", "data cancel x",
                     "data relations lite", "data access lite", "data saved list", "data saved show x", "data saved delete x"):
            r = h.run(f"{line} --param a=1")
            assert r.exit_code == 2 and "unknown option --param" in r.plain, line
        assert h.run('data query lite "select :a as a" --param a=1').exit_code == 0
        assert "unknown option --value" in h.run("data sources --value x").plain
        assert "unknown option --value" in h.run('data query lite "select 1" --value x').plain
        assert h.run('data query lite "select 1"').exit_code == 0

    def test_yes_is_answered_before_an_unknown_option_and_a_mistyped_confirm_runs_and_lists_nothing(self, h: Harness) -> None:
        for line in ('data query lite "select 1" --yes --bogus', 'data query lite "select 1" --bogus --yes', 'data query lite "select 1" -y --bogus', 'data query lite "select 1" --Yes --bogus'):
            r = h.run(line)
            assert r.exit_code == 2 and "--yes does not exist on the server" in r.plain and "unknown option" not in r.plain, line
        for line in ('data query lite "delete from notes where id = 1" --confirmm abc', 'data query lite "delete from notes where id = 1" --Confirm=abc --bogus',
                     'data query lite "delete from notes where id = 1" --confirmm abc --json'):
            r = h.run(line)
            assert r.exit_code == 2 and "unknown option" in r.plain + r.text, line
            assert not any(word in r.plain + r.text for word in ("Token", "confirmation", "Statement")), line
            assert not any(t in ("table", "key-value") for t in _non_table_outputs(r)), line
        assert len(tables_of(h.run('data query lite "select id from notes where id = 1"'))[0]["rows"]) == 1

    def test_words_after_a_double_dash_are_not_options_even_for_a_client_that_parsed_them(self, h: Harness) -> None:
        r = h.run("data schema lite --before -- --after")
        assert "unknown option --before" in r.plain and "--after" not in r.plain
        assert "unknown option" not in h.run("data schema lite -- --not-an-option").plain
