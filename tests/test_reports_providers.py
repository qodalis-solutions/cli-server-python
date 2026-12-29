"""The data providers of the reports plugin (contract section 5a): the registry and its routes, the built-in ``data-explorer`` and
``code`` providers, custom providers and their refusals.  Ported from the Node provider tests."""

from __future__ import annotations

import logging
from types import SimpleNamespace
from typing import Any, Optional

import pytest

from qodalis_server_reports import IReportDataProvider, ReportError

from .reports_helpers import ADMIN, EVERYTHING, build_plugin, client_of, sample_report, user

CAPS_NONE = {"query": False, "builder": False, "schema": False, "parameters": False}


class StaticProvider(IReportDataProvider):
    """Rows kept in memory; no query, no builder, no schema.  Every request is recorded."""

    id = "static"
    title = "Static rows"

    def __init__(self, rows: Optional[list] = None, can: bool = True) -> None:
        self.rows = rows if rows is not None else [["a", 1], ["b", 2]]
        self.requests: list = []
        self.can = can

    def sources(self, caller: Any = None):
        return [{"id": "nums", "title": "Numbers", "description": "two rows", "capabilities": dict(CAPS_NONE)}]

    def can_use(self, caller: Any, source: str) -> bool:
        return self.can

    async def execute(self, request):
        self.requests.append(request)
        return {"columns": ["k", "v"], "rows": self.rows}


class QueryProvider(IReportDataProvider):
    """Takes queries (``language`` json) and a schema, but has no ``compile``: a model is refused."""

    id = "http"
    title = "HTTP"

    def __init__(self) -> None:
        self.requests: list = []

    def sources(self, caller: Any = None):
        return [{"id": "api", "title": "API", "language": "json", "capabilities": {"query": True, "builder": True, "schema": True, "parameters": False}}]

    def schema(self, source: str, caller: Any = None):
        return {"tables": [{"name": "items", "columns": [{"name": "id", "type": "integer"}]}]}

    def validate(self, dataset: dict, caller: Any = None) -> None:
        if dataset["source"].get("query") == "forbidden-query":
            raise ReportError.of("invalid_definition", "that query is not allowed", {"path": "datasets[0].source.query"})

    def can_use(self, caller: Any, source: str) -> bool:
        return caller.can("http:use")

    async def execute(self, request):
        self.requests.append(request)
        return [{"id": 1}, {"id": 2}]


class CompilingProvider(StaticProvider):
    """A provider with ``compile`` (the builder)."""

    id = "builder"
    title = "Builder"

    def sources(self, caller: Any = None):
        return [{"id": "t", "title": "T", "capabilities": {"query": False, "builder": True, "schema": False, "parameters": True}}]

    def compile(self, source: str, model: dict, params: dict, lenient: bool = False):
        return {"query": f"FROM {model['from']['table']}", "language": "text", "parameters": {"lenient": lenient}}


def dataset(provider: str, source: str, **extra: Any) -> dict:
    return {"id": "d", "source": {"provider": provider, "source": source, **extra}}


def report(provider: str, source: str, id_: str = "r", **extra: Any) -> dict:
    return {"id": id_, "title": "R", "parameters": [], "datasets": [dataset(provider, source, **extra)], "blocks": [{"id": "t", "type": "table", "dataset": "d"}]}


@pytest.fixture()
async def env(tmp_path):
    custom = StaticProvider()
    h = build_plugin(str(tmp_path), configure=lambda b, e: b.add_data_provider(custom))
    async with client_of(h.plugin, headers=EVERYTHING) as c:
        yield SimpleNamespace(h=h, c=c, service=h.service, explorer=h.explorer, custom=custom)
    h.plugin.dispose()


async def test_lists_the_providers(env):
    res = await env.c.get(f"{ADMIN}/providers")
    assert res.status_code == 200
    assert res.json() == [{"id": "data-explorer", "title": "Data explorer"}, {"id": "code", "title": "Code"}, {"id": "static", "title": "Static rows"}]


