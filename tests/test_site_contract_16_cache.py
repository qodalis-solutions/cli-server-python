"""Port of the Node contract 16c (`site-contract-16.test.ts`): every cache entry honours drops.  The allowed map and the listing of an external source are
stored only when no drop of the data cache (any scope) happened while they were worked out; the listing is one call at a time per source.  Plus the nit of
the batch: "warn once a minute" keeps the time of the last warning and warns on the first failure whatever the clock."""

from __future__ import annotations

import asyncio
import threading
import time

from qodalis_server_site.data import SiteData, SiteDataOptions


class Store:
    def __init__(self, delay: float = 0) -> None:
        self.forms: list = []
        self.delay = delay

    async def all_datasets(self):
        return []

    async def list_forms(self, site_id):
        answer = list(self.forms)
        if self.delay:
            await asyncio.sleep(self.delay)
        return answer


class Source:
    id = "slow"
    label = "Slow"

    def __init__(self) -> None:
        self.calls = 0
        self.listed = [{"id": "one", "label": "One", "fields": [{"name": "a", "label": "A", "type": "text"}]}]

    async def collections(self):
        self.calls += 1
        answer = self.listed
        await asyncio.sleep(0.04)
        return answer

    async def rows(self, collection, limit):
        return []


def make(store=None, source=None, now=None, warn=None):
    source = source or Source()
    options = {"store": store or Store(), "sources": lambda: [source], "cache_seconds": lambda: 30}
    if now:
        options["now"] = now
    if warn:
        options["warn"] = warn
    return SiteData(SiteDataOptions(**options)), source


SITE = {"id": "S", "dataCollections": ["slow/one", "slow/two"]}


def slow_keys(allowed):
    return sorted(k for k in allowed if k.startswith("slow/"))


def two():
    return {"id": "two", "label": "Two", "fields": [{"name": "a", "label": "A", "type": "text"}]}


def test_16c_a_drop_during_a_listing_is_not_lost_and_the_listing_of_a_source_is_one_call_at_a_time():
    async def run():
        data, source = make()
        first = [asyncio.ensure_future(data.allowed(SITE)) for _ in range(3)]
        await asyncio.sleep(0.01)
        data.invalidate("slow")
        source.listed = [*source.listed, two()]
        answers = await asyncio.gather(*first)
        assert [slow_keys(a) for a in answers] == [["slow/one"]] * 3
        assert source.calls == 1
        # the old answers were not kept: the next call sees the new listing
        assert slow_keys(await data.allowed(SITE)) == ["slow/one", "slow/two"]
        assert source.calls == 2
    asyncio.run(run())


def test_16c_the_listing_is_single_flight_and_kept_without_a_drop():
    async def run():
        data, source = make()
        await asyncio.gather(*[data.offered("S") for _ in range(10)])
        assert source.calls == 1
        await data.offered("S")
        assert source.calls == 1
    asyncio.run(run())


def test_16c_a_drop_of_any_scope_during_the_listing_keeps_the_listing_out_of_the_cache():
    async def run():
        for drop in (lambda d: d.invalidate(), lambda d: d.invalidate("other"), lambda d: d.invalidate("slow", "one"), lambda d: d.invalidate("slow")):
            data, source = make()
            task = asyncio.ensure_future(data.offered("S"))
            await asyncio.sleep(0.01)
            drop(data)
            await task
            assert source.calls == 1
            await data.offered("S")
            assert source.calls == 2
    asyncio.run(run())


def test_16c_a_drop_while_the_allowed_map_is_worked_out_is_not_lost():
    async def run():
        # a form's public field made private while a request works out the map: the old fields are not served from the cache afterwards
        store = Store(delay=0.05)
        data, _ = make(store=store)
        data.options.sources = lambda: []
        form = {"id": "F1", "name": "Contact", "fields": [{"name": "email", "type": "text"}, {"name": "note", "type": "text"}], "publicFields": ["email", "note"]}
        store.forms = [form]
        site = {"id": "S", "dataCollections": []}
        task = asyncio.ensure_future(data.allowed(site))
        await asyncio.sleep(0.02)
        store.forms = [{**form, "publicFields": ["email"]}]
        data.invalidate("forms")
        stale = await task
        assert [f["name"] for f in stale["forms/f1"].fields] == ["email", "note", "id", "createdAt"]
        fresh = await data.allowed(site)
        assert [f["name"] for f in fresh["forms/f1"].fields] == ["email", "id", "createdAt"]
    asyncio.run(run())


def test_16c_without_a_drop_the_allowed_map_is_kept_and_a_drop_removes_it():
    async def run():
        data, source = make()
        a = await data.allowed(SITE)
        assert await data.allowed(SITE) is a
        assert source.calls == 1
        data.invalidate("other")
        assert await data.allowed(SITE) is not a
    asyncio.run(run())


def test_16c_a_cancelled_caller_does_not_cancel_the_listing_the_others_wait_for():
    async def run():
        data, source = make()
        a = asyncio.ensure_future(data.offered("S"))
        b = asyncio.ensure_future(data.offered("S"))
        await asyncio.sleep(0.01)
        a.cancel()
        assert [c.id for c in await b] == ["slow/one"]
        assert source.calls == 1
    asyncio.run(run())


def test_the_warning_of_a_failing_source_is_given_once_a_minute_and_the_first_failure_is_warned_whatever_the_clock():
    async def run():
        clock = {"now": 0.0}
        messages: list[str] = []

        class Failing(Source):
            async def collections(self):
                raise RuntimeError("boom")

        data, _ = make(source=Failing(), now=lambda: clock["now"], warn=messages.append)
        await data.offered("S")
        assert len(messages) == 1  # the clock starts at 0: no "?? 0" swallows it
        for t in (10_000.0, 59_999.0):
            clock["now"] = t
            data.invalidate()
            await data.offered("S")
        assert len(messages) == 1
        clock["now"] = 60_000.0
        data.invalidate()
        await data.offered("S")
        assert len(messages) == 2
    asyncio.run(run())


def test_a_synchronous_source_does_not_block_the_event_loop():
    class Sync:
        id = "sync"

        def collections(self):
            return [{"id": "c", "fields": [{"name": "a", "type": "text"}], "keyField": "a"}]

        def rows(self, collection, limit):
            time.sleep(0.3)
            return [{"a": "x"}]

        def get(self, collection, key):
            time.sleep(0.3)
            return {"a": key}

    async def run():
        source = Sync()
        data = SiteData(SiteDataOptions(store=Store(), sources=lambda: [source], cache_seconds=lambda: 30))
        site = {"id": "S", "dataCollections": ["sync/c"]}
        allowed = await data.allowed(site)
        ticks = 0

        async def ticker():
            nonlocal ticks
            while True:
                await asyncio.sleep(0.01)
                ticks += 1

        tk = asyncio.ensure_future(ticker())
        await asyncio.sleep(0.05)
        before = ticks
        assert (await data.rows(site, "sync/c", None, allowed))["rows"] == [{"a": "x"}]
        assert ticks - before >= 10
        before = ticks
        assert (await data.row(site, "sync/c", "k", allowed)) == {"a": "k"}
        assert ticks - before >= 10
        tk.cancel()
        assert threading.active_count() >= 1
    asyncio.run(run())
