"""The data explorer against a real Elasticsearch, through the routes.  Runs only when ``DX_IT_ELASTICSEARCH`` holds the node
URL (for example ``http://127.0.0.1:19200``, no security); uses the sample index ``products`` (a text ``name`` with a
``name.keyword``, a keyword ``category``, a float ``price``, ``contact.email``, a date ``added``) and ``logs-2026``.
Everything it creates is named ``it_py_...`` and is deleted at the end.  A port of the Node reference's
``data-explorer-real-elasticsearch.test.ts``, case for case.  The test talks to the cluster with plain HTTP (the 9.x client
refuses an 8.x cluster on its generated methods)."""

from __future__ import annotations

import json
import os
import re
import time
from typing import Any, Iterator
from urllib.parse import quote

import httpx
import pytest

from qodalis_cli_data_explorer_elasticsearch import ElasticsearchDataExplorerProvider
from qodalis_cli_server_abstractions import DataExplorerLanguage

from .dx_real_helpers import execute_confirming, RealServer, first_set, includes, real_server, rid, text_of, wait_until, start_server_with

NODE = os.environ.get("DX_IT_ELASTICSEARCH")
pytestmark = pytest.mark.skipif(not NODE, reason="DX_IT_ELASTICSEARCH is not set")

INDICES = ["it_py_items", "it_py_big", "it_py_slow", "it_py_values", "it_py_created"]
RESTRICTED = {"allowed_objects": ["products", "it_py_items"], "mask_columns": ["contact.email"]}
# A script that burns CPU for every one of 20,000 documents: over 30 seconds on any machine, and a legitimate read
SCRIPT = "double s = 0; for (int i = 0; i < 300000; i++) { s += Math.sqrt(i + doc['n'].value); } return s;"
SLOW = "POST /it_py_slow/_search\n" + json.dumps({"size": 1, "query": {"script_score": {"query": {"match_all": {}}, "script": {"source": SCRIPT}}}})

_http: httpx.Client | None = None


def es() -> httpx.Client:
    global _http
    if _http is None:
        _http = httpx.Client(base_url=NODE or "", timeout=60)
    return _http


def call(method: str, path: str, body: Any = None, **params: Any) -> Any:
    res = es().request(method, path, json=body, params=params or None)
    assert res.status_code < 400 or res.status_code == 404, res.text
    return res.json() if res.content else None


def bulk(index: str, docs: list[tuple[str | None, dict[str, Any]]], refresh: bool) -> None:
    lines: list[str] = []
    for doc_id, doc in docs:
        lines.append(json.dumps({"index": {"_index": index, **({"_id": doc_id} if doc_id else {})}}))
        lines.append(json.dumps(doc))
    res = es().post("/_bulk", content="\n".join(lines) + "\n", params={"refresh": str(refresh).lower()}, headers={"content-type": "application/x-ndjson"})
    assert res.status_code == 200 and not res.json()["errors"], res.text[:300]


def count(index: str) -> int:
    es().post(f"/{index}/_refresh")
    return int(call("GET", f"/{index}/_count")["count"])


def slow_tasks() -> int:
    """Search tasks the cluster is running on the slow index."""
    res = es().get("/_tasks", params={"actions": "*search*", "detailed": "true"}).json()
    tasks = [t for node in (res.get("nodes") or {}).values() for t in (node.get("tasks") or {}).values()]
    return len([t for t in tasks if "it_py_slow" in str(t.get("description") or "") and not t.get("parent_task_id")])


def settle() -> None:
    """Waits (up to 60 s) until the cluster runs no search on the slow index.  A cancelled search only stops at its next
    cancellation check, so leftover tasks of an earlier test are cancelled again until none remain."""
    deadline = time.monotonic() + 60
    tick = 0
    while slow_tasks() > 0 and time.monotonic() < deadline:
        if tick % 8 == 0:
            try:
                es().post("/_tasks/_cancel", params={"actions": "*search*"})
            except httpx.HTTPError:
                pass
        tick += 1
        time.sleep(0.25)
    assert slow_tasks() == 0


