"""The data explorer against a real MongoDB, through the routes.  Runs only when ``DX_IT_MONGO`` holds a connection URI (for
example ``mongodb://127.0.0.1:27117``); uses the database ``demo`` with the sample collections ``customers`` (a NumberLong
``big`` above 2^53, a Decimal128 ``price``, dates, a nested ``address``, arrays), ``orders`` (an index on ``status``) and
``order items``.  Everything it creates is named ``it_py_...`` and is dropped at the end.  A port of the Node reference's
``data-explorer-real-mongo.test.ts``, case for case."""

from __future__ import annotations

import datetime
import json
import os
import re
import time
import uuid
from typing import Any, Iterator
from urllib.parse import quote

import pytest
from bson.binary import Binary
from bson.decimal128 import Decimal128
from bson.int64 import Int64
from bson.max_key import MaxKey
from bson.min_key import MinKey
from bson.objectid import ObjectId
from bson.timestamp import Timestamp
from pymongo import MongoClient

from qodalis_cli_data_explorer_mongo import MongoDataExplorerProvider
from qodalis_cli_server_abstractions import DataExplorerLanguage

from .dx_real_helpers import execute_confirming, RealServer, first_set, includes, real_server, rid, text_of, wait_until, start_server_with

URL = os.environ.get("DX_IT_MONGO")
DATABASE = "demo"
pytestmark = pytest.mark.skipif(not URL, reason="DX_IT_MONGO is not set")

COLLECTIONS = ["it_py_items", "it_py_big", "it_py_slow", "it_py_values", "it_py_created"]
RESTRICTED = {"allowed_objects": ["customers", "it_py_items"], "mask_columns": ["email", "address.zip"]}
SLOW = 'db.it_py_slow.aggregate([{$lookup: {from: "it_py_slow", localField: "n", foreignField: "m", as: "x"}}, {$count: "n"}])'


def database() -> Any:
    return client()[DATABASE]


_client: MongoClient[Any] | None = None


def client() -> MongoClient[Any]:
    global _client
    if _client is None:
        _client = MongoClient(URL)
    return _client


def count(collection: str, flt: dict[str, Any] | None = None) -> int:
    return int(database()[collection].count_documents(flt or {}))


def slow_ops() -> int:
    """The aggregations of the slow collection that the server is still running."""
    ops = list(client()["admin"].aggregate([{"$currentOp": {"allUsers": True}}, {"$match": {"ns": f"{DATABASE}.it_py_slow", "op": {"$in": ["command", "getmore"]}}}]))
    return sum(1 for o in ops if "$lookup" in json.dumps(o.get("command") or {}, default=str))


def slow_writes() -> int:
    """The updates of the slow collection that the server is still running."""
    return len(list(client()["admin"].aggregate([{"$currentOp": {"allUsers": True}}, {"$match": {"ns": f"{DATABASE}.it_py_slow", "op": "update"}}])))


@pytest.fixture(scope="module")
def s(tmp_path_factory: pytest.TempPathFactory) -> Iterator[RealServer]:
    for name in COLLECTIONS:
        database().drop_collection(name)
    database()["it_py_items"].insert_many([{"label": f"row {n}", "qty": n} for n in range(1, 6)])
    database()["it_py_big"].insert_many([{"n": i + 1, "label": f"big {i + 1}"} for i in range(3500)])
    database()["it_py_slow"].insert_many([{"n": i, "m": -i} for i in range(30000)])
    database()["it_py_values"].insert_one({
        "_id": ObjectId("64b7f0c2a1b2c3d4e5f60718"),
        "int": 7,
        "double": 1.5,
        "small": Int64(42),
        "big": Int64(9007199254740993),
        "negative": Int64(-9223372036854775808),
        "dec": Decimal128("12345678901234567890.123"),
        "when": datetime.datetime(2026, 1, 2, 3, 4, 5),
        "ts": Timestamp(7, 9),
        "lo": MinKey(),
        "hi": MaxKey(),
        "uuid": Binary.from_uuid(uuid.UUID("11111111-2222-4333-8444-555555555555")),
        "bin": Binary(bytes([1, 2, 3])),
        "re": re.compile("ab+", re.IGNORECASE),
        "nothing": None,
        "nested": {"deep": {"big": Int64(9007199254740993), "list": [Int64(9007199254740993), Decimal128("1.5"), {"d": datetime.datetime(2026, 1, 2)}]}},
    })
    try:
        yield from real_server(
            DataExplorerLanguage.JSON, lambda: MongoDataExplorerProvider(URL or "", DATABASE), RESTRICTED,
            data_dir=str(tmp_path_factory.mktemp("dx-mongo")),
        )
    finally:
        for name in COLLECTIONS:
            database().drop_collection(name)
        client().close()


