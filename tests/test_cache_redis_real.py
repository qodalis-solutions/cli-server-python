"""What only a real Redis shows (contract 11.1, 20.4, 35-39).  Skipped without ``QCLI_TEST_REDIS``; the restart test also needs
``QCLI_TEST_REDIS_CONTAINER`` (the name of the Docker container that runs that Redis) and the ``maxmemory`` test changes the server's ``maxmemory`` for
its duration (a Redis of its own, please).  Every test uses a key prefix of its own."""

from __future__ import annotations

import asyncio
import base64
import gc
import json
import os
import random
import string
import subprocess
import time

import pytest
import pytest_asyncio

from qodalis_cli.cache import CliCache
from qodalis_cli.services.cli_event_bus import CliEventBus
from qodalis_cli_cache_redis import HybridCacheStore, RedisCacheStore
from qodalis_cli_config_redis import CliRedisConfigStore
from qodalis_cli_server_abstractions.cache import CACHE_INVALIDATED_EVENT, CACHE_MISS, CliCacheOptions, CliCacheStored, MemoryCacheStore

URL = os.environ.get("QCLI_TEST_REDIS")
CONTAINER = os.environ.get("QCLI_TEST_REDIS_CONTAINER")
needs_redis = pytest.mark.skipif(not URL, reason="QCLI_TEST_REDIS is not set")
needs_container = pytest.mark.skipif(not (URL and CONTAINER), reason="QCLI_TEST_REDIS and QCLI_TEST_REDIS_CONTAINER are not set")


def fresh_prefix() -> str:
    return "qcli:testreal:" + "".join(random.choices(string.ascii_lowercase + string.digits, k=8)) + ":"


def entry(value, tags=(), ttl_ms=60_000) -> CliCacheStored:
    now = time.time() * 1000
    return CliCacheStored(value=json.dumps(value, ensure_ascii=False), written_at=now, expires_at=now + ttl_ms, stale_until=now + ttl_ms, tags=list(tags))


@pytest_asyncio.fixture
async def cleanup():
    things: list = []
    prefixes: list = []
    yield things, prefixes
    for stop in reversed(things):
        await stop()
    if URL and prefixes:
        import redis.asyncio as aioredis

        r = aioredis.from_url(URL)
        for p in prefixes:
            batch = [k async for k in r.scan_iter(match=f"{p}*", count=1000)]
            for i in range(0, len(batch), 1000):
                await r.delete(*batch[i:i + 1000])
        await r.aclose()


async def make_store(cleanup, **kw) -> RedisCacheStore:
    things, prefixes = cleanup
    prefix = kw.pop("prefix", None) or fresh_prefix()
    prefixes.append(prefix)
    store = RedisCacheStore(url=URL, key_prefix=prefix, **kw)
    things.append(store.stop)
    return store


@needs_redis
@pytest.mark.asyncio
async def test_the_scripts_really_run_a_write_prunes_expired_tag_members_and_a_rewrite_leaves_the_old_tag(cleanup):
    store = await make_store(cleanup)
    p = store.key_prefix
    await store.set("a:1", entry(1, ["t"], ttl_ms=150))
    await store.set("a:2", entry(2, ["t"], ttl_ms=60_000))
    assert await store.client.zcard(f"{p}~tag:t") == 2
    await asyncio.sleep(0.25)
    # The script of the next write removes the members whose time passed (ZREMRANGEBYSCORE), and keeps the set as long as its longest member
    await store.set("a:3", entry(3, ["t"], ttl_ms=60_000))
    assert sorted(await store.client.zrange(f"{p}~tag:t", 0, -1)) == ["a:2", "a:3"]
    assert 50_000 < await store.client.pttl(f"{p}~tag:t") <= 60_000
    # A rewrite without the tag takes the key out of its set; the delete takes it out of every set
    await store.set("a:2", entry(2, ["u"]))
    assert sorted(await store.client.zrange(f"{p}~tag:t", 0, -1)) == ["a:3"] and await store.client.zrange(f"{p}~tag:u", 0, -1) == ["a:2"]
    assert await store.delete("a:3") is True
    assert await store.client.exists(f"{p}~tag:t") == 0  # the last member leaves, the empty sorted set is gone
    # A tag delete prunes expired members too and answers what it really deleted
    await store.set("b:1", entry(1, ["w"], ttl_ms=100))
    await store.set("b:2", entry(2, ["w"]))
    await asyncio.sleep(0.2)
    assert await store.delete_by_tag("w") == 1 and await store.client.exists(f"{p}~tag:w") == 0


