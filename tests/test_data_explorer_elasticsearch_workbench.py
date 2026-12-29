"""The Elasticsearch provider of the data explorer workbench, on a fake client: the request line, mapping flattening, hits as
rows, the row cap and timeout pushed into a search, hits and aggregations as two sets, paging and sorting, explain, export with
a point in time and without, errors, and the transport the provider must use (an 8.x cluster refuses the media types of the
9.x client's own API methods).  The same behaviour against a real cluster is in
``tests/integration/test_data_explorer_real_elasticsearch.py``."""

from __future__ import annotations

import asyncio
import json
import os
import sys
from types import SimpleNamespace
from typing import Any

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "plugins", "data-explorer-elasticsearch"))

import qodalis_server_data_explorer_elasticsearch.elasticsearch_provider as ep  # noqa: E402
from qodalis_server_data_explorer_elasticsearch.elasticsearch_support import (  # noqa: E402
    EngineError,
    engine_message,
    flatten_mapping,
    hits_to_table,
    index_part_of,
    is_cat_path,
    is_plain_search_path,
    is_search_path,
    parse_request,
    properties_of,
)
from qodalis_server_abstractions import (  # noqa: E402
    DataExplorerBrowseRequest,
    DataExplorerExecutionContext,
    DataExplorerLanguage,
    DataExplorerObject,
    DataExplorerObjectsRequest,
    DataExplorerOperationContext,
    DataExplorerProviderOptions,
)


def options(**changes: Any) -> DataExplorerProviderOptions:
    values: dict[str, Any] = {"name": "es", "description": "d", "language": DataExplorerLanguage.ELASTICSEARCH, "read_only": True, "timeout": 3000}
    values.update(changes)
    return DataExplorerProviderOptions(**values)


def context(query: str, signal: Any = None, max_rows: int | None = 5, **changes: Any) -> DataExplorerExecutionContext:
    return DataExplorerExecutionContext(query=query, parameters={}, options=options(**changes), signal=signal, max_rows=max_rows)


def operation(signal: Any = None, **changes: Any) -> DataExplorerOperationContext:
    return DataExplorerOperationContext(options=options(**changes), max_rows=1000, signal=signal)


class TestRequestLine:
    def test_verb_path_query_string_and_body(self) -> None:
        request = parse_request('POST /products/_search?size=3&pretty\n{"query": {"match_all": {}}}')
        assert (request.method, request.path, request.querystring) == ("POST", "/products/_search", {"size": "3", "pretty": ""})
        assert request.body == {"query": {"match_all": {}}}

    def test_a_bare_path_is_a_get_and_a_path_without_a_slash_gets_one(self) -> None:
        assert (parse_request("_cat/indices").method, parse_request("_cat/indices").path) == ("GET", "/_cat/indices")
        assert parse_request("get products/_count").path == "/products/_count"

    def test_a_fragment_is_dropped(self) -> None:
        assert parse_request("GET /a/_search#x").path == "/a/_search"

    def test_a_long_above_2_53_in_the_body_stays_whole(self) -> None:
        assert parse_request('POST /a/_search\n{"query":{"term":{"n":9007199254740993}}}').body["query"]["term"]["n"] == 9007199254740993

    def test_refuses_what_is_not_a_request(self) -> None:
        with pytest.raises(ValueError, match="Invalid query format"):
            parse_request("products")
        with pytest.raises(ValueError, match="Unsupported HTTP method: PATCH. Allowed: GET, POST, PUT, DELETE, HEAD"):
            parse_request("PATCH /a")

    def test_paths(self) -> None:
        assert is_search_path("/a/_search") and is_search_path("/_search/scroll") and not is_search_path("/a/_count")
        assert is_plain_search_path("/a,b/_search") and is_plain_search_path("/_all/_search") and not is_plain_search_path("/_search/scroll")
        assert not is_plain_search_path("/_cat/_search")
        assert is_cat_path("/_cat/indices") and not is_cat_path("/a/_search")
        assert index_part_of("/a,b/_search") == "/a,b" and index_part_of("/_search") == ""


