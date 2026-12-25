"""The core cache over the memory store (contract sections 11, 17 and 20): ttl, sliding expiry, eviction, single flight, stale-while-revalidate, tags,
namespaces, counters, a failing store, ``local`` and the invalidation counter."""

from __future__ import annotations

import asyncio
import datetime as dt

import pytest

from qodalis_cli import CliEventBus
from qodalis_cli.cache import CliCache
from qodalis_cli_server_abstractions.cache import CACHE_MISS, CliCacheOptions, MemoryCacheStore

pytestmark = pytest.mark.asyncio


class Rig:
    def __init__(self, **options) -> None:
        self.now = 1_000_000.0
        self.store = MemoryCacheStore(max_entries=options.pop("max_entries", 10_000), max_bytes=options.pop("max_bytes", 67_108_864), now=lambda: self.now)
        self.health: list[str] = []
        self.cache = CliCache(self.store, now=lambda: self.now, health_ok=lambda: self.health.append("ok"), health_failing=lambda m: self.health.append(f"failing: {m}"), **options)

    def tick(self, seconds: float) -> None:
        self.now += seconds * 1000


async def test_values_are_json_readers_never_share_an_object_null_is_a_value_and_what_is_not_json_cannot_be_cached():
    r = Rig()
    await r.cache.set("a", {"x": [1, 2]})
    first, second = await r.cache.get("a"), await r.cache.get("a")
    assert first == second == {"x": [1, 2]} and first is not second
    await r.cache.set("n", None)
    assert await r.cache.get("n") is None
    assert await r.cache.get("missing") is CACHE_MISS
    for bad in (object(), float("nan"), {1, 2}):
        with pytest.raises(ValueError, match="cannot be cached"):
            await r.cache.set("bad", bad)
    cycle: dict = {}
    cycle["self"] = cycle
    with pytest.raises(ValueError, match="cannot be cached"):
        await r.cache.set("bad", cycle)


async def test_keys_are_1_to_512_characters_without_control_characters_at_most_16_tags():
    r = Rig()
    for key in ("", "k" * 513, "tab\there"):
        with pytest.raises(ValueError, match="cache key"):
            await r.cache.set(key, 1)
    with pytest.raises(ValueError, match="at most 16 tags"):
        await r.cache.set("a", 1, CliCacheOptions(tags=[f"t{i}" for i in range(17)]))
    with pytest.raises(ValueError, match="tag:"):
        await r.cache.set("a", 1, CliCacheOptions(tags=["bad\ttag"]))
    await r.cache.set("a", 1, CliCacheOptions(tags=[f"t{i}" for i in range(16)]))


async def test_ttl_default_300_s_an_entry_expires_ttl_0_or_less_is_not_stored():
    r = Rig()
    await r.cache.set("a", 1)
    r.tick(299)
    assert await r.cache.get("a") == 1
    r.tick(2)
    assert await r.cache.get("a") is CACHE_MISS
    await r.cache.set("b", 1, CliCacheOptions(ttl=0))
    await r.cache.set("c", 1, CliCacheOptions(ttl=-5))
    assert await r.cache.get("b") is CACHE_MISS and await r.cache.get("c") is CACHE_MISS
    await r.cache.set("d", 1, CliCacheOptions(ttl=10))
    r.tick(11)
    assert await r.cache.get("d") is CACHE_MISS


async def test_sliding_expiry_every_read_moves_the_expiry_never_beyond_ttl_from_the_write():
    r = Rig()
    await r.cache.set("a", 1, CliCacheOptions(ttl=100, sliding_ttl=30))
    for _ in range(3):
        r.tick(20)
        assert await r.cache.get("a") == 1
    r.tick(31)
    assert await r.cache.get("a") is CACHE_MISS
    await r.cache.set("b", 1, CliCacheOptions(ttl=50, sliding_ttl=30))
    r.tick(25)
    assert await r.cache.get("b") == 1
    r.tick(20)  # 45 s from the write: still inside the sliding window of the last read
    assert await r.cache.get("b") == 1
    r.tick(10)  # 55 s: past ttl
    assert await r.cache.get("b") is CACHE_MISS


