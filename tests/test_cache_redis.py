"""The cache-redis plugin (contract 11.1 and 20.4).  Needs a Redis: ``docker run --rm -d -p 56381:6379 redis:7`` and ``QCLI_TEST_REDIS=redis://localhost:56381``.
Every test uses a key prefix of its own."""

from __future__ import annotations

import asyncio
import json
import os
import random
import string
import time

import pytest
import pytest_asyncio

from qodalis_cli.cache import CliCache
from qodalis_cli.services.cli_event_bus import CliEventBus
from qodalis_cli_cache_redis import HybridCacheStore, RedisCacheStore, cache_key_prefix
from qodalis_cli_server_abstractions.cache import CACHE_INVALIDATED_EVENT, CACHE_MISS, CliCacheOptions, CliCacheStored, MemoryCacheStore

URL = os.environ.get("QCLI_TEST_REDIS")
needs_redis = pytest.mark.skipif(not URL, reason="QCLI_TEST_REDIS is not set")


async def until(condition, seconds: float = 5.0) -> None:
    end = time.time() + seconds
    while True:
        value = condition()
        if asyncio.iscoroutine(value):
            value = await value
        if value:
            return
        if time.time() > end:
            raise AssertionError("timed out")
        await asyncio.sleep(0.015)


def fresh_prefix() -> str:
    return "qcli:test:" + "".join(random.choices(string.ascii_lowercase + string.digits, k=8)) + ":"


def entry(value, tags=(), ttl_ms=60_000) -> CliCacheStored:
    now = time.time() * 1000
    return CliCacheStored(value=json.dumps(value), written_at=now, expires_at=now + ttl_ms, stale_until=now + ttl_ms, tags=list(tags))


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
            keys = await r.keys(f"{p}*")
            if keys:
                await r.delete(*keys)
        await r.aclose()


def test_the_key_prefix_has_the_deployment_id_unless_a_setting_gives_one():
    assert cache_key_prefix("", "") == "qcli:cache:default:" and cache_key_prefix("qcli:cache:", "prod") == "qcli:cache:prod:"
    assert cache_key_prefix("mine:", "prod") == "mine:"


@needs_redis
@pytest.mark.asyncio
async def test_store_basics_get_set_expiry_delete_tags_prefix_keys_stats_and_the_internal_keys(cleanup):
    things, prefixes = cleanup
    prefix = fresh_prefix()
    prefixes.append(prefix)
    store = RedisCacheStore(url=URL, key_prefix=prefix)
    things.append(store.stop)
    assert await store.get("a") is None
    await store.set("a", entry({"n": 1}, ["t"]))
    assert json.loads((await store.get("a")).value) == {"n": 1}
    await store.set("short", entry(1, ttl_ms=120))
    await asyncio.sleep(0.2)
    assert await store.get("short") is None
    assert await store.delete("a") is True and await store.delete("a") is False
    await store.set("x:1", entry(1, ["x", "y"]))
    await store.set("x:2", entry(2, ["x"]))
    await store.set("x:3", entry(3, ["y"]))
    await store.set("x:1", entry(1, ["y"]))  # a rewrite leaves the old tag
    assert await store.delete_by_tag("x") == 1 and await store.get("x:1") is not None
    assert await store.delete_by_tag("y") == 2 and (await store.keys("", "", 1, 10))[1] == 0
    for i in range(5):
        await store.set(f"ns:k{i}", entry("x" * (i + 1), ["t"]))
    await store.set("u*sers:c", entry(1))
    await store.set("other:Z", entry(1))
    items, total = await store.keys("ns:", "", 2, 2)
    assert total == 5 and [k.key for k in items] == ["ns:k2", "ns:k3"] and items[0].bytes == len('"xxx"') and items[0].tags == ["t"]
    assert [k.key for k in (await store.keys("", "K4", 1, 10))[0]] == ["ns:k4"]
    stats = await store.stats()
    assert stats.entries == 7 and {n["name"]: n["entries"] for n in stats.namespaces} == {"ns": 5, "other": 1, "u*sers": 1}
    assert await store.delete_by_prefix("u*") == 1  # glob characters are plain text
    assert await store.delete_by_prefix("ns:") == 5
    assert await store.delete_by_prefix("") == 1
    # keys that start with ~ are the store's own: refused everywhere
    with pytest.raises(ValueError, match="cannot start with ~"):
        await store.set("~tag:x", entry(1))
    assert await store.get("~tag:x") is None and await store.delete("~lock:x") is False
    assert await store.delete_by_tag("~x") == 0 and await store.delete_by_prefix("~") == 0 and (await store.keys("~", "", 1, 5))[1] == 0


