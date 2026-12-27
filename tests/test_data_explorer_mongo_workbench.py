"""The MongoDB provider of the data explorer workbench: the value rules (BSON types as the data explorer sends them), field
inference, plans, and the provider on a fake Motor client (the row cap that is pushed to the cursor, the bound every call
carries, and the kill of a cancelled operation by its comment).  The same behaviour against a real server is in
``tests/integration/test_data_explorer_real_mongo.py``."""

from __future__ import annotations

import asyncio
import datetime
import os
import re
import sys
import uuid
from typing import Any

import pytest

pytest.importorskip("bson", reason="the BSON codec (pymongo) is not installed")

from bson.binary import Binary  # noqa: E402
from bson.code import Code  # noqa: E402
from bson.decimal128 import Decimal128  # noqa: E402
from bson.int64 import Int64  # noqa: E402
from bson.max_key import MaxKey  # noqa: E402
from bson.min_key import MinKey  # noqa: E402
from bson.objectid import ObjectId  # noqa: E402
from bson.timestamp import Timestamp  # noqa: E402

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "plugins", "data-explorer-mongo"))

import qodalis_cli_data_explorer_mongo.mongo_provider as mp  # noqa: E402
from qodalis_cli_data_explorer_mongo.mongo_support import (  # noqa: E402
    bson_type_of,
    compact_json,
    describe_index,
    infer_fields,
    plan_of,
    to_driver_value,
    to_plain_value,
)
from qodalis_cli_server_abstractions import (  # noqa: E402
    DataExplorerExecutionContext,
    DataExplorerLanguage,
    DataExplorerOperationContext,
    DataExplorerProviderOptions,
)


def options(**changes: Any) -> DataExplorerProviderOptions:
    values: dict[str, Any] = {"name": "mg", "description": "d", "language": DataExplorerLanguage.JSON, "read_only": True, "timeout": 4000}
    values.update(changes)
    return DataExplorerProviderOptions(**values)


def context(query: str, signal: Any = None, max_rows: int | None = 3, **changes: Any) -> DataExplorerExecutionContext:
    return DataExplorerExecutionContext(query=query, parameters={}, options=options(**changes), signal=signal, max_rows=max_rows)


class TestValues:
    def test_every_bson_type_becomes_what_json_can_carry(self) -> None:
        when = datetime.datetime(2026, 1, 2, 3, 4, 5)
        assert to_plain_value({
            "id": ObjectId("64b7f0c2a1b2c3d4e5f60718"), "small": Int64(42), "big": Int64(9007199254740993), "dec": Decimal128("12.50"),
            "when": when, "ts": Timestamp(7, 9), "lo": MinKey(), "hi": MaxKey(),
            "uuid": Binary.from_uuid(uuid.UUID("11111111-2222-4333-8444-555555555555")), "bin": Binary(b"\x01\x02"),
            "re": re.compile("ab+", re.IGNORECASE), "code": Code("x = 1"), "list": [Int64(1), {"d": Decimal128("1")}],
        }) == {
            "id": "64b7f0c2a1b2c3d4e5f60718", "small": 42, "big": 9007199254740993, "dec": "12.50", "when": when,
            "ts": {"$timestamp": {"t": 7, "i": 9}}, "lo": {"$minKey": 1}, "hi": {"$maxKey": 1},
            "uuid": "11111111-2222-4333-8444-555555555555", "bin": b"\x01\x02", "re": {"$regex": "ab+", "$options": "i"},
            "code": {"$code": "x = 1"}, "list": [1, {"d": "1"}],
        }

    def test_the_parsers_extended_json_becomes_driver_values(self) -> None:
        value = to_driver_value({"_id": {"$oid": "64b7f0c2a1b2c3d4e5f60718"}, "n": {"$numberLong": "9007199254740993"}, "d": {"$numberDecimal": "1.5"}, "t": {"$date": "2026-01-02T00:00:00Z"}})
        assert isinstance(value["_id"], ObjectId) and value["n"] == Int64(9007199254740993) and isinstance(value["d"], Decimal128)
        assert value["t"].year == 2026

    def test_a_wrapper_with_a_bad_value_is_reported_in_the_queries_words(self) -> None:
        with pytest.raises(ValueError, match="Invalid value in the query"):
            to_driver_value({"_id": {"$oid": "zzz"}})

    def test_type_names_tell_a_long_from_an_int(self) -> None:
        assert [bson_type_of(v) for v in (1, Int64(1), 1.5, Decimal128("1"), True, None, "s", [1], ObjectId(), Binary(b"x"), {})] == [
            "int", "long", "double", "decimal", "bool", "null", "string", "array", "objectId", "binData", "object",
        ]
        assert [bson_type_of(v) for v in (Code("x = 1"), re.compile("a"), Timestamp(1, 2), MinKey(), MaxKey())] == ["javascript", "regex", "timestamp", "minKey", "maxKey"]

    def test_compact_json_cuts_a_long_value(self) -> None:
        assert compact_json({"a": 1}) == '{"a":1}'
        assert compact_json({"a": "x" * 400}).endswith("...") and len(compact_json({"a": "x" * 400})) == 303


