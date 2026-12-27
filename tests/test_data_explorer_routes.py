"""The data explorer workbench routes (objects, describe, browse, count, execute, explain, cancel, export) and MCP
tools, over ``create_cli_server`` with the users plugin: a fake provider that implements every optional method and the
real SQLite provider on a temp file (spec: web-cli docs/superpowers/specs/2026-12-26-data-explorer-workbench-design.md).
A port of the Node reference's data-explorer-routes tests."""

from __future__ import annotations

import asyncio
import json
import re
import sqlite3
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Callable, Iterator
from urllib.parse import quote

import pytest
from fastapi.testclient import TestClient

from .data_explorer_fakes import opts as base_opts

from qodalis_cli import CliServerOptions, create_cli_server
from qodalis_cli_data_explorer.data_explorer_export import DataExplorerExportWriter
from qodalis_cli_data_explorer_sql import SqlDataExplorerProvider
from qodalis_cli_server_abstractions import (
    DataExplorerBrowseResult,
    DataExplorerField,
    DataExplorerIndex,
    DataExplorerObject,
    DataExplorerObjectDetails,
    DataExplorerObjectsPage,
    DataExplorerPlan,
    DataExplorerPlanNode,
    DataExplorerProperty,
    DataExplorerRateLimit,
    DataExplorerResult,
    DataExplorerSchemaColumn,
    DataExplorerSchemaResult,
    DataExplorerSchemaTable,
    IDataExplorerProvider,
)
from qodalis_cli_server_abstractions import DataExplorerLanguage as L
from qodalis_cli_users import CliUsersBuilder

V1 = "/api/v1/qcli"
DE = "/api/qcli/data-explorer"
MCP = "/api/qcli/mcp"
ROOT_PASS = "rootpass1"


def opts(**extra: Any) -> Any:
    values: dict[str, Any] = {"name": "full"}
    values.update(extra)
    return base_opts(**values)


def ok(columns: list[str], rows: list[list[Any]]) -> DataExplorerResult:
    return DataExplorerResult(
        success=True, source="full", language=L.SQL, default_output_format="table", execution_time=1,
        columns=columns, rows=rows, row_count=len(rows), truncated=False, error=None,
    )


# ── The fake provider ───────────────────────────────────────────────

LOG: list[dict[str, Any]] = []


def ops(op: str) -> list[dict[str, Any]]:
    return [entry for entry in LOG if entry["op"] == op]


class Slow:
    """Armed by a test before it starts a slow request: tells the test when the provider started and hands it the
    signal the provider was given."""

    def __init__(self) -> None:
        self.started = threading.Event()
        self.signal: Any = None

    def arm(self) -> None:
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

OBJECTS = [
    DataExplorerObject(name="users", label="users", type="table"),
    DataExplorerObject(name="order items", label="order items", type="table"),
    DataExplorerObject(name="audit", label="audit", type="table"),
]
OBJECTS_WIRE = [{"name": o.name, "label": o.label, "type": o.type} for o in OBJECTS]

FIXTURE_COLUMNS = ["id", "id", "name", "note", "empty", "data"]
FIXTURE_ROWS: list[list[Any]] = [
    [1, 10, "a,b", 'say "hi"\nbye', None, {"a": 1, "b": [2]}],
    [2, 20, "=1+1", "@x", None, [1, 2]],
    [3, 30, "plain", "-12.5", None, bytes([1, 2, 3])],
]


class FakeProvider(IDataExplorerProvider):
    capabilities = {"browse": "page", "browse_sort": True, "cancel": "database"}

    async def execute_async(self, ctx: Any) -> DataExplorerResult:
        LOG.append({"op": "execute", "query": ctx.query})
        if "slow" in ctx.query:
            await SLOW.wait(ctx.signal)
        if "boom" in ctx.query:
            raise RuntimeError("boom")
        return ok(["n"], [[1]])

    async def get_schema_async(self, options: Any) -> DataExplorerSchemaResult:
        return DataExplorerSchemaResult(source="full", tables=[
            DataExplorerSchemaTable(o.name, o.type, [DataExplorerSchemaColumn("id", "int", False, True)]) for o in OBJECTS
        ])

    async def list_objects_async(self, request: Any, context: Any) -> DataExplorerObjectsPage:
        LOG.append({"op": "list", "q": request.q, "page": request.page, "size": request.size})
        q = (request.q or "").lower()
        every = [o for o in OBJECTS if q in o.name.lower()]
        size = request.size or 50
        page = request.page or 1
        return DataExplorerObjectsPage(source="", items=every[(page - 1) * size: page * size], total=len(every))

    async def describe_object_async(self, obj: Any, context: Any) -> DataExplorerObjectDetails:
        LOG.append({"op": "describe", "object": obj.name})
        return DataExplorerObjectDetails(
            source="", object=obj,
            fields=[DataExplorerField("id", "int", key="primary", nullable=False), DataExplorerField("email", "text")],
            indexes=[DataExplorerIndex("pk", ["id"], True, True)],
            references=[],
            properties=[DataExplorerProperty("engine", "fake")],
        )

    async def browse_object_async(self, obj: Any, request: Any, fields: Any, ctx: Any) -> DataExplorerBrowseResult:
        LOG.append({"op": "browse", "object": obj.name, "request": request, "max_rows": ctx.max_rows})
        return DataExplorerBrowseResult(
            columns=["id", "email"], rows=[[1, "a@x.test"], [2, "b@x.test"]], row_count=2, truncated=False, execution_time=1,
            page=request.page or 1, size=request.size or 50, total=2,
        )

    async def count_object_async(self, obj: Any, context: Any) -> tuple[int, bool]:
        LOG.append({"op": "count", "object": obj.name})
        return 2, False

    async def explain_async(self, ctx: Any) -> DataExplorerPlan:
        LOG.append({"op": "explain", "query": ctx.query})
        if "slow" in ctx.query:
            await SLOW.wait(ctx.signal)
        return DataExplorerPlan(source="", format="tree", plan=DataExplorerPlanNode(label="Seq Scan", detail="on users", children=[]), raw={"node": "Seq Scan"})

    async def export_rows_async(self, ctx: Any, on_rows: Any) -> None:
        LOG.append({"op": "export", "query": ctx.query})
        q = ctx.query
        if "slow" in q:
            await SLOW.wait(ctx.signal)
        if "earlyfail" in q:
            raise RuntimeError("no cursor")
        if "empty" in q:
            return
        if "latefail" in q:
            await on_rows(["n"], [[1]])
            raise RuntimeError("disk on fire")
        if "fixture" in q:
            await on_rows(FIXTURE_COLUMNS, [FIXTURE_ROWS[0]])
            await on_rows(FIXTURE_COLUMNS, FIXTURE_ROWS[1:])
            return
        if "many" in q or "watched" in q:
            if "watched" in q:
                SLOW.signal = ctx.signal
            for start in range(1, 11, 4):
                await on_rows(["n"], [[start + i] for i in range(min(4, 11 - start))])
                LOG.append({"op": "chunk-done", "start": start})
            return
        await on_rows(["n"], [[1], [2]])