@needs_redis
@pytest.mark.asyncio
async def test_lock_one_holder_released_by_its_own_token_only_and_ended_by_its_time(cleanup):
    things, prefixes = cleanup
    prefix = fresh_prefix()
    prefixes.append(prefix)
    store = RedisCacheStore(url=URL, key_prefix=prefix)
    things.append(store.stop)
    release = await store.lock("k", 5000)
    assert release is not None and await store.lock("k", 5000) is None
    await release()
    again = await store.lock("k", 80)
    assert again is not None
    await asyncio.sleep(0.15)
    second = await store.lock("k", 5000)
    assert second is not None
    await again()  # the first holder's late release must not free the second's lock
    assert await store.lock("k", 5000) is None
    await second()


@needs_redis
@pytest.mark.asyncio
async def test_ten_thousand_members_in_one_tag_are_deleted_in_batches_and_the_set_is_gone(cleanup):
    things, prefixes = cleanup
    prefix = fresh_prefix()
    prefixes.append(prefix)
    store = RedisCacheStore(url=URL, key_prefix=prefix)
    things.append(store.stop)
    pipe = store.client.pipeline()
    for i in range(10_000):
        pipe.set(f"{prefix}bulk:{i}", json.dumps(entry(i, ["big"]).to_dict()), px=60_000)
        pipe.zadd(f"{prefix}~tag:big", {f"bulk:{i}": time.time() * 1000 + 60_000})
    await pipe.execute()
    assert await store.delete_by_tag("big") == 10_000
    assert await store.client.exists(f"{prefix}~tag:big") == 0 and (await store.keys("bulk:", "", 1, 5))[1] == 0


@needs_redis
@pytest.mark.asyncio
async def test_two_copies_share_one_redis_the_factory_runs_once_and_tags_and_prefixes_delete_for_both(cleanup):
    things, prefixes = cleanup
    prefix = fresh_prefix()
    prefixes.append(prefix)

    def make() -> CliCache:
        cache = CliCache(RedisCacheStore(url=URL, key_prefix=prefix))
        things.append(cache.stop)
        return cache

    a, b = make(), make()
    runs = {"n": 0}

    async def factory():
        runs["n"] += 1
        await asyncio.sleep(0.12)
        return {"n": runs["n"]}

    x, y = await asyncio.gather(a.get_or_create("shared:k", factory, CliCacheOptions(ttl=30)), b.get_or_create("shared:k", factory, CliCacheOptions(ttl=30)))
    assert runs["n"] == 1 and x == y
    await a.set("t:1", {"v": 1}, CliCacheOptions(tags=["grp"]))
    await a.set("t:2", {"v": 2}, CliCacheOptions(tags=["grp"]))
    assert await b.get("t:1") == {"v": 1}
    assert await b.delete_by_tag("grp") == 2 and await a.get("t:2") is CACHE_MISS
    assert await a.delete_by_prefix("shared:") == 1 and await b.get("shared:k") is CACHE_MISS
    assert (await b.statistics()).backend == "redis"


@needs_redis
@pytest.mark.asyncio
async def test_two_deployments_with_their_own_prefix_on_one_redis_do_not_see_each_other(cleanup):
    things, prefixes = cleanup
    base = fresh_prefix()
    prefixes.append(base)
    prefixes.extend(["qcli:cache:t-one:", "qcli:cache:t-two:"])
    one = CliCache(RedisCacheStore(url=URL, key_prefix=cache_key_prefix("", "t-one")))
    two = CliCache(RedisCacheStore(url=URL, key_prefix=cache_key_prefix("", "t-two")))
    things.extend([one.stop, two.stop])
    await one.set("app:k", 1)
    assert await two.get("app:k") is CACHE_MISS and await one.get("app:k") == 1
    await two.delete_by_prefix("")
    assert await one.get("app:k") == 1


class Copy:
    pass