@needs_redis
@pytest.mark.asyncio
async def test_a_ttl_really_expires_in_redis_the_entry_and_a_tag_set_with_no_live_member(cleanup):
    store = await make_store(cleanup)
    p = store.key_prefix
    await store.set("e:1", entry("x", ["short"], ttl_ms=300))
    assert 0 < await store.client.pttl(f"{p}e:1") <= 300 and 0 < await store.client.pttl(f"{p}~tag:short") <= 300
    await asyncio.sleep(0.5)
    assert await store.client.exists(f"{p}e:1") == 0 and await store.client.exists(f"{p}~tag:short") == 0
    assert await store.get("e:1") is None and await store.delete_by_tag("short") == 0
    # A stale-while-revalidate entry stays in Redis for its whole window; the store hides it once the window passed
    now = time.time() * 1000
    await store.set("e:2", CliCacheStored(value="1", written_at=now, expires_at=now + 100, stale_until=now + 400, tags=[]))
    await asyncio.sleep(0.2)
    assert await store.get("e:2") is not None
    await asyncio.sleep(0.4)
    assert await store.get("e:2") is None and await store.client.exists(f"{p}e:2") == 0


@needs_redis
@pytest.mark.asyncio
async def test_the_config_stores_scripts_really_run_the_version_script_and_the_write_script(cleanup):
    things, prefixes = cleanup
    prefix = fresh_prefix()
    prefixes.append(prefix)
    store = CliRedisConfigStore(url=URL, key_prefix=prefix)
    things.append(store.close)
    assert await store.versions([("p", "a"), ("p", "b")]) == [0, 0]
    await store.write("p", "a", {"x": 1})
    await store.write("p", "a", {"x": 2})
    await store.write("p", "b", {"y": "日本語"})
    assert await store.versions([("p", "b"), ("p", "missing"), ("p", "a")]) == [1, 0, 2]
    assert await store.versions([]) == []
    assert (await store.read("p", "b")).values == {"y": "日本語"}


@needs_redis
@pytest.mark.asyncio
async def test_the_lock_is_released_only_by_its_holder_and_ends_by_its_time_on_redis(cleanup):
    store = await make_store(cleanup)
    lock_key = f"{store.key_prefix}~lock:k"
    release = await store.lock("k", 60_000)
    assert release is not None and await store.client.pttl(lock_key) > 50_000
    await store.client.set(lock_key, "someone-else", px=60_000)  # the lock passed to another holder
    await release()  # the script compares the token: it must not delete the other holder's lock
    assert await store.client.get(lock_key) == "someone-else"
    await store.client.delete(lock_key)
    again = await store.lock("k", 60_000)
    assert again is not None
    await again()
    assert await store.client.exists(lock_key) == 0


@needs_redis
@pytest.mark.asyncio
async def test_fifty_thousand_keys_list_in_pages_with_scan_and_stats_and_a_prefix_delete_count_them_all(cleanup):
    store = await make_store(cleanup)
    p = store.key_prefix
    now = time.time() * 1000
    blob = json.dumps(CliCacheStored(value='"v"', written_at=now, expires_at=now + 600_000, stale_until=now + 600_000, tags=["bulk"]).to_dict())
    for start in range(0, 50_000, 5_000):
        pipe = store.client.pipeline()
        for i in range(start, start + 5_000):
            pipe.set(f"{p}ns{i % 2}:k{i:05d}", blob, px=600_000)
        await pipe.execute()
    items, total = await store.keys("", "", 1, 10)
    assert total == 50_000 and len(items) == 10 and items[0].key == "ns0:k00000"
    seen = set()
    for page in (1, 250, 500):
        items, total = await store.keys("", "", page, 100)
        assert total == 50_000 and len(items) == 100
        seen.update(k.key for k in items)
    assert len(seen) == 300
    items, total = await store.keys("ns1:", "", 3, 1000)
    assert total == 25_000 and len(items) == 1000 and all(k.key.startswith("ns1:") for k in items)
    items, total = await store.keys("", "k4999", 1, 100)
    assert total == 10 and len(items) == 10
    items, total = await store.keys("", "", 501, 100)
    assert total == 50_000 and items == []
    stats = await store.stats()
    assert stats.entries == 50_000 and {n["name"]: n["entries"] for n in stats.namespaces} == {"ns0": 25_000, "ns1": 25_000}
    assert await store.delete_by_prefix("ns0:") == 25_000
    assert (await store.keys("", "", 1, 10))[1] == 25_000
    assert await store.delete_by_prefix("") == 25_000