# ── The server ──────────────────────────────────────────────────────


class Server:
    def __init__(self, client: TestClient, tokens: dict[str, str]) -> None:
        self.client = client
        self.tokens = tokens
        self.rpc_id = 1

    def auth(self, who: str) -> dict[str, str]:
        return {"Authorization": f"Bearer {self.tokens[who]}"}

    def get(self, url: str, who: str = "querier") -> Any:
        return self.client.get(DE + url, headers=self.auth(who))

    def post(self, url: str, body: Any, who: str = "querier") -> Any:
        return self.client.post(DE + url, headers=self.auth(who), json=body)

    def download(self, body: Any, who: str = "exporter") -> Any:
        return self.client.post(DE + "/export", headers=self.auth(who), json=body)

    def background(self, call: Callable[[], Any]) -> Any:
        """Starts a request in another thread (the app runs it on its own loop, next to the test's other requests)."""
        pool = ThreadPoolExecutor(max_workers=1)
        future = pool.submit(call)
        pool.shutdown(wait=False)
        return future

    def raw(self, url: str, body: Any, who: str, drive: Callable[["RawCall"], Any]) -> "RawCall":
        """Calls the app over ASGI with a connection the test controls (it can drop it, or stop reading the answer)."""
        call = RawCall(self.client.app, DE + url, body, self.tokens[who])
        self.client.portal.call(call.run, drive)  # type: ignore[union-attr]
        return call

    def rpc(self, method: str, params: Any, who: str = "querier") -> Any:
        self.rpc_id += 1
        return self.client.post(
            MCP, headers={**self.auth(who), "Accept": "application/json, text/event-stream"},
            json={"jsonrpc": "2.0", "id": self.rpc_id, "method": method, "params": params},
        )

    def tool(self, name: str, args: dict[str, Any], who: str = "querier") -> Any:
        res = self.rpc("tools/call", {"name": name, "arguments": args}, who)
        assert res.status_code == 200, res.text
        return res.json()


class RawCall:
    """One request sent to the ASGI app by hand: the test decides when the client disconnects and when it reads."""

    def __init__(self, app: Any, path: str, body: Any, token: str) -> None:
        self.app = app
        self.payload = json.dumps(body).encode("utf-8")
        self.scope = {
            "type": "http", "asgi": {"version": "3.0", "spec_version": "2.3"}, "http_version": "1.1", "method": "POST",
            "scheme": "http", "path": path, "raw_path": path.encode("ascii"), "query_string": b"", "root_path": "",
            "headers": [
                (b"host", b"testserver"), (b"content-type", b"application/json"),
                (b"content-length", str(len(self.payload)).encode("ascii")), (b"authorization", f"Bearer {token}".encode("ascii")),
            ],
            "client": ("testclient", 50000), "server": ("testserver", 80), "state": {},
        }
        self.messages: list[dict[str, Any]] = []
        self.error: BaseException | None = None
        self.dropped: asyncio.Event
        self.reading: asyncio.Event
        self.task: "asyncio.Task[None]"

    @property
    def status(self) -> int:
        return next((m["status"] for m in self.messages if m["type"] == "http.response.start"), 0)

    @property
    def received(self) -> str:
        return b"".join(m.get("body", b"") for m in self.messages if m["type"] == "http.response.body").decode("utf-8")

    @property
    def complete(self) -> bool:
        """Whether the answer ended as HTTP ends one (a last body message)."""
        bodies = [m for m in self.messages if m["type"] == "http.response.body"]
        return self.error is None and bool(bodies) and not bodies[-1].get("more_body", False)

    async def run(self, drive: Callable[["RawCall"], Any]) -> None:
        self.dropped = asyncio.Event()
        self.reading = asyncio.Event()
        self.reading.set()
        sent_body = False

        async def receive() -> dict[str, Any]:
            nonlocal sent_body
            if not sent_body:
                sent_body = True
                return {"type": "http.request", "body": self.payload, "more_body": False}
            await self.dropped.wait()
            return {"type": "http.disconnect"}

        async def send(message: dict[str, Any]) -> None:
            if message["type"] == "http.response.body":
                await self.reading.wait()
            self.messages.append(message)

        async def call() -> None:
            try:
                await self.app(self.scope, receive, send)
            except BaseException as err:  # noqa: BLE001 - what a server would turn into a dropped connection
                self.error = err

        self.task = asyncio.get_running_loop().create_task(call())
        try:
            await drive(self)
            await asyncio.wait_for(asyncio.shield(self.task), 5)
        finally:
            if not self.task.done():
                self.task.cancel()


async def until(condition: Callable[[], bool], seconds: float = 5) -> None:
    deadline = time.monotonic() + seconds
    while not condition():
        assert time.monotonic() < deadline, "timed out waiting"
        await asyncio.sleep(0.005)