@pytest.fixture(scope="module")
def s(tmp_path_factory: pytest.TempPathFactory) -> Iterator[RealServer]:
    for index in INDICES:
        es().delete(f"/{index}")
    call("PUT", "/it_py_items", {"mappings": {"properties": {"label": {"type": "keyword"}, "qty": {"type": "integer"}}}})
    bulk("it_py_items", [(f"i{n}", {"label": f"row {n}", "qty": n}) for n in range(1, 6)], True)
    call("PUT", "/it_py_big", {"mappings": {"properties": {"n": {"type": "integer"}, "label": {"type": "keyword"}}}})
    for start in range(0, 3500, 1000):
        bulk("it_py_big", [(str(n), {"n": n, "label": f"big {n}"}) for n in range(start + 1, min(start + 1000, 3500) + 1)], False)
    call("PUT", "/it_py_slow", {"settings": {"number_of_shards": 1}, "mappings": {"properties": {"n": {"type": "integer"}}}})
    for start in range(0, 20000, 5000):
        bulk("it_py_slow", [(None, {"n": n}) for n in range(start, start + 5000)], False)
    es().post("/it_py_slow/_refresh")
    call("PUT", "/it_py_values", {"mappings": {"properties": {
        "big": {"type": "long"}, "price": {"type": "scaled_float", "scaling_factor": 100}, "when": {"type": "date"},
        "bin": {"type": "binary"}, "nothing": {"type": "keyword"}}}})
    es().put("/it_py_values/_doc/v1", params={"refresh": "true"}, content=(
        '{"big": "9007199254740993", "price": 12.34, "when": "2026-01-02T03:04:05.000Z", "bin": "AQID", "nothing": null,'
        ' "nested": {"deep": {"list": [1, 2, null], "obj": {"x": 1}}}}'), headers={"content-type": "application/json"})
    es().post("/it_py_big/_refresh")
    try:
        yield from real_server(
            DataExplorerLanguage.ELASTICSEARCH, lambda: ElasticsearchDataExplorerProvider(NODE or ""), RESTRICTED,
            data_dir=str(tmp_path_factory.mktemp("dx-es")),
        )
    finally:
        for index in INDICES:
            es().delete(f"/{index}")
        es().close()


def run(s: RealServer, source: str, query: str, **extra: Any) -> Any:
    """Runs a request.  A write is asked to be confirmed: the answer's token is sent back with the same request, as a client does
    (``ask=True`` stops at the question; ``confirmWrites`` is the old, ignored flag and is not sent)."""
    return execute_confirming(s, {"source": source, "query": query, **extra})


def browse(s: RealServer, source: str, obj: str, **extra: Any) -> Any:
    return s.post("/objects/browse", {"source": source, "object": obj, **extra})


