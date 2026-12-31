"""SiteData (dynamic data of the sites) with a fake store, sources and data explorer: single flight, the allowed map, generations, the item cache, logging,
coercion, form collections and data set conversion."""

from __future__ import annotations

import asyncio
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace
from typing import Any, Optional

import pytest

from qodalis_server_abstractions import QdDataExplorerRequest
from qodalis_server_site.data import (
    DATASETS_SOURCE, FORMS_SOURCE, RESERVED_FORM_COLUMNS, SiteData, SiteDataOptions, SourceUnavailableError, coerce_row, coerce_value, is_site_key,
    explorer_of, sources_of,
)

class Clock:
    def __init__(self) -> None:
        self.ms = 1_000_000.0

    def __call__(self) -> float:
        return self.ms


class FakeStore:
    def __init__(self) -> None:
        self.datasets: list[dict] = []
        self.forms: list[dict] = []
        self.submissions: list[dict] = []
        self.dataset_reads = 0

    async def all_datasets(self):
        return list(self.datasets)

    async def get_dataset(self, id_):
        self.dataset_reads += 1
        return next((d for d in self.datasets if d["id"] == id_), None)

    async def list_forms(self, site_id):
        return [f for f in self.forms if f["siteId"] == site_id]

    async def get_form(self, id_):
        return next((f for f in self.forms if f["id"] == id_), None)

    async def list_submissions(self, form_id, status, skip, take):
        wanted = None if status is None else [status] if isinstance(status, str) else list(status)
        items = [s for s in self.submissions if s["formId"] == form_id and (wanted is None or s["status"] in wanted)]
        return {"items": items[skip:skip + take], "total": len(items)}

    async def get_submission(self, id_):
        return next((s for s in self.submissions if s["id"] == id_), None)


class Source:
    """An external source with a gate: ``rows`` waits for ``gate`` when it is set."""

    def __init__(self, id_="shop", rows=None, keyed=True, get=False) -> None:
        self.id = id_
        self.label = id_
        self.data = rows if rows is not None else [{"sku": "a", "name": "A", "price": 1}, {"sku": "b", "name": "B", "price": 2}]
        self.keyed = keyed
        self.rows_calls = 0
        self.get_calls = 0
        self.list_calls = 0
        self.gate: Optional[asyncio.Event] = None
        self.fail: Optional[str] = None
        if get:
            self.get = self._get  # type: ignore[assignment]

    async def collections(self):
        self.list_calls += 1
        return [{"id": "products", "label": "Products", "keyField": "sku" if self.keyed else None,
                 "fields": [{"name": "sku", "label": "SKU", "type": "text"}, {"name": "name", "label": "Name", "type": "text"}, {"name": "price", "label": "Price", "type": "number"}]}]

    async def rows(self, collection, limit):
        self.rows_calls += 1
        if self.gate is not None:
            await self.gate.wait()
        if self.fail:
            raise RuntimeError(self.fail)
        return self.data[:limit]

    async def _get(self, collection, key):
        self.get_calls += 1
        return next((r for r in self.data if r["sku"] == key), None)


class Explorer:
    def __init__(self, columns=None, rows=None, error=None) -> None:
        self.columns, self.rows, self.error = columns, rows or [], error
        self.requests: list[QdDataExplorerRequest] = []

    async def execute(self, request):
        self.requests.append(request)
        return SimpleNamespace(success=self.error is None, error=self.error, columns=self.columns, rows=self.rows)


def make(sources=None, explorer=None, cache=300, max_rows=100):
    store, clock, warnings = FakeStore(), Clock(), []
    holder = {"sources": sources if sources is not None else [], "explorer": explorer, "cache": cache}
    data = SiteData(SiteDataOptions(store=store, sources=lambda: holder["sources"], explorer=lambda: holder["explorer"], max_rows=lambda: max_rows,
                                    cache_seconds=lambda: holder["cache"], now=clock, warn=warnings.append))
    return data, store, clock, warnings, holder


def site(*collections, id_="S1"):
    return {"id": id_, "dataCollections": list(collections)}


def dataset(id_="d1", **kw):
    base = {"id": id_, "name": "Data " + id_, "source": "db", "query": "select 1", "keyField": "id",
            "fields": [{"name": "id", "label": "Id", "type": "text"}, {"name": "n", "type": "number"}]}
    base.update(kw)
    return base