@pytest.fixture(scope="module")
def server(tmp_path_factory: pytest.TempPathFactory) -> Iterator[Server]:
    directory = tmp_path_factory.mktemp("qcli-dx-routes")
    file = str(directory / "data.db")
    db = sqlite3.connect(file)
    db.executescript(
        """CREATE TABLE users (id INTEGER PRIMARY KEY, name TEXT, note TEXT);
        CREATE TABLE "order items" (id INTEGER PRIMARY KEY, sku TEXT);
        INSERT INTO users (name, note) VALUES ('ann', 'a,b'), ('bob', '=2+2'), ('cyd', NULL);"""
    )
    db.commit()
    db.close()
    lite = SqlDataExplorerProvider(file)

    def configure(b: Any) -> None:
        b.add_data_explorer_provider(FakeProvider(), opts(name="full", export_permissions=["data:export"]))
        b.add_data_explorer_provider(FakeProvider(), opts(name="capped", export_max_rows=5))
        b.add_data_explorer_provider(FakeProvider(), opts(name="we ird;x"))
        b.add_data_explorer_provider(FakeProvider(), opts(name="restricted", allowed_objects=["users"]))
        b.add_data_explorer_provider(FakeProvider(), opts(name="billing", required_permissions=["data:billing"]))
        b.add_data_explorer_provider(FakeProvider(), opts(name="limited", rate_limit=DataExplorerRateLimit(max_queries=2, window_seconds=60)))
        b.add_data_explorer_provider(lite, opts(name="lite", description="SQLite"))

    result = create_cli_server(CliServerOptions(configure=configure, mcp=True, data_dir=str(directory / "data")))
    result.mount_plugin(CliUsersBuilder().set_default_admin_password(ROOT_PASS).set_rate_limit(10_000).set_protect_server(True).build())
    with TestClient(result.app) as client:
        def login(name: str, password: str) -> str:
            res = client.post(V1 + "/sessions", json={"username": name, "password": password})
            assert res.status_code == 201, res.text
            return str(res.json()["token"])

        root = {"Authorization": f"Bearer {login('root', ROOT_PASS)}"}
        # commands:execute lets a caller reach the MCP endpoint at all
        for group, permissions in (
            ("queriers", ["data:query", "commands:execute"]),
            ("exporters", ["data:query", "data:export", "commands:execute"]),
            ("billers", ["data:query", "data:billing", "data:export", "commands:execute"]),
            ("nodata", ["data:billing", "commands:execute"]),
        ):
            assert client.post(V1 + "/groups", headers=root, json={"name": group, "permissions": permissions}).status_code == 201
        tokens: dict[str, str] = {}
        for name, group in (("querier", "queriers"), ("bob", "queriers"), ("exporter", "exporters"), ("biller", "billers"), ("nodata", "nodata")):
            res = client.post(V1 + "/users", headers=root, json={"name": name, "email": f"{name}@x.io", "password": f"{name}-pass1", "groups": [group]})
            assert res.status_code == 201, res.text
            tokens[name] = login(name, f"{name}-pass1")
        yield Server(client, tokens)
    lite.dispose()


def js(value: Any) -> str:
    """``JSON.stringify`` of a value."""
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


FIXTURE_CSV = (
    "﻿id,id,name,note,empty,data\r\n"
    '1,10,"a,b","say ""hi""\nbye",,"{""a"":1,""b"":[2]}"\r\n'
    "2,20,'=1+1,'@x,,\"[1,2]\"\r\n"
    "3,30,plain,-12.5,,AQID\r\n"
)
FIXTURE_OBJECTS = [
    {"id": 1, "id_2": 10, "name": "a,b", "note": 'say "hi"\nbye', "empty": None, "data": {"a": 1, "b": [2]}},
    {"id": 2, "id_2": 20, "name": "=1+1", "note": "@x", "empty": None, "data": [1, 2]},
    {"id": 3, "id_2": 30, "name": "plain", "note": "-12.5", "empty": None, "data": {"$binary": "AQID", "size": 3}},
]


def includes(actual: Any, expected: Any) -> bool:
    """Whether ``actual`` holds everything ``expected`` does (the ``toMatchObject`` of the Node tests)."""
    if isinstance(expected, dict):
        return isinstance(actual, dict) and all(k in actual and includes(actual[k], v) for k, v in expected.items())
    if isinstance(expected, list):
        return isinstance(actual, list) and len(actual) == len(expected) and all(includes(a, e) for a, e in zip(actual, expected))
    return bool(actual == expected)


def source_named(res: Any, name: str) -> dict[str, Any]:
    return next(s for s in res.json() if s["name"] == name)


# ── /sources and /schema ────────────────────────────────────────────


class TestSourcesAndSchema:
    def test_lists_kind_terms_capabilities_and_the_row_limit_of_each_source(self, server: Server) -> None:
        res = server.get("/sources")
        assert res.status_code == 200
        full = source_named(res, "full")
        assert includes(full, {
            "kind": "relational",
            "terms": {"object": "table", "field": "column"},
            "maxRows": 1000,
            "readOnly": True,
            "capabilities": {
                "objects": True, "describe": True, "browse": "page", "browseSort": True, "count": True, "explain": True,
                "cancel": "database", "export": False, "savedQueries": False,
            },
        })
        lite = source_named(server.get("/sources"), "lite")
        # Python stops a running SQLite statement on the database (``interrupt``), so its cancel is "database"; the Node
        # provider cannot interrupt better-sqlite3 and says "request"
        assert includes(lite["capabilities"], {
            "objects": True, "describe": True, "browse": "page", "browseSort": True, "count": True, "explain": True,
            "multipleResults": True, "parameters": True, "cancel": "database",
        })
        exporter = source_named(server.get("/sources", "exporter"), "full")
        assert exporter["capabilities"]["export"] is True

    def test_keeps_schema_as_it_was_with_its_paging(self, server: Server) -> None:
        every = server.get("/schema?source=lite")
        assert every.status_code == 200
        assert [t["name"] for t in every.json()["tables"]] == ["order items", "users"]
        paged = server.get("/schema?source=lite&page=1&size=1")
        assert paged.status_code == 200 and paged.json()["total"] == 2 and len(paged.json()["items"]) == 1
        # the paged answer names its source, as Node's does
        assert paged.json()["source"] == "lite"
        assert server.get("/schema?source=zzz").status_code == 404
        assert server.get("/schema").status_code == 400


# ── Permissions ─────────────────────────────────────────────────────


