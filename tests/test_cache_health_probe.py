"""A cache whose store failed turns ``ok`` again by itself when the store answers (contract 38): with no cache call in between, so a quiet server
does not stay ``failing`` after its Redis came back."""

from __future__ import annotations

import asyncio

from qodalis_cli.cache import CliCache
from qodalis_cli_server_abstractions.cache import CliCacheOptions, MemoryCacheStore


class _Redisish(MemoryCacheStore):
    name = "redis"
    shared = True

    def __init__(self) -> None:
        super().__init__()
        self.down = False
        self.pings = 0

    async def ping(self) -> None:
        self.pings += 1
        if self.down:
            raise ConnectionError("connection refused")

    async def get(self, key):  # noqa: ANN001
        if self.down:
            raise ConnectionError("connection refused")
        return await super().get(key)


async def until(condition, seconds: float = 3.0) -> None:
    end = asyncio.get_running_loop().time() + seconds
    while not condition():
        if asyncio.get_running_loop().time() > end:
            raise AssertionError("timed out")
        await asyncio.sleep(0.01)


async def test_a_failing_cache_probes_the_store_and_reports_ok_when_it_answers_with_no_cache_call_in_between():
    store = _Redisish()
    states: list = []
    cache = CliCache(store, health_ok=lambda: states.append("ok"), health_failing=lambda m: states.append("failing"), probe_seconds=(0.02, 0.05))
    store.down = True
    assert await cache.get("app:k") is not None and states == ["failing"]  # a miss (CACHE_MISS), the failure is reported once
    await until(lambda: store.pings >= 2)  # it keeps probing while the store is down
    assert states == ["failing"]
    store.down = False
    await until(lambda: states == ["failing", "ok"])
    pings = store.pings
    await asyncio.sleep(0.2)
    assert store.pings == pings and states == ["failing", "ok"]  # and stops probing
    await cache.stop()


async def test_a_call_that_works_ends_the_probe_and_stop_cancels_it():
    store = _Redisish()
    states: list = []
    cache = CliCache(store, health_ok=lambda: states.append("ok"), health_failing=lambda m: states.append("failing"), probe_seconds=(0.02,))
    store.down = True
    await cache.get("app:k")
    store.down = False
    await cache.set("app:k", 1, CliCacheOptions(ttl=30))  # the next store call that works reports ok
    assert states == ["failing", "ok"]
    await asyncio.sleep(0.1)
    assert cache._probe_task is None or cache._probe_task.done()
    store.down = True
    await cache.get("app:j")
    assert cache._probe_task is not None and not cache._probe_task.done()
    await cache.stop()
    await asyncio.sleep(0.05)
    assert cache._probe_task is None or cache._probe_task.done()


class _FrontBack(MemoryCacheStore):
    """The store behind a hybrid: reachable or not."""

    name = "redis"
    shared = True

    def __init__(self) -> None:
        super().__init__()
        self.down = False

    async def ping(self) -> None:
        if self.down:
            raise ConnectionError("down")

    async def get(self, key):  # noqa: ANN001
        if self.down:
            raise ConnectionError("down")
        return await super().get(key)


async def test_a_hybrid_read_answered_by_the_memory_does_not_make_a_failing_cache_ok():
    from qodalis_cli_cache_redis import HybridCacheStore
    from qodalis_cli_server_abstractions.cache import CliCacheStored

    back = _FrontBack()
    front = MemoryCacheStore()
    store = HybridCacheStore(back, front)
    states: list = []
    cache = CliCache(store, health_ok=lambda: states.append("ok"), health_failing=lambda m: states.append("failing"), probe_seconds=(30,))
    now = 1e12
    await front.set("app:near", CliCacheStored(value="1", written_at=now, expires_at=now * 2, stale_until=now * 2, tags=[]))
    back.down = True
    assert await cache.get("app:far") is not None and states == ["failing"]
    assert await cache.get("app:near") == 1  # the memory answers; Redis was not asked
    assert states == ["failing"], "the memory answered, Redis is still down"
    back.down = False
    assert await cache.get("app:far") is not None  # a call that reached Redis and worked
    assert states == ["failing", "ok"]
    await cache.stop()


async def test_a_hybrid_delete_Redis_refused_is_answered_but_does_not_make_a_failing_cache_ok():
    from qodalis_cli_cache_redis import HybridCacheStore

    class Back(_FrontBack):
        async def delete(self, key):  # noqa: ANN001
            if self.down:
                raise ConnectionError("down")
            return await super().delete(key)

    back = Back()
    store = HybridCacheStore(back, MemoryCacheStore(), retry_seconds=(30,))
    states: list = []
    cache = CliCache(store, health_ok=lambda: states.append("ok"), health_failing=lambda m: states.append("failing"), probe_seconds=(30,))
    back.down = True
    await cache.get("app:far")
    assert states == ["failing"]
    await cache.delete("app:far")  # the hybrid keeps it pending and answers
    assert states == ["failing"]
    await cache.stop()


async def test_the_answer_of_one_call_never_clears_the_mark_of_another_running_at_the_same_time():
    """A delete awaits its announcement after the hybrid answered without Redis: other calls in between must not make it count as a working call."""
    from qodalis_cli_cache_redis import HybridCacheStore

    class Back(_FrontBack):
        async def delete(self, key):  # noqa: ANN001
            if self.down:
                raise ConnectionError("down")
            return await super().delete(key)

    back = Back()
    store = HybridCacheStore(back, MemoryCacheStore(), retry_seconds=(30,))
    states: list = []
    cache = CliCache(store, health_ok=lambda: states.append("ok"), health_failing=lambda m: states.append("failing"), probe_seconds=(30,))

    class SlowBus:
        async def publish(self, *a):  # noqa: ANN002
            await asyncio.sleep(0.05)

    store._bus = SlowBus()
    back.down = True
    await cache.get("app:far")
    await asyncio.gather(*[cache.delete(f"app:k{i}") for i in range(5)], *[cache.get(f"app:g{i}") for i in range(5)])
    assert states == ["failing"]
    await cache.stop()


async def test_a_failing_cache_is_pinged_every_5_seconds_by_default(monkeypatch):
    """Contract 40: one wait of 5 seconds, repeated (not 2, 5, 10, 30)."""
    waits: list = []
    real_sleep = asyncio.sleep

    async def fake_sleep(seconds, *args):  # noqa: ANN001, ANN202
        if seconds >= 1:
            waits.append(seconds)
            seconds = 0.001
        return await real_sleep(seconds, *args)

    store = _Redisish()
    store.down = True
    states: list = []
    cache = CliCache(store, health_ok=lambda: states.append("ok"), health_failing=lambda m: states.append("failing"))
    monkeypatch.setattr(asyncio, "sleep", fake_sleep)
    await cache.get("app:k")
    await until(lambda: store.pings >= 4)
    store.down = False
    await until(lambda: states == ["failing", "ok"])
    await cache.stop()
    assert set(waits) == {5} and len(waits) >= 4