def form(id_="F1", public=("name",), **kw):
    base = {"id": id_, "siteId": "S1", "name": "Guestbook", "publicFields": list(public),
            "fields": [{"name": "name", "label": "Name", "type": "text"}, {"name": "email", "label": "Email", "type": "email"}, {"name": "msg", "label": "Message", "type": "textarea"},
                       {"name": "id", "label": "Id", "type": "text"}, {"name": "createdAt", "label": "C", "type": "date"}]}
    base.update(kw)
    return base


def submission(id_, form_id="F1", status="approved", **data):
    return {"id": id_, "formId": form_id, "siteId": "S1", "createdAt": "2026-12-14T10:00:00.000Z", "status": status, "data": data}


# -- single flight (12c) ----------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("cache", [300, 0])
async def test_twenty_concurrent_requests_run_one_rows_call_even_without_a_cache(cache):
    src = Source()
    src.gate = asyncio.Event()
    data, *_ = make([src], cache=cache)
    s = site("shop/products")
    tasks = [asyncio.ensure_future(data.rows(s, "shop/products")) for _ in range(20)]
    await asyncio.sleep(0.01)
    assert src.rows_calls == 1
    src.gate.set()
    results = await asyncio.gather(*tasks)
    assert src.rows_calls == 1
    assert all([r["sku"] for r in x["rows"]] == ["a", "b"] for x in results)
    # with no cache the next request fetches again; with a cache it does not
    await data.rows(s, "shop/products")
    assert src.rows_calls == (1 if cache else 2)


async def test_a_failed_fetch_fails_every_waiter_once_and_the_next_request_tries_again():
    src = Source()
    src.gate = asyncio.Event()
    src.fail = "boom"
    data, _, _, warnings, _ = make([src])
    s = site("shop/products")
    tasks = [asyncio.ensure_future(data.rows(s, "shop/products")) for _ in range(5)]
    await asyncio.sleep(0.01)
    src.gate.set()
    results = await asyncio.gather(*tasks, return_exceptions=True)
    assert all(isinstance(r, SourceUnavailableError) and "boom" in str(r) for r in results)
    assert src.rows_calls == 1 and len(warnings) == 1
    src.fail = None
    assert len((await data.rows(s, "shop/products"))["rows"]) == 2
    assert src.rows_calls == 2


async def test_a_cancelled_waiter_does_not_cancel_the_fetch_the_others_wait_for():
    src = Source()
    src.gate = asyncio.Event()
    data, *_ = make([src])
    s = site("shop/products")
    first = asyncio.ensure_future(data.rows(s, "shop/products"))
    second = asyncio.ensure_future(data.rows(s, "shop/products"))
    await asyncio.sleep(0.01)
    first.cancel()
    src.gate.set()
    assert len((await second)["rows"]) == 2 and src.rows_calls == 1


# -- allowed once (12d) -----------------------------------------------------------------------------------------------------


async def test_allowed_is_worked_out_once_per_site_and_dropped_by_an_invalidate_or_a_changed_list():
    src = Source()
    data, store, clock, _, _ = make([src])
    s = site("shop/products")
    first = await data.allowed(s)
    assert list(first) == ["shop/products"]
    assert await data.allowed(s) is first
    assert src.list_calls == 1
    # the list is part of the key
    other = await data.allowed(site())
    assert other == {}
    data.invalidate()
    assert await data.allowed(s) is not first
    # time: expires with the cache seconds
    again = await data.allowed(s)
    clock.ms += 301_000
    assert await data.allowed(s) is not again


async def test_allowed_is_not_kept_when_a_drop_happened_while_it_was_worked_out_or_without_a_cache():
    src = Source()
    data, *_ = make([src], cache=0)
    s = site("shop/products")
    assert await data.allowed(s) is not await data.allowed(s)
    assert src.list_calls == 2
    src2 = Source()
    data2, *_ = make([src2])
    gate = asyncio.Event()
    original = src2.collections

    async def slow():
        await gate.wait()
        return await original()

    src2.collections = slow  # type: ignore[method-assign]
    task = asyncio.ensure_future(data2.allowed(s))
    await asyncio.sleep(0.01)
    data2.invalidate()
    gate.set()
    await task
    assert data2._allowed_cache == {}
    await data2.allowed(s)
    assert list(data2._allowed_cache) == ["S1"]