class TestPermissions:
    def call(self, server: Server, method: str, url: str, body: Any, who: str) -> Any:
        return server.get(url, who) if method == "get" else server.post(url, body, who)

    def test_a_caller_without_data_query_gets_403_from_every_route(self, server: Server) -> None:
        every_route: list[tuple[str, str, Any]] = [
            ("get", "/sources", None),
            ("get", "/schema?source=full", None),
            ("get", "/objects?source=full", None),
            ("get", "/objects/describe?source=full&object=users", None),
            ("post", "/objects/browse", {"source": "full", "object": "users"}),
            ("post", "/objects/count", {"source": "full", "object": "users"}),
            ("post", "/execute", {"source": "full", "query": "SELECT 1"}),
            ("post", "/explain", {"source": "full", "query": "SELECT 1"}),
            ("post", "/cancel", {"requestId": "x"}),
            ("post", "/export", {"source": "full", "query": "SELECT 1", "format": "csv"}),
        ]
        for method, url, body in every_route:
            assert self.call(server, method, url, body, "nodata").status_code == 403, f"{method} {url}"

    def test_a_caller_without_the_sources_required_permissions_gets_403_from_every_operation(self, server: Server) -> None:
        calls: list[tuple[str, str, Any]] = [
            ("get", "/objects?source=billing", None),
            ("get", "/objects/describe?source=billing&object=users", None),
            ("post", "/objects/browse", {"source": "billing", "object": "users"}),
            ("post", "/objects/count", {"source": "billing", "object": "users"}),
            ("post", "/execute", {"source": "billing", "query": "SELECT 1"}),
            ("post", "/explain", {"source": "billing", "query": "SELECT 1"}),
            ("post", "/export", {"source": "billing", "query": "SELECT 1", "format": "csv"}),
        ]
        for method, url, body in calls:
            res = self.call(server, method, url, body, "querier")
            assert res.status_code == 403, f"{method} {url}"
            assert "data:billing" in res.json()["error"]
        assert server.get("/objects?source=billing", "biller").status_code == 200

    def test_answers_429_over_the_rate_limit_counting_every_operation_but_the_listing(self, server: Server) -> None:
        def browse() -> Any:
            return server.post("/objects/browse", {"source": "limited", "object": "users"})

        assert browse().status_code == 200
        assert server.get("/objects?source=limited").status_code == 200
        assert server.post("/objects/count", {"source": "limited", "object": "users"}).status_code == 200
        limited = browse()
        assert limited.status_code == 429
        assert "Too many queries" in limited.json()["error"]
        assert server.post("/execute", {"source": "limited", "query": "SELECT 1"}).status_code == 429
        assert server.get("/objects?source=limited").status_code == 200
        assert server.get("/objects/describe?source=limited&object=users").status_code == 429


# ── Objects ─────────────────────────────────────────────────────────


class TestGetObjects:
    def test_answers_a_page_of_the_listed_objects(self, server: Server) -> None:
        res = server.get("/objects?source=full&size=2&page=1")
        assert res.status_code == 200
        assert res.json() == {"source": "full", "items": [OBJECTS_WIRE[0], OBJECTS_WIRE[1]], "total": 3}
        filtered = server.get("/objects?source=full&q=ORDER").json()
        assert [o["name"] for o in filtered["items"]] == ["order items"]

    def test_lists_the_objects_of_a_source_that_has_only_a_schema(self, server: Server) -> None:
        res = server.get("/objects?source=lite")
        assert res.status_code == 200
        assert [o["name"] for o in res.json()["items"]] == ["order items", "users"]
        assert res.json()["total"] == 2

    def test_validates_its_input_with_400(self, server: Server) -> None:
        for url in (
            "/objects",
            "/objects?source=",
            "/objects?source=full&size=0",
            "/objects?source=full&size=101",
            "/objects?source=full&page=0",
            "/objects?source=full&page=abc",
            f"/objects?source=full&cursor={'c' * 513}",
            "/objects?source=a&source=b",
        ):
            res = server.get(url)
            assert res.status_code == 400, url
            assert isinstance(res.json()["error"], str)
        assert server.get("/objects?source=full&size=100").status_code == 200
        assert server.get(f"/objects?source=full&cursor={'c' * 512}").status_code == 200

    def test_answers_404_for_an_unknown_source(self, server: Server) -> None:
        res = server.get("/objects?source=zzz")
        assert res.status_code == 404
        assert res.json()["errorCode"] == "unknown_source"

    def test_hides_what_allowed_objects_does_not_allow(self, server: Server) -> None:
        res = server.get("/objects?source=restricted")
        assert res.status_code == 200
        assert [o["name"] for o in res.json()["items"]] == ["users"]


class TestDescribe:
    def test_describes_a_listed_object_with_a_sample(self, server: Server) -> None:
        res = server.get("/objects/describe?source=full&object=users")
        assert res.status_code == 200
        body = res.json()
        assert includes(body, {
            "source": "full",
            "object": {"name": "users"},
            "fields": [{"name": "id", "key": "primary"}, {"name": "email"}],
            "indexes": [{"name": "pk", "primary": True}],
            "properties": [{"name": "engine", "value": "fake"}],
        })
        assert "sample" in body
        assert "success" not in body
        lite = server.get("/objects/describe?source=lite&object=users")
        assert lite.status_code == 200
        assert [f["name"] for f in lite.json()["fields"]] == ["id", "name", "note"]

    def test_answers_400_without_its_fields_404_for_an_unknown_object_404_for_an_unknown_source(self, server: Server) -> None:
        assert server.get("/objects/describe?source=full").status_code == 400
        assert server.get("/objects/describe?object=users").status_code == 400
        unknown = server.get("/objects/describe?source=full&object=nope")
        assert unknown.status_code == 404
        assert unknown.json()["errorCode"] == "unknown_object"
        assert server.get("/objects/describe?source=zzz&object=users").status_code == 404


HOSTILE = ['x"; DROP TABLE y; --', "a b", "users'--", "users; DROP TABLE users", "../etc/passwd"]


class TestObjectNamesAreNeverSplicedIntoAnything:
    def test_answers_404_for_a_name_the_list_does_not_hold_and_the_provider_never_sees_it_as_an_object(self, server: Server) -> None:
        LOG.clear()
        for name in HOSTILE:
            assert server.get(f"/objects/describe?source=full&object={quote(name, safe='')}").status_code == 404, name
            assert server.post("/objects/browse", {"source": "full", "object": name}).status_code == 404, name
            assert server.post("/objects/count", {"source": "full", "object": name}).status_code == 404, name
            assert server.download({"source": "full", "object": name, "format": "csv"}).status_code == 404, name
        assert [e for e in LOG if e["op"] in ("describe", "browse", "count", "execute", "export")] == []

    def test_does_the_same_on_the_real_sqlite_source_and_the_tables_survive(self, server: Server) -> None:
        for name in HOSTILE:
            assert server.get(f"/objects/describe?source=lite&object={quote(name, safe='')}").status_code == 404, name
            # The name is not one the source lists: refused before the provider sees it
            assert server.post("/objects/browse", {"source": "lite", "object": name}).json()["errorCode"] == "unknown_object", name
            assert server.post("/objects/count", {"source": "lite", "object": name}).json()["errorCode"] == "unknown_object", name
            assert "unknown_object" in server.download({"source": "lite", "object": name, "format": "csv"}).text
        res = server.post("/execute", {"source": "lite", "query": "SELECT count(*) AS n FROM users"})
        assert res.status_code == 200
        assert res.json()["rows"] == [[3]]

    def test_allowed_objects_hides_an_object_404_for_describe_browse_and_count_and_the_provider_is_not_asked(self, server: Server) -> None:
        LOG.clear()
        assert server.get("/objects/describe?source=restricted&object=audit").status_code == 404
        assert server.post("/objects/browse", {"source": "restricted", "object": "audit"}).status_code == 404
        assert server.post("/objects/count", {"source": "restricted", "object": "audit"}).status_code == 404
        assert [e for e in LOG if e["op"] in ("describe", "browse", "count")] == []
        assert server.get("/objects/describe?source=restricted&object=users").status_code == 200