async def test_the_least_recently_used_entry_goes_first_when_over_max_entries_and_the_eviction_is_counted():
    r = Rig(max_entries=3)
    await r.cache.set("n1:a", 1)
    await r.cache.set("n2:b", 2)
    await r.cache.set("n3:c", 3)
    await r.cache.get("n1:a")  # most recently used now
    await r.cache.set("n4:d", 4)
    assert await r.cache.get("n2:b") is CACHE_MISS and await r.cache.get("n1:a") == 1
    stats = await r.cache.statistics()
    assert stats.entries == 3 and (stats.backend, stats.shared, stats.lists, stats.max_entries) == ("memory", False, True, 3)
    row = {n.name: n for n in stats.namespaces}["n2"]
    assert (row.evictions, row.entries) == (1, 0)


async def test_bounded_by_bytes_of_values_too_and_an_entry_over_max_entry_bytes_is_not_stored():
    r = Rig(max_bytes=100, max_entry_bytes=60)
    await r.cache.set("a:1", "x" * 40)
    await r.cache.set("a:2", "y" * 40)
    await r.cache.set("a:3", "z" * 40)
    assert (await r.cache.statistics()).bytes <= 100
    await r.cache.set("a:big", "q" * 100)
    assert await r.cache.get("a:big") is CACHE_MISS
    assert {n.name: n for n in (await r.cache.statistics()).namespaces}["a"].rejected == 1


async def test_the_sweep_removes_expired_entries():
    r = Rig()
    await r.cache.set("a", 1, CliCacheOptions(ttl=5))
    r.tick(6)
    assert r.store.sweep() == 1
    assert (await r.cache.statistics()).entries == 0


async def test_single_flight_50_concurrent_callers_run_the_factory_once():
    r = Rig()
    runs = 0

    async def factory():
        nonlocal runs
        runs += 1
        await asyncio.sleep(0.05)
        return {"n": runs}

    results = await asyncio.gather(*[r.cache.get_or_create("a:k", factory, CliCacheOptions(ttl=30)) for _ in range(50)])
    assert runs == 1 and all(x == {"n": 1} for x in results)
    assert len({id(x) for x in results}) == 50  # every caller its own copy
    assert await r.cache.get_or_create("a:k", factory, CliCacheOptions(ttl=30)) == {"n": 1} and runs == 1
    row = {n.name: n for n in (await r.cache.statistics()).namespaces}["a"]
    assert (row.factory_count, row.hits) == (1, 1)


async def test_a_factory_that_raises_caches_nothing_and_every_waiting_caller_gets_the_error_the_next_call_tries_again():
    r = Rig()
    calls = 0

    async def factory():
        nonlocal calls
        calls += 1
        await asyncio.sleep(0.02)
        raise RuntimeError("boom")

    results = await asyncio.gather(*[r.cache.get_or_create("a", factory) for _ in range(5)], return_exceptions=True)
    assert calls == 1 and all(isinstance(x, RuntimeError) for x in results)
    with pytest.raises(RuntimeError):
        await r.cache.get_or_create("a", factory)
    assert calls == 2


async def test_stale_while_revalidate_the_old_value_comes_at_once_and_one_refresh_runs_a_failed_refresh_keeps_the_old_value_and_waits_30_seconds():
    r = Rig()
    state = {"n": 0, "fail": False}

    async def factory():
        state["n"] += 1
        await asyncio.sleep(0.02)
        if state["fail"]:
            raise RuntimeError("down")
        return f"v{state['n']}"

    options = CliCacheOptions(ttl=10, stale_while_revalidate=60)
    assert await r.cache.get_or_create("a", factory, options) == "v1"
    r.tick(11)
    assert await asyncio.gather(*[r.cache.get_or_create("a", factory, options) for _ in range(5)]) == ["v1"] * 5
    await asyncio.sleep(0.1)
    assert state["n"] == 2  # one refresh
    assert await r.cache.get_or_create("a", factory, options) == "v2"
    r.tick(11)
    state["fail"] = True
    assert await r.cache.get_or_create("a", factory, options) == "v2"
    await asyncio.sleep(0.1)
    assert state["n"] == 3
    # a failed refresh is not tried again for 30 seconds
    assert await r.cache.get_or_create("a", factory, options) == "v2"
    await asyncio.sleep(0.1)
    assert state["n"] == 3
    r.tick(31)
    assert await r.cache.get_or_create("a", factory, options) == "v2"
    await asyncio.sleep(0.1)
    assert state["n"] == 4
    r.tick(40)  # past the window: the factory runs for the caller, and its error reaches them
    with pytest.raises(RuntimeError):
        await r.cache.get_or_create("a", factory, options)