def run(s: RealServer, source: str, query: str, **extra: Any) -> Any:
    """Runs a request.  A write is asked to be confirmed: the answer's token is sent back with the same request, as a client does
    (``ask=True`` stops at the question; ``confirmWrites`` is the old, ignored flag and is not sent)."""
    return execute_confirming(s, {"source": source, "query": query, **extra})


class TestSourcesAndObjects:
    def test_declares_a_document_source_with_its_capabilities(self, s: RealServer) -> None:
        ro = next(x for x in s.get("/sources").json() if x["name"] == "ro")
        assert includes(ro, {"kind": "document", "terms": {"object": "collection", "field": "field"}, "readOnly": True, "maxRows": 1000})
        assert includes(ro["capabilities"], {
            "objects": True, "describe": True, "browse": "page", "browseSort": True, "count": True, "explain": True,
            "cancel": "database", "multipleResults": False, "parameters": False,
        })

    def test_lists_collections_pages_them_and_searches_by_q(self, s: RealServer) -> None:
        all_ = s.get("/objects?source=ro&size=100").json()
        names = [o["name"] for o in all_["items"]]
        assert {"customers", "orders", "order items", "it_py_items"} <= set(names)
        assert includes(next(o for o in all_["items"] if o["name"] == "customers"), {"type": "collection", "rows": 120})
        p1 = s.get("/objects?source=ro&size=2&page=1").json()
        p2 = s.get("/objects?source=ro&size=2&page=2").json()
        assert len(p1["items"]) == 2
        assert p2["items"][0]["name"] != p1["items"][0]["name"]
        assert p1["total"] == all_["total"]
        search = s.get("/objects?source=ro&q=order").json()
        assert sorted(o["name"] for o in search["items"]) == ["order items", "orders"]

    def test_describes_a_collection_fields_inferred_from_a_sample_indexes_properties(self, s: RealServer) -> None:
        res = s.get("/objects/describe?source=ro&object=customers").json()
        by_name = {f["name"]: f for f in res["fields"]}
        assert includes(by_name["_id"], {"type": "objectId", "key": "primary"})
        assert by_name["big"]["type"] == "long"
        assert by_name["price"]["type"] == "decimal"
        assert by_name["joined"]["type"] == "date"
        assert by_name["address.city"]
        assert by_name["tags"]["type"] == "array"
        assert any(i["primary"] and ",".join(i["fields"]) == "_id" for i in res["indexes"])
        assert len(res["properties"]) > 0
        assert len(res["sample"]["rows"]) > 0
        orders = s.get("/objects/describe?source=ro&object=orders").json()
        assert any(i["name"] == "status_1" and ",".join(i["fields"]) == "status" for i in orders["indexes"])

    def test_describes_a_collection_whose_name_has_a_space(self, s: RealServer) -> None:
        res = s.get("/objects/describe?source=ro&object=" + quote("order items")).json()
        assert [f["name"] for f in res["fields"]] == ["_id", "note"]

    def test_answers_404_unknown_object_for_a_collection_that_does_not_exist_or_is_not_a_plain_name(self, s: RealServer) -> None:
        for name in ["nope", 'customers"; db.dropDatabase(); "', "system.indexes"]:
            res = s.get("/objects/describe?source=ro&object=" + quote(name))
            assert res.status_code == 404, name
            assert res.json()["errorCode"] == "unknown_object"