class TestSourcesAndObjects:
    def test_declares_a_search_source_with_its_capabilities(self, s: RealServer) -> None:
        ro = next(x for x in s.get("/sources").json() if x["name"] == "ro")
        assert includes(ro, {"kind": "search", "terms": {"object": "index", "field": "field"}, "readOnly": True, "maxRows": 1000})
        assert includes(ro["capabilities"], {"objects": True, "describe": True, "browse": "page", "browseSort": True, "count": True, "explain": True, "cancel": "request"})

    def test_lists_indices_pages_them_and_searches_by_q(self, s: RealServer) -> None:
        all_ = s.get("/objects?source=ro&size=100").json()
        names = [o["name"] for o in all_["items"]]
        assert {"products", "logs-2026", "it_py_items"} <= set(names)
        assert all(not n.startswith(".") for n in names)
        products = next(o for o in all_["items"] if o["name"] == "products")
        assert includes(products, {"type": "index", "rows": 300})
        assert re.search(r"green|yellow|red", products["subtype"])
        p1 = s.get("/objects?source=ro&size=2&page=1").json()
        p2 = s.get("/objects?source=ro&size=2&page=2").json()
        assert len(p1["items"]) == 2
        assert p2["items"][0]["name"] != p1["items"][0]["name"]
        assert p1["total"] == all_["total"]
        assert [o["name"] for o in s.get("/objects?source=ro&q=LOGS").json()["items"]] == ["logs-2026"]

    def test_describes_an_index_fields_multi_fields_nested_fields_properties(self, s: RealServer) -> None:
        res = s.get("/objects/describe?source=ro&object=products").json()
        by_name = {f["name"]: f for f in res["fields"]}
        assert includes(res["fields"][0], {"name": "_id", "key": "primary"})
        assert by_name["name"]["type"] == "text"
        assert by_name["name.keyword"]["type"] == "keyword"
        assert by_name["category"]["type"] == "keyword"
        assert by_name["price"]["type"] == "float"
        assert by_name["contact.email"]["type"] == "keyword"
        assert by_name["added"]["type"] == "date"

        def prop(name: str) -> Any:
            return next((p["value"] for p in res["properties"] if p["name"].lower() == name), None)

        assert len(res["properties"]) > 2
        assert prop("documents") or prop("docs")
        assert len(res["sample"]["rows"]) > 0

    def test_answers_404_unknown_object_for_an_index_that_does_not_exist_or_is_not_a_plain_name(self, s: RealServer) -> None:
        for name in ["nope", "products/_search", "*", "_all", "products,logs-2026", "../_cluster/settings"]:
            res = s.get("/objects/describe?source=ro&object=" + quote(name, safe=""))
            assert res.status_code == 404, name
            assert res.json()["errorCode"] == "unknown_object"


class TestBrowseAndCount:
    def test_pages_and_counts(self, s: RealServer) -> None:
        p1 = browse(s, "ro", "products", page=1, size=10).json()
        assert includes(p1, {"success": True, "page": 1, "size": 10, "rowCount": 10, "total": 300})
        assert p1["columns"][:2] == ["_id", "name"]
        p3 = browse(s, "ro", "products", page=3, size=100).json()
        assert p3["rowCount"] == 100
        assert p3["rows"][0][0] != p1["rows"][0][0]
        assert includes(s.post("/objects/count", {"source": "ro", "object": "products"}).json(), {"object": "products", "count": 300, "estimated": False})

    def test_sorts_ascending_and_descending_a_text_field_by_its_keyword_sibling(self, s: RealServer) -> None:
        asc = browse(s, "ro", "products", size=3, sort={"field": "price", "descending": False}).json()
        desc = browse(s, "ro", "products", size=3, sort={"field": "price", "descending": True}).json()
        col = asc["columns"].index("price")
        assert [r[col] for r in asc["rows"]] == [1.25, 2.5, 3.75]
        assert [r[col] for r in desc["rows"]] == [375, 373.75, 372.5]
        by_name = browse(s, "ro", "products", size=3, sort={"field": "name"}).json()
        assert by_name["success"] is True
        name_col = by_name["columns"].index("name")
        assert [r[name_col] for r in by_name["rows"]] == ["Product 1", "Product 10", "Product 100"]
        by_name_desc = browse(s, "ro", "products", size=2, sort={"field": "name", "descending": True}).json()
        assert [r[name_col] for r in by_name_desc["rows"]] == ["Product 99", "Product 98"]
        assert browse(s, "ro", "products", sort={"field": "nope"}).json()["success"] is False

    def test_refuses_a_page_past_10000_documents_and_says_how_to_continue(self, s: RealServer) -> None:
        res = browse(s, "ro", "products", page=101, size=100).json()
        assert res["success"] is False
        assert "10,000" in res["error"]
        # the last page of 3,500 documents is the 35th, the 36th is empty
        assert includes(browse(s, "ro", "it_py_big", page=35, size=100).json(), {"success": True, "rowCount": 100, "total": 3500})
        assert includes(browse(s, "ro", "it_py_big", page=36, size=100).json(), {"success": True, "rowCount": 0})
        assert browse(s, "ro", "it_py_big", page=100, size=100).json()["success"] is True

    def test_keeps_nested_objects_as_objects_and_answers_dates_as_the_index_holds_them(self, s: RealServer) -> None:
        res = browse(s, "ro", "products", size=1, sort={"field": "price"}).json()
        assert res["rows"][0][res["columns"].index("contact")] == {"email": "p1@example.com"}
        assert res["rows"][0][res["columns"].index("added")] == "2026-01-02"

    def test_answers_unknown_object_for_an_index_that_is_not_listed(self, s: RealServer) -> None:
        res = browse(s, "ro", "nope")
        assert res.status_code == 404
        assert res.json()["errorCode"] == "unknown_object"