async def test_delete_by_tag_and_delete_by_prefix_and_namespace_views():
    r = Rig()
    await r.cache.set("a:1", 1, CliCacheOptions(tags=["a:t"]))
    await r.cache.set("a:2", 2, CliCacheOptions(tags=["a:t"]))
    await r.cache.set("b:1", 3, CliCacheOptions(tags=["a:t"]))
    assert await r.cache.delete_by_tag("a:t") == 3
    ns = r.cache.namespace("users")
    await ns.set("1", "x", CliCacheOptions(tags=["g"]))
    await ns.set("2", "y")
    await r.cache.set("plain", "z")
    assert await r.cache.get("users:1") == "x" and await r.cache.get("plain") == "z"
    assert await ns.delete_by_tag("g") == 1 and await ns.get("1") is CACHE_MISS
    assert await ns.namespace("deep").get("k") is CACHE_MISS
    await ns.namespace("deep").set("k", 5)
    assert await r.cache.get("users:deep:k") == 5
    assert await ns.delete_by_prefix("deep:") == 1
    stats = {n.name: n for n in (await r.cache.statistics()).namespaces}
    assert "default" in stats and stats["users"].sets >= 3
    with pytest.raises(ValueError):
        r.cache.namespace("bad:name")


async def test_keys_are_listed_per_namespace_sorted_filtered_and_paged_entry_shows_the_value():
    r = Rig()
    for i in range(5):
        await r.cache.set(f"a:k{i}", {"i": i}, CliCacheOptions(tags=["t"]))
    await r.cache.set("b:other", 1)
    await r.cache.set("loose", 1)
    items, total = await r.cache.keys("a", "", 1, 3)
    assert total == 5 and [k.key for k in items] == ["a:k0", "a:k1", "a:k2"]
    items, total = await r.cache.keys("a", "K4", 1, 10)
    assert [k.key for k in items] == ["a:k4"] and total == 1
    assert [k.key for k in (await r.cache.keys("default", "", 1, 10))[0]] == ["loose"]
    entry = await r.cache.entry("a:k1")
    assert entry["value"] == '{"i":1}' and entry["tags"] == ["t"] and entry["bytes"] == 7
    assert await r.cache.entry("a:none") is None


async def test_invalidate_on_deletes_tags_when_an_event_arrives_the_view_prefixes_them_unsubscribe_stops_it():
    r = Rig()
    bus = CliEventBus()
    r.cache.attach_bus(bus)
    view = r.cache.namespace("users")
    await view.set("1", "x", CliCacheOptions(tags=["user:1"]))
    off = view.invalidate_on("user:*", lambda e: [f"user:{e.data['id']}"])
    await bus.publish("user:changed", {"id": 1})
    await asyncio.sleep(0.05)
    assert await view.get("1") is CACHE_MISS
    await view.set("1", "x", CliCacheOptions(tags=["user:1"]))
    off()
    await bus.publish("user:changed", {"id": 1})
    await asyncio.sleep(0.05)
    assert await view.get("1") == "x"


class FlakyStore:
    name, shared, lists = "flaky", False, True

    def __init__(self) -> None:
        self.inner = MemoryCacheStore()
        self.broken = True
        self.eviction_listener = None

    def _gate(self):
        if self.broken:
            raise RuntimeError("down")

    async def get(self, k):
        self._gate()
        return await self.inner.get(k)

    async def set(self, k, e):
        self._gate()
        return await self.inner.set(k, e)

    async def delete(self, k):
        self._gate()
        return await self.inner.delete(k)

    async def delete_by_tag(self, t, quiet=False):
        self._gate()
        return await self.inner.delete_by_tag(t)

    async def delete_by_prefix(self, p, quiet=False):
        self._gate()
        return await self.inner.delete_by_prefix(p)

    async def keys(self, *a):
        self._gate()
        return await self.inner.keys(*a)

    async def stats(self):
        self._gate()
        return await self.inner.stats()