class TestFields:
    def test_infers_types_nullability_and_one_level_of_nested_keys(self) -> None:
        fields = infer_fields([
            {"_id": 1, "name": "a", "address": {"city": "Oslo"}, "tags": ["x"]},
            {"_id": 2, "name": None, "address": {"city": "Rome", "zip": "1"}},
        ])
        by_name = {f.name: f for f in fields}
        assert by_name["_id"].key == "primary" and by_name["_id"].type == "int"
        assert by_name["name"].nullable is True and by_name["name"].type == "null|string"
        assert by_name["address.city"].nullable is False and by_name["address.zip"].nullable is True
        assert by_name["tags"].nullable is True and by_name["tags"].type == "array"

    def test_describes_an_index(self) -> None:
        index = describe_index({"name": "status_1", "key": {"status": 1}, "unique": True})
        assert (index.name, index.fields, index.unique) == ("status_1", ["status"], True)
        assert describe_index({"name": "t_text", "key": {"_fts": "text", "_ftsx": 1}, "weights": {"title": 1}}).type == "text"


class TestPlans:
    def test_reads_find_plans_as_stage_trees(self) -> None:
        tree = plan_of({"queryPlanner": {"winningPlan": {"stage": "FETCH", "inputStage": {"stage": "IXSCAN", "indexName": "status_1"}}}})
        assert tree.label == "FETCH" and tree.children[0].label == "IXSCAN" and tree.children[0].detail == "status_1"
        scan = plan_of({"queryPlanner": {"winningPlan": {"stage": "COLLSCAN", "filter": {"total": 5}}}})
        assert scan.label == "COLLSCAN" and scan.detail == '{"total":5}'

    def test_an_aggregate_has_a_node_per_stage_the_last_being_the_root(self) -> None:
        tree = plan_of({"stages": [{"$cursor": {"queryPlanner": {"winningPlan": {"stage": "COLLSCAN"}}}}, {"$group": {"_id": "$a"}}]})
        assert tree.label == "$group" and tree.children[0].label == "$cursor" and tree.children[0].children[0].label == "COLLSCAN"


class FakeCursor:
    def __init__(self, docs: list[Any], log: list[Any]) -> None:
        self.docs, self.log, self.closed = docs, log, False
        self._limit: int | None = None

    def sort(self, spec: Any) -> "FakeCursor":
        self.log.append(("sort", spec))
        return self

    def skip(self, n: int) -> "FakeCursor":
        self.log.append(("skip", n))
        return self

    def limit(self, n: int) -> "FakeCursor":
        self.log.append(("limit", n))
        self._limit = n
        return self

    def __aiter__(self) -> "FakeCursor":
        return self

    async def __anext__(self) -> Any:
        if self._limit is not None and self._limit <= 0 or not self.docs:
            raise StopAsyncIteration
        if self._limit is not None:
            self._limit -= 1
        self.log.append(("pull",))
        return self.docs.pop(0)

    async def close(self) -> None:
        self.closed = True

    async def to_list(self, _n: Any) -> list[Any]:
        docs, self.docs = self.docs, []
        return docs