async def test_allowed_holds_the_listed_collections_the_forms_of_the_site_and_the_datasets_only_with_an_explorer():
    data, store, *_ = make([Source()])
    store.datasets.append(dataset())
    store.forms.append(form())
    store.forms.append(form("F2", siteId="S2", public=("name",)))
    a = await data.allowed(site())
    assert list(a) == ["forms/f1"]
    assert a["forms/f1"].formId == "F1"
    assert sorted(await data.allowed(site("shop/products", "datasets/d1", "nope/x"))) == ["forms/f1", "shop/products"]
    data2, store2, *_ = make([Source()], explorer=Explorer())
    store2.datasets.append(dataset())
    assert sorted(await data2.allowed(site("datasets/d1"))) == ["datasets/d1"]
    assert sorted((await data2.bundle_collections(site("datasets/d1", "shop/products")))) == ["datasets/d1", "shop/products"]


# -- generations (12e) ------------------------------------------------------------------------------------------------------


async def test_a_drop_during_a_fetch_means_the_rows_are_not_stored_and_later_requests_do_not_join_it():
    src = Source()
    src.gate = asyncio.Event()
    data, *_ = make([src])
    s = site("shop/products")
    old = asyncio.ensure_future(data.rows(s, "shop/products"))
    await asyncio.sleep(0.01)
    data.invalidate("shop", "products")
    src.data = [{"sku": "z", "name": "Z", "price": 9}]
    fresh = asyncio.ensure_future(data.rows(s, "shop/products"))
    await asyncio.sleep(0.01)
    assert src.rows_calls == 2
    src.gate.set()
    assert [r["sku"] for r in (await old)["rows"]] == ["z"]  # both read the source after the drop (the gate opened later)
    await fresh
    src.gate = None
    await data.rows(s, "shop/products")
    assert src.rows_calls == 2  # the second fetch stored its rows


@pytest.mark.parametrize("args", [(), ("shop",), ("shop", "products")])
async def test_each_kind_of_drop_during_a_fetch_keeps_the_stale_result_out_of_the_cache(args):
    src = Source()
    src.gate = asyncio.Event()
    data, *_ = make([src])
    s = site("shop/products")
    task = asyncio.ensure_future(data.rows(s, "shop/products"))
    await asyncio.sleep(0.01)
    data.invalidate(*args)
    src.gate.set()
    await task
    await data.rows(s, "shop/products")
    assert src.rows_calls == 2


async def test_a_drop_of_another_source_keeps_the_cache():
    src = Source()
    data, *_ = make([src])
    s = site("shop/products")
    await data.rows(s, "shop/products")
    data.invalidate("other")
    data.invalidate("shop", "orders")
    await data.rows(s, "shop/products")
    assert src.rows_calls == 1
    data.invalidate("shop")
    await data.rows(s, "shop/products")
    assert src.rows_calls == 2


# -- item rows and their cache (12g) ----------------------------------------------------------------------------------------


async def test_item_rows_use_get_else_the_rows_and_are_cached_a_miss_too():
    s = site("shop/products")
    src = Source(get=True)
    data, *_ = make([src])
    assert (await data.row(s, "shop/products", "a"))["name"] == "A"
    assert (await data.row(s, "shop/products", "a"))["name"] == "A"
    assert await data.row(s, "shop/products", "zz") is None
    assert await data.row(s, "shop/products", "zz") is None
    assert src.get_calls == 2 and src.rows_calls == 0
    plain = Source()
    data2, *_ = make([plain])
    assert (await data2.row(s, "shop/products", "b"))["price"] == 2
    assert await data2.row(s, "shop/products", "q") is None
    assert plain.rows_calls == 1  # the rows are cached too
    # no key field: no item pages
    nokey = Source(keyed=False)
    data3, *_ = make([nokey])
    assert await data3.row(s, "shop/products", "a") is None and nokey.rows_calls == 0


async def test_item_keys_must_match_the_key_rule_and_not_be_only_dots_and_never_reach_the_source():
    src = Source(get=True)
    data, *_ = make([src])
    s = site("shop/products")
    for key in ["", ".", "..", "...", "a/b", "a b", "ä", "a" * 201, "a\n", "../x"]:
        assert await data.row(s, "shop/products", key) is None, key
    assert src.get_calls == 0
    assert is_site_key("a.b") and is_site_key("a" * 200) and is_site_key(".a") and not is_site_key("..") and not is_site_key(None)
    with pytest.raises(SourceUnavailableError):
        await data.row(s, "shop/other", "a")