class TestBrowseAndCount:
    def test_pages_and_counts(self, s: RealServer) -> None:
        p1 = s.post("/objects/browse", {"source": "ro", "object": "customers", "page": 1, "size": 10}).json()
        assert includes(p1, {"success": True, "page": 1, "size": 10, "rowCount": 10, "total": 120, "columns": None})
        assert p1["rows"][0]["name"] == "Customer 1"
        p3 = s.post("/objects/browse", {"source": "ro", "object": "customers", "page": 3, "size": 50}).json()
        assert p3["rowCount"] == 20
        count_ = s.post("/objects/count", {"source": "ro", "object": "customers"}).json()
        assert includes(count_, {"object": "customers", "count": 120, "estimated": True})

    def test_sorts_ascending_and_descending(self, s: RealServer) -> None:
        asc = s.post("/objects/browse", {"source": "ro", "object": "it_py_big", "size": 3, "sort": {"field": "n"}}).json()
        desc = s.post("/objects/browse", {"source": "ro", "object": "it_py_big", "size": 3, "sort": {"field": "n", "descending": True}}).json()
        assert [r["n"] for r in asc["rows"]] == [1, 2, 3]
        assert [r["n"] for r in desc["rows"]] == [3500, 3499, 3498]
        bad = s.post("/objects/browse", {"source": "ro", "object": "it_py_big", "sort": {"field": "$where"}})
        assert bad.status_code == 200 and bad.json()["success"] is False

    def test_browses_a_name_with_a_space(self, s: RealServer) -> None:
        res = s.post("/objects/browse", {"source": "ro", "object": "order items", "size": 5}).json()
        assert res["rows"][0]["note"] == "name with a space"

    def test_carries_every_bson_type_as_json_can_64_bit_integers_exact_decimals_dates_binary_ids(self, s: RealServer) -> None:
        res = s.post("/objects/browse", {"source": "ro", "object": "it_py_values"}).json()
        assert res["rows"][0] == {
            "_id": "64b7f0c2a1b2c3d4e5f60718",
            "int": 7,
            "double": 1.5,
            "small": 42,
            "big": "9007199254740993",
            "negative": "-9223372036854775808",
            "dec": "12345678901234567890.123",
            "when": "2026-01-02T03:04:05.000Z",
            "ts": {"$timestamp": {"t": 7, "i": 9}},
            "lo": {"$minKey": 1},
            "hi": {"$maxKey": 1},
            "uuid": "11111111-2222-4333-8444-555555555555",
            "bin": {"$binary": "AQID", "size": 3},
            "re": {"$regex": "ab+", "$options": "i"},
            "nothing": None,
            "nested": {"deep": {"big": "9007199254740993", "list": ["9007199254740993", "1.5", {"d": "2026-01-02T00:00:00.000Z"}]}},
        }

    def test_answers_unknown_object_for_a_collection_that_is_not_listed(self, s: RealServer) -> None:
        res = s.post("/objects/browse", {"source": "ro", "object": "nope", "size": 3})
        assert res.status_code == 404
        assert res.json()["errorCode"] == "unknown_object"