async def copies(things, prefixes, n: int = 2, **kw) -> list:
    """Hybrid copies on one Redis; the buses forward the announcements to each other (the shared transport)."""
    prefix = fresh_prefix()
    prefixes.append(prefix)
    out: list = []
    for i in range(n):
        c = Copy()
        c.bus = CliEventBus()
        c.front = MemoryCacheStore(max_entries=2000)
        c.back = RedisCacheStore(url=URL, key_prefix=prefix)
        c.store = HybridCacheStore(c.back, c.front, **kw)
        c.cache = CliCache(c.store)
        await c.cache.start(f"copy-{i}", c.bus)
        things.append(c.cache.stop)
        c.announced = []
        out.append(c)
    for c in out:
        def forward(event, me=c, mine=f"copy-{out.index(c)}"):
            if event.data.get("origin") != mine:
                return  # one that came from the other copy
            me.announced.append(event.data)
            for other in out:
                if other is not me:
                    asyncio.ensure_future(other.bus.publish(CACHE_INVALIDATED_EVENT, event.data))
        c.bus.subscribe(CACHE_INVALIDATED_EVENT, forward)
    return out


async def in_memory(front, key) -> bool:
    return await front.get(key) is not None


async def gone(front, key) -> bool:
    return not await in_memory(front, key)


@needs_redis
@pytest.mark.asyncio
async def test_hybrid_a_read_fills_the_memory_and_a_delete_by_key_tag_and_prefix_empties_the_other_copys_memory(cleanup):
    things, prefixes = cleanup
    a, b = await copies(things, prefixes)
    await a.cache.set("app:one", {"v": 1}, CliCacheOptions(tags=["grp"]))
    await a.cache.set("app:two", {"v": 2}, CliCacheOptions(tags=["grp"]))
    await a.cache.set("lib:three", {"v": 3})
    for k in ("app:one", "app:two", "lib:three"):
        assert await b.cache.get(k) is not None
    assert await in_memory(b.front, "app:one") and not await in_memory(a.front, "app:one")
    await a.cache.delete("app:one")
    await until(lambda: gone(b.front, "app:one"))
    assert await b.cache.get("app:one") is CACHE_MISS
    await a.cache.delete_by_tag("grp")
    await until(lambda: gone(b.front, "app:two"))
    assert await b.cache.get("app:two") is CACHE_MISS
    await a.cache.delete_by_prefix("lib:")
    await until(lambda: gone(b.front, "lib:three"))
    assert await b.cache.get("lib:three") is CACHE_MISS
    await a.cache.set("app:x", {"v": 1})
    assert await b.cache.get("app:x") == {"v": 1}
    await a.cache.set("app:x", {"v": 2})  # an overwrite reaches the other copy
    await until(lambda: _is_v2(b))
    assert await b.cache.get("app:x") == {"v": 2}


async def _is_v2(copy) -> bool:
    return (await copy.cache.get("app:x")) == {"v": 2}


@needs_redis
@pytest.mark.asyncio
async def test_hybrid_a_new_key_is_not_announced_a_replacement_and_every_delete_are(cleanup):
    things, prefixes = cleanup
    a, b = await copies(things, prefixes)
    await a.cache.set("app:new", 1)
    await asyncio.sleep(0.1)
    assert a.announced == []
    await a.cache.set("app:new", 2)
    await a.cache.delete("app:new")
    await a.cache.delete_by_tag("t")
    await a.cache.delete_by_prefix("zz:")  # a namespace clear is announced as {namespace, all: true} (contract 35.9), not as a prefix
    await a.cache.delete_by_prefix("zz:sub:")  # a prefix below a namespace is announced as a prefix
    await until(lambda: len(a.announced) == 5)
    assert a.announced[0]["keys"] == ["app:new"] and a.announced[2]["tags"] == ["t"] and a.announced[0]["origin"] == "copy-0"
    assert a.announced[3] == {"origin": "copy-0", "namespace": "zz", "all": True}
    assert a.announced[4] == {"origin": "copy-0", "namespace": "zz", "prefixes": ["zz:sub:"]}