async def test_the_item_cache_keeps_at_most_two_thousand_entries_oldest_out():
    src = Source(get=True)
    data, *_ = make([src])
    s = site("shop/products")
    for i in range(SiteData.MAX_ITEMS + 5):
        await data.row(s, "shop/products", f"k{i}")
    assert len(data._item_cache) == SiteData.MAX_ITEMS
    assert "shop/products\x00k0" not in data._item_cache and f"shop/products\x00k{SiteData.MAX_ITEMS + 4}" in data._item_cache
    calls = src.get_calls
    await data.row(s, "shop/products", f"k{SiteData.MAX_ITEMS + 4}")
    assert src.get_calls == calls
    await data.row(s, "shop/products", "k0")
    assert src.get_calls == calls + 1


async def test_a_drop_during_an_item_lookup_is_not_stored_and_a_zero_cache_stores_nothing():
    src = Source(get=True)
    data, *_ = make([src])
    s = site("shop/products")
    gate = asyncio.Event()
    original = src._get

    async def slow(c, k):
        await gate.wait()
        return await original(c, k)

    src.get = slow  # type: ignore[assignment]
    task = asyncio.ensure_future(data.row(s, "shop/products", "a"))
    await asyncio.sleep(0.01)
    data.invalidate("shop", "products")
    gate.set()
    assert (await task)["sku"] == "a"
    assert data._item_cache == {}
    data0, *_ = make([Source(get=True)], cache=0)
    await data0.row(s, "shop/products", "a")
    assert data0._item_cache == {}


async def test_an_item_lookup_that_fails_is_unavailable_and_logged():
    src = Source(get=True)
    data, _, _, warnings, _ = make([src])

    async def broken(c, k):
        raise ValueError("nope")

    src.get = broken  # type: ignore[assignment]
    with pytest.raises(SourceUnavailableError, match="shop/products: nope"):
        await data.row(site("shop/products"), "shop/products", "a")
    assert len(warnings) == 1


# -- logging once a minute (12j) --------------------------------------------------------------------------------------------


async def test_a_failing_source_is_logged_once_a_minute_for_each_collection_with_the_injected_clock():
    src = Source()
    src.fail = "down"
    data, _, clock, warnings, _ = make([src], cache=0)
    s = site("shop/products")
    for _ in range(5):
        with pytest.raises(SourceUnavailableError):
            await data.rows(s, "shop/products")
    assert len(warnings) == 1 and "shop/products" in warnings[0] and "down" in warnings[0]
    clock.ms += 59_000
    with pytest.raises(SourceUnavailableError):
        await data.rows(s, "shop/products")
    assert len(warnings) == 1
    clock.ms += 1_000
    with pytest.raises(SourceUnavailableError):
        await data.rows(s, "shop/products")
    assert len(warnings) == 2


async def test_a_failing_listing_is_logged_and_offers_nothing_a_bad_source_is_ignored():
    class Bad(Source):
        async def collections(self):
            raise RuntimeError("no list")

    bad = Bad("badone")
    data, _, _, warnings, _ = make([bad, SimpleNamespace(id="BAD ID", collections=lambda: [], rows=lambda *a: []), SimpleNamespace(id="datasets", collections=lambda: [], rows=lambda *a: []),
                                    SimpleNamespace(id="norows", collections=lambda: []), None, Source("shop")])
    offered = await data.offered("S1")
    assert [o.id for o in offered] == ["shop/products"]
    assert len(warnings) == 1 and "badone" in warnings[0]


async def test_collections_of_a_source_are_cleaned():
    class Messy(Source):
        async def collections(self):
            return [{"id": "ok", "label": None, "keyField": "ghost", "fields": [{"name": "a", "type": "text"}, {"name": "1bad", "type": "text"}, {"name": "b", "label": 5, "type": 3},
                                                                                *({"name": f"f{i}", "type": "text"} for i in range(80))]},
                    {"id": "UPPER", "fields": []}, {"id": "nofields"}, "junk", {"id": "last\n", "fields": []}]

    data, *_ = make([Messy("messy")])
    [o] = await data.offered("S1")
    assert o.id == "messy/ok" and o.label == "ok" and o.keyField is None
    assert len(o.fields) == 64 and o.fields[0] == {"name": "a", "label": "a", "type": "text"}