class TestExecute:
    def test_runs_a_search_and_answers_hits_and_aggregations_as_two_sets(self, s: RealServer) -> None:
        res = run(s, "ro", 'GET /products/_search\n{"query":{"term":{"category":"books"}},"size":3,"aggs":{"c":{"terms":{"field":"category"}}}}')
        assert len(res["results"]) == 2
        assert includes(res["results"][0], {"statement": "hits"})
        assert res["results"][0]["columns"][:3] == ["_id", "_index", "_score"]
        assert res["results"][0]["rowCount"] == 3
        assert includes(res["results"][1], {"statement": "aggregations", "columns": ["aggregation", "value"]})
        assert res["results"][1]["rows"][0][1]["buckets"][0] == {"key": "books", "doc_count": 100}

    def test_runs_count_cat_and_other_endpoints(self, s: RealServer) -> None:
        assert first_set(run(s, "ro", "GET /products/_count"))["rows"][0]
        cat = first_set(run(s, "ro", "GET _cat/indices"))
        assert "index" in cat["columns"]
        assert len(cat["rows"]) > 1
        assert "index" in first_set(run(s, "ro", "_cat/indices"))["columns"]

    def test_carries_values_json_cannot_a_long_above_2_53_scaled_floats_dates_binary_null_nested_arrays(self, s: RealServer) -> None:
        item = first_set(run(s, "ro", 'GET /it_py_values/_search\n{"query":{"match_all":{}}}'))
        row = dict(zip(item["columns"], item["rows"][0]))
        assert row["big"] == "9007199254740993"
        assert row["price"] == 12.34
        assert row["when"] == "2026-01-02T03:04:05.000Z"
        assert row["bin"] == "AQID"
        assert row["nothing"] is None
        assert row["nested"] == {"deep": {"list": [1, 2, None], "obj": {"x": 1}}}

    def test_answers_the_engine_error_for_a_bad_request_as_an_error(self, s: RealServer) -> None:
        res = run(s, "ro", 'GET /products/_search\n{"query":{"nope":{}}}')
        assert res["success"] is False
        assert re.search(r"nope|parsing", res["error"], re.IGNORECASE)
        missing = run(s, "ro", "GET /does-not-exist/_search")
        assert missing["success"] is False
        assert re.search(r"no such index|index_not_found", missing["error"], re.IGNORECASE)

    def test_stops_at_max_rows_and_pushes_the_cap_into_the_search(self, s: RealServer) -> None:
        item = first_set(run(s, "ro", 'GET /it_py_big/_search\n{"query":{"match_all":{}}}'))
        assert item["rowCount"] == 1000
        assert item["truncated"] is True

    def test_refuses_a_method_that_writes_on_the_read_only_source(self, s: RealServer) -> None:
        for query in [
            'PUT /it_py_items/_doc/x\n{"label":"x"}', 'POST /it_py_items/_doc\n{"label":"x"}', "DELETE /it_py_items",
            'POST /it_py_items/_delete_by_query\n{"query":{"match_all":{}}}', 'POST /it_py_items/_update_by_query\n{"query":{"match_all":{}}}',
        ]:
            assert includes(run(s, "ro", query), {"success": False, "errorCode": "read_only"}), query
        assert count("it_py_items") == 5