async def test_lists_sources_of_every_provider_or_of_one(env):
    env.service.add_data_source("app.h", lambda p, c: [], {"title": "Handler", "description": "d", "params": [{"key": "country", "label": "Country", "type": "string"}]})
    allsrc = (await env.c.get(f"{ADMIN}/sources")).json()
    assert [(s["provider"], s["id"]) for s in allsrc] == [("data-explorer", "main"), ("data-explorer", "secret"), ("data-explorer", "cache"), ("code", "app.h"), ("static", "nums")]
    main = allsrc[0]
    assert (main["language"], main["dialect"], main["capabilities"]) == ("sql", "sqlite", {"query": True, "builder": True, "schema": True, "parameters": True})
    cache = allsrc[2]
    assert cache["capabilities"]["builder"] is False and "dialect" not in cache and cache["capabilities"]["parameters"] is False
    code = allsrc[3]
    assert code["title"] == "Handler" and code["description"] == "d"
    assert code["capabilities"] == {"query": False, "builder": False, "schema": False, "parameters": True, "params": [{"key": "country", "label": "Country", "type": "string"}]}
    only = (await env.c.get(f"{ADMIN}/sources?provider=static")).json()
    assert only == [{"provider": "static", "id": "nums", "title": "Numbers", "description": "two rows", "capabilities": CAPS_NONE}]
    unknown = await env.c.get(f"{ADMIN}/sources?provider=nope")
    assert (unknown.status_code, unknown.json()["code"]) == (400, "unknown_source")


async def test_the_schema_of_a_source(env):
    cols = (await env.c.get(f"{ADMIN}/sources/data-explorer/main/schema")).json()["tables"][0]["columns"]
    assert [(c["name"], c["type"]) for c in cols] == [("id", "integer"), ("total", "numeric"), ("created_at", "timestamp with time zone")]
    # a provider without schema(): schema_unsupported (decision 27)
    r = await env.c.get(f"{ADMIN}/sources/static/nums/schema")
    assert r.status_code == 400 and r.json()["code"] == "schema_unsupported"
    assert (await env.c.get(f"{ADMIN}/sources/data-explorer/zzz/schema")).json()["code"] == "unknown_source"
    assert (await env.c.get(f"{ADMIN}/sources/nope/x/schema")).json()["code"] == "unknown_source"


async def test_a_source_name_with_slashes_reaches_its_schema(tmp_path):
    class Slashy(QueryProvider):
        id = "slashy"

        def sources(self, caller=None):
            return [{"id": "a/b", "title": "AB", "capabilities": {"query": True, "builder": False, "schema": True, "parameters": False}}]

        def can_use(self, caller, source):
            return True

    h = build_plugin(str(tmp_path), configure=lambda b, e: b.add_data_provider(Slashy()))
    async with client_of(h.plugin, headers=EVERYTHING) as c:
        assert (await c.get(f"{ADMIN}/sources/slashy/a/b/schema")).json()["tables"][0]["name"] == "items"


async def test_compile_goes_through_the_provider(tmp_path):
    h = build_plugin(str(tmp_path), configure=lambda b, e: (b.add_data_provider(CompilingProvider()), b.add_data_provider(StaticProvider())))
    async with client_of(h.plugin, headers=EVERYTHING) as c:
        res = await c.post(f"{ADMIN}/compile", json={"provider": "builder", "source": "t", "model": {"from": {"table": "orders"}}})
        assert res.status_code == 200
        assert res.json() == {"query": "FROM orders", "language": "text", "parameters": {"lenient": True}}
        no_compile = await c.post(f"{ADMIN}/compile", json={"provider": "static", "source": "nums", "model": {"from": {"table": "x"}}})
        assert (no_compile.status_code, no_compile.json()["code"]) == (400, "builder_unsupported")
        assert (await c.post(f"{ADMIN}/compile", json={"provider": "nope", "source": "t", "model": {}})).json()["code"] == "unknown_source"
        assert (await c.post(f"{ADMIN}/compile", json={"source": "t", "model": {}})).json()["code"] == "unknown_source"
        assert (await c.post(f"{ADMIN}/compile", json={"provider": "builder", "source": "zzz", "model": {"from": {"table": "x"}}})).json()["code"] == "unknown_source"


async def test_an_unknown_provider_or_source_is_a_400_on_save(env):
    res = await env.c.post(ADMIN, json=report("nope", "x"))
    assert (res.status_code, res.json()["code"]) == (400, "unknown_source")
    missing = await env.c.post(ADMIN, json=report("static", "zzz"))
    assert (missing.status_code, missing.json()["code"], missing.json()["path"]) == (400, "unknown_source", "datasets[0].source")
    assert (await env.c.post(f"{ADMIN}/preview", json={"definition": report("nope", "x")})).json()["code"] == "unknown_source"
    assert (await env.c.post(f"{ADMIN}/import", json={"definition": report("nope", "x")})).json()["code"] == "unknown_source"