# ── Browse and count ────────────────────────────────────────────────


class TestBrowseAndCount:
    def test_browse_answers_a_page_with_success_source_and_error_null(self, server: Server) -> None:
        LOG.clear()
        res = server.post("/objects/browse", {"source": "full", "object": "users", "page": 2, "size": 25, "sort": {"field": "email", "descending": True}})
        assert res.status_code == 200
        body = res.json()
        assert includes(body, {
            "success": True, "source": "full", "error": None, "columns": ["id", "email"], "rows": [[1, "a@x.test"], [2, "b@x.test"]],
            "rowCount": 2, "page": 2, "size": 25, "total": 2,
        })
        assert "error" in body and "executionTime" in body and "truncated" in body
        call = ops("browse")[0]
        assert call["object"] == "users" and call["max_rows"] == 1000
        assert (call["request"].page, call["request"].size, call["request"].sort) == (2, 25, {"field": "email", "descending": True})

    def test_browse_validates_its_input_with_400(self, server: Server) -> None:
        bad: list[dict[str, Any]] = [
            {"object": "users"},
            {"source": "full"},
            {"source": "full", "object": 5},
            {"source": "full", "object": "users", "size": 201},
            {"source": "full", "object": "users", "size": 0},
            {"source": "full", "object": "users", "page": 0},
            {"source": "full", "object": "users", "page": "x"},
            {"source": "full", "object": "users", "cursor": "c" * 513},
            {"source": "full", "object": "users", "sort": "email"},
            {"source": "full", "object": "users", "sort": {"descending": True}},
            {"source": "full", "object": "users", "sort": {"field": "email", "descending": "yes"}},
            {"source": "full", "object": "users", "requestId": 7},
        ]
        for body in bad:
            res = server.post("/objects/browse", body)
            assert res.status_code == 400, json.dumps(body)
            assert set(res.json()) == {"error", "errorCode"}
        assert server.post("/objects/browse", [1]).status_code == 400
        assert server.post("/objects/browse", {"source": "full", "object": "users", "size": 200}).status_code == 200

    def test_browse_refuses_a_sort_field_that_describe_does_not_list_and_browses_the_real_sqlite_source(self, server: Server) -> None:
        sort = server.post("/objects/browse", {"source": "full", "object": "users", "sort": {"field": "nope"}})
        assert sort.status_code == 200
        assert includes(sort.json(), {"success": False, "errorCode": "not_supported"})
        lite = server.post("/objects/browse", {"source": "lite", "object": "users"})
        assert lite.status_code == 200
        assert includes(lite.json(), {"success": True, "source": "lite", "columns": ["id", "name", "note"], "rowCount": 3, "total": 3, "page": 1, "size": 50})
        assert server.post("/objects/browse", {"source": "full", "object": "nope"}).status_code == 404
        assert server.post("/objects/browse", {"source": "zzz", "object": "users"}).status_code == 404

    def test_count_answers_the_number_and_whether_it_is_an_estimate(self, server: Server) -> None:
        res = server.post("/objects/count", {"source": "full", "object": "users"})
        assert res.status_code == 200
        assert res.json() == {"source": "full", "object": "users", "count": 2, "estimated": False}
        assert server.post("/objects/count", {"source": "full"}).status_code == 400
        assert server.post("/objects/count", {"object": "users"}).status_code == 400
        assert server.post("/objects/count", {"source": "full", "object": "nope"}).status_code == 404
        lite = server.post("/objects/count", {"source": "lite", "object": "users"})
        assert lite.status_code == 200
        assert lite.json() == {"source": "lite", "object": "users", "count": 3, "estimated": False}


# ── Execute ─────────────────────────────────────────────────────────


