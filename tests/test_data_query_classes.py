"""The class of ``data_query`` and ``data_saved_run`` by the statement (spec 5.1): ``read`` for what only reads, ``change`` for one statement that writes,
``destructive`` for what cannot be undone or cannot be told.  The statement is read by the data explorer's own lexer and policy, not by patterns.  Ported
from the Node ``tool-previews.test.ts`` ("data_query and data_saved_run classes"), plus every case of the shared vectors (``dataQueryClasses``)."""

from __future__ import annotations

import inspect
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from qodalis_server.mcp import McpCallContext
from qodalis_server.mcp.data_explorer_tools import DataExplorerMcpToolProvider
from qodalis_server_abstractions import (
    DataExplorerLanguage as L,
    DataExplorerProviderOptions,
)
from qodalis_server_data_explorer import DataExplorerExecutor, DataExplorerRegistry, MemorySavedQueryStore, SavedQueriesOptions

VECTORS = Path(__file__).parent / "fixtures" / "2026-12-30-ai-assistant-vectors.json"
CASES: list[dict[str, Any]] = json.loads(VECTORS.read_text(encoding="utf-8"))["dataQueryClasses"]["cases"]
CONTEXT = McpCallContext()


class Fake:
    """A provider that never runs anything: classifying reads the statement only."""

    async def execute(self, request: Any) -> Any:
        raise AssertionError("classifying must not run the statement")


def options(name: str, **extra: Any) -> DataExplorerProviderOptions:
    return DataExplorerProviderOptions(name=name, description=name, language=extra.pop("language", L.SQL), **extra)


def tools_of(registry: DataExplorerRegistry, saved: Any = None) -> dict[str, Any]:
    provider = DataExplorerMcpToolProvider(registry, DataExplorerExecutor(registry), saved_queries=SavedQueriesOptions(store=lambda: saved) if saved is not None else None)
    return {t.name: t for t in provider.get_tools(CONTEXT)}, provider


def registry_of() -> DataExplorerRegistry:
    registry = DataExplorerRegistry()
    registry.register(Fake(), options("ro"))  # read-only by default
    registry.register(Fake(), options("rw", read_only=False))
    registry.register(Fake(), options("pg", read_only=False, dialect="postgres"))
    registry.register(Fake(), options("mongo", read_only=False, language=L.SHELL))
    registry.register(Fake(), options("redis", read_only=False, language=L.REDIS))
    registry.register(Fake(), options("mongoro", language=L.SHELL))
    return registry


async def classified(tool: Any, args: dict[str, Any]) -> str:
    """The class a tool gives these arguments: a ``classify`` may be a plain function or a coroutine."""
    got = tool.classify(args, CONTEXT)
    return await got if inspect.isawaitable(got) else got


SAVED = MemorySavedQueryStore()
TOOLS, PROVIDER = tools_of(registry_of(), SAVED)


async def class_of(source: str, query: Any) -> str:
    return await classified(TOOLS["data_query"], {"source": source, "query": query})


async def test_select_1_is_read_an_insert_or_update_is_change() -> None:
    assert await class_of("rw", "select 1") == "read"
    assert await class_of("rw", "update t set a = 1 where id = 2") == "change"
    assert await class_of("rw", "insert into t (a) values (1)") == "change"


async def test_any_statement_on_a_source_that_enforces_read_only_is_read_the_source_refuses_what_writes() -> None:
    assert await class_of("ro", "update t set a = 1") == "read"
    assert await class_of("ro", "drop table t") == "read"
    assert await class_of("mongoro", "db.c.insertOne({a: 1})") == "read"


async def test_several_statements_or_a_text_that_cannot_be_told_take_the_most_dangerous_class() -> None:
    for text in ("select 1; drop table t", "select 1;drop table t", "select 1 ; /* hi */ delete from t", "WITH x AS (DELETE FROM t RETURNING *) SELECT * FROM x",
                 "select * into copy from t", "exec sp_who", "call do_it()", "SeLeCt 1; DrOp TaBlE t", "/* select */ drop table t", "", "select 1 --\n; drop table t"):
        assert await class_of("rw", text) != "read", text
    assert await class_of("rw", "select 1; drop table t") == "destructive"
    assert await class_of("rw", "exec sp_who") == "destructive"
    assert await class_of("pg", "select 1; delete from t") == "destructive"


async def test_a_read_with_comments_or_casing_is_still_read_a_write_hidden_by_them_is_not() -> None:
    assert await class_of("rw", "/* note */ SeLeCt 1 -- trailing") == "read"
    assert await class_of("rw", 'select 1 as "drop table t"') == "read"


async def test_other_languages_mongo_and_redis_commands_that_write_are_not_read_a_mongo_text_that_does_not_parse_is_destructive() -> None:
    assert await class_of("mongo", "db.c.find({})") == "read"
    assert await class_of("mongo", "db.c.insertOne({a: 1})") == "change"
    assert await class_of("mongo", "db.c.updateMany({}, {$set: {a: 1}})") == "destructive"
    assert await class_of("mongo", "db.c.deleteMany({})") == "destructive"
    assert await class_of("mongo", "db.c.deleteMany({a: 1})") == "change"
    assert await class_of("mongo", "db.c.drop()") != "read"
    assert await class_of("mongo", 'db.c.aggregate([{$out: "x"}])') != "read"
    assert await class_of("mongo", "not json at all") == "destructive"
    assert await class_of("redis", "GET key") == "read"
    assert await class_of("redis", "FLUSHALL") != "read"
    assert await class_of("redis", "SET a 1") != "read"


async def test_gives_every_case_of_the_shared_vectors_its_class() -> None:
    assert len(CASES) > 20
    got = []
    for i, v in enumerate(CASES):
        registry = DataExplorerRegistry()
        registry.register(Fake(), options("s", language=v["language"], read_only=v["readOnly"], **({"dialect": v["dialect"]} if v.get("dialect") else {})))
        tools, _ = tools_of(registry)
        got.append([i, v["query"], await classified(tools["data_query"], {"source": "s", "query": v["query"]})])
    assert got == [[i, v["query"], v["class"]] for i, v in enumerate(CASES)]


async def test_arguments_that_are_not_a_source_and_a_text_or_an_unknown_source_are_destructive() -> None:
    assert await classified(TOOLS["data_query"], {}) == "destructive"
    assert await class_of("nope", "select 1") == "destructive"
    assert await class_of("rw", 42) == "destructive"


async def test_data_saved_run_is_classed_from_the_saved_statement() -> None:
    async def create(name: str, text: str) -> str:
        answer = await PROVIDER.facade.saved_create({"name": name, "source": "rw", "language": "sql", "query": text}, SimpleNamespace(caller=None, signal=None))
        assert answer.ok, answer.data
        return answer.data["id"]

    reader, writer, multi = await create("reader", "select 1"), await create("writer", "update t set a = 1 where id = 2"), await create("multi", "select 1; drop table t")
    run = TOOLS["data_saved_run"]
    assert await classified(run, {"id": reader}) == "read"
    assert await classified(run, {"id": writer}) == "change"
    assert await classified(run, {"id": multi}) == "destructive"
    assert await classified(run, {"name": "writer"}) == "change"
    assert await classified(run, {"id": "missing"}) == "destructive"
    assert await classified(run, {}) == "destructive"