class TestWrites:
    def test_indexes_updates_and_deletes_documents_and_says_how_many(self, s: RealServer) -> None:
        assert run(s, "rw", 'POST /it_py_items/_doc?refresh=true\n{"label":"w1","qty":10}')["success"] is True
        run(s, "rw", 'PUT /it_py_items/_doc/w2?refresh=true\n{"label":"w2","qty":10}')
        assert count("it_py_items") == 7
        upd = run(s, "rw", 'POST /it_py_items/_update_by_query?refresh=true\n{"query":{"term":{"qty":10}},"script":{"source":"ctx._source.qty = 99","lang":"painless"}}')
        assert upd["success"] is True
        assert call("POST", "/it_py_items/_count", {"query": {"term": {"qty": 99}}})["count"] == 2
        assert run(s, "rw", 'POST /it_py_items/_delete_by_query?refresh=true\n{"query":{"term":{"qty":99}}}')["success"] is True
        assert count("it_py_items") == 5

    def test_asks_for_confirmation_then_runs_the_confirmed_request(self, s: RealServer) -> None:
        query = 'POST /it_py_items/_delete_by_query?refresh=true\n{"query":{"range":{"qty":{"lte":2}}}}'
        first = run(s, "rw", query, ask=True)
        assert includes(first, {"success": False, "errorCode": "confirmation_required"})
        assert isinstance(first["confirmation"]["statements"][0]["kind"], str)
        assert count("it_py_items") == 5
        assert run(s, "rw", query)["success"] is True
        assert count("it_py_items") == 3
        bulk("it_py_items", [(f"i{n}", {"label": f"row {n}", "qty": n}) for n in (1, 2)], True)

    def test_creates_and_deletes_an_index_through_the_explorer(self, s: RealServer) -> None:
        assert run(s, "rw", 'PUT /it_py_created\n{"mappings":{"properties":{"a":{"type":"keyword"}}}}')["success"] is True
        assert es().head("/it_py_created").status_code == 200
        assert run(s, "rw", "DELETE /it_py_created")["success"] is True
        assert es().head("/it_py_created").status_code == 404


class TestPolicyOnTheRestrictedSource:
    def test_lists_and_describes_only_the_allowed_indices(self, s: RealServer) -> None:
        listing = s.get("/objects?source=restricted&size=100").json()
        assert sorted(o["name"] for o in listing["items"]) == ["it_py_items", "products"]
        assert s.get("/objects/describe?source=restricted&object=logs-2026").status_code == 404
        assert browse(s, "restricted", "logs-2026").status_code == 404

    def test_refuses_a_request_on_an_index_outside_allowed_objects(self, s: RealServer) -> None:
        for query in ["GET /logs-2026/_search", "GET /_search", "GET /*/_search", "GET /products,logs-2026/_search", "GET _cat/indices", "GET /logs-*/_search"]:
            assert run(s, "restricted", query)["success"] is False, query
        assert run(s, "restricted", "GET /logs-2026/_search")["errorCode"] == "object_not_allowed"
        assert run(s, "restricted", "GET /products/_search")["success"] is True

    def test_masks_the_field_in_browse_execute_aggregation_free_searches_and_describe(self, s: RealServer) -> None:
        res = browse(s, "restricted", "products", size=2).json()
        assert "@example.com" not in json.dumps(res["rows"])
        assert res["rows"][0][res["columns"].index("contact")] == {"email": "***"}
        item = first_set(run(s, "restricted", 'GET /products/_search\n{"size":2}'))
        assert "@example.com" not in json.dumps(item["rows"])
        fields = first_set(run(s, "restricted", 'GET /products/_search\n{"size":1,"_source":false,"fields":["contact.email"]}'))
        assert "@example.com" not in json.dumps(fields)
        described = s.get("/objects/describe?source=restricted&object=products").json()
        assert next(f for f in described["fields"] if f["name"] == "contact.email")["masked"] is True
        assert "@example.com" not in json.dumps(described["sample"])