class TestExecute:
    def test_answers_an_older_clients_body_with_todays_fields_plus_results_and_messages(self, server: Server) -> None:
        res = server.post("/execute", {"source": "full", "query": "SELECT 1"})
        assert res.status_code == 200
        body = res.json()
        assert set(body) >= {"success", "source", "language", "defaultOutputFormat", "executionTime", "columns", "rows", "rowCount", "truncated", "error", "results", "messages"}
        assert includes(body, {"success": True, "source": "full", "language": "sql", "columns": ["n"], "rows": [[1]], "rowCount": 1, "truncated": False, "error": None})
        assert len(body["results"]) == 1
        assert body["messages"] == ["1 rows"]

    def test_keeps_its_other_answers_400_without_fields_403_200_for_a_refusal_and_an_unknown_source(self, server: Server) -> None:
        assert server.post("/execute", {"source": "full"}).status_code == 400
        assert server.post("/execute", {"query": "SELECT 1"}).status_code == 400
        assert server.post("/execute", {"source": "full", "query": 5}).status_code == 400
        assert server.post("/execute", {"source": "full", "query": "SELECT 1", "parameters": "x"}).status_code == 400
        assert server.post("/execute", {"source": "full", "query": "SELECT 1", "statement": -1}).status_code == 400
        assert server.post("/execute", {"source": "full", "query": "SELECT 1", "confirmWrites": "yes"}).status_code == 400
        billing = server.post("/execute", {"source": "billing", "query": "SELECT 1"})
        assert billing.status_code == 403 and "data:billing" in billing.json()["error"]
        read_only = server.post("/execute", {"source": "full", "query": "DELETE FROM users"})
        assert read_only.status_code == 200
        assert includes(read_only.json(), {"success": False, "errorCode": "read_only"})
        unknown = server.post("/execute", {"source": "zzz", "query": "SELECT 1"})
        assert unknown.status_code == 200
        assert includes(unknown.json(), {"success": False, "errorCode": "unknown_source"})

    def test_a_malformed_body_answers_400_with_an_error_and_never_fastapis_422(self, server: Server) -> None:
        headers = {**server.auth("querier"), "Content-Type": "application/json"}
        for url in ("/execute", "/explain", "/objects/browse", "/objects/count", "/cancel", "/export"):
            for raw in ("{not json", "[1]", '"text"', "5"):
                res = server.client.post(DE + url, headers=headers, content=raw)
                assert res.status_code == 400, f"{url} {raw}"
                assert isinstance(res.json()["error"], str) and "detail" not in res.json()

    def test_answers_409_for_a_request_id_that_is_still_running(self, server: Server) -> None:
        SLOW.arm()
        first = server.background(lambda: server.post("/execute", {"source": "full", "query": "SELECT slow", "requestId": "dup-1"}))
        SLOW.wait_started()
        second = server.post("/execute", {"source": "full", "query": "SELECT 2", "requestId": "dup-1"})
        assert second.status_code == 409
        assert second.json()["errorCode"] == "duplicate_request"
        # Another user's request with the same id is its own
        assert server.post("/execute", {"source": "full", "query": "SELECT 3", "requestId": "dup-1"}, "bob").status_code == 200
        assert server.post("/cancel", {"requestId": "dup-1"}).status_code == 204
        assert includes(first.result(5).json(), {"success": False, "errorCode": "cancelled"})

    def test_a_provider_that_throws_answers_its_message_only(self, server: Server) -> None:
        res = server.post("/execute", {"source": "full", "query": "SELECT boom"})
        assert res.status_code == 200
        assert includes(res.json(), {"success": False, "error": "boom"})
        assert not re.search(r"Traceback|\.py|site-packages", res.text)


class TestExplain:
    def test_answers_the_plan(self, server: Server) -> None:
        res = server.post("/explain", {"source": "full", "query": "SELECT 1"})
        assert res.status_code == 200
        assert res.json() == {"source": "full", "format": "tree", "plan": {"label": "Seq Scan", "detail": "on users", "children": []}, "raw": {"node": "Seq Scan"}}

    def test_validates_with_400_maps_404_and_answers_200_success_false_for_what_is_not_supported_or_not_allowed(self, server: Server) -> None:
        assert server.post("/explain", {"source": "full"}).status_code == 400
        assert server.post("/explain", {"query": "SELECT 1"}).status_code == 400
        assert server.post("/explain", {"source": "full", "query": "SELECT 1", "parameters": []}).status_code == 400
        assert server.post("/explain", {"source": "zzz", "query": "SELECT 1"}).status_code == 404
        lite = server.post("/explain", {"source": "lite", "query": "SELECT 1"})
        assert lite.status_code == 200
        assert includes(lite.json(), {"source": "lite", "format": "tree", "plan": {"label": "Query plan"}})
        write = server.post("/explain", {"source": "full", "query": "DELETE FROM users"})
        assert write.status_code == 200
        assert includes(write.json(), {"success": False, "errorCode": "read_only"})
        several = server.post("/explain", {"source": "full", "query": "SELECT 1; SELECT 2"})
        assert several.status_code == 200
        assert includes(several.json(), {"success": False, "errorCode": "single_statement"})


# ── Cancel and disconnect ───────────────────────────────────────────


class TestCancel:
    def test_answers_204_for_the_owner_and_the_run_answers_cancelled_404_for_another_user_and_for_an_unknown_id(self, server: Server) -> None:
        SLOW.arm()
        pending = server.background(lambda: server.post("/execute", {"source": "full", "query": "SELECT slow", "requestId": "cancel-1"}))
        signal = SLOW.wait_started()
        assert server.post("/cancel", {"requestId": "cancel-1"}, "bob").status_code == 404
        assert signal.is_set() is False
        assert server.post("/cancel", {"requestId": "nope"}).status_code == 404
        cancel = server.post("/cancel", {"requestId": "cancel-1"})
        assert cancel.status_code == 204
        assert cancel.text == ""
        result = pending.result(5)
        assert result.status_code == 200
        assert includes(result.json(), {"success": False, "errorCode": "cancelled"})
        assert signal.is_set() is True
        assert server.post("/cancel", {"requestId": "cancel-1"}).status_code == 404

    def test_answers_400_without_a_request_id(self, server: Server) -> None:
        assert server.post("/cancel", {}).status_code == 400
        assert server.post("/cancel", {"requestId": 5}).status_code == 400
        assert server.post("/cancel", []).status_code == 400

    def test_stops_an_explain_too(self, server: Server) -> None:
        SLOW.arm()
        pending = server.background(lambda: server.post("/explain", {"source": "full", "query": "SELECT slow", "requestId": "cancel-2"}))
        SLOW.wait_started()
        assert server.post("/cancel", {"requestId": "cancel-2"}).status_code == 204
        assert includes(pending.result(5).json(), {"success": False, "errorCode": "cancelled"})


class TestAClientThatDisconnects:
    @pytest.mark.parametrize(("url", "name", "body"), [
        ("/execute", "execute", {"source": "full", "query": "SELECT slow"}),
        ("/explain", "explain", {"source": "full", "query": "SELECT slow"}),
        ("/export", "export", {"source": "full", "query": "SELECT slow", "format": "csv"}),
    ])
    def test_aborts_the_providers_signal_during_a_slow_request(self, server: Server, url: str, name: str, body: dict[str, Any]) -> None:
        SLOW.arm()
        seen: dict[str, Any] = {}

        async def drive(call: RawCall) -> None:
            await until(SLOW.started.is_set)
            seen["before"] = SLOW.signal.is_set()
            call.dropped.set()
            await until(SLOW.signal.is_set)
            seen["after"] = SLOW.signal.is_set()

        server.raw(url, body, "exporter" if name == "export" else "querier", drive)
        assert seen == {"before": False, "after": True}


# ── Export ──────────────────────────────────────────────────────────