@needs_redis
@pytest.mark.asyncio
async def test_hybrid_a_failed_redis_delete_drops_memory_at_once_reads_miss_it_is_retried_and_announced(cleanup):
    things, prefixes = cleanup
    (a,) = await copies(things, prefixes, 1, retry_seconds=(0.05,))
    await a.cache.set("app:k", 1)
    assert await a.cache.get("app:k") == 1 and await in_memory(a.front, "app:k")
    real = a.back.delete
    fails = {"n": 2}

    async def flaky(key):
        if fails["n"] > 0:
            fails["n"] -= 1
            raise ConnectionError("down")
        return await real(key)

    a.back.delete = flaky  # type: ignore[method-assign]
    await a.cache.delete("app:k")
    assert not await in_memory(a.front, "app:k") and await a.cache.get("app:k") is CACHE_MISS  # pending: reads miss
    await until(lambda: not a.store.pending["keys"])
    assert await a.back.get("app:k") is None and a.announced and a.announced[-1]["keys"] == ["app:k"]


@needs_redis
@pytest.mark.asyncio
async def test_hybrid_a_read_in_flight_while_a_delete_happens_does_not_fill_the_memory(cleanup):
    things, prefixes = cleanup
    (a,) = await copies(things, prefixes, 1)
    await a.cache.set("app:k", 1)
    real = a.back.get
    started, gate = asyncio.Event(), asyncio.Event()

    async def slow(key):
        stored = await real(key)
        started.set()
        await gate.wait()
        return stored

    a.back.get = slow  # type: ignore[method-assign]
    reading = asyncio.ensure_future(a.store.get("app:k"))
    await started.wait()
    a.back.get = real  # type: ignore[method-assign]
    await a.cache.delete("app:k")
    gate.set()
    await reading
    assert not await in_memory(a.front, "app:k") and await a.cache.get("app:k") is CACHE_MISS


@needs_redis
@pytest.mark.asyncio
async def test_hybrid_the_front_keeps_an_entry_at_most_30_seconds_and_never_past_its_own_time(cleanup):
    things, prefixes = cleanup
    a, b = await copies(things, prefixes)
    await a.cache.set("app:short", 1, CliCacheOptions(ttl=1))
    assert await b.cache.get("app:short") == 1
    await asyncio.sleep(1.2)
    assert await b.cache.get("app:short") is CACHE_MISS
    assert b.front.limits[0] == 2000
    await a.cache.set("app:long", 1, CliCacheOptions(ttl=600))
    await b.cache.get("app:long")
    near = await b.front.get("app:long")
    assert near is not None and near.stale_until - time.time() * 1000 <= 30_500


# ------------------------------------------------------------------ the entry in a server


def test_without_a_url_the_entry_needs_configuration_and_the_cache_stays_in_memory(monkeypatch):
    from fastapi.testclient import TestClient

    from qodalis_cli import CliServerOptions, create_cli_server
    from qodalis_cli_cache_redis import plugin as entry

    monkeypatch.delenv("QCLI_CACHE_REDIS_URL", raising=False)
    monkeypatch.delenv("QCLI_CACHE_BACKEND", raising=False)
    result = create_cli_server(CliServerOptions(configure=lambda b: b.add_plugin(entry)))
    with TestClient(result.app):
        assert result.cache.store.name == "memory"
        state = {s.name: s.to_dict() for s in result.server_plugins.states()}["cache-redis"]
        assert state["status"] == "needs-configuration"


@needs_redis
def test_the_entry_with_a_url_mounts_the_store_of_the_mode_and_the_backend_environment_overrides_the_setting(monkeypatch):
    from fastapi.testclient import TestClient

    from qodalis_cli import CliServerOptions, create_cli_server
    from qodalis_cli_cache_redis import plugin as entry

    monkeypatch.setenv("QCLI_CACHE_REDIS_URL", URL)
    for backend, name in (("", "hybrid"), ("redis", "redis")):
        monkeypatch.setenv("QCLI_CACHE_BACKEND", backend) if backend else monkeypatch.delenv("QCLI_CACHE_BACKEND", raising=False)
        result = create_cli_server(CliServerOptions(configure=lambda b: b.add_plugin(entry)))
        with TestClient(result.app):
            assert result.cache.store.name == name


