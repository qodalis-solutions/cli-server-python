"""Follow-up 8, C1: every failure of the data explorer facade (what the ``data`` command and the ``data_*`` MCP tools call) carries an ``error_code``: the
one the REST route answers, or the one its status stands for (``not_found``, ``invalid_argument``, ...).  A table drives every error path of every
operation; a second test holds the REST routes of the saved queries and of the executor's own answers to the same codes (port of Node's
``data-explorer-facade-errors.test.ts``)."""

from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Any, Awaitable, Callable, Iterator

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from qodalis_server_data_explorer import DataExplorerExecutor, DataExplorerRegistry
from qodalis_server_data_explorer.data_explorer_controller import create_data_explorer_router
from qodalis_server_data_explorer.data_explorer_facade import DataAnswer, DataCall, DataExplorerFacade, DataExplorerFacadeOptions
from qodalis_server_data_explorer.saved_queries.controller import SavedQueriesOptions
from qodalis_server_data_explorer.saved_queries.memory_store import MemorySavedQueryStore
from qodalis_server_data_explorer_sql import SqlDataExplorerProvider
from qodalis_server_abstractions import DataExplorerCaller, DataExplorerProviderOptions, IDataExplorerProvider
from qodalis_server_abstractions import DataExplorerLanguage as L

from .data_explorer_fakes import opts as base_opts


def opts(**extra: Any) -> DataExplorerProviderOptions:
    return base_opts(**{"name": "x", "description": "Test", **extra})


everything = DataExplorerCaller(user_id="u1", user_name="One", has_permission=lambda p: True)
other = DataExplorerCaller(user_id="u2", user_name="Two", has_permission=lambda p: p != "data:manage")
nothing = DataExplorerCaller(user_id="u3", user_name="Three", has_permission=lambda p: False)


def as_(caller: DataExplorerCaller) -> DataCall:
    return DataCall(caller=caller)


class NoSchema(IDataExplorerProvider):
    async def execute_async(self, context: Any) -> Any:
        raise RuntimeError("unused")


class NoValue(IDataExplorerProvider):
    async def execute_async(self, context: Any) -> Any:
        err = RuntimeError("Missing parameter: nosuch")
        err.code = "missing_parameter"  # type: ignore[attr-defined]
        raise err


class Broken(IDataExplorerProvider):
    async def execute_async(self, context: Any) -> Any:
        raise RuntimeError("boom")

    async def get_schema_async(self, options: Any) -> Any:
        raise RuntimeError("the schema could not be read")


@pytest.fixture(scope="module")
def world(tmp_path_factory: pytest.TempPathFactory) -> Iterator[dict[str, Any]]:
    directory = tmp_path_factory.mktemp("facade-errors")
    file = str(Path(directory) / "data.db")
    db = sqlite3.connect(file)
    db.executescript("CREATE TABLE notes (id INTEGER PRIMARY KEY, body TEXT); INSERT INTO notes (body) VALUES ('a'), ('b'); CREATE TABLE other (id INTEGER)")
    db.commit()
    db.close()
    registry = DataExplorerRegistry()
    registry.register(SqlDataExplorerProvider(file), opts(name="rw", dialect="sqlite", read_only=False))
    registry.register(SqlDataExplorerProvider(file), opts(name="ro", dialect="sqlite"))
    registry.register(SqlDataExplorerProvider(file), opts(name="masked", dialect="sqlite", mask_columns=["body"]))
    registry.register(SqlDataExplorerProvider(file), opts(name="restricted", dialect="sqlite", allowed_objects=["notes"]))
    registry.register(SqlDataExplorerProvider(file), opts(name="guarded", dialect="sqlite", required_permissions=["data:guarded"]))
    registry.register(Broken(), opts(name="broken"))
    registry.register(NoSchema(), opts(name="noschema"))
    registry.register(NoValue(), opts(name="novalue"))
    executor = DataExplorerExecutor(registry)
    store = MemorySavedQueryStore()
    facade = DataExplorerFacade(DataExplorerFacadeOptions(registry=lambda: registry, executor=lambda: executor, saved_queries=SavedQueriesOptions(store=lambda: store)))
    app = FastAPI()
    app.include_router(create_data_explorer_router(registry, executor, caller=lambda request: everything, saved_queries=SavedQueriesOptions(store=lambda: store)), prefix="/api/qd/data-explorer")
    yield {"facade": facade, "client": TestClient(app)}