@needs_redis
@pytest.mark.asyncio
async def test_binary_unicode_and_five_megabyte_values_round_trip_through_the_store_and_the_cache(cleanup):
    store = await make_store(cleanup)
    cache = CliCache(store, max_entry_bytes=8 * 1024 * 1024)
    values = {
        "unicode": "日本語 ключ 🎉 é́ \U0001f469‍\U0001f4bb",
        "controls": "".join(chr(c) for c in range(0, 32)) + "\u007f\u0085  ﻿￿",
        "binary": base64.b64encode(os.urandom(300_000)).decode("ascii"),
        "quotes": 'a"b\\c\'d\n\r\t</script>',
        "nested": {"kü": [1, 2.5, None, True, {"": ""}], "big": list(range(1000))},
    }
    for name, value in values.items():
        await cache.set(f"rt:{name}", value, CliCacheOptions(ttl=60, tags=["rt"]))
        assert await cache.get(f"rt:{name}") == value, name
    big = "ж" * 2_800_000  # 5.6 MB as UTF-8
    assert len(big.encode("utf-8")) > 5 * 1024 * 1024
    await cache.set("rt:big", big, CliCacheOptions(ttl=60))
    assert await cache.get("rt:big") == big
    items, total = await store.keys("rt:", "big", 1, 10)
    assert total == 1 and items[0].bytes == len(json.dumps(big, ensure_ascii=False).encode("utf-8"))
    # The default limit of one entry still refuses it (one MB), without an error
    small = CliCache(store)
    await small.set("rt:over", "x" * 1_200_000, CliCacheOptions(ttl=60))
    assert await small.get("rt:over") is CACHE_MISS
    assert await cache.delete_by_tag("rt") == len(values)


async def two_shared_copies(cleanup, hybrid: bool):
    things, prefixes = cleanup
    prefix = fresh_prefix()
    prefixes.append(prefix)
    copies = []
    for i in range(2):
        back = RedisCacheStore(url=URL, key_prefix=prefix)
        store = HybridCacheStore(back, MemoryCacheStore(max_entries=100)) if hybrid else back
        cache = CliCache(store)
        bus = CliEventBus()
        seen: list = []
        bus.subscribe(CACHE_INVALIDATED_EVENT, lambda e, seen=seen: seen.append(e.data))
        # ``transport_shared``: a shared event transport, as with RabbitMQ or the database: a store that is not shared would announce
        await cache.start(f"copy-{i}", bus, transport_shared=lambda: True)
        things.append(cache.stop)
        copies.append((cache, bus, seen))
    return copies


@needs_redis
@pytest.mark.asyncio
async def test_two_servers_on_one_redis_see_each_others_writes_and_announce_nothing_in_redis_mode(cleanup):
    (a, _, seen_a), (b, _, seen_b) = await two_shared_copies(cleanup, hybrid=False)
    await a.set("app:one", {"v": 1}, CliCacheOptions(ttl=60, tags=["g"]))
    assert await b.get("app:one") == {"v": 1}
    await b.set("app:two", {"v": 2}, CliCacheOptions(ttl=60))
    assert await a.get("app:two") == {"v": 2}
    await a.set("app:one", {"v": 3})  # a replacement is seen at once, with no memory in front to empty
    assert await b.get("app:one") == {"v": 3}
    await a.delete("app:one")
    assert await b.get("app:one") is CACHE_MISS
    await b.delete_by_tag("g")
    await a.delete_by_prefix("app:")
    assert await b.get("app:two") is CACHE_MISS
    await asyncio.sleep(0.2)
    assert seen_a == [] and seen_b == []  # the store is shared: nothing is announced