@needs_redis
@pytest.mark.asyncio
async def test_hybrid_a_read_that_starts_while_redis_is_still_deleting_does_not_refill_the_memory_with_the_old_value(cleanup):
    things, prefixes = cleanup
    (a,) = await copies(things, prefixes, 1)
    await a.cache.set("app:k", 1)
    real = a.back.delete
    started, gate = asyncio.Event(), asyncio.Event()

    async def slow(key):
        started.set()
        await gate.wait()
        return await real(key)

    a.back.delete = slow  # type: ignore[method-assign]
    deleting = asyncio.ensure_future(a.cache.delete("app:k"))
    await started.wait()
    await a.cache.get("app:k")  # Redis still has it: this read must not put it back in memory
    gate.set()
    await deleting
    assert not await in_memory(a.front, "app:k") and await a.cache.get("app:k") is CACHE_MISS


@needs_redis
def test_the_cache_backend_option_of_the_server_decides_the_mode_like_the_environment_variable(monkeypatch):
    from fastapi.testclient import TestClient

    from qodalis_cli import CliServerOptions, create_cli_server
    from qodalis_cli_cache_redis import plugin as entry

    monkeypatch.setenv("QCLI_CACHE_REDIS_URL", URL)
    monkeypatch.delenv("QCLI_CACHE_BACKEND", raising=False)
    result = create_cli_server(CliServerOptions(cache={"backend": "redis"}, configure=lambda b: b.add_plugin(entry)))
    with TestClient(result.app):
        assert result.cache.store.name == "redis"


@needs_redis
@pytest.mark.asyncio
async def test_two_level_mode_lists_main_and_memory_clearing_memory_acts_on_this_copy_clearing_main_empties_redis_and_every_copys_memory(cleanup):
    things, prefixes = cleanup
    a, b = await copies(things, prefixes, 2)
    await a.cache.set("app:one", 1)
    await a.cache.set("app:two", 2)
    assert await b.cache.get("app:one") == 1 and await b.cache.get("app:two") == 2
    assert a.cache.store_ids() == ["main", "memory", "local"]
    stores = {s["id"]: s for s in await b.cache.stores_stats()}
    assert stores["main"]["kind"] == "redis" and stores["main"]["shared"] is True and stores["main"]["entries"] == 2
    assert stores["memory"]["kind"] == "memory" and stores["memory"]["shared"] is False and stores["memory"]["entries"] == 2
    memory = b.cache.for_store("memory")
    keys, _ = await memory.keys(None, "", 1, 10)
    assert [k.key for k in keys] == ["app:one", "app:two"]
    assert await memory.clear_all() == 2
    assert await b.cache.get("app:one") == 1  # still in Redis
    await b.cache.get("app:two")
    await a.cache.get("app:two")
    assert await in_memory(b.front, "app:two") and await in_memory(a.front, "app:two")
    assert await b.cache.clear_all() == 2
    for _ in range(100):
        if not await in_memory(a.front, "app:two"):
            break
        await asyncio.sleep(0.05)
    assert not await in_memory(a.front, "app:two")
    assert await a.cache.get("app:two") is CACHE_MISS and await b.cache.get("app:one") is CACHE_MISS


@needs_redis
@pytest.mark.asyncio
async def test_stats_read_no_values_and_a_keys_page_reads_only_the_values_of_its_own_rows(cleanup):
    things, prefixes = cleanup
    prefix = fresh_prefix()
    prefixes.append(prefix)
    store = RedisCacheStore(url=URL, key_prefix=prefix)
    cache = CliCache(store)
    for i in range(40):
        await cache.set(f"app:k{i:02d}", "x" * 10)
    gets = lambda info: int(info.get("cmdstat_get", {}).get("calls", 0))  # noqa: E731
    await store.client.config_resetstat()
    stats = await store.stats()
    assert stats.entries == 40 and stats.bytes > 40 * 10
    assert gets(await store.client.info("commandstats")) == 0
    await store.client.config_resetstat()
    items, total = await store.keys("app:", "", 2, 5)
    assert total == 40 and [k.key for k in items] == [f"app:k{i:02d}" for i in range(5, 10)] and items[0].bytes == 12
    assert gets(await store.client.info("commandstats")) <= 5