class TestExecute:
    def test_runs_a_read(self, s: RealServer) -> None:
        item = first_set(run(s, "ro", "db.customers.find({'address.city': 'Oslo'}).sort({name: 1}).limit(2)"))
        assert item["columns"] is None
        assert item["rowCount"] == 2
        assert item["rows"][0]["address"]["city"] == "Oslo"

    def test_carries_a_number_long_a_decimal128_a_date_and_an_object_id_exact(self, s: RealServer) -> None:
        item = first_set(run(s, "ro", "db.customers.find({}, {name: 1, big: 1, price: 1, joined: 1}).sort({name: 1}).limit(1)"))
        row = item["rows"][0]
        assert re.fullmatch(r"[0-9a-f]{24}", row.pop("_id"))
        assert row == {"name": "Customer 1", "big": "9007199254740993", "price": "19.99", "joined": "2025-01-01T00:00:00.000Z"}
        values = first_set(run(s, "ro", "db.it_py_values.findOne({})"))
        assert values["rows"][0]["big"] == "9007199254740993"
        assert values["rows"][0]["nested"]["deep"]["list"][0] == "9007199254740993"
        agg = first_set(run(s, "ro", "db.it_py_values.aggregate([{$project: {big: 1, nested: 1}}])"))
        assert agg["rows"][0]["nested"]["deep"]["big"] == "9007199254740993"
        distinct = first_set(run(s, "ro", "db.it_py_values.distinct('big')"))
        assert distinct["rows"] == [{"value": "9007199254740993"}]

    def test_runs_counts_and_aggregations(self, s: RealServer) -> None:
        assert first_set(run(s, "ro", "db.customers.countDocuments({})"))["rows"] == [[120]]
        agg = first_set(run(s, "ro", 'db.orders.aggregate([{$group: {_id: "$status", n: {$sum: 1}}}, {$sort: {_id: 1}}])'))
        assert sum(r["n"] for r in agg["rows"]) == 600

    def test_refuses_a_script_of_several_statements_and_a_source_of_parameters(self, s: RealServer) -> None:
        assert run(s, "ro", "db.customers.find({}); db.orders.find({})")["success"] is False

    def test_does_not_run_javascript_in_an_argument(self, s: RealServer) -> None:
        for query in [
            'db.customers.find({$where: "sleep(1000)"})',
            "db.customers.find({a: (() => 1)()})",
            'db.customers.aggregate([{$project: {x: {$function: {body: "function(){return 1}", args: [], lang: "js"}}}}])',
        ]:
            assert run(s, "ro", query)["success"] is False, query

    def test_stops_reading_at_max_rows_and_does_not_ask_the_database_for_the_rest(self, s: RealServer) -> None:
        started = time.monotonic()
        item = first_set(run(s, "ro", "db.it_py_big.find({})"))
        assert item["rowCount"] == 1000
        assert item["truncated"] is True
        assert time.monotonic() - started < 5
        agg = first_set(run(s, "ro", "db.it_py_big.aggregate([{$match: {}}])"))
        assert agg["rowCount"] == 1000
        assert agg["truncated"] is True


class TestWrites:
    def test_inserts_updates_and_deletes_with_affected_counts(self, s: RealServer) -> None:
        ins = run(s, "rw", "db.it_py_items.insertMany([{label: 'w1', qty: 10}, {label: 'w2', qty: 10}, {label: 'w3', qty: 11}])")
        assert includes(ins, {"success": True, "affectedRows": 3})
        one = run(s, "rw", "db.it_py_items.insertOne({label: 'w4', qty: 12})")
        assert includes(one, {"success": True, "affectedRows": 1})
        assert run(s, "rw", "db.it_py_items.updateMany({qty: 10}, {$set: {qty: 99}})")["affectedRows"] == 2
        assert count("it_py_items", {"qty": 99}) == 2
        assert run(s, "rw", "db.it_py_items.deleteMany({label: {$regex: '^w'}})")["affectedRows"] == 4
        assert count("it_py_items") == 5

    def test_asks_for_confirmation_then_runs_the_confirmed_request(self, s: RealServer) -> None:
        query = "db.it_py_items.updateMany({qty: {$lte: 5}}, {$inc: {qty: 100}})"
        first = run(s, "rw", query, ask=True)
        assert includes(first, {"success": False, "errorCode": "confirmation_required"})
        statement = first["confirmation"]["statements"][0]
        assert isinstance(statement["kind"], str) and statement["object"] == "it_py_items"
        assert count("it_py_items", {"qty": {"$gt": 100}}) == 0
        second = run(s, "rw", query)
        assert includes(second, {"success": True, "affectedRows": 5})
        database()["it_py_items"].update_many({"qty": {"$gt": 100}}, {"$inc": {"qty": -100}})

    def test_refuses_a_write_on_the_read_only_source_and_leaves_the_data_alone(self, s: RealServer) -> None:
        def snapshot() -> list[Any]:
            return list(database()["it_py_items"].find({}, {"_id": 0}).sort("qty", 1))

        before = snapshot()
        for query in [
            "db.it_py_items.insertOne({label: 'x'})", "db.it_py_items.updateMany({}, {$set: {qty: 0}})", "db.it_py_items.deleteMany({})",
            "db.it_py_items.drop()", "db.it_py_items.aggregate([{$match: {}}, {$out: 'it_py_created'}])",
        ]:
            assert run(s, "ro", query)["success"] is False, query
        assert snapshot() == before
        assert "it_py_created" not in database().list_collection_names()