class TestMapping:
    def test_flattens_objects_and_multi_fields_with_dots(self) -> None:
        fields = flatten_mapping({
            "name": {"type": "text", "fields": {"keyword": {"type": "keyword"}}},
            "contact": {"properties": {"email": {"type": "keyword"}, "phone": {"properties": {"home": {"type": "keyword"}}}}},
            "obj": {},
        })
        assert [(f.name, f.type) for f in fields] == [
            ("name", "text"), ("name.keyword", "keyword"), ("contact.email", "keyword"), ("contact.phone.home", "keyword"), ("obj", "object"),
        ]

    def test_takes_the_properties_of_the_named_index_or_the_only_one(self) -> None:
        answer = {"real": {"mappings": {"properties": {"a": {"type": "keyword"}}}}}
        assert properties_of(answer, "real") == properties_of(answer, "alias") == {"a": {"type": "keyword"}}
        assert properties_of(None, "x") == {} and properties_of({"x": {}}, "x") == {}


class TestHits:
    def test_columns_are_id_index_score_then_the_source_keys_in_first_seen_order(self) -> None:
        columns, rows = hits_to_table([
            {"_id": "1", "_index": "i", "_score": 1.0, "_source": {"b": 1, "a": 2}},
            {"_id": "2", "_index": "i", "_score": None, "_source": {"c": 3, "b": 4}},
        ])
        assert columns == ["_id", "_index", "_score", "b", "a", "c"]
        assert rows == [["1", "i", 1.0, 1, 2, None], ["2", "i", None, 4, None, 3]]

    def test_fields_highlight_and_sort_are_columns_when_a_hit_has_them_and_the_source_wins(self) -> None:
        columns, rows = hits_to_table([{"_id": "1", "_source": {"sort": "mine"}, "fields": {"x": [1]}, "highlight": {"a": ["<em>"]}, "sort": [5]}])
        assert columns == ["_id", "_index", "_score", "sort", "fields", "highlight"]
        assert rows == [["1", None, None, "mine", {"x": [1]}, {"a": ["<em>"]}]]

    def test_a_later_chunk_keeps_the_columns_of_the_first(self) -> None:
        columns, rows = hits_to_table([{"_id": "9", "_source": {"z": 1}}], ["_id", "_index", "_score", "a"])
        assert columns == ["_id", "_index", "_score", "a"] and rows == [["9", None, None, None]]

    def test_the_engines_reason_is_the_message(self) -> None:
        body = {"error": {"type": "index_not_found_exception", "reason": "no such index [nope]"}, "status": 404}
        assert engine_message(404, body) == "Elasticsearch answered 404: no such index [nope] (index_not_found_exception)"
        assert engine_message(500, {"error": "boom"}) == "Elasticsearch answered 500: boom"
        assert engine_message(502, None) == "Elasticsearch answered 502: request failed"


class FakeTransport:
    """Answers requests by method and path (a function of the request or a body)."""

    def __init__(self, client: "FakeClient") -> None:
        self.client = client

    async def perform_request(self, method: str, target: str, headers: Any = None, body: Any = None, **kwargs: Any) -> Any:
        self.client.requests.append({"method": method, "target": target, "headers": headers, "body": body, **kwargs})
        if FakeClient.hang is not None:
            FakeClient.hang.set()
            await asyncio.sleep(60)
        key = f"{method} {target.split('?')[0]}"
        for pattern, reply in FakeClient.routes:
            if key == pattern or (pattern.endswith("*") and key.startswith(pattern[:-1])):
                answer = reply(body) if callable(reply) else reply
                status, payload = answer if isinstance(answer, tuple) else (200, answer)
                return SimpleNamespace(meta=SimpleNamespace(status=status), body=payload)
        return SimpleNamespace(meta=SimpleNamespace(status=404), body={"error": {"type": "not_found", "reason": f"no route {key}"}})