@needs_redis
@pytest.mark.asyncio
async def test_a_failed_redis_delete_is_announced_as_pending_every_copy_treats_the_key_as_missing_until_the_retrying_copy_announces_its_success(cleanup):
    things, prefixes = cleanup
    a, b = await copies(things, prefixes, 2, retry_seconds=(0.03, 0.03, 0.03))
    await a.cache.set("app:k", "old")
    assert await b.cache.get("app:k") == "old"
    real_delete = a.back.delete

    async def refused(key):
        raise RuntimeError("redis refused")

    a.back.delete = refused  # type: ignore[method-assign]
    await a.cache.delete("app:k")
    for _ in range(100):
        if not await in_memory(b.front, "app:k"):
            break
        await asyncio.sleep(0.02)
    assert a.announced[-1].get("pending") is True
    # Redis still has it, but neither copy serves it and b's memory is not refilled from it
    assert await b.cache.get("app:k") is CACHE_MISS
    assert not await in_memory(b.front, "app:k")
    a.back.delete = real_delete  # type: ignore[method-assign]
    for _ in range(200):
        if len(a.announced) >= 2 and "pending" not in a.announced[-1]:
            break
        await asyncio.sleep(0.02)
    assert "pending" not in a.announced[-1]
    await a.cache.set("app:k", "new")
    for _ in range(100):
        if await b.cache.get("app:k") == "new":
            break
        await asyncio.sleep(0.02)
    assert await b.cache.get("app:k") == "new"


def test_the_deployment_id_always_exists_so_the_redis_prefix_and_the_rabbitmq_exchange_always_carry_it(monkeypatch):
    from fastapi.testclient import TestClient

    from qodalis_cli import CliServerOptions, create_cli_server
    from qodalis_cli_events_rabbitmq.plugin import events_exchange
    from qodalis_cli_server_abstractions import CliPluginEntryInfo

    assert events_exchange("", "") == "qcli.events.default" and events_exchange("", "prod") == "qcli.events.prod"
    monkeypatch.delenv("QCLI_DEPLOYMENT_ID", raising=False)
    seen: list = []

    def entry(context):
        seen.append(context.deployment_id)

    entry.plugin = CliPluginEntryInfo(id="probe", package="acme-probe", version="1.0.0")  # type: ignore[attr-defined]
    result = create_cli_server(CliServerOptions(configure=lambda b: b.add_plugin(entry)))
    with TestClient(result.app):
        pass
    assert seen == ["default"]


# ---------------------------------------------------------------------------
# A Redis that does not answer: the second call does not wait again
# ---------------------------------------------------------------------------


class _DownClient:
    def __init__(self) -> None:
        self.calls = 0
        self.down = True

    async def get(self, key):  # noqa: ANN001
        self.calls += 1
        if self.down:
            from redis.exceptions import TimeoutError as RedisTimeout

            raise RedisTimeout("Timeout reading from socket")
        return None

    async def ping(self):  # noqa: ANN201
        return True


@pytest.mark.asyncio
async def test_after_a_timeout_the_store_answers_at_once_for_a_second_instead_of_waiting_for_the_next_timeout():
    client = _DownClient()
    store = RedisCacheStore(client=client, breaker_seconds=0.3)
    with pytest.raises(Exception, match="Timeout"):
        await store.get("a")  # reached Redis, waited, failed
    started = time.monotonic()
    for _ in range(50):
        with pytest.raises(ConnectionError, match="not asked again"):
            await store.get("a")
    assert client.calls == 1 and time.monotonic() - started < 0.2
    await asyncio.sleep(0.35)
    client.down = False
    assert await store.get("a") is None and client.calls == 2  # the window ended: asked again, answered, closed
    client.down = True
    with pytest.raises(Exception, match="Timeout"):
        await store.get("a")
    client.down = False
    await store.ping()  # the probe of the cache's health always asks, and an answer closes the window
    assert await store.get("a") is None and client.calls == 4


@pytest.mark.asyncio
async def test_a_refused_connection_opens_the_window_as_a_timeout_does():
    class Refused(_DownClient):
        async def get(self, key):  # noqa: ANN001
            self.calls += 1
            raise ConnectionError("Connection refused")

    client = Refused()
    store = RedisCacheStore(client=client, breaker_seconds=5)
    with pytest.raises(ConnectionError, match="refused"):
        await store.get("a")
    for _ in range(3):
        with pytest.raises(ConnectionError, match="not asked again"):
            await store.get("a")
    assert client.calls == 1