Run = Callable[[DataExplorerFacade], Awaitable[DataAnswer]]
PATHS: list[tuple[str, str, Run]] = []


def add(name: str, code: str, run: Run) -> None:
    PATHS.append((name, code, run))


# Arguments left out or wrong, for every operation that takes a source
for op, args in [
    ("schema", {}), ("objects", {}), ("describe", {}), ("describe", {"source": "rw"}), ("browse", {"source": "rw"}), ("count", {}), ("relations", {}), ("access", {}), ("explain", {"source": "rw"}),
    ("cancel", {}), ("execute", {"source": "rw"}), ("execute", {"query": "select 1"}),
]:
    add(f"{op} {args}: a missing argument", "invalid_argument", lambda f, op=op, args=args: getattr(f, op)(args, as_(everything)))  # type: ignore[misc]
add("objects: a page that is no number", "invalid_argument", lambda f: f.objects({"source": "rw", "page": "x"}, as_(everything)))
add("objects: a page size over the limit", "invalid_argument", lambda f: f.objects({"source": "rw", "size": 100000}, as_(everything)))
add("access: refresh that is no boolean", "invalid_argument", lambda f: f.access({"source": "rw", "refresh": "maybe"}, as_(everything)))
add("execute: a statement that is no number", "invalid_argument", lambda f: f.execute({"source": "rw", "query": "select 1", "statement": "x"}, as_(everything)))
add("execute: parameters that are no object", "invalid_argument", lambda f: f.execute({"source": "rw", "query": "select 1", "parameters": "x"}, as_(everything)))
add("execute: a confirmation token that is no string", "invalid_argument", lambda f: f.execute({"source": "rw", "query": "select 1", "confirmationToken": 5}, as_(everything)))
add("export: a format that is none", "invalid_argument", lambda f: f.export_text({"source": "rw", "query": "select 1", "format": "xml"}, as_(everything)))
add("export: neither a query nor an object", "invalid_argument", lambda f: f.export_text({"source": "rw"}, as_(everything)))
add("export: both a query and an object", "invalid_argument", lambda f: f.export_text({"source": "rw", "query": "select 1", "object": "notes"}, as_(everything)))

# A source the caller cannot use
for op in ["schema", "objects", "describe", "browse", "count", "relations", "access", "explain", "execute"]:
    add(f"{op}: an unknown source", "unknown_source", lambda f, op=op: getattr(f, op)({"source": "nope", "object": "notes", "query": "select 1"}, as_(everything)))  # type: ignore[misc]
add("export: an unknown source", "unknown_source", lambda f: f.export_text({"source": "nope", "query": "select 1"}, as_(everything)))
add("schema: a source that needs a permission", "forbidden", lambda f: f.schema({"source": "guarded"}, as_(nothing)))
add("objects: a source that needs a permission", "forbidden", lambda f: f.objects({"source": "guarded"}, as_(nothing)))
add("execute: a source that needs a permission", "forbidden", lambda f: f.execute({"source": "guarded", "query": "select 1"}, as_(nothing)))
add("schema: a provider that cannot", "not_supported", lambda f: f.schema({"source": "noschema"}, as_(everything)))
add("schema: a provider that throws", "internal_error", lambda f: f.schema({"source": "broken"}, as_(everything)))