class TestPolicyOnTheRestrictedSource:
    def test_lists_and_describes_only_the_allowed_collections(self, s: RealServer) -> None:
        listing = s.get("/objects?source=restricted&size=100").json()
        assert sorted(o["name"] for o in listing["items"]) == ["customers", "it_py_items"]
        assert s.get("/objects/describe?source=restricted&object=orders").status_code == 404
        assert s.post("/objects/browse", {"source": "restricted", "object": "orders"}).status_code == 404

    def test_refuses_a_query_on_a_collection_outside_allowed_objects(self, s: RealServer) -> None:
        for query in [
            "db.orders.find({})", "db.getCollection('orders').find({})",
            'db.customers.aggregate([{$lookup: {from: "orders", localField: "x", foreignField: "y", as: "o"}}])',
        ]:
            assert includes(run(s, "restricted", query), {"success": False}), query
        assert run(s, "restricted", "db.orders.find({})")["errorCode"] == "object_not_allowed"

    def test_masks_the_fields_in_browse_execute_and_describe(self, s: RealServer) -> None:
        browse = s.post("/objects/browse", {"source": "restricted", "object": "customers", "size": 2}).json()
        assert [r["email"] for r in browse["rows"]] == ["***", "***"]
        assert browse["rows"][0]["address"] == {"city": "Oslo", "zip": "***"}
        assert browse["rows"][0]["name"] == "Customer 1"
        exec_ = first_set(run(s, "restricted", "db.customers.find({}).sort({name: 1}).limit(2)"))
        assert [r["email"] for r in exec_["rows"]] == ["***", "***"]
        assert "@example.com" not in json.dumps(exec_["rows"])
        projected = run(s, "restricted", "db.customers.find({}, {email: 1}).limit(1)")
        assert "@example.com" not in json.dumps(projected)
        described = s.get("/objects/describe?source=restricted&object=customers").json()
        assert next(f for f in described["fields"] if f["name"] == "email")["masked"] is True
        assert "@example.com" not in json.dumps(described["sample"])

    def test_allows_a_filter_on_a_masked_field_and_still_masks_the_answer(self, s: RealServer) -> None:
        res = run(s, "restricted", "db.customers.find({email: 'c1@example.com'})")
        assert res["success"] is True
        assert [r["email"] for r in first_set(res)["rows"]] == ["***"]


class TestExplain:
    def test_answers_a_plan_tree_for_an_indexed_query_and_for_a_collection_scan(self, s: RealServer) -> None:
        indexed = s.post("/explain", {"source": "ro", "query": "db.orders.find({status: 'paid'})"}).json()
        assert indexed["format"] == "tree"
        assert "IXSCAN" in json.dumps(indexed["plan"])
        assert "status_1" in json.dumps(indexed["plan"])
        plain = s.post("/explain", {"source": "ro", "query": "db.orders.find({total: 5})"}).json()
        assert "COLLSCAN" in json.dumps(plain["plan"])
        assert "IXSCAN" not in json.dumps(plain["plan"])
        assert plain["raw"]["queryPlanner"]

    def test_does_not_run_the_statement(self, s: RealServer) -> None:
        before = count("it_py_items")
        res = s.post("/explain", {"source": "rw", "query": "db.it_py_items.deleteMany({})"})
        assert res.json().get("success") is False or res.status_code == 200
        assert count("it_py_items") == before