async def test_a_dataset_of_a_provider_removed_after_saving_fails_only_that_dataset(env):
    body = {"id": "two", "title": "Two", "parameters": [],
            "datasets": [dataset("static", "nums"), {**dataset("data-explorer", "main", query="select 1"), "id": "e"}],
            "blocks": [{"id": "t", "type": "table", "dataset": "d"}]}
    assert (await env.c.post(ADMIN, json=body)).status_code == 201
    del env.service.providers["static"]
    run = (await env.c.post(f"{ADMIN}/two/run", json={})).json()
    assert run["status"] == "partial", run["status"]
    assert run["datasets"]["d"]["error"]["code"] == "unknown_source"
    assert run["datasets"]["e"]["rowCount"] == 2 and "error" not in run["datasets"]["e"]


async def test_a_provider_without_compile_refuses_a_model_and_without_query_capability_refuses_a_query(tmp_path):
    h = build_plugin(str(tmp_path), configure=lambda b, e: (b.add_data_provider(StaticProvider()), b.add_data_provider(QueryProvider())))
    async with client_of(h.plugin, headers=user(*[p for p in EVERYTHING["X-Perms"].split(",")], "http:use")) as c:
        model = {"from": {"table": "t"}, "columns": [{"column": "id"}]}
        # the source says builder but the provider cannot compile
        res = await c.post(ADMIN, json=report("http", "api", model=model))
        assert (res.status_code, res.json()["code"], res.json()["path"]) == (400, "builder_unsupported", "datasets[0].source.model")
        res = await c.post(ADMIN, json=report("static", "nums", model=model))
        assert (res.status_code, res.json()["code"]) == (400, "builder_unsupported")
        res = await c.post(ADMIN, json=report("static", "nums", query="select 1"))
        assert (res.status_code, res.json()["code"], res.json()["path"]) == (400, "query_unsupported", "datasets[0].source.query")
        assert (await c.post(ADMIN, json=report("http", "api", query='{"path": "/x"}'))).status_code == 201
        # the provider's own validation
        res = await c.post(ADMIN, json=report("http", "api", id_="v", query="forbidden-query"))
        assert (res.status_code, res.json()["code"]) == (400, "invalid_definition")


async def test_a_custom_provider_registered_by_the_builder_runs_and_gets_what_the_spec_says(env):
    body = report("static", "nums", id_="custom", options={"flag": True})
    body["parameters"] = [{"key": "range", "label": "Range", "type": "dateRange", "default": "last-7-days"}, {"key": "who", "label": "Who", "type": "string", "default": "x"}]
    assert (await env.c.post(ADMIN, json=body)).status_code == 201
    run = (await env.c.post(f"{ADMIN}/custom/run", json={"timeZone": "Europe/Chisinau"})).json()
    assert run["status"] == "completed" and run["datasets"]["d"]["rows"] == [["a", 1], ["b", 2]]
    request = env.custom.requests[0]
    assert (request.source, request.options, request.origin, request.time_zone, request.user, request.max_rows) == ("nums", {"flag": True}, "reports", "Europe/Chisinau", "ann", 50000)
    assert request.parameters["range_from"] == "2026-12-12T22:00:00.000Z" and request.parameters["who"] == "x"
    assert request.resolved["range"] == {"from": "2026-12-12T22:00:00.000Z", "to": "2026-12-19T22:00:00.000Z"}
    assert request.timeout_ms <= 60_000 and hasattr(request.signal, "aborted")


async def test_a_provider_that_a_plugin_adds_through_the_service_is_listed_and_runs(env):
    class FromPlugin(StaticProvider):
        id = "plugin.metrics"
        title = "Metrics"

    env.service.add_data_provider(FromPlugin([["m", 7]]))
    assert "plugin.metrics" in [p["id"] for p in (await env.c.get(f"{ADMIN}/providers")).json()]
    assert (await env.c.post(ADMIN, json=report("plugin.metrics", "nums"))).status_code == 201
    run = (await env.c.post(f"{ADMIN}/r/run", json={})).json()
    assert run["datasets"]["d"]["rows"] == [["m", 7]]


async def test_a_provider_id_registered_twice_the_later_replaces_the_earlier(tmp_path, caplog):
    first, second = StaticProvider([["first", 1]]), StaticProvider([["second", 2]])
    h = build_plugin(str(tmp_path), configure=lambda b, e: (b.add_data_provider(first), b.add_data_provider(second)))
    with caplog.at_level(logging.WARNING):
        h.service.add_data_provider(StaticProvider([["third", 3]]))
    assert any("static" in r.getMessage() and "replaced" in r.getMessage() for r in caplog.records)
    async with client_of(h.plugin, headers=EVERYTHING) as c:
        assert [p["id"] for p in (await c.get(f"{ADMIN}/providers")).json()].count("static") == 1
        await c.post(ADMIN, json=report("static", "nums"))
        assert (await c.post(f"{ADMIN}/r/run", json={})).json()["datasets"]["d"]["rows"] == [["third", 3]]
    assert first.requests == [] and second.requests == []