# What the executor refuses
add("describe: an object that is not there", "unknown_object", lambda f: f.describe({"source": "rw", "object": "nosuch"}, as_(everything)))
add("execute: a write on a read-only source", "read_only", lambda f: f.execute({"source": "ro", "query": "insert into notes (body) values ('x')"}, as_(everything)))
add("execute: a masked column in an expression", "masked_column", lambda f: f.execute({"source": "masked", "query": "select upper(body) from notes"}, as_(everything)))
add("execute: an object that is not allowed", "object_not_allowed", lambda f: f.execute({"source": "restricted", "query": "select * from other"}, as_(everything)))
add("execute: a parameter without a value", "missing_parameter", lambda f: f.execute({"source": "novalue", "query": "select 1"}, as_(everything)))
add("execute: a statement that changes data, not confirmed", "confirmation_required", lambda f: f.execute({"source": "rw", "query": "update notes set body = 'z'"}, as_(everything)))
add("execute: the database's own error", "query_failed", lambda f: f.execute({"source": "rw", "query": "select nosuch from notes"}, as_(everything)))
add("execute: a provider that throws", "query_failed", lambda f: f.execute({"source": "broken", "query": "select 1"}, as_(everything)))
add("explain: several statements on a source that runs one", "single_statement", lambda f: f.explain({"source": "rw", "query": "select 1; select 2"}, as_(everything)))
add("explain: a text the database cannot plan", "query_failed", lambda f: f.explain({"source": "rw", "query": "select nosuch from notes"}, as_(everything)))
add("browse: an object that is not there", "unknown_object", lambda f: f.browse({"source": "rw", "object": "nosuch"}, as_(everything)))
add("count: an object that is not there", "unknown_object", lambda f: f.count({"source": "rw", "object": "nosuch"}, as_(everything)))
add("cancel: a request that is not running", "not_found", lambda f: f.cancel({"requestId": "nothing"}, as_(everything)))
add("export: the database's own error", "query_failed", lambda f: f.export_text({"source": "rw", "query": "select nosuch from notes"}, as_(everything)))

# Saved queries
add("saved show: an id that is not there", "not_found", lambda f: f.saved_get({"id": "nosuch"}, as_(everything)))
add("saved show: no id", "invalid_argument", lambda f: f.saved_get({}, as_(everything)))
add("saved update: an id that is not there", "not_found", lambda f: f.saved_update({"id": "nosuch", "version": 1, "name": "x", "query": "select 1", "source": "rw", "language": "sql", "description": "", "shared": False}, as_(everything)))
add("saved delete: an id that is not there", "not_found", lambda f: f.saved_delete({"id": "nosuch"}, as_(everything)))
add("saved create: no name", "invalid_argument", lambda f: f.saved_create({"query": "select 1", "source": "rw"}, as_(everything)))
add("saved list: a scope that is none", "invalid_argument", lambda f: f.saved_list({"scope": "everyone"}, as_(everything)))
add("saved run: neither an id nor a name", "invalid_argument", lambda f: f.saved_run({}, as_(everything)))
add("saved run: a name that is not there", "not_found", lambda f: f.saved_run({"name": "nothing by that name"}, as_(everything)))
add("saved run: an id that is not there", "not_found", lambda f: f.saved_run({"id": "nosuch"}, as_(everything)))