class FakeClient:
    routes: list[tuple[str, Any]] = []
    instances: list["FakeClient"] = []
    hang: asyncio.Event | None = None

    def __init__(self, node: str, **kwargs: Any) -> None:
        self.node, self.kwargs = node, kwargs
        self.requests: list[dict[str, Any]] = []
        self.closed = False
        self.transport = FakeTransport(self)
        FakeClient.instances.append(self)

    async def close(self) -> None:
        self.closed = True

    async def perform_request(self, *_a: Any, **_k: Any) -> Any:
        raise AssertionError("the generated API methods send media types an 8.x cluster refuses: use the transport")


def hit(n: int, **source: Any) -> dict[str, Any]:
    return {"_id": str(n), "_index": "it", "_score": 1.0, "_source": source or {"n": n}, "sort": [n]}


@pytest.fixture
def es(monkeypatch: pytest.MonkeyPatch) -> list[FakeClient]:
    FakeClient.routes = []
    FakeClient.instances = []
    FakeClient.hang = None
    monkeypatch.setattr(ep, "AsyncElasticsearch", FakeClient)
    return FakeClient.instances


def route(pattern: str, reply: Any) -> None:
    FakeClient.routes.append((pattern, reply))


class TestExecute:
    async def test_pushes_the_cap_and_the_timeout_into_a_search_and_uses_the_transport_with_plain_json(self, es: list[FakeClient]) -> None:
        route("POST /it/_search", {"hits": {"total": {"value": 40, "relation": "eq"}, "hits": [hit(n) for n in range(1, 7)]}})
        result = await ep.ElasticsearchDataExplorerProvider("http://x").execute_async(context("POST /it/_search\n{\"query\": {\"match_all\": {}}}", max_rows=5))
        request = es[0].requests[0]
        assert request["body"] == {"query": {"match_all": {}}, "size": 6, "timeout": "3000ms"}
        assert request["headers"] == {"accept": "application/json", "content-type": "application/json"}
        # the request timeout is the source's timeout (as in the Node server), the answers are read by a serializer that keeps the engine's text
        assert request["request_timeout"] == 3.0 and es[0].kwargs["max_retries"] == 0 and set(es[0].kwargs["serializers"]) == {"application/json"}
        assert result.success and result.row_count == 5 and result.truncated is True
        assert result.columns == ["_id", "_index", "_score", "n", "sort"] and es[0].closed

    async def test_a_size_the_user_wrote_is_kept_and_a_size_of_zero_is_not_truncated(self, es: list[FakeClient]) -> None:
        route("GET /it/_search", {"hits": {"total": {"value": 10, "relation": "eq"}, "hits": []}, "aggregations": {"c": {"value": 10}}})
        result = await ep.ElasticsearchDataExplorerProvider("http://x").execute_async(context('GET /it/_search\n{"size": 0, "aggs": {"c": {"value_count": {"field": "n"}}}}'))
        assert es[0].requests[0]["body"]["size"] == 0
        # aggregations without hits: the whole response is the one cell
        assert result.columns == ["response"] and json.loads(result.rows[0][0])["aggregations"] == {"c": {"value": 10}}

    async def test_hits_and_aggregations_are_two_sets(self, es: list[FakeClient]) -> None:
        route("GET /it/_search", {"hits": {"total": {"value": 1, "relation": "eq"}, "hits": [hit(1)]}, "aggregations": {"c": {"buckets": [{"key": "books", "doc_count": 1}]}}})
        result = await ep.ElasticsearchDataExplorerProvider("http://x").execute_async(context("GET /it/_search"))
        assert [(s.statement, s.columns) for s in result.results or []] == [("hits", ["_id", "_index", "_score", "n", "sort"]), ("aggregations", ["aggregation", "value"])]
        assert (result.results or [])[1].rows == [["c", {"buckets": [{"key": "books", "doc_count": 1}]}]]

    async def test_a_cat_answer_is_forced_to_json_and_laid_out_by_the_first_records_keys(self, es: list[FakeClient]) -> None:
        route("GET /_cat/indices", [{"index": "a", "docs.count": "1"}, {"index": "b", "docs.count": "2"}])
        result = await ep.ElasticsearchDataExplorerProvider("http://x").execute_async(context("GET /_cat/indices"))
        assert "format=json" in es[0].requests[0]["target"]
        assert result.columns == ["index", "docs.count"] and result.rows == [["a", "1"], ["b", "2"]]

    async def test_a_long_above_2_53_is_carried_exactly(self, es: list[FakeClient]) -> None:
        route("GET /it/_search", {"hits": {"total": {"value": 1, "relation": "eq"}, "hits": [{"_id": "1", "_source": {"big": 9007199254740993}}]}})
        result = await ep.ElasticsearchDataExplorerProvider("http://x").execute_async(context("GET /it/_search"))
        assert result.rows[0][3] == 9007199254740993

    async def test_the_engines_error_is_the_error_of_the_result(self, es: list[FakeClient]) -> None:
        route("GET /nope/_search", (404, {"error": {"type": "index_not_found_exception", "reason": "no such index [nope]"}}))
        result = await ep.ElasticsearchDataExplorerProvider("http://x").execute_async(context("GET /nope/_search"))
        assert result.success is False and result.error == "Elasticsearch answered 404: no such index [nope] (index_not_found_exception)"

    def test_an_answer_keeps_the_text_the_engine_sent_and_the_numbers_as_it_wrote_them(self) -> None:
        pytest.importorskip("elastic_transport", reason="the Elasticsearch client is not installed")
        text = b'{"_id":"1","_source":{"price":1.0,"big":9007199254740993,"exp":1.0E21}}'
        answer = ep._AnswerSerializer().loads(text)
        assert answer["_source"]["big"] == 9007199254740993 and answer["_id"] == "1"
        assert ep._answer_text(answer) == text.decode()
        assert ep._answer_text([1, 2]) == "[\n  1,\n  2\n]"

    async def test_any_other_answer_is_one_response_cell_of_indented_json(self, es: list[FakeClient]) -> None:
        route("GET /it/_count", {"count": 3})
        result = await ep.ElasticsearchDataExplorerProvider("http://x").execute_async(context("GET /it/_count"))
        assert result.columns == ["response"] and result.rows == [['{\n  "count": 3\n}']]

    async def test_a_cancel_ends_the_waiting_request_and_closes_the_client(self, es: list[FakeClient]) -> None:
        FakeClient.hang = asyncio.Event()
        signal = asyncio.Event()
        task = asyncio.ensure_future(ep.ElasticsearchDataExplorerProvider("http://x").execute_async(context("GET /it/_search", signal=signal)))
        await FakeClient.hang.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert es[0].closed