class TestExplain:
    def test_answers_the_rewritten_query_as_text_for_a_term_and_a_text_query(self, s: RealServer) -> None:
        term = s.post("/explain", {"source": "ro", "query": 'GET /products/_search\n{"query":{"term":{"category":"books"}}}'}).json()
        assert term["format"] == "text"
        assert "products" in term["text"]
        assert "category:books" in term["text"]
        assert term["raw"]["valid"] is True
        match = s.post("/explain", {"source": "ro", "query": 'GET /products/_search\n{"query":{"match":{"name":"product 5"}}}'}).json()
        assert "name:product" in match["text"]

    def test_refuses_a_request_that_is_not_a_search_and_does_not_run_anything(self, s: RealServer) -> None:
        before = count("it_py_items")
        res = s.post("/explain", {"source": "rw", "query": 'POST /it_py_items/_delete_by_query\n{"query":{"match_all":{}}}'})
        assert res.status_code == 200
        assert res.json()["success"] is False
        assert count("it_py_items") == before


class TestCancelAndTimeout:
    @pytest.fixture(autouse=True)
    def _settled(self) -> Iterator[None]:
        settle()
        yield
        settle()

    def test_stops_a_slow_search_on_post_cancel_and_the_cluster_stops_running_it(self, s: RealServer) -> None:
        request_id = rid("es")
        pending = s.background(lambda: s.post("/execute", {"source": "rw", "query": SLOW, "requestId": request_id}))
        assert wait_until(lambda: slow_tasks() > 0, 4)
        started = time.monotonic()
        assert s.post("/cancel", {"requestId": request_id}).status_code == 204
        res = pending.result(timeout=15).json()
        assert time.monotonic() - started < 3
        assert includes(res, {"success": False, "errorCode": "cancelled"})
        settle()

    def test_answers_404_for_a_request_id_that_is_not_running(self, s: RealServer) -> None:
        assert s.post("/cancel", {"requestId": rid("none")}).status_code == 404

    def test_answers_timeout_after_the_source_timeout_and_the_cluster_stopped_too(self, s: RealServer) -> None:
        started = time.monotonic()
        res = run(s, "short", SLOW)
        assert time.monotonic() - started < 4
        assert includes(res, {"success": False, "errorCode": "timeout"})
        settle()