class TestExport:
    def test_answers_403_json_without_the_sources_export_permissions_before_any_stream(self, server: Server) -> None:
        res = server.post("/export", {"source": "full", "query": "SELECT 1", "format": "csv"})
        assert res.status_code == 403
        assert "application/json" in res.headers["content-type"]
        assert "content-disposition" not in res.headers
        assert "data:export" in res.json()["error"]

    def test_sets_the_headers_type_attachment_the_limit_no_store(self, server: Server) -> None:
        csv = server.download({"source": "full", "query": "SELECT 1", "format": "csv"})
        assert csv.status_code == 200
        assert csv.headers["content-type"] == "text/csv; charset=utf-8"
        assert re.fullmatch(r'attachment; filename="full-\d{8}-\d{6}\.csv"', csv.headers["content-disposition"])
        assert csv.headers["x-qcli-export-max-rows"] == "100000"
        assert csv.headers["cache-control"] == "no-store"
        as_json = server.download({"source": "full", "query": "SELECT 1", "format": "json"})
        assert as_json.status_code == 200
        assert as_json.headers["content-type"].startswith("application/json")
        assert re.fullmatch(r'attachment; filename="full-\d{8}-\d{6}\.json"', as_json.headers["content-disposition"])
        nd = server.download({"source": "full", "query": "SELECT 1", "format": "ndjson"})
        assert nd.status_code == 200
        assert nd.headers["content-type"] == "application/x-ndjson"
        assert nd.headers["content-disposition"].endswith('.ndjson"')
        capped = server.download({"source": "capped", "query": "SELECT 1", "format": "csv"})
        assert capped.status_code == 200 and capped.headers["x-qcli-export-max-rows"] == "5"
        odd = server.download({"source": "we ird;x", "query": "SELECT 1", "format": "csv"})
        assert odd.status_code == 200
        assert re.fullmatch(r'attachment; filename="weirdx-\d{8}-\d{6}\.csv"', odd.headers["content-disposition"])

    def test_writes_the_three_formats_byte_for_byte_for_a_fixture(self, server: Server) -> None:
        csv = server.download({"source": "full", "query": "SELECT fixture", "format": "csv"})
        assert csv.status_code == 200
        assert csv.content == FIXTURE_CSV.encode("utf-8")
        assert csv.content[:3] == bytes([0xEF, 0xBB, 0xBF])
        as_json = server.download({"source": "full", "query": "SELECT fixture", "format": "json"})
        assert as_json.status_code == 200
        assert as_json.content.decode("utf-8") == "[\n" + ",\n".join(js(o) for o in FIXTURE_OBJECTS) + "\n]\n"
        assert json.loads(as_json.content) == FIXTURE_OBJECTS
        nd = server.download({"source": "full", "query": "SELECT fixture", "format": "ndjson"})
        assert nd.status_code == 200
        assert nd.content.decode("utf-8") == "".join(js(o) + "\n" for o in FIXTURE_OBJECTS)

    def test_answers_an_empty_result_as_a_valid_file_of_each_format(self, server: Server) -> None:
        for fmt, expected in (("csv", "﻿"), ("json", "[]\n"), ("ndjson", "")):
            res = server.download({"source": "full", "query": "SELECT empty", "format": fmt})
            assert res.status_code == 200
            assert res.content.decode("utf-8") == expected, fmt
            assert "attachment" in res.headers["content-disposition"]

    def test_delivers_exactly_export_max_rows_rows_when_more_exist(self, server: Server) -> None:
        nd = server.download({"source": "capped", "query": "SELECT many", "format": "ndjson"})
        assert nd.status_code == 200
        assert [json.loads(line)["n"] for line in nd.text.rstrip().split("\n")] == [1, 2, 3, 4, 5]
        as_json = server.download({"source": "capped", "query": "SELECT many", "format": "json"})
        assert as_json.status_code == 200 and len(json.loads(as_json.content)) == 5
        csv = server.download({"source": "capped", "query": "SELECT many", "format": "csv"})
        assert csv.status_code == 200
        assert len([line for line in csv.content.decode("utf-8").split("\r\n") if line]) == 6
        every = server.download({"source": "full", "query": "SELECT many", "format": "ndjson"})
        assert every.status_code == 200 and len(every.text.rstrip().split("\n")) == 10

    def test_exports_an_object_through_browse_and_a_query_of_the_real_sqlite_source(self, server: Server) -> None:
        obj = server.download({"source": "full", "object": "users", "format": "ndjson"})
        assert obj.status_code == 200
        assert obj.content.decode("utf-8") == '{"id":1,"email":"a@x.test"}\n{"id":2,"email":"b@x.test"}\n'
        lite = server.download({"source": "lite", "query": "SELECT id, name, note FROM users ORDER BY id", "format": "csv"})
        assert lite.status_code == 200
        assert lite.content.decode("utf-8") == "﻿id,name,note\r\n1,ann,\"a,b\"\r\n2,bob,'=2+2\r\n3,cyd,\r\n"

    def test_answers_a_refusal_or_an_early_failure_as_json_with_its_status_never_as_a_download(self, server: Server) -> None:
        cases: list[tuple[dict[str, Any], int, str | None]] = [
            ({"source": "zzz", "query": "SELECT 1", "format": "csv"}, 404, "unknown_source"),
            ({"source": "full", "object": "nope", "format": "csv"}, 404, "unknown_object"),
            ({"source": "full", "query": "DELETE FROM users", "format": "csv"}, 200, "read_only"),
            ({"source": "lite", "object": "nope", "format": "csv"}, 404, "unknown_object"),
            ({"source": "full", "query": "SELECT earlyfail", "format": "csv"}, 200, None),
            ({"source": "full", "query": "SELECT 1", "format": "xml"}, 400, None),
            ({"source": "full", "query": "SELECT 1"}, 400, None),
            ({"source": "full", "format": "csv"}, 400, None),
            ({"source": "full", "query": "SELECT 1", "object": "users", "format": "csv"}, 400, None),
            ({"query": "SELECT 1", "format": "csv"}, 400, None),
            ({"source": "full", "query": "SELECT 1", "format": "csv", "parameters": 5}, 400, None),
        ]
        for body, status, code in cases:
            res = server.download(body)
            assert res.status_code == status, json.dumps(body)
            assert "application/json" in res.headers["content-type"], json.dumps(body)
            assert "content-disposition" not in res.headers
            parsed = res.json()
            assert isinstance(parsed["error"], str)
            if code:
                assert parsed["errorCode"] == code
            if status == 200:
                assert parsed["success"] is False

    def test_breaks_the_connection_when_the_failure_comes_after_the_first_rows(self, server: Server) -> None:
        async def drive(call: RawCall) -> None:
            await until(call.task.done)

        # The app ends the answer without its last message: a server drops the connection, so the client sees a response
        # that never completes
        outcome = server.raw("/export", {"source": "full", "query": "SELECT latefail", "format": "csv"}, "exporter", drive)
        assert outcome.status == 200
        assert outcome.complete is False
        assert "disk on fire" not in outcome.received