@needs_redis
@pytest.mark.asyncio
async def test_in_hybrid_mode_copy_b_memory_is_dropped_when_copy_a_deletes_and_every_delete_is_announced(cleanup):
    copies = await two_shared_copies(cleanup, hybrid=True)
    (a, bus_a, seen_a), (b, bus_b, seen_b) = copies
    # The test's buses are separate memory transports: forward the announcement of one to the other, as a shared transport does
    bus_a.subscribe(CACHE_INVALIDATED_EVENT, lambda e: asyncio.ensure_future(bus_b.publish(CACHE_INVALIDATED_EVENT, e.data)) if e.data.get("origin") == "copy-0" else None)
    await a.set("app:one", 1, CliCacheOptions(ttl=60, tags=["g"]))
    assert await b.get("app:one") == 1
    front_b = b.store.front
    assert await front_b.get("app:one") is not None  # B holds it in memory now
    await a.delete("app:one")
    for _ in range(100):
        if await front_b.get("app:one") is None:
            break
        await asyncio.sleep(0.02)
    assert await front_b.get("app:one") is None and await b.get("app:one") is CACHE_MISS
    assert [e["keys"] for e in seen_a if "keys" in e] == [["app:one"]]


# ---------------------------------------------------------------------------
# A Redis that restarts
# ---------------------------------------------------------------------------


async def docker(*args: str) -> str:
    out = await asyncio.to_thread(subprocess.run, ["docker", *args], capture_output=True, text=True, timeout=120, check=True)
    return out.stdout


async def connections_received(client) -> int:
    return int((await client.info("stats"))["total_connections_received"])


@needs_container
@pytest.mark.asyncio
async def test_a_redis_restart_mid_use_fails_cleanly_health_follows_and_nothing_is_left_behind(cleanup):
    import redis.asyncio as aioredis

    things, prefixes = cleanup
    prefix = fresh_prefix()
    prefixes.append(prefix)
    loop = asyncio.get_running_loop()
    unhandled: list = []
    loop.set_exception_handler(lambda _loop, ctx: unhandled.append(ctx))
    states: list = []
    store = HybridCacheStore(RedisCacheStore(url=URL, key_prefix=prefix), MemoryCacheStore(max_entries=100), retry_seconds=(0.2,))
    cache = CliCache(store, health_ok=lambda: states.append("ok"), health_failing=lambda m: states.append("failing"))
    bus = CliEventBus()
    await cache.start("copy-0", bus)
    things.append(cache.stop)
    probe = aioredis.from_url(URL)
    try:
        await cache.set("app:k", {"v": 1}, CliCacheOptions(ttl=300, tags=["g"]))
        assert await cache.get("app:k") == {"v": 1}
        assert await cache.verify() is True
        before = await connections_received(probe)
        restart = asyncio.ensure_future(docker("restart", "-t", "1", CONTAINER))
        errors: dict = {}
        ops = 0
        recovered_at = None
        started = time.time()
        # The store itself raises while Redis is away: a connection error or a timeout, nothing else
        while not restart.done() or recovered_at is None:
            ops += 1
            try:
                await store.back.set("probe", entry(1))
                if restart.done() and recovered_at is None:
                    recovered_at = time.time()
            except Exception as err:  # noqa: BLE001
                errors[type(err).__name__] = errors.get(type(err).__name__, 0) + 1
            # The cache over it never raises: a read misses, a write is dropped, health says failing
            assert await cache.get("app:nothing") is CACHE_MISS
            await cache.set("app:during", 1, CliCacheOptions(ttl=60))
            await cache.delete("app:during")
            if time.time() - started > 60:
                raise AssertionError("Redis did not come back")
            await asyncio.sleep(0.05)
        await restart
        assert set(errors) <= {"ConnectionError", "TimeoutError", "BusyLoadingError", "ClientConnectionError"}, errors
        assert errors, "the restart was not noticed"
        # Without restarting anything here: the cache works again and the health entry is ok again
        await cache.set("app:after", {"v": 2}, CliCacheOptions(ttl=60))
        assert await cache.get("app:after") == {"v": 2}
        assert states and states[0] == "failing" and states[-1] == "ok", states
        # No reconnect storm: a few connections, not one per attempt
        storm = await connections_received(probe) - before
        assert storm < 40 and storm < ops, (storm, ops)
        await asyncio.sleep(1.0)  # the retry of a pending delete runs
        assert not store.pending["keys"] and not store.pending["tags"] and not store.pending["prefixes"]
        gc.collect()
        await asyncio.sleep(0.1)
        gc.collect()
        assert unhandled == [], unhandled
    finally:
        loop.set_exception_handler(None)
        await probe.aclose()


