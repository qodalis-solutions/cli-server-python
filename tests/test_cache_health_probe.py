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