class TestExportStream:
    """The Node tests of ``writeExport`` (a writable stream that fills up, a closed connection, repeated column names).
    In Python the writer only formats; the route streams with one chunk in flight, so the same behaviour is checked at
    the route."""

    def test_waits_for_the_client_when_it_does_not_read(self, server: Server) -> None:
        LOG.clear()
        seen: dict[str, Any] = {}

        async def drive(call: RawCall) -> None:
            call.reading.clear()
            await until(lambda: len(ops("chunk-done")) >= 1)
            for _ in range(50):
                await asyncio.sleep(0)
            await asyncio.sleep(0.05)
            # The client reads nothing: the provider is held before its last chunk is taken
            seen["while_blocked"] = len(ops("chunk-done"))
            call.reading.set()
            await until(call.task.done)

        outcome = server.raw("/export", {"source": "full", "query": "SELECT many", "format": "ndjson"}, "exporter", drive)
        assert seen["while_blocked"] < 3
        assert len(ops("chunk-done")) == 3
        assert outcome.complete is True
        assert [json.loads(line)["n"] for line in outcome.received.rstrip().split("\n")] == list(range(1, 11))

    def test_stops_the_export_when_the_connection_is_closed(self, server: Server) -> None:
        LOG.clear()
        SLOW.arm()
        seen: dict[str, Any] = {}

        async def drive(call: RawCall) -> None:
            call.reading.clear()
            await until(lambda: SLOW.signal is not None and len(ops("chunk-done")) >= 1)
            seen["before"] = SLOW.signal.is_set()
            call.dropped.set()
            await until(SLOW.signal.is_set)
            call.reading.set()
            await until(call.task.done)

        server.raw("/export", {"source": "full", "query": "SELECT watched", "format": "csv"}, "exporter", drive)
        assert seen["before"] is False
        assert SLOW.signal.is_set() is True
        assert len(ops("chunk-done")) < 3

    def test_names_repeated_columns_id_id_2_id_3_and_keeps_object_rows_as_they_are(self) -> None:
        writer = DataExplorerExportWriter("ndjson")
        text = writer.on_rows(["id", "id", "id"], [[1, 2, 3]]) + writer.on_rows(None, [{"a": 1}]) + writer.end()
        assert text == '{"id":1,"id_2":2,"id_3":3}\n{"a":1}\n'


# ── MCP ─────────────────────────────────────────────────────────────

WORKBENCH = ["data_objects", "data_describe", "data_browse", "data_count", "data_explain"]


class TestMcpTools:
    def tools(self, server: Server, who: str = "querier") -> list[dict[str, Any]]:
        res = server.rpc("tools/list", {}, who)
        assert res.status_code == 200, res.text
        return list(res.json()["result"]["tools"])

    def test_lists_the_workbench_tools_next_to_the_old_ones_for_a_caller_with_data_query_and_hides_them_from_one_without(self, server: Server) -> None:
        names = [t["name"] for t in self.tools(server)]
        assert set(names) >= {"data_sources", "data_schema", "data_query", *WORKBENCH}
        bare = [t["name"] for t in self.tools(server, "nodata")]
        assert [n for n in bare if n.startswith("data_")] == []
        for name in WORKBENCH:
            refused = server.tool(name, {"source": "full", "object": "users", "query": "SELECT 1"}, "nodata")
            assert refused.get("error", {}).get("code") == -32602, name

    def test_describes_each_tool_with_its_input_schema(self, server: Server) -> None:
        by_name = {t["name"]: t for t in self.tools(server)}
        assert "namespace" in by_name["data_objects"]["inputSchema"]["properties"]
        assert by_name["data_objects"]["inputSchema"]["required"] == ["source"]
        assert by_name["data_browse"]["inputSchema"]["required"] == ["source", "object"]
        assert "sort" in by_name["data_browse"]["inputSchema"]["properties"]
        assert by_name["data_explain"]["inputSchema"]["required"] == ["source", "query"]
        for name in WORKBENCH:
            assert len(by_name[name]["description"]) > 40, name

    def test_runs_them_through_the_executor(self, server: Server) -> None:
        objects = server.tool("data_objects", {"source": "full", "size": 2})["result"]
        assert objects["isError"] is False
        assert includes(objects["structuredContent"], {"source": "full", "total": 3})
        assert len(objects["structuredContent"]["items"]) == 2
        assert len(server.tool("data_describe", {"source": "full", "object": "users"})["result"]["structuredContent"]["fields"]) == 2
        assert includes(server.tool("data_browse", {"source": "full", "object": "users"})["result"]["structuredContent"], {"rowCount": 2, "columns": ["id", "email"]})
        assert server.tool("data_count", {"source": "full", "object": "users"})["result"]["structuredContent"] == {"source": "full", "object": "users", "count": 2, "estimated": False}
        assert includes(server.tool("data_explain", {"source": "full", "query": "SELECT 1"})["result"]["structuredContent"], {"format": "tree", "plan": {"label": "Seq Scan"}})
        schema = server.tool("data_schema", {"source": "restricted"})["result"]
        assert [t["name"] for t in schema["structuredContent"]["tables"]] == ["users"]

    def test_applies_the_same_checks_unknown_and_hidden_objects_permissions_read_only_unsupported(self, server: Server) -> None:
        for name, args in (
            ("data_describe", {"source": "full", "object": 'x"; DROP TABLE y; --'}),
            ("data_browse", {"source": "restricted", "object": "audit"}),
            ("data_count", {"source": "full", "object": "a b"}),
            ("data_objects", {"source": "billing"}),
            ("data_explain", {"source": "full", "query": "DELETE FROM users"}),
            ("data_browse", {"source": "lite", "object": "nope"}),
            ("data_objects", {"source": "zzz"}),
        ):
            res = server.tool(name, args)["result"]
            assert res["isError"] is True, f"{name} {args}"
            assert isinstance(res["content"][0]["text"], str)