# ---------------------------------------------------------------------------
# maxmemory: Redis evicts what it likes
# ---------------------------------------------------------------------------


@needs_redis
@pytest.mark.asyncio
async def test_a_tag_set_or_an_entry_evicted_by_redis_is_harmless_to_the_cache_and_the_step_cache_key(cleanup):
    from qodalis_cli_flows.steps.step_cache_key import STEP_KEY_ENTRY, STEP_KEY_NAMESPACE, StepCacheKey

    store = await make_store(cleanup)
    p = store.key_prefix
    cache = CliCache(store)
    view = cache.namespace_for(STEP_KEY_NAMESPACE, "flows")
    first = await StepCacheKey(lambda: view).get()
    assert first is not None and len(first) == 32
    assert await StepCacheKey(lambda: view).get() == first  # another copy reads the same key
    # An eviction is a DEL of one key.  The key's entry: the next reader makes a new key, nothing raises, and the old key's entries are simply never found
    await store.client.delete(f"{p}{STEP_KEY_NAMESPACE}:{STEP_KEY_ENTRY}")
    second = await StepCacheKey(lambda: view).get()
    assert second is not None and second != first and await StepCacheKey(lambda: view).get() == second
    # A tag set: the entries it listed stay in Redis until their own time, a tag delete answers 0 and raises nothing; no new write is confused by it
    await cache.set("t:1", 1, CliCacheOptions(ttl=60, tags=["g"]))
    await store.client.delete(f"{p}~tag:g")
    assert await cache.delete_by_tag("g") == 0
    await cache.set("t:2", 2, CliCacheOptions(ttl=60, tags=["g"]))
    assert await cache.delete_by_tag("g") == 1 and await cache.get("t:2") is CACHE_MISS and await cache.delete("t:1") is True
    # An entry evicted while its tag set lives: the tag delete skips it and removes the member
    await cache.set("t:3", 3, CliCacheOptions(ttl=60, tags=["g"]))
    await store.client.delete(f"{p}t:3")
    assert await cache.delete_by_tag("g") == 0 and await store.client.exists(f"{p}~tag:g") == 0
    assert (await store.stats()).entries == 1  # the step cache key


@needs_redis
@pytest.mark.asyncio
async def test_real_eviction_under_maxmemory_allkeys_lru_never_makes_an_operation_fail(cleanup):
    import redis.asyncio as aioredis

    store = await make_store(cleanup)
    admin = aioredis.from_url(URL, decode_responses=True)
    old_max = (await admin.config_get("maxmemory"))["maxmemory"]
    old_policy = (await admin.config_get("maxmemory-policy"))["maxmemory-policy"]
    cache = CliCache(store)
    filler = f"{store.key_prefix}filler:"
    try:
        used = int((await admin.info("memory"))["used_memory"])
        await admin.config_set("maxmemory", str(used + 6 * 1024 * 1024))
        await admin.config_set("maxmemory-policy", "allkeys-lru")
        evicted_before = int((await admin.info("stats"))["evicted_keys"])
        payload = "x" * 20_000
        for i in range(2_000):  # 40 MB through a 6 MB room
            await cache.set(f"fill:{i}", payload, CliCacheOptions(ttl=300, tags=[f"t{i % 7}"]))
        assert int((await admin.info("stats"))["evicted_keys"]) > evicted_before, "Redis did not evict"
        for tag in (f"t{i}" for i in range(7)):
            assert await cache.delete_by_tag(tag) >= 0
        assert await cache.delete_by_prefix("fill:") >= 0
        await cache.set("fill:last", 1, CliCacheOptions(ttl=60))
        assert await cache.get("fill:last") == 1
        assert (await store.stats()).entries == 1
    finally:
        await admin.config_set("maxmemory-policy", old_policy)
        await admin.config_set("maxmemory", old_max)
        await admin.aclose()
        del filler


# ---------------------------------------------------------------------------
# More callers than connections
# ---------------------------------------------------------------------------