class TestCancelAndTimeout:
    def test_stops_a_slow_aggregation_on_cancel_and_the_database_stops_running_it(self, s: RealServer) -> None:
        request_id = rid("mongo")
        pending = s.background(lambda: s.post("/execute", {"source": "rw", "query": SLOW, "requestId": request_id}))
        assert wait_until(lambda: slow_ops() > 0, 4)
        started = time.monotonic()
        assert s.post("/cancel", {"requestId": request_id}).status_code == 204
        res = pending.result(timeout=15).json()
        assert time.monotonic() - started < 5
        assert includes(res, {"success": False, "errorCode": "cancelled"})
        assert wait_until(lambda: slow_ops() == 0, 10, 0.25)

    def test_answers_404_for_a_request_id_that_is_not_running(self, s: RealServer) -> None:
        assert s.post("/cancel", {"requestId": rid("none")}).status_code == 404

    def test_answers_timeout_after_the_source_timeout_and_the_database_stopped_too(self, s: RealServer) -> None:
        started = time.monotonic()
        res = run(s, "short", SLOW)
        assert time.monotonic() - started < 5
        assert includes(res, {"success": False, "errorCode": "timeout"})
        assert wait_until(lambda: slow_ops() == 0, 10, 0.25)


class TestTimeoutOfAWrite:
    def test_stops_a_slow_write_at_the_source_timeout_and_the_database_stopped_it_too_the_write_carries_the_time_limit(self, s: RealServer) -> None:
        started = time.monotonic()
        res = run(s, "short", 'db.it_py_slow.updateMany({$where: "sleep(1) || true"}, {$set: {w: 1}})')
        assert time.monotonic() - started < 5
        assert includes(res, {"success": False, "errorCode": "timeout"})
        assert wait_until(lambda: slow_writes() == 0, 10, 0.25)


class TestExport:
    def test_exports_a_query_as_csv_json_and_ndjson_more_rows_than_one_chunk(self, s: RealServer) -> None:
        body = {"source": "ro", "query": "db.it_py_big.find({}, {_id: 0, n: 1, label: 1}).sort({n: 1})"}
        csv = s.download({**body, "format": "csv"})
        assert csv.status_code == 200
        assert "csv" in csv.headers["content-type"]
        assert csv.headers["x-qcli-export-max-rows"] == "100000"
        lines = text_of(csv).lstrip("﻿").strip().split("\r\n")
        assert lines[0] == "n,label"
        assert len(lines) == 3501
        assert lines[3500] == "3500,big 3500"
        parsed = json.loads(text_of(s.download({**body, "format": "json"})))
        assert len(parsed) == 3500
        assert parsed[3499] == {"n": 3500, "label": "big 3500"}
        nd = text_of(s.download({**body, "format": "ndjson"})).strip().split("\n")
        assert len(nd) == 3500
        assert json.loads(nd[0]) == {"n": 1, "label": "big 1"}

    def test_exports_a_whole_object(self, s: RealServer) -> None:
        res = s.download({"source": "ro", "object": "it_py_big", "format": "ndjson"})
        assert res.status_code == 200
        assert len(text_of(res).strip().split("\n")) == 3500

    def test_exports_exact_64_bit_integers_and_decimals(self, s: RealServer) -> None:
        res = json.loads(text_of(s.download({"source": "ro", "query": "db.it_py_values.find({}, {_id: 0, big: 1, dec: 1})", "format": "json"})))
        assert res == [{"big": "9007199254740993", "dec": "12345678901234567890.123"}]

    def test_stops_at_the_export_row_limit_and_says_which_limit_it_was(self, s: RealServer, tmp_path_factory: pytest.TempPathFactory) -> None:
        servers = real_server(
            DataExplorerLanguage.JSON, lambda: MongoDataExplorerProvider(URL or "", DATABASE), {},
            data_dir=str(tmp_path_factory.mktemp("dx-mongo-cap")), common={"export_max_rows": 1200},
        )
        capped = next(servers)
        try:
            res = capped.download({"source": "ro", "query": "db.it_py_big.find({}).sort({n: 1})", "format": "ndjson"})
            assert res.status_code == 200
            assert res.headers["x-qcli-export-max-rows"] == "1200"
            assert len(text_of(res).strip().split("\n")) == 1200
        finally:
            servers.close()

    def test_refuses_to_export_a_statement_that_is_not_a_read_on_the_writable_source_too(self, s: RealServer) -> None:
        before = count("it_py_items")
        res = s.download({"source": "rw", "query": "db.it_py_items.deleteMany({})", "format": "csv"})
        assert res.status_code == 200
        assert "json" in res.headers["content-type"]
        assert includes(json.loads(text_of(res)), {"success": False, "errorCode": "not_supported"})
        assert count("it_py_items") == before


