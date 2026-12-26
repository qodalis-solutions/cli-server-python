"""The shared vectors of contract 35.8, cache part (``cacheInvalidated``): what is published and what a receiving copy removes.  The file is copied byte for
byte from the Node server; the keys this test does not know (the flows parts) are ignored."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import pytest

from qodalis_cli.cache import CliCache
from qodalis_cli_server_abstractions.cache import CACHE_MISS, CacheChange, CliCacheOptions, MemoryCacheStore, cache_invalidation_events
from qodalis_cli_server_abstractions.events import CliEvent

PART = json.loads((Path(__file__).parent / "fixtures" / "2026-12-26-cache-one-mechanism-vectors.json").read_text(encoding="utf-8"))["cacheInvalidated"]


class FakeBus:
    """A bus that records what is published and hands the subscribed handler to the test."""

    def __init__(self) -> None:
        self.published: list[dict] = []
        self.handlers: list[Any] = []

    async def publish(self, type_: str, data: Any = None, audience: Any = None, **kw: Any) -> None:
        self.published.append(json.loads(json.dumps(data)))

    def subscribe(self, pattern: str, handler: Any, options: Any = None) -> Any:
        self.handlers.append(handler)
        return lambda: None


@pytest.mark.parametrize("case", PART["published"], ids=lambda c: c["name"])
async def test_what_is_published(case):
    change = case["change"]
    assert cache_invalidation_events(PART["origin"], CacheChange(keys=change.get("keys", []), tags=change.get("tags", []), prefixes=change.get("prefixes", []), pending=change.get("pending", False))) == case["expected"]
    op = case.get("operation")
    if not op:
        return
    # The same through the cache service
    bus = FakeBus()
    cache = CliCache(MemoryCacheStore())
    await cache.start(PART["origin"], bus, transport_shared=lambda: True)
    if op["op"] == "delete":
        await cache.delete(op["key"])
    elif op["op"] == "deleteByTag":
        await cache.delete_by_tag(op["tag"])
    elif op["op"] == "deleteByPrefix":
        await cache.delete_by_prefix(op["prefix"])
    elif op["op"] == "invalidateOnFollowUp":
        # the follow-up of an event every copy received: the handler of invalidate_on deletes without announcing
        cache.invalidate_on("thing:changed", lambda e: [op["tag"]])
        await cache.set("x:a", 1, CliCacheOptions(tags=[op["tag"]]))
        bus.handlers[-1](CliEvent(type="thing:changed", timestamp="", data={}))
        await asyncio.sleep(0.02)
        assert await cache.get("x:a") is CACHE_MISS
    assert bus.published == case["expected"]
    await cache.stop()


@pytest.mark.parametrize("case", PART["received"], ids=lambda c: c["name"])
async def test_what_a_receiving_copy_removes(case):
    bus = FakeBus()
    cache = CliCache(MemoryCacheStore())
    await cache.start(case.get("receiver", "copy-z"), bus, transport_shared=lambda: True)
    for e in case["entries"]:
        await cache.set(e["key"], 1, CliCacheOptions(tags=e.get("tags")))
    assert len(bus.handlers) == 1
    await bus.handlers[0](CliEvent(type="cache:invalidated", timestamp="", data=case["event"]))
    items, _total = await cache.keys(None, "", 1, 100)
    assert sorted(k.key for k in items) == sorted(case["remaining"])
    await cache.stop()