# -- coercion ---------------------------------------------------------------------------------------------------------------


def test_values_are_coerced_to_the_type_or_null():
    assert coerce_value("a\x00b", "text") == "ab"
    assert coerce_value("a\ud800b", "longtext") == "a\ufffdb"
    assert coerce_value(5, "text") is None and coerce_value(None, "text") is None and coerce_value(True, "number") is None
    assert coerce_value(5, "number") == 5 and coerce_value(2.5, "number") == 2.5 and coerce_value(3.0, "number") == 3 and isinstance(coerce_value(3.0, "number"), int)
    assert coerce_value(float("nan"), "number") is None and coerce_value(float("inf"), "number") is None and coerce_value("5", "number") is None
    assert coerce_value(2**53, "number") == 2**53 and coerce_value(2**60, "number") == float(2**60) and isinstance(coerce_value(2**60, "number"), float)
    assert coerce_value(10**400, "number") is None
    assert coerce_value(True, "boolean") is True and coerce_value(1, "boolean") is None
    assert coerce_value(["a", "b\x00"], "list") == ["a", "b"] and coerce_value(["a", 1], "list") is None and coerce_value("a", "list") is None
    assert coerce_value("x", "mystery") is None
    row = coerce_row({"a": "x", "extra": 1}, [{"name": "a", "type": "text"}, {"name": "b", "type": "number"}])
    assert row == {"a": "x", "b": None}
    assert coerce_row("junk", [{"name": "a", "type": "text"}]) == {"a": None}


async def test_rows_are_coerced_capped_and_limited():
    src = Source(rows=[{"sku": f"s{i}", "name": i, "price": "x", "extra": 1} for i in range(10)])
    data, *_ = make([src], max_rows=4)
    s = site("shop/products")
    result = await data.rows(s, "shop/products")
    assert len(result["rows"]) == 4 and src.rows_calls == 1
    assert result["rows"][0] == {"sku": "s0", "name": None, "price": None}
    assert len((await data.rows(s, "shop/products", 2))["rows"]) == 2
    assert result["collection"].id == "shop/products"
    with pytest.raises(SourceUnavailableError, match="may not use"):
        await data.rows(s, "shop/none")


# -- form collections (13g, 13h) --------------------------------------------------------------------------------------------


def test_a_form_collection_is_its_public_fields_plus_id_as_key_and_created_at_and_never_the_reserved_ones():
    c = SiteData.form_collection(form(public=("name", "id", "createdAt", "msg", "ghost")))
    assert c is not None and c.id == "forms/f1" and c.keyField == "id" and c.formId == "F1" and c.source == FORMS_SOURCE
    assert [(f["name"], f["type"]) for f in c.fields] == [("name", "text"), ("msg", "longtext"), ("id", "text"), ("createdAt", "date")]
    assert RESERVED_FORM_COLUMNS == ["id", "createdAt"]
    assert SiteData.form_collection(form(public=("id", "createdAt"))) is None
    assert SiteData.form_collection(form(public=())) is None
    types = SiteData.form_collection(form(public=("a", "b", "c", "d", "e"), fields=[{"name": "a", "label": "A", "type": "email"}, {"name": "b", "label": "B", "type": "tel"},
                                                                                     {"name": "c", "label": "C", "type": "url"}, {"name": "d", "label": "D", "type": "checkbox"},
                                                                                     {"name": "e", "label": "E", "type": "select"}]))
    assert [f["type"] for f in types.fields[:5]] == ["text", "text", "url", "boolean", "text"]


async def test_form_rows_are_the_approved_submissions_public_fields_with_id_and_created_at():
    data, store, *_ = make()
    store.forms.append(form(public=("name",)))
    store.submissions += [submission("s1", name="Ann", email="private@x"), submission("s2", status="new", name="Pending"), submission("s3", name="Bo", id="spoof", createdAt="spoof")]
    s = site()
    rows = (await data.rows(s, "forms/f1"))["rows"]
    assert rows == [{"name": "Ann", "id": "s1", "createdAt": "2026-12-14T10:00:00.000Z"}, {"name": "Bo", "id": "s3", "createdAt": "2026-12-14T10:00:00.000Z"}]
    assert (await data.row(s, "forms/f1", "s1"))["name"] == "Ann"
    assert await data.row(s, "forms/f1", "s2") is None  # not approved
    assert await data.row(s, "forms/f1", "nope") is None
    store.forms.append(form("F9", public=("name",)))
    store.submissions.append(submission("s9", form_id="F9", name="Other"))
    assert await data.row(s, "forms/f1", "s9") is None  # a submission of another form