async def test_a_failing_store_behaves_as_empty_nothing_raises_health_fails_then_recovers():
    store = FlakyStore()
    health: list[str] = []
    cache = CliCache(store, health_ok=lambda: health.append("ok"), health_failing=lambda m: health.append(m))
    assert await cache.get("a") is CACHE_MISS
    await cache.set("a", 1)
    assert await cache.delete("a") is False and await cache.delete_by_tag("t") == 0
    runs = 0

    async def factory():
        nonlocal runs
        runs += 1
        return runs

    assert await cache.get_or_create("a", factory) == 1 and await cache.get_or_create("a", factory) == 2
    assert (await cache.statistics()).entries == 0
    assert len(health) == 1 and health[0].startswith("the cache store flaky failed: down")
    store.broken = False
    await cache.set("a", 1)
    assert await cache.get("a") == 1
    assert health[1:] == ["ok"]


class CountingStore(MemoryCacheStore):
    def __init__(self) -> None:
        super().__init__()
        self.sets: list[str] = []

    async def set(self, key, entry):
        self.sets.append(key)
        await super().set(key, entry)


async def test_local_is_process_memory_whatever_the_store_not_listed_by_main_a_store_of_its_own_in_the_api():
    store = CountingStore()
    cache = CliCache(store)
    await cache.local.set("users:p", {"a": 1}, CliCacheOptions(ttl=30))
    await cache.namespace("users").local.set("q", 2, CliCacheOptions(ttl=30))
    assert await cache.local.get("users:p") == {"a": 1}
    assert await cache.get("users:p") is CACHE_MISS and await cache.entry("users:p") is None
    assert (await cache.keys(None, "", 1, 10))[1] == 0 and store.sets == []
    stats = {n.name: n for n in (await cache.statistics()).namespaces}
    assert "users" not in stats or stats["users"].entries == 0
    local = cache.for_store("local")
    assert {n.name: n for n in (await local.statistics()).namespaces}["users"].entries == 2
    assert await local.clear_namespace("users") == 2
    assert await cache.local.get("users:p") is CACHE_MISS
    await cache.local.set("users:p", {"a": 1}, CliCacheOptions(ttl=30))
    await cache.namespace("users").local.set("q", 2, CliCacheOptions(ttl=30))
    assert await cache.for_store("local").clear_namespace("users") == 2
    await cache.local.set("users:p", 1)
    assert await cache.for_store("local").clear_all() == 1


async def test_a_get_or_create_in_flight_during_a_delete_tag_delete_or_prefix_delete_returns_its_value_but_does_not_keep_it():
    cache = CliCache(MemoryCacheStore())
    for invalidate in (lambda: cache.delete("a:k"), lambda: cache.delete_by_tag("a:t"), lambda: cache.delete_by_prefix("a:")):
        gate = asyncio.Event()

        async def factory():
            await gate.wait()
            return "old"

        pending = asyncio.ensure_future(cache.get_or_create("a:k", factory, CliCacheOptions(ttl=30, tags=["a:t"])))
        await asyncio.sleep(0.01)
        await invalidate()
        gate.set()
        assert await pending == "old"
        assert await cache.get("a:k") is CACHE_MISS
    # another namespace's delete does not stop it being kept
    gate = asyncio.Event()

    async def kept():
        await gate.wait()
        return "kept"

    pending = asyncio.ensure_future(cache.get_or_create("a:k", kept, CliCacheOptions(ttl=30)))
    await asyncio.sleep(0.01)
    await cache.delete("b:other")
    gate.set()
    await pending
    assert await cache.get("a:k") == "kept"