class TestObjects:
    async def test_lists_open_indices_without_dot_indices_filtered_sorted_and_paged(self, es: list[FakeClient]) -> None:
        route("GET /_cat/indices", [
            {"index": "logs-2026", "health": "green", "docs.count": "1"}, {"index": ".kibana", "docs.count": "9"},
            {"index": "products", "health": "yellow", "docs.count": "300"}, {"index": "a", "docs.count": None},
        ])
        provider = ep.ElasticsearchDataExplorerProvider("http://x")
        page = await provider.list_objects_async(DataExplorerObjectsRequest(size=2, page=1), operation())
        assert [(o.name, o.type, o.subtype, o.rows) for o in page.items] == [("a", "index", None, None), ("logs-2026", "index", "green", 1)] and page.total == 3
        assert [o.name for o in (await provider.list_objects_async(DataExplorerObjectsRequest(size=2, page=2), operation())).items] == ["products"]
        assert [o.name for o in (await provider.list_objects_async(DataExplorerObjectsRequest(q="LOGS"), operation())).items] == ["logs-2026"]
        assert "expand_wildcards=open" in es[0].requests[0]["target"]

    async def test_resolves_an_index_by_exact_name_and_nothing_for_a_dot_index_or_a_missing_one(self, es: list[FakeClient]) -> None:
        route("GET /_cat/indices/products", [{"index": "products", "health": "green", "docs.count": "300"}])
        route("GET /_cat/indices/nope", (404, {"error": {"type": "index_not_found_exception", "reason": "no such index"}}))
        provider = ep.ElasticsearchDataExplorerProvider("http://x")
        found = await provider.resolve_object_async("products", operation())
        assert found is not None and found.rows == 300
        assert await provider.resolve_object_async("nope", operation()) is None
        assert await provider.resolve_object_async(".kibana", operation()) is None
        assert await provider.resolve_object_async("products/_search", operation()) is None

    async def test_names_with_odd_characters_are_one_path_segment(self, es: list[FakeClient]) -> None:
        route("GET /_cat/indices/*", [])
        await ep.ElasticsearchDataExplorerProvider("http://x").resolve_object_async("a/b c", operation())
        assert es[0].requests[0]["target"].startswith("/_cat/indices/a%2Fb%20c?")

    async def test_describes_with_the_id_field_first_and_leaves_out_what_a_call_could_not_answer(self, es: list[FakeClient]) -> None:
        route("GET /products/_mapping", {"products": {"mappings": {"properties": {"name": {"type": "text", "fields": {"keyword": {"type": "keyword"}}}}}}})
        route("GET /_cat/indices/products", [{"index": "products", "health": "green", "status": "open", "docs.count": "300", "store.size": "10kb", "pri": "1", "rep": "1"}])
        route("GET /products/_alias", {"products": {"aliases": {"p": {}, "q": {}}}})
        # no settings route: that call fails and only its properties are left out
        details = await ep.ElasticsearchDataExplorerProvider("http://x").describe_object_async(DataExplorerObject(name="products", label="products", type="index"), operation())
        assert [(f.name, f.key) for f in details.fields] == [("_id", "primary"), ("name", None), ("name.keyword", None)]
        assert [(p.name, p.value) for p in details.properties] == [
            ("documents", "300"), ("store size", "10kb"), ("primary shards", "1"), ("replicas", "1"), ("health", "green"), ("status", "open"), ("aliases", "p, q"),
        ]

    async def test_the_creation_date_is_an_iso_instant(self, es: list[FakeClient]) -> None:
        route("GET /i/_settings", {"i": {"settings": {"index": {"creation_date": "1767323045123", "number_of_shards": "2", "number_of_replicas": "0"}}}})
        details = await ep.ElasticsearchDataExplorerProvider("http://x").describe_object_async(DataExplorerObject(name="i", label="i", type="index"), operation())
        props = {p.name: p.value for p in details.properties}
        assert props["created"] == "2026-01-02T03:04:05.123Z" and props["primary shards"] == "2" and props["replicas"] == "0"