class TestEveryErrorPathOfTheFacadeYieldsACode:
    @pytest.mark.parametrize("name,code,run", PATHS, ids=[f"{n} -> {c}" for n, c, _ in PATHS])
    async def test_path(self, world: dict[str, Any], name: str, code: str, run: Run) -> None:
        answer = await run(world["facade"])
        assert not answer.ok, f"{name} succeeded: {str(answer.data)[:200]}"
        assert answer.error_code == code, f"{name}: {answer.error}"
        if code != "confirmation_required":
            assert isinstance(answer.error, str)

    async def test_a_version_conflict_a_refused_change_of_someone_elses_query_an_ambiguous_name_and_a_missing_store_each_carry_their_code(self, world: dict[str, Any]) -> None:
        facade: DataExplorerFacade = world["facade"]
        body = {"name": "Mine", "description": "", "source": "rw", "language": "sql", "query": "select 1", "shared": True}
        created = await facade.saved_create(body, as_(everything))
        assert created.ok
        id_ = created.data["id"]
        stale = await facade.saved_update({"id": id_, "version": 99, **{**body, "query": "select 2"}}, as_(everything))
        assert stale.error_code == "version_conflict"
        assert stale.status == 409
        foreign = await facade.saved_update({"id": id_, "version": 1, **{**body, "query": "select 3"}}, as_(other))
        assert foreign.error_code == "forbidden"
        deleted = await facade.saved_delete({"id": id_}, as_(other))
        assert deleted.error_code == "forbidden"
        await facade.saved_create({**body, "name": "Twin", "query": "select 1", "shared": True}, as_(everything))
        await facade.saved_create({**body, "name": "Twin", "query": "select 2", "shared": False}, as_(everything))
        ambiguous = await facade.saved_run({"name": "Twin"}, as_(everything))
        assert ambiguous.error_code == "ambiguous_name", str((ambiguous.ok, ambiguous.error, ambiguous.data))[:300]
        bare = DataExplorerFacade(DataExplorerFacadeOptions(registry=lambda: None, executor=lambda: None))
        none = await bare.saved_get({"id": "x"}, as_(everything))
        assert none.error_code == "not_supported"
        no_sources = await bare.schema({"source": "x"}, as_(everything))
        assert no_sources.error_code == "unknown_source"

    def test_a_failure_without_a_route_code_is_the_one_its_status_stands_for(self) -> None:
        from qodalis_server_data_explorer.data_explorer_facade import error_code_of_status

        assert [error_code_of_status(s) for s in (400, 401, 403, 404, 409, 413, 429, 500, 502)] == [
            "invalid_argument", "unauthorized", "forbidden", "not_found", "conflict", "query_too_long", "rate_limited", "internal_error", "internal_error",
        ]


class TestTheRestRoutesAnswerTheSameCodes:
    BASE = "/api/qd/data-explorer"

    def body(self, world: dict[str, Any], method: str, url: str, payload: Any = None) -> tuple[int, Any]:
        res = getattr(world["client"], method)(f"{self.BASE}{url}", **({"json": payload} if payload is not None else {}))
        return res.status_code, res.json()

    def test_saved_queries_an_unknown_id_is_404_not_found_a_bad_scope_400_invalid_argument(self, world: dict[str, Any]) -> None:
        status, body = self.body(world, "get", "/saved-queries/nosuch")
        assert (status, body["errorCode"]) == (404, "not_found")
        status, body = self.body(world, "get", "/saved-queries?scope=everyone")
        assert (status, body["errorCode"]) == (400, "invalid_argument")
        status, body = self.body(world, "delete", "/saved-queries/nosuch")
        assert (status, body["errorCode"]) == (404, "not_found")

    async def test_the_facades_rest_body_equals_the_routes_for_a_saved_query(self, world: dict[str, Any]) -> None:
        answer = await world["facade"].saved_get({"id": "nosuch"}, as_(everything))
        status, body = self.body(world, "get", "/saved-queries/nosuch")
        assert answer.body == body
        assert answer.status == status

    def test_schema_execute_and_cancel_the_codes_of_the_refusals(self, world: dict[str, Any]) -> None:
        assert self.body(world, "get", "/schema")[1]["errorCode"] == "invalid_argument"
        assert self.body(world, "get", "/schema?source=nope")[1]["errorCode"] == "unknown_source"
        assert self.body(world, "post", "/execute", {})[1]["errorCode"] == "invalid_argument"
        assert self.body(world, "post", "/cancel", {"requestId": "none"})[1]["errorCode"] == "not_found"
        assert self.body(world, "post", "/cancel", {})[1]["errorCode"] == "invalid_argument"