def test_a_provider_needs_an_id_and_its_methods(tmp_path):
    h = build_plugin(str(tmp_path))
    for bad in (SimpleNamespace(id="Bad Id", sources=lambda: [], execute=lambda r: 1, can_use=lambda c, s: True),
                SimpleNamespace(id="ok", sources=lambda: [], can_use=lambda c, s: True), None):
        with pytest.raises(ValueError):
            h.service.add_data_provider(bad)


async def test_the_data_explorer_provider_lists_no_sources_without_a_data_explorer_service(tmp_path):
    h = build_plugin(str(tmp_path), no_explorer=True)
    assert [p["id"] for p in h.service.provider_list(SimpleNamespace(can=lambda p: True))] == ["data-explorer", "code"]
    async with client_of(h.plugin, headers=EVERYTHING) as c:
        assert (await c.get(f"{ADMIN}/sources?provider=data-explorer")).json() == []
        assert (await c.get(f"{ADMIN}/sources/data-explorer/main/schema")).json()["code"] == "source_forbidden"
        assert (await c.post(ADMIN, json=sample_report())).json()["code"] == "source_forbidden"


async def test_the_data_explorer_binds_only_the_names_the_query_uses(env):
    query = "select 'a @in_string' as s, amount -- @in_comment\n from t where a = @@global and d >= @range_from /* @in_block */ and x = @who"
    body = {**report("data-explorer", "main", id_="bind", query=query),
            "parameters": [{"key": "range", "label": "R", "type": "dateRange", "default": "today"}, {"key": "who", "label": "W", "type": "string", "default": "me"},
                           {"key": "unused", "label": "U", "type": "string", "default": "z"}]}
    assert (await env.c.post(ADMIN, json=body)).status_code == 201
    await env.c.post(f"{ADMIN}/bind/run", json={})
    call = env.explorer.calls[0]
    assert sorted(call.parameters) == ["range_from", "who"]
    assert call.parameters["who"] == "me" and call.query == query
    assert (call.origin, call.caller) == ("reports", None)


async def test_a_query_without_parameters_binds_none(env):
    await env.c.post(ADMIN, json=report("data-explorer", "main", query="select 1"))
    await env.c.post(f"{ADMIN}/r/run", json={})
    assert not env.explorer.calls[0].parameters


async def test_dataset_params_mappings_are_bound_by_name(env):
    body = {**report("data-explorer", "main", query="select @start, @end, @who"),
            "parameters": [{"key": "range", "label": "R", "type": "dateRange", "default": "last-7-days"}, {"key": "who", "label": "W", "type": "string", "default": "me"}]}
    body["datasets"][0]["params"] = {"start": "range.from", "end": "range.to"}
    assert (await env.c.post(ADMIN, json=body)).status_code == 201
    await env.c.post(f"{ADMIN}/r/run", json={})
    params = env.explorer.calls[0].parameters
    assert sorted(params) == ["end", "start", "who"] and params["start"] == "2026-12-13T00:00:00.000Z"


async def test_a_data_explorer_refusal_becomes_the_dataset_error_code(env):
    await env.c.post(ADMIN, json=report("data-explorer", "main", query="select 1"))
    for code, expected in (("forbidden", "source_forbidden"), ("object_not_allowed", "source_forbidden"), ("masked_column", "source_forbidden"),
                           ("missing_parameter", "missing_parameter"), ("rate_limited", "rate_limited"), (None, "dataset_failed")):
        env.explorer.answer = lambda r, c=code: {"success": False, "error": "no", "error_code": c, "rows": []}
        run = (await env.c.post(f"{ADMIN}/r/run", json={})).json()
        assert run["datasets"]["d"]["error"]["code"] == expected, code