class FakeCollection:
    def __init__(self, client: "FakeClient", docs: list[Any]) -> None:
        self.client, self.docs = client, docs

    def find(self, flt: Any = None, **kwargs: Any) -> FakeCursor:
        self.client.log.append(("find", flt, kwargs))
        cursor = FakeCursor(list(self.docs), self.client.log)
        self.client.cursors.append(cursor)
        return cursor

    def aggregate(self, pipeline: Any, **kwargs: Any) -> FakeCursor:
        self.client.log.append(("aggregate", pipeline, kwargs))
        if self.client.hang is not None:
            return HangingCursor(self.client)  # type: ignore[return-value]
        return FakeCursor(list(self.docs), self.client.log)

    async def count_documents(self, flt: Any, **kwargs: Any) -> int:
        self.client.log.append(("count_documents", flt, kwargs))
        return len(self.docs)


class HangingCursor:
    def __init__(self, client: "FakeClient") -> None:
        self.client = client

    def __aiter__(self) -> "HangingCursor":
        return self

    async def __anext__(self) -> Any:
        assert self.client.hang is not None
        self.client.hang.set()
        await asyncio.sleep(60)

    async def close(self) -> None:
        return None


class FakeDb:
    def __init__(self, client: "FakeClient") -> None:
        self.client = client

    def __getitem__(self, name: str) -> FakeCollection:
        return FakeCollection(self.client, self.client.docs)

    def list_collections(self, **kwargs: Any) -> Any:
        self.client.log.append(("list_collections", kwargs))

        async def go() -> FakeCursor:
            return FakeCursor([{"name": "customers", "type": "collection"}, {"name": "v", "type": "view"}], self.client.log)

        # the newer drivers answer an awaitable of a cursor, the older ones the cursor itself
        return go() if self.client.awaitable_collections else FakeCursor([{"name": "customers", "type": "collection"}], self.client.log)


class FakeAdmin:
    def __init__(self, client: "FakeClient") -> None:
        self.client = client

    def aggregate(self, pipeline: Any) -> FakeCursor:
        self.client.log.append(("currentOp", pipeline))
        return FakeCursor([{"opid": 99}], self.client.log)

    async def command(self, command: Any) -> Any:
        self.client.log.append(("command", command))
        return {"ok": 1}


class FakeClient:
    instances: list["FakeClient"] = []
    docs: list[Any] = []
    hang: asyncio.Event | None = None
    awaitable_collections = True

    def __init__(self, _uri: str) -> None:
        self.log: list[Any] = []
        self.cursors: list[FakeCursor] = []
        self.closed = False
        FakeClient.instances.append(self)

    def __getitem__(self, _name: str) -> FakeDb:
        return FakeDb(self)

    def get_database(self, _name: str) -> FakeAdmin:
        return FakeAdmin(self)

    def close(self) -> None:
        self.closed = True


@pytest.fixture
def clients(monkeypatch: pytest.MonkeyPatch) -> list[FakeClient]:
    FakeClient.instances = []
    FakeClient.docs = [{"_id": ObjectId("64b7f0c2a1b2c3d4e5f60718"), "n": Int64(i)} for i in range(10)]
    FakeClient.hang = None
    FakeClient.awaitable_collections = True
    monkeypatch.setattr(mp, "AsyncIOMotorClient", FakeClient)
    return FakeClient.instances