# ── Access ──────────────────────────────────────────────────────────


@pytest.fixture(scope="module")
def access(tmp_path_factory: pytest.TempPathFactory) -> Iterator[RealServer]:
    yield from start_server_with(
        [
            (MongoDataExplorerProvider(URL or "", DATABASE), {"name": "mongo", "language": DataExplorerLanguage.JSON}),
            (MongoDataExplorerProvider(URL or "", DATABASE), {"name": "allow", "language": DataExplorerLanguage.JSON, "allowed_objects": ["customers"]}),
        ],
        data_dir=str(tmp_path_factory.mktemp("dx-mongo-access")),
    )


class TestAccess:
    def test_has_no_diagram_no_declared_relations_and_says_so(self, access: RealServer) -> None:
        sources = access.get("/sources").json()
        assert includes(next(x for x in sources if x["name"] == "mongo")["capabilities"], {"relations": False, "access": True})
        res = access.get("/relations?source=mongo")
        assert res.status_code == 400
        assert res.json()["errorCode"] == "not_supported"

    def test_reports_a_connection_without_authentication_everything_allowed(self, access: RealServer) -> None:
        res = access.get("/access?source=mongo&refresh=true").json()
        assert res["account"] == {"name": "(no authentication)", "database": DATABASE, "superuser": True}
        assert res["server"]["product"] == "MongoDB"
        assert res["summary"] == {"read": "all", "write": "all", "ddl": "yes", "admin": "yes"}
        assert {"customers", "orders", "order items"} <= {o["object"] for o in res["objects"]["items"]}
        assert "find" in res["objects"]["items"][0]["privileges"]
        assert "not authenticated" in res["notes"][0]

    def test_lists_only_the_objects_allowed_objects_allows(self, access: RealServer) -> None:
        res = access.get("/access?source=allow&refresh=true").json()
        assert [o["object"] for o in res["objects"]["items"]] == ["customers"]


class TestFinalFixes:
    """A sort on a masked field is refused, and a projection never collides on a path and its sub-path."""

    def test_a_sort_on_a_masked_field_or_its_parent_is_refused_with_masked_column(self, s: RealServer) -> None:
        for field in ("email", "address.zip", "address"):
            res = s.post("/objects/browse", {"source": "restricted", "object": "customers", "size": 2, "sort": {"field": field}})
            assert includes(res.json(), {"success": False, "errorCode": "masked_column"}), (field, res.text)
        ok = s.post("/objects/browse", {"source": "restricted", "object": "customers", "size": 2, "sort": {"field": "name"}})
        assert ok.json().get("success", True) is not False and len(ok.json()["rows"]) == 2

    def test_a_browse_over_a_path_and_its_sub_paths_does_not_collide(self) -> None:
        import asyncio

        from qodalis_cli_server_abstractions import (
            DataExplorerBrowseRequest,
            DataExplorerObject,
            DataExplorerOperationContext,
            DataExplorerProviderOptions,
        )

        name = "it_pyf_nested"
        database().drop_collection(name)
        try:
            database()[name].insert_many([{"a": {"b": 1, "c": 2, "d": {"e": 3, "f": 4}}, "secret": {"x": 9, "y": 8}, "n": i} for i in range(3)])
            options = DataExplorerProviderOptions(
                name="rw", description="d", language=DataExplorerLanguage.JSON, read_only=True,
                drop_columns=["a.b", "a.d.e"], mask_columns=["secret.x"],
            )
            fields = ["a", "a.b", "a.c", "a.d", "a.d.e", "a.d.f", "secret", "secret.x", "secret.y", "n"]
            result = asyncio.run(
                MongoDataExplorerProvider(URL or "", DATABASE).browse_object_async(
                    DataExplorerObject(name=name, label=name, type="collection"), DataExplorerBrowseRequest(object=name, size=5), fields,
                    DataExplorerOperationContext(options=options, max_rows=1000, signal=None),
                )
            )
            assert result.row_count == 3 and all("a" in r and "secret" in r for r in result.rows)
        finally:
            database().drop_collection(name)