async def test_a_builder_dataset_compiles_and_runs_through_the_data_explorer_provider(env):
    model = {"from": {"table": "orders"}, "columns": [{"column": "id"}, {"column": "total", "aggregate": "sum", "as": "amount"}], "groupBy": ["id"]}
    body = report("data-explorer", "main", id_="b", model=model)
    assert (await env.c.post(ADMIN, json=body)).status_code == 201, await env.c.post(ADMIN, json=body)
    run = (await env.c.post(f"{ADMIN}/b/run", json={})).json()
    assert run["status"] == "completed"
    call = env.explorer.calls[0]
    assert 'FROM "orders"' in call.query and 'SUM("orders"."total") AS "amount"' in call.query
    assert call.caller is None and call.origin == "reports"
    # a source with no SQL dialect refuses the builder on save
    refused = await env.c.post(ADMIN, json=report("data-explorer", "cache", id_="c", model=model))
    assert (refused.status_code, refused.json()["code"]) == (400, "builder_unsupported")
    assert refused.json()["path"] == "datasets[0].source.model"


async def test_code_handlers_sync_and_async_receive_the_parameters_and_the_context(tmp_path):
    seen: list = []

    def sync_handler(params, context):
        seen.append(("sync", params, context))
        return [{"k": "x", "v": 1}]

    async def async_handler(params, context):
        seen.append(("async", params, context))
        return {"columns": ["k", "v"], "rows": [["y", 2]]}

    def configure(b, e):
        b.add_data_source("h.sync", sync_handler, {"title": "Sync"})
        b.add_data_source("h.async", async_handler)
        b.add_data_source("h.none", lambda p, c: None)

    h = build_plugin(str(tmp_path), configure=configure)
    body = {"id": "hs", "title": "H", "parameters": [{"key": "range", "label": "R", "type": "dateRange", "default": "today"}, {"key": "country", "label": "C", "type": "string", "default": "RO"}],
            "datasets": [dataset("code", "h.sync"), {**dataset("code", "h.async"), "id": "a"}, {**dataset("code", "h.none"), "id": "n"}], "blocks": []}
    async with client_of(h.plugin, headers=EVERYTHING) as c:
        assert (await c.post(ADMIN, json=body)).status_code == 201
        run = (await c.post(f"{ADMIN}/hs/run", json={"timeZone": "Europe/Chisinau"})).json()
    assert run["status"] == "completed", run
    assert run["datasets"]["d"]["rows"] == [["x", 1]] and run["datasets"]["a"]["rows"] == [["y", 2]] and run["datasets"]["n"]["rowCount"] == 0
    kind, params, context = seen[0]
    assert params["country"] == "RO" and "range_from" in params and params["range"]["from"].endswith("Z")
    assert (context.time_zone, context.max_rows, context.user) == ("Europe/Chisinau", 50000, "ann")
    assert {s[0] for s in seen} == {"sync", "async"}


async def test_a_failing_handler_fails_its_dataset_and_an_unregistered_one_is_refused_on_save(tmp_path):
    def boom(params, context):
        raise RuntimeError("handler broke")

    h = build_plugin(str(tmp_path), configure=lambda b, e: b.add_data_source("h.boom", boom))
    async with client_of(h.plugin, headers=EVERYTHING) as c:
        assert (await c.post(ADMIN, json=report("code", "nope"))).json()["code"] == "unknown_source"
        await c.post(ADMIN, json=report("code", "h.boom"))
        run = (await c.post(f"{ADMIN}/r/run", json={})).json()
    assert run["status"] == "failed" and "handler broke" in run["datasets"]["d"]["error"]["message"]


async def test_code_needs_reports_admin_and_a_provider_can_use_rule_is_checked_on_save(tmp_path):
    h = build_plugin(str(tmp_path), configure=lambda b, e: (b.add_data_source("h", lambda p, c: [[1]]), b.add_data_provider(StaticProvider(can=False))))
    writer = user("reports:read", "reports:write", "data:query")
    admin = user("reports:read", "reports:write", "reports:admin", "data:query")
    async with client_of(h.plugin) as c:
        assert (await c.get(f"{ADMIN}/sources?provider=code", headers=writer)).json() == []
        assert [s["id"] for s in (await c.get(f"{ADMIN}/sources?provider=code", headers=admin)).json()] == ["h"]
        refused = await c.post(ADMIN, json=report("code", "h"), headers=writer)
        assert (refused.status_code, refused.json()["code"], refused.json()["provider"], refused.json()["source"]) == (403, "source_forbidden", "code", "h")
        assert (await c.post(ADMIN, json=report("code", "h"), headers=admin)).status_code == 201
        denied = await c.post(ADMIN, json=report("static", "nums", id_="s"), headers=admin)
        assert (denied.status_code, denied.json()["code"]) == (403, "source_forbidden")
        assert (await c.get(f"{ADMIN}/sources/static/nums/schema", headers=admin)).json()["code"] == "source_forbidden"