@pytest.mark.asyncio
async def test_a_reply_of_redis_does_not_open_the_window():
    from redis.exceptions import ResponseError

    class Wrong(_DownClient):
        async def get(self, key):  # noqa: ANN001
            self.calls += 1
            raise ResponseError("WRONGTYPE Operation against a key holding the wrong kind of value")

    client = Wrong()
    store = RedisCacheStore(client=client, breaker_seconds=5)
    for _ in range(3):
        with pytest.raises(ResponseError):
            await store.get("a")
    assert client.calls == 3


@pytest.mark.asyncio
async def test_a_store_made_from_a_client_given_by_the_host_is_gated_too_and_zero_turns_the_gate_off():
    client = _DownClient()
    store = RedisCacheStore(client=client)
    with pytest.raises(Exception, match="Timeout"):
        await store.get("a")
    with pytest.raises(ConnectionError, match="not asked again"):
        await store.get("a")
    assert client.calls == 1
    off = _DownClient()
    ungated = RedisCacheStore(client=off, breaker_seconds=0)
    for _ in range(3):
        with pytest.raises(Exception, match="Timeout"):
            await ungated.get("a")
    assert off.calls == 3


@pytest.mark.asyncio
async def test_a_ping_always_goes_to_redis_an_answer_closes_the_window_and_a_failure_opens_it():
    client = _DownClient()
    store = RedisCacheStore(client=client, breaker_seconds=60)
    with pytest.raises(Exception, match="Timeout"):
        await store.get("a")  # opens
    with pytest.raises(ConnectionError, match="not asked again"):
        await store.get("a")
    pings = 0
    real_ping = client.ping

    async def ping():  # noqa: ANN202
        nonlocal pings
        pings += 1
        if client.down:
            from redis.exceptions import TimeoutError as RedisTimeout

            raise RedisTimeout("Timeout reading from socket")
        return await real_ping()

    client.ping = ping
    with pytest.raises(Exception, match="Timeout"):
        await store.ping()  # asked although the window is open
    assert pings == 1
    client.down = False
    await store.ping()  # answered: the window closes
    assert pings == 2 and await store.get("a") is None
    client.down = True
    with pytest.raises(Exception, match="Timeout"):
        await store.ping()  # a failed ping opens it
    with pytest.raises(ConnectionError, match="not asked again"):
        await store.get("a")


@pytest.mark.asyncio
async def test_a_command_of_a_pipeline_that_was_not_answered_opens_the_window():
    from redis.exceptions import TimeoutError as RedisTimeout

    class Pipe:
        def __init__(self) -> None:
            self.executed = 0

        def get(self, key):  # noqa: ANN001
            return self

        async def execute(self, raise_on_error=True):  # noqa: ANN001, ANN201
            self.executed += 1
            return [RedisTimeout("Timeout reading from socket")]

    class Client(_DownClient):
        def __init__(self) -> None:
            super().__init__()
            self.pipe = Pipe()

        def pipeline(self):  # noqa: ANN201
            return self.pipe

        async def scan(self, cursor, match=None, count=None):  # noqa: ANN001, ANN201
            return 0, ["p:a"]

    client = Client()
    store = RedisCacheStore(client=client, key_prefix="p:", breaker_seconds=5)
    await store.keys("", "", 1, 10)
    with pytest.raises(ConnectionError, match="not asked again"):
        await store.get("a")


@pytest.mark.asyncio
async def test_a_real_refused_connection_costs_one_attempt_then_the_calls_fail_at_once():
    """Nothing listens on port 1: the first call is refused, the next fifty never try to connect."""
    store = RedisCacheStore(url="redis://127.0.0.1:1/0")
    try:
        with pytest.raises(Exception):
            await store.get("a")
        started = time.monotonic()
        for _ in range(50):
            with pytest.raises(ConnectionError, match="not asked again"):
                await store.get("a")
        assert time.monotonic() - started < 0.2
    finally:
        await store.stop()


@pytest.mark.asyncio
async def test_the_pool_waits_for_a_free_connection_no_longer_than_a_command_may_take():
    """Contract 40: the wait for a connection is bounded by the command timeout (2 seconds), not longer."""
    store = RedisCacheStore(url="redis://127.0.0.1:1/0")
    try:
        pool = store.client.connection_pool
        assert pool.max_connections == 100
        assert pool.timeout == 2 and pool.connection_kwargs["socket_timeout"] == 2 and pool.connection_kwargs["socket_connect_timeout"] == 2
    finally:
        await store.stop()