async def test_tags_from_adds_tags_from_the_value_and_invalidate_prefix_on_deletes_by_prefix_when_an_event_arrives():
    cache = CliCache(MemoryCacheStore())
    bus = CliEventBus()
    cache.attach_bus(bus)
    await cache.get_or_create("a:k", _const({"id": 7}), CliCacheOptions(ttl=30, tags_from=lambda v: [f"a:id:{v['id']}"]))
    assert await cache.delete_by_tag("a:id:7") == 1
    await cache.set("p:x:1", 1)
    await cache.set("p:x:2", 2)
    await cache.set("p:y:1", 3)
    cache.invalidate_prefix_on("p:*", lambda e: ["p:x:"])
    await bus.publish("p:changed", {})
    await asyncio.sleep(0.05)
    assert await cache.get("p:x:1") is CACHE_MISS and await cache.get("p:y:1") == 3


def _const(value):
    async def f():
        return value

    return f


async def test_no_namespace_holds_more_than_half_of_the_memory_store_a_flood_evicts_its_own_entries_not_another_namespaces():
    r = Rig(max_entries=100)
    for i in range(10):
        await r.cache.set(f"keep:{i}", i)
    for i in range(1000):
        await r.cache.set(f"http:flood:{i}", i)
    stats = {n.name: n for n in (await r.cache.statistics()).namespaces}
    assert stats["http"].entries == 50 and stats["keep"].entries == 10
    # the flood's own least recently used went; the newest are there
    assert await r.cache.get("http:flood:999") == 999 and await r.cache.get("http:flood:0") is CACHE_MISS
    r2 = Rig(max_bytes=1000)
    await r2.cache.set("keep:a", "k" * 100)
    for i in range(20):
        await r2.cache.set(f"big:{i}", "x" * 100)
    assert await r2.cache.get("keep:a") == "k" * 100
    assert {n.name: n for n in (await r2.cache.statistics()).namespaces}["big"].bytes <= 500


async def test_a_factory_that_never_settles_fails_its_callers_with_a_timeout_and_frees_the_key():
    r = Rig()

    async def never():
        await asyncio.sleep(60)

    results = await asyncio.gather(*[r.cache.get_or_create("a", never, CliCacheOptions(factory_timeout=0.05)) for _ in range(3)], return_exceptions=True)
    assert all(isinstance(x, TimeoutError) and "did not finish" in str(x) for x in results)
    assert await r.cache.get_or_create("a", _const(1)) == 1


async def test_every_caller_of_one_flight_gets_its_own_copy_a_date_is_not_json():
    r = Rig()

    async def factory():
        await asyncio.sleep(0.02)
        return {"list": [1]}

    a, b = await asyncio.gather(r.cache.get_or_create("a", factory), r.cache.get_or_create("a", factory))
    a["list"].append(2)
    assert b == {"list": [1]} and await r.cache.get("a") == {"list": [1]}
    with pytest.raises(ValueError, match="cannot be cached"):
        await r.cache.set("d", dt.datetime.now())


async def test_one_owner_per_plugin_cache_namespace_a_second_owner_is_an_error_naming_both():
    cache = CliCache(MemoryCacheStore())
    cache.namespace_for("reports", "pkg-a")
    cache.namespace_for("reports", "pkg-a")
    with pytest.raises(ValueError, match="pkg-a and pkg-b"):
        cache.namespace_for("reports", "pkg-b")


async def test_a_store_set_after_the_cache_started_is_started():
    import asyncio

    started: list = []

    class Late(MemoryCacheStore):
        async def start(self, host):
            started.append(host.instance_id)

    cache = CliCache(MemoryCacheStore())
    await cache.start("copy-1", None)
    cache.use_store(Late())
    await asyncio.sleep(0.05)
    assert started == ["copy-1"]


async def test_reading_a_sliding_entry_that_was_deleted_meanwhile_does_not_bring_it_back():
    from qodalis_cli_server_abstractions.cache import CliCacheOptions

    cache = CliCache(MemoryCacheStore())
    await cache.set("app:k", 1, CliCacheOptions(ttl=60, sliding_ttl=30))
    stored = await cache._read("app:k")
    await cache.delete("app:k")
    await cache._fresh("app:k", stored)
    assert await cache.get("app:k") is CACHE_MISS