async def test_a_form_collection_with_a_stored_public_field_id_ignores_it():
    data, store, *_ = make()
    store.forms.append(form(public=("id", "name")))
    store.submissions.append(submission("s1", name="Ann", id="spoof"))
    [c] = [x for x in await data.offered("S1")]
    assert [f["name"] for f in c.fields] == ["name", "id", "createdAt"]
    assert (await data.rows(site(), "forms/f1"))["rows"][0]["id"] == "s1"


# -- data sets --------------------------------------------------------------------------------------------------------------


async def test_the_dataset_rows_call_the_explorer_with_the_origin_site_the_row_cap_and_no_caller():
    explorer = Explorer(columns=["id", "n"], rows=[["a", 1], ["b", 2], ["c", 3]])
    data, store, *_ = make(explorer=explorer, max_rows=2)
    store.datasets.append(dataset())
    s = site("datasets/d1")
    rows = (await data.rows(s, "datasets/d1"))["rows"]
    assert rows == [{"id": "a", "n": 1}, {"id": "b", "n": 2}]
    [req] = explorer.requests
    assert req.source == "db" and req.query == "select 1" and req.max_rows == 2 and req.origin == "site" and req.caller is None
    assert (await data.row(s, "datasets/d1", "b"))["n"] == 2
    assert await data.row(s, "datasets/d1", "zz") is None
    assert len(explorer.requests) == 1  # rows are cached


async def test_dataset_values_are_converted_from_what_sql_drivers_return():
    when = datetime(2026, 12, 14, 10, 5, 6, 789000, tzinfo=timezone.utc)
    explorer = Explorer(columns=["t", "num", "txt", "flag", "d", "lst", "dt", "n2", "dec", "ts"],
                        rows=[["x", Decimal("12.50"), 7, 1, date(2026, 1, 2), "a, b,,c", when, "3.25", Decimal("4"), datetime(2026, 1, 2, 3, 4, 5)]])
    data, store, *_ = make(explorer=explorer)
    store.datasets.append(dataset(keyField="t", fields=[
        {"name": "t", "type": "text"}, {"name": "num", "type": "number"}, {"name": "txt", "type": "text"}, {"name": "flag", "type": "boolean"}, {"name": "d", "type": "date"},
        {"name": "lst", "type": "list"}, {"name": "dt", "type": "date"}, {"name": "n2", "type": "number"}, {"name": "dec", "type": "number"}, {"name": "ts", "type": "date"}]))
    [row] = (await data.rows(site("datasets/d1"), "datasets/d1"))["rows"]
    assert row == {"t": "x", "num": 12.5, "txt": "7", "flag": True, "d": "2026-01-02", "lst": ["a", "b", "c"], "dt": "2026-12-14T10:05:06.789Z", "n2": 3.25, "dec": 4,
                   "ts": "2026-01-02T03:04:05.000Z"}
    assert isinstance(row["dec"], int)
    # an offset datetime is shown in UTC
    other = datetime(2026, 12, 14, 12, 0, 0, tzinfo=timezone(timedelta(hours=2)))
    explorer.rows = [["k", 1, "s", "TRUE", other, "", other, "x", 1, other]]
    data.invalidate()
    [row] = (await data.rows(site("datasets/d1"), "datasets/d1"))["rows"]
    assert row["dt"] == "2026-12-14T10:00:00.000Z" and row["flag"] is True and row["n2"] is None and row["lst"] == []