class TestBrowse:
    async def test_pages_with_from_and_size_and_reports_the_total(self, es: list[FakeClient]) -> None:
        route("POST /it/_search", {"hits": {"total": {"value": 3500, "relation": "eq"}, "hits": [hit(1, a=1), hit(2, a=2, b=3)]}})
        result = await ep.ElasticsearchDataExplorerProvider("http://x").browse_object_async(
            DataExplorerObject(name="it", label="it", type="index"), DataExplorerBrowseRequest(object="it", page=3, size=100), None, operation(),
        )
        assert es[0].requests[0]["body"] == {
            "from": 200, "size": 100, "track_total_hits": True, "sort": ["_doc"], "_source": True, "query": {"match_all": {}}, "timeout": "3000ms",
        }
        assert result.columns == ["_id", "a", "b"] and result.rows == [["1", 1, None], ["2", 2, 3]] and (result.page, result.size, result.total) == (3, 100, 3500)

    async def test_selected_fields_become_the_source_filter_and_the_id_is_never_asked_of_the_source(self, es: list[FakeClient]) -> None:
        route("POST /it/_search", {"hits": {"total": {"value": 0, "relation": "eq"}, "hits": []}})
        provider = ep.ElasticsearchDataExplorerProvider("http://x")
        obj = DataExplorerObject(name="it", label="it", type="index")
        await provider.browse_object_async(obj, DataExplorerBrowseRequest(object="it"), ["_id", "a"], operation())
        await provider.browse_object_async(obj, DataExplorerBrowseRequest(object="it"), ["_id"], operation())
        assert [r["body"]["_source"] for r in (es[0].requests[0], es[1].requests[0])] == [["a"], False]

    async def test_refuses_a_page_past_10000_documents(self, es: list[FakeClient]) -> None:
        with pytest.raises(ValueError, match="stop at 10,000 documents"):
            await ep.ElasticsearchDataExplorerProvider("http://x").browse_object_async(
                DataExplorerObject(name="it", label="it", type="index"), DataExplorerBrowseRequest(object="it", page=101, size=100), None, operation(),
            )
        assert es == []

    async def test_sorts_a_text_field_by_its_keyword_sibling_and_says_why_it_cannot(self, es: list[FakeClient]) -> None:
        route("GET /it/_mapping", {"it": {"mappings": {"properties": {
            "name": {"type": "text", "fields": {"keyword": {"type": "keyword"}}}, "body": {"type": "text"}, "price": {"type": "float"},
        }}}})
        route("POST /it/_search", {"hits": {"total": {"value": 0, "relation": "eq"}, "hits": []}})
        provider = ep.ElasticsearchDataExplorerProvider("http://x")
        obj = DataExplorerObject(name="it", label="it", type="index")
        await provider.browse_object_async(obj, DataExplorerBrowseRequest(object="it", sort={"field": "name", "descending": True}), None, operation())
        await provider.browse_object_async(obj, DataExplorerBrowseRequest(object="it", sort={"field": "price"}), None, operation())
        assert [c.requests[-1]["body"]["sort"] for c in es] == [[{"name.keyword": {"order": "desc"}}], [{"price": {"order": "asc"}}]]
        for field, message in (("body", "text field without a keyword sub-field"), ("nope", "not a field of the index"), ("_id", "Cannot sort by _id")):
            with pytest.raises(ValueError, match=message):
                await provider.browse_object_async(obj, DataExplorerBrowseRequest(object="it", sort={"field": field}), None, operation())

    async def test_counts_with_count_not_an_estimate(self, es: list[FakeClient]) -> None:
        route("GET /it/_count", {"count": 300})
        assert await ep.ElasticsearchDataExplorerProvider("http://x").count_object_async(DataExplorerObject(name="it", label="it", type="index"), operation()) == (300, False)
        route("GET /bad/_count", {"nothing": 1})
        with pytest.raises(ValueError, match="did not answer a count"):
            await ep.ElasticsearchDataExplorerProvider("http://x").count_object_async(DataExplorerObject(name="bad", label="bad", type="index"), operation())