def test_the_store_has_a_pool_that_waits_for_a_free_connection_instead_of_refusing_the_one_after_the_limit():
    """redis-py's default pool raises MaxConnectionsError at its 101st connection: a busy server then lost its cache calls (reads missed, locks failed, health flapped)."""
    import redis.asyncio as aioredis

    store = RedisCacheStore(url="redis://localhost:1/0")
    pool = store.client.connection_pool
    assert isinstance(pool, aioredis.BlockingConnectionPool) and 16 <= pool.max_connections <= 512 and pool.timeout >= 1
    assert pool.connection_kwargs["socket_timeout"] <= 5 and pool.connection_kwargs["socket_connect_timeout"] <= 5


@needs_redis
@pytest.mark.asyncio
async def test_five_hundred_concurrent_calls_all_succeed_on_a_bounded_number_of_connections(cleanup):
    store = await make_store(cleanup)
    await store.set("c:k", entry({"v": 1}))
    before = int((await store.client.info("clients"))["connected_clients"])
    results = await asyncio.gather(*[store.get("c:k") if i % 2 else store.set(f"c:{i}", entry(i, ["g"])) for i in range(500)], return_exceptions=True)
    assert [r for r in results if isinstance(r, Exception)] == []
    after = int((await store.client.info("clients"))["connected_clients"])
    assert after - before <= store.client.connection_pool.max_connections
    cache = CliCache(store)
    got = await asyncio.gather(*[cache.get_or_create("c:made", _slow_value, CliCacheOptions(ttl=30)) for _ in range(400)])
    assert got == [{"made": 1}] * 400


async def _slow_value():
    await asyncio.sleep(0.05)
    return {"made": 1}


@needs_container
@pytest.mark.asyncio
async def test_after_a_redis_restart_an_idle_cache_turns_ok_again_by_itself(cleanup):
    things, prefixes = cleanup
    prefix = fresh_prefix()
    prefixes.append(prefix)
    states: list = []
    cache = CliCache(RedisCacheStore(url=URL, key_prefix=prefix), health_ok=lambda: states.append("ok"), health_failing=lambda m: states.append("failing"), probe_seconds=(0.2,))
    things.append(cache.stop)
    await cache.start("copy-0", CliEventBus())
    await docker("pause", CONTAINER)
    try:
        assert await cache.get("app:k") is CACHE_MISS  # the first call that fails reports it ...
    finally:
        await docker("unpause", CONTAINER)
    deadline = time.time() + 10
    while states != ["failing", "ok"] and time.time() < deadline:  # ... and nothing else calls the cache: the probe finds Redis again
        await asyncio.sleep(0.1)
    assert states == ["failing", "ok"], states


@needs_container
@pytest.mark.asyncio
async def test_while_redis_hangs_a_get_or_create_waits_for_one_timeout_not_three_and_the_loop_stays_free(cleanup):
    things, prefixes = cleanup
    prefix = fresh_prefix()
    prefixes.append(prefix)
    cache = CliCache(RedisCacheStore(url=URL, key_prefix=prefix), probe_seconds=(0.2,))
    things.append(cache.stop)
    await cache.start("copy-0", CliEventBus())
    runs = {"n": 0}

    async def factory():
        runs["n"] += 1
        return {"v": runs["n"]}

    lag = {"max": 0.0}

    async def watch():
        while True:
            t = time.perf_counter()
            await asyncio.sleep(0.01)
            lag["max"] = max(lag["max"], time.perf_counter() - t - 0.01)

    watcher = asyncio.ensure_future(watch())
    await docker("pause", CONTAINER)
    try:
        started = time.monotonic()
        # The read waits for the socket timeout (2 s); the lock and the write after it are refused at once: before, each waited its own 2 s (6+ s in all)
        assert await cache.get_or_create("app:hung", factory, CliCacheOptions(ttl=30)) == {"v": 1}
        first = time.monotonic() - started
        started = time.monotonic()
        answers = await asyncio.gather(*[cache.get_or_create(f"app:hung{i}", factory, CliCacheOptions(ttl=30)) for i in range(50)])
        second = time.monotonic() - started
    finally:
        await docker("unpause", CONTAINER)
        watcher.cancel()
    assert len(answers) == 50 and runs["n"] == 51
    assert first < 3.5, first  # one timeout, not three
    assert second < 0.5, second  # inside the window: nothing waits at all
    assert lag["max"] < 0.5, lag