class TestExecute:
    async def test_asks_the_cursor_for_one_past_the_cap_and_reads_no_more(self, clients: list[FakeClient]) -> None:
        result = await mp.MongoDataExplorerProvider("mongodb://x", "demo").execute_async(context("db.c.find({}).sort({n: 1})", max_rows=3))
        log = clients[0].log
        assert result.success and result.row_count == 3 and result.truncated is True and result.columns is None
        assert ("limit", 4) in log and log.count(("pull",)) == 4
        find = next(e for e in log if e[0] == "find")
        # every call carries the time bound and a comment, so a cancel can find the operation
        assert find[2]["max_time_ms"] == 4000 and str(find[2]["comment"]).startswith("qcli-data-explorer-")
        assert result.rows[0]["_id"] == "64b7f0c2a1b2c3d4e5f60718" and result.rows[0]["n"] == 0 and clients[0].closed

    async def test_a_count_and_an_aggregate_carry_the_bound_too(self, clients: list[FakeClient]) -> None:
        provider = mp.MongoDataExplorerProvider("mongodb://x", "demo")
        count = await provider.execute_async(context("db.c.countDocuments({})"))
        assert count.rows == [[10]]
        await provider.execute_async(context("db.c.aggregate([{$match: {}}])"))
        agg = next(e for e in clients[1].log if e[0] == "aggregate")
        assert agg[2]["maxTimeMS"] == 4000 and agg[2]["batchSize"] == 4

    async def test_a_query_that_is_code_is_refused_with_the_parsers_words(self, clients: list[FakeClient]) -> None:
        result = await mp.MongoDataExplorerProvider("mongodb://x", "demo").execute_async(context("db.c.find({a: (() => 1)()})"))
        assert result.success is False and "Arguments are data, not code" in (result.error or "")

    async def test_collections_listing_works_with_an_awaitable_or_a_cursor(self, clients: list[FakeClient]) -> None:
        provider = mp.MongoDataExplorerProvider("mongodb://x", "demo")
        for awaitable in (True, False):
            FakeClient.awaitable_collections = awaitable
            result = await provider.execute_async(context("show collections"))
            assert result.success and result.rows[0] == {"name": "customers", "type": "collection"}

    async def test_a_bad_object_id_is_reported_not_raised(self, clients: list[FakeClient]) -> None:
        result = await mp.MongoDataExplorerProvider("mongodb://x", "demo").execute_async(context('db.c.find({_id: ObjectId("zzz")})'))
        assert result.success is False and result.error


class TestCancel:
    async def test_a_cancel_closes_the_cursors_and_kills_the_operation_by_its_comment_on_a_second_client(self, clients: list[FakeClient]) -> None:
        hang = asyncio.Event()
        FakeClient.hang = hang
        signal = asyncio.Event()
        task = asyncio.ensure_future(mp.MongoDataExplorerProvider("mongodb://x", "demo").execute_async(context("db.c.aggregate([{$match: {}}])", signal=signal)))
        await hang.wait()
        signal.set()
        with pytest.raises(mp.OperationCancelled):
            await task
        first, killer = clients[0], clients[1]
        comment = next(e for e in first.log if e[0] == "aggregate")[2]["comment"]
        current = next(e for e in killer.log if e[0] == "currentOp")
        assert {"command.comment": comment} in current[1][1]["$match"]["$or"]
        assert ("command", {"killOp": 1, "op": 99}) in killer.log
        assert first.closed and killer.closed

    async def test_an_already_set_signal_opens_no_client(self, clients: list[FakeClient]) -> None:
        signal = asyncio.Event()
        signal.set()
        with pytest.raises(mp.OperationCancelled):
            await mp.MongoDataExplorerProvider("mongodb://x", "demo").execute_async(context("db.c.find({})", signal=signal))
        assert clients == []


class TestObjects:
    async def test_lists_collections_and_views_with_their_types(self, clients: list[FakeClient]) -> None:
        page = await mp.MongoDataExplorerProvider("mongodb://x", "demo").list_objects_async(
            type("R", (), {"q": None, "page": None, "size": None, "namespace": None, "cursor": None})(),
            DataExplorerOperationContext(options=options(), max_rows=1000),
        )
        assert [(o.name, o.type) for o in page.items][:1] == [("customers", "collection")]