async def test_a_dataset_that_cannot_run_is_unavailable_a_missing_one_too_and_no_explorer_offers_none():
    explorer = Explorer(error="denied")
    data, store, _, warnings, holder = make(explorer=explorer)
    store.datasets.append(dataset())
    with pytest.raises(SourceUnavailableError, match="denied"):
        await data.rows(site("datasets/d1"), "datasets/d1")
    assert warnings
    allowed = await data.allowed(site("datasets/d1"))
    store.datasets.clear()
    explorer.error = None
    data.invalidate()
    with pytest.raises(SourceUnavailableError, match="gone"):
        await data.rows(site("datasets/d1"), "datasets/d1", allowed=allowed)
    assert await data.allowed(site("datasets/d1")) == {}
    # explorer rows as dicts (document sources) and an explorer that raises
    store.datasets.append(dataset())
    explorer.columns, explorer.rows = None, [{"id": "a", "n": 1}]
    data.invalidate()
    assert (await data.rows(site("datasets/d1"), "datasets/d1"))["rows"] == [{"id": "a", "n": 1}]

    async def raising(request):
        raise RuntimeError("driver crashed")

    explorer.execute = raising  # type: ignore[method-assign]
    data.invalidate()
    with pytest.raises(SourceUnavailableError, match="datasets/d1: driver crashed"):
        await data.rows(site("datasets/d1"), "datasets/d1")
    holder["explorer"] = None
    data.invalidate()
    assert await data.allowed(site("datasets/d1")) == {}


async def test_test_query_returns_the_columns_and_json_safe_first_rows():
    explorer = Explorer(columns=["a", "b", "c", "d", "e"], rows=[[1, Decimal("2.5"), datetime(2026, 1, 1, tzinfo=timezone.utc), {"k": [1]}, None], [2, 0, None, None, None], [3, 0, None, None, None]])
    data, *_ = make(explorer=explorer)
    result = await data.test_query("db", "select *", 2)
    assert result["columns"] == ["a", "b", "c", "d", "e"]
    assert result["rows"] == [{"a": 1, "b": 2.5, "c": "2026-01-01T00:00:00.000Z", "d": '{"k": [1]}', "e": None}, {"a": 2, "b": 0, "c": None, "d": None, "e": None}]
    req = explorer.requests[0]
    assert req.max_rows == 2 and req.origin == "site" and req.caller is None
    explorer.columns, explorer.rows = None, [{"x": 1, "y": 2}]
    assert (await data.test_query("db", "q", 5))["columns"] == ["x", "y"]
    explorer.error = "bad sql"
    with pytest.raises(SourceUnavailableError, match="bad sql"):
        await data.test_query("db", "q", 5)
    nothing, *_ = make()
    with pytest.raises(SourceUnavailableError, match="not there"):
        await nothing.test_query("db", "q", 5)


# -- info, helpers ----------------------------------------------------------------------------------------------------------


async def test_the_bundle_info_lists_label_key_and_fields_in_a_stable_order():
    data, store, *_ = make([Source()])
    store.forms.append(form(public=("name",)))
    bundle = await data.bundle_collections(site("shop/products"))
    assert list(bundle) == ["forms/f1", "shop/products"]
    assert bundle["shop/products"] == {"label": "Products", "keyField": "sku", "fields": [{"name": "sku", "label": "SKU", "type": "text"}, {"name": "name", "label": "Name", "type": "text"},
                                                                                         {"name": "price", "label": "Price", "type": "number"}]}
    assert SiteData.dataset_collection(dataset()).id == f"{DATASETS_SOURCE}/d1"


def test_sources_and_explorer_are_found_on_the_plugin_services():
    class Services:
        def __init__(self, values):
            self.values = values

        def get(self, name):
            return self.values.get(name)

        def names(self, prefix=""):
            return [n for n in self.values if n.startswith(prefix)]

    src = Source()
    services = Services({"site.sources:shop": src, "other": 1, "data-explorer": "explorer"})
    assert sources_of(services)() == [src]
    assert explorer_of(services)() == "explorer"
    assert sources_of(None)() == [] and explorer_of(None)() is None


async def test_a_form_without_moderation_shows_everything_but_spam_and_rejected():
    data, store, *_ = make()
    store.forms.append(form(public=("name",), moderation=False))
    store.submissions += [submission("s1", status="new", name="New"), submission("s2", status="read", name="Read"), submission("s3", status="done", name="Done"),
                          submission("s4", status="approved", name="Ok"), submission("s5", status="spam", name="Spam"), submission("s6", status="rejected", name="No")]
    rows = (await data.rows(site(), "forms/f1"))["rows"]
    assert sorted(r["name"] for r in rows) == ["Done", "New", "Ok", "Read"]
    assert (await data.row(site(), "forms/f1", "s1"))["name"] == "New"
    assert await data.row(site(), "forms/f1", "s5") is None and await data.row(site(), "forms/f1", "s6") is None