class TestExplain:
    async def test_sends_only_the_query_to_validate_and_answers_one_text_line_per_index(self, es: list[FakeClient]) -> None:
        route("GET /products/_validate/query", {"valid": True, "explanations": [{"index": "products", "valid": True, "explanation": "category:books"}]})
        plan = await ep.ElasticsearchDataExplorerProvider("http://x").explain_async(context('GET /products/_search\n{"query": {"term": {"category": "books"}}, "size": 5}'))
        request = es[0].requests[0]
        assert request["body"] == {"query": {"term": {"category": "books"}}} and "explain=true" in request["target"] and "rewrite=true" in request["target"]
        assert plan.format == "text" and plan.text == "products: category:books" and plan.raw["valid"] is True

    async def test_an_invalid_query_says_why_and_a_request_that_is_not_a_search_is_refused(self, es: list[FakeClient]) -> None:
        route("GET /_validate/query", {"valid": False, "explanations": [{"index": "i", "valid": False, "error": "bad query"}]})
        provider = ep.ElasticsearchDataExplorerProvider("http://x")
        assert (await provider.explain_async(context("GET /_search"))).text == "i: valid: false, bad query"
        with pytest.raises(ValueError, match="Explain is not supported"):
            await provider.explain_async(context('POST /it/_delete_by_query\n{"query": {"match_all": {}}}'))
        assert len(es) == 1