class TestExport:
    def test_exports_a_search_as_csv_json_and_ndjson_more_hits_than_one_chunk(self, s: RealServer) -> None:
        body = {"source": "ro", "query": 'GET /it_py_big/_search\n{"query":{"match_all":{}},"sort":[{"n":"asc"}],"_source":["n","label"]}'}
        csv = s.download({**body, "format": "csv"})
        assert csv.status_code == 200
        assert "csv" in csv.headers["content-type"]
        assert csv.headers["x-qcli-export-max-rows"] == "100000"
        lines = text_of(csv).lstrip("﻿").strip().split("\r\n")
        # a search with a sort answers the sort values of each hit as a column
        assert lines[0] == "_id,_index,_score,n,label,sort"
        assert len(lines) == 3501
        parsed = json.loads(text_of(s.download({**body, "format": "json"})))
        assert len(parsed) == 3500
        assert includes(parsed[0], {"n": 1, "label": "big 1"})
        assert includes(parsed[3499], {"n": 3500, "label": "big 3500"})
        nd = text_of(s.download({**body, "format": "ndjson"})).strip().split("\n")
        assert len(nd) == 3500
        assert len({json.loads(line)["_id"] for line in nd}) == 3500

    def test_exports_a_whole_index(self, s: RealServer) -> None:
        res = s.download({"source": "ro", "object": "it_py_big", "format": "ndjson"})
        assert len(text_of(res).strip().split("\n")) == 3500

    def test_exports_a_long_above_2_53_exactly(self, s: RealServer) -> None:
        res = json.loads(text_of(s.download({"source": "ro", "query": 'GET /it_py_values/_search\n{"_source":["big"]}', "format": "json"})))
        assert res[0]["big"] == "9007199254740993"

    def test_stops_at_the_export_row_limit_and_says_which_limit_it_was(self, s: RealServer, tmp_path_factory: pytest.TempPathFactory) -> None:
        servers = real_server(
            DataExplorerLanguage.ELASTICSEARCH, lambda: ElasticsearchDataExplorerProvider(NODE or ""), {},
            data_dir=str(tmp_path_factory.mktemp("dx-es-cap")), common={"export_max_rows": 1200},
        )
        capped = next(servers)
        try:
            res = capped.download({"source": "ro", "query": 'GET /it_py_big/_search\n{"query":{"match_all":{}}}', "format": "ndjson"})
            assert res.status_code == 200
            assert res.headers["x-qcli-export-max-rows"] == "1200"
            assert len(text_of(res).strip().split("\n")) == 1200
        finally:
            servers.close()

    def test_refuses_to_export_a_request_that_is_not_a_read_on_the_writable_source_too(self, s: RealServer) -> None:
        before = count("it_py_items")
        res = s.download({"source": "rw", "query": 'POST /it_py_items/_delete_by_query\n{"query":{"match_all":{}}}', "format": "csv"})
        assert res.status_code == 200
        assert "json" in res.headers["content-type"]
        assert includes(json.loads(text_of(res)), {"success": False, "errorCode": "not_supported"})
        assert count("it_py_items") == before


# ── Access ──────────────────────────────────────────────────────────


@pytest.fixture(scope="module")
def access(tmp_path_factory: pytest.TempPathFactory) -> Iterator[RealServer]:
    yield from start_server_with(
        [
            (ElasticsearchDataExplorerProvider(NODE or ""), {"name": "es", "language": DataExplorerLanguage.ELASTICSEARCH}),
            (ElasticsearchDataExplorerProvider(NODE or ""), {"name": "allow", "language": DataExplorerLanguage.ELASTICSEARCH, "allowed_objects": ["products"]}),
        ],
        data_dir=str(tmp_path_factory.mktemp("dx-es-access")),
    )


class TestAccess:
    def test_has_no_diagram(self, access: RealServer) -> None:
        sources = access.get("/sources").json()
        assert includes(next(x for x in sources if x["name"] == "es")["capabilities"], {"relations": False, "access": True})
        res = access.get("/relations?source=es")
        assert res.status_code == 400
        assert res.json()["errorCode"] == "not_supported"

    def test_reports_a_cluster_without_security_everything_allowed(self, access: RealServer) -> None:
        res = access.get("/access?source=es&refresh=true").json()
        assert res["account"] == {"name": "(security disabled)", "superuser": True}
        assert res["server"]["product"] == "Elasticsearch"
        assert re.match(r"^\d+\.", res["server"]["version"])
        assert res["summary"] == {"read": "all", "write": "all", "ddl": "yes", "admin": "yes"}
        assert {"products", "logs-2026"} <= {o["object"] for o in res["objects"]["items"]}
        assert "Security is not enabled on this cluster: every request is allowed." in res["notes"]

    def test_lists_only_the_objects_allowed_objects_allows(self, access: RealServer) -> None:
        res = access.get("/access?source=allow&refresh=true").json()
        assert [o["object"] for o in res["objects"]["items"]] == ["products"]