class TestExport:
    async def collect(self, query: str, max_rows: int | None = 1200) -> tuple[list[list[str] | None], list[int]]:
        columns: list[list[str] | None] = []
        sizes: list[int] = []

        async def on_rows(c: Any, rows: list[Any]) -> None:
            columns.append(c)
            sizes.append(len(rows))

        await ep.ElasticsearchDataExplorerProvider("http://x").export_rows_async(context(query, max_rows=max_rows), on_rows)
        return columns, sizes

    async def test_streams_with_search_after_on_a_point_in_time_and_closes_it(self, es: list[FakeClient]) -> None:
        route("POST /it/_pit", {"id": "pit-1"})
        served = {"n": 0}

        def search(body: dict[str, Any]) -> Any:
            start = served["n"]
            count = min(body["size"], 1300 - start)
            served["n"] += count
            return {"pit_id": "pit-2", "hits": {"hits": [hit(start + i) for i in range(count)]}}

        route("POST /_search", search)
        route("DELETE /_pit", {"succeeded": True})
        columns, sizes = await self.collect('GET /it/_search\n{"query": {"match_all": {}}, "sort": [{"n": "asc"}]}', max_rows=1200)
        assert sizes == [500, 500, 201] and all(c == columns[0] for c in columns)
        searches = [r["body"] for c in es for r in c.requests if r["method"] == "POST" and r["target"].startswith("/_search")]
        assert searches[0]["pit"] == {"id": "pit-1", "keep_alive": "1m"} and searches[1]["pit"]["id"] == "pit-2"
        assert searches[0]["sort"] == [{"n": "asc"}, {"_shard_doc": "asc"}] and searches[1]["search_after"] == [499]
        assert any(r["method"] == "DELETE" and r["body"] == {"id": "pit-2"} for c in es for r in c.requests)

    async def test_without_a_point_in_time_it_pages_with_from_and_size_up_to_10000(self, es: list[FakeClient]) -> None:
        route("POST /it/_pit", (400, {"error": {"type": "x", "reason": "no pit"}}))

        def search(body: dict[str, Any]) -> Any:
            return {"hits": {"hits": [hit(body["from"] + i) for i in range(min(body["size"], 700 - body["from"]))]}}

        route("POST /it/_search", search)
        columns, sizes = await self.collect('POST /it/_search\n{"query": {"match_all": {}}}', max_rows=5000)
        assert sizes == [500, 200]
        # no sort of the user's: the hits' own sort values are not a column
        assert columns[0] == ["_id", "_index", "_score", "n"]

    async def test_a_request_with_url_parameters_pages_without_a_point_in_time(self, es: list[FakeClient]) -> None:
        route("POST /it/_search", {"hits": {"hits": [hit(1)]}})
        await self.collect("POST /it/_search?routing=a\n{}")
        assert not any(r["target"].endswith("_pit?keep_alive=1m") for c in es for r in c.requests)

    async def test_a_request_that_is_not_a_search_is_one_execute(self, es: list[FakeClient]) -> None:
        route("GET /_cat/indices", [{"index": "a"}])
        columns, sizes = await self.collect("GET /_cat/indices")
        assert columns == [["index"]] and sizes == [1]
