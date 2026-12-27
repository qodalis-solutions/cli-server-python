"""Deletes on a store that is not shared are announced (contract 35.3): with a memory store and an event transport shared between copies, an explicit
delete, tag invalidation or clear publishes ``cache:invalidated`` and the other copies apply it.  Ported from cli-server-node ``cache-announce.test.ts``."""

from __future__ import annotations

import asyncio
import contextlib
import os
import shutil
import sqlite3
import tempfile
import uuid
from types import SimpleNamespace

import pytest

from qodalis_cli.cache import CliCache
from qodalis_cli.events import CliEventCatalog
from qodalis_cli.events.core_declarations import CORE_EVENT_DECLARATIONS
from qodalis_cli.services.cli_event_bus import CliEventBus
from qodalis_cli_admin.services.store_list_cache import StoreListCache
from qodalis_cli_cache_redis import HybridCacheStore
from qodalis_cli_data_explorer import DataExplorerRegistry
from qodalis_cli_data_explorer.data_explorer_registry import DataExplorerRegistryEntry
from qodalis_cli_databases import sqlite_connection
from qodalis_cli_events_database import DatabaseEventTransport
from qodalis_cli_server_abstractions import DataExplorerProviderOptions
from qodalis_cli_server_abstractions.cache import CACHE_MISS, CliCacheOptions, MemoryCacheStore
from qodalis_cli_server_abstractions.data_explorer_types import DataExplorerSchemaResult, DataExplorerSchemaTable

from .cache_copies_helpers import open_copy, until
from .events_copies_helpers import Hub, HubTransport
from .test_events_database import FAST


class Copy:
    def __init__(self, cache: CliCache, bus: CliEventBus) -> None:
        self.cache, self.bus = cache, bus
        self.published: list[dict] = []
        bus.subscribe("cache:invalidated", lambda e: self.published.append(e.data))
        #: The marker events this copy saw (see :func:`settle`).
        self.markers: list[str] = []
        bus.subscribe("config:changed", lambda e: self.markers.append(str(e.data.get("provider"))))

    def own(self) -> list[dict]:
        return [d for d in self.published if d["origin"] == self.bus.instance_id]


async def settle(copies: list) -> None:
    """Waits until every copy received a marker event published now, after the action under test: events arrive in the order they were published, so what
    an action published (or did not) is complete once the marker is there.  For the assertions that nothing happened (no sleep as proof)."""
    marker = f"marker-{uuid.uuid4().hex}"
    await copies[0].bus.publish("config:changed", {"provider": marker, "section": "m", "keys": []})
    await until(lambda: all(marker in c.markers for c in copies))


@pytest.fixture
async def stack():
    async with contextlib.AsyncExitStack() as s:
        yield s


async def rig(stack: contextlib.AsyncExitStack, shared: bool = True):
    """Two copies of the cache over the database transport (two SQLite handles on one file), each with its own memory store."""
    directory = tempfile.mkdtemp(prefix="qcli-cache-announce-")
    path = os.path.join(directory, "events.db")
    first = sqlite3.connect(path, check_same_thread=False, timeout=10)
    first.execute("PRAGMA journal_mode = WAL")
    second = sqlite3.connect(path, check_same_thread=False, timeout=10)

    adapters = {}

    async def cleanup() -> None:
        # sqlite3 crashes the process when a connection is closed while a statement runs on another thread: wait for them first
        for adapter in adapters.values():
            await adapter.drain()
        first.close()
        second.close()
        shutil.rmtree(directory, ignore_errors=True)

    stack.push_async_callback(cleanup)
    copies = []
    for connection, name in ((first, "copy-a"), (second, "copy-b")):
        adapters[name] = sqlite_connection(connection)
        transport = DatabaseEventTransport(adapters[name], table_prefix="Qcli", **FAST)
        await transport.ready()
        catalog = CliEventCatalog()
        catalog.add("core", CORE_EVENT_DECLARATIONS)
        bus = CliEventBus(catalog=lambda c=catalog: c, instance_id=name, transport=transport)
        await bus.start()
        cache = CliCache(MemoryCacheStore())
        await cache.start(name, bus.system_view("cache"), transport_shared=lambda: shared)
        copy = Copy(cache, bus)
        stack.push_async_callback(bus.stop)
        stack.push_async_callback(cache.stop)
        copies.append(copy)
    return copies


async def gone(cache, key) -> bool:
    return await cache.get(key) is CACHE_MISS


async def test_a_delete_on_a_removes_the_key_on_b_a_published_one_event_and_did_not_apply_its_own(stack):
    a, b = await rig(stack)
    await a.cache.set("x:k", 1)
    await b.cache.set("x:k", 1)
    await b.cache.set("x:other", 2)
    assert await a.cache.delete("x:k") is True
    await until(lambda: gone(b.cache, "x:k"))
    assert await b.cache.get("x:other") == 2
    await settle([a, b])
    assert a.own() == [{"origin": "copy-a", "namespace": "x", "keys": ["x:k"]}]
    assert b.own() == []  # B did not announce what it applied


async def test_a_tag_invalidation_and_a_namespace_clear_reach_the_other_copy(stack):
    a, b = await rig(stack)
    await b.cache.set("x:1", 1, CliCacheOptions(tags=["x:t"]))
    await b.cache.set("x:2", 2)
    await b.cache.set("y:1", 3)
    await a.cache.delete_by_tag("x:t")
    await until(lambda: gone(b.cache, "x:1"))
    assert await b.cache.get("x:2") == 2
    await a.cache.delete_by_prefix("x:")
    await until(lambda: gone(b.cache, "x:2"))
    assert await b.cache.get("y:1") == 3
    assert a.own() == [{"origin": "copy-a", "namespace": "x", "tags": ["x:t"]}, {"origin": "copy-a", "namespace": "x", "all": True}]


async def test_a_follow_up_delete_of_invalidate_on_is_not_announced_again_every_copy_received_the_event(stack):
    a, b = await rig(stack)
    a.cache.invalidate_on("config:changed", lambda e: ["t"])
    b.cache.invalidate_on("config:changed", lambda e: ["t"])
    await a.cache.set("t", 1, CliCacheOptions(tags=["t"]))
    await b.cache.set("t", 1, CliCacheOptions(tags=["t"]))
    await a.bus.publish("config:changed", {"provider": "p", "section": "s", "keys": []})
    await until(lambda: _both_gone(a, b))
    await settle([a, b])
    assert len(a.published) + len(b.published) == 0


async def _both_gone(a: Copy, b: Copy) -> bool:
    return await gone(a.cache, "t") and await gone(b.cache, "t")


async def test_a_memory_transport_announces_nothing_and_neither_does_a_shared_store(stack):
    (a, _b) = await rig(stack, shared=False)
    await a.cache.set("x:k", 1)
    await a.cache.delete("x:k")
    await settle([a])
    assert a.published == []


async def test_the_plugin_store_refresh_and_the_data_explorer_refresh_clear_both_copies(stack):
    a, b = await rig(stack)
    list_a, list_b = StoreListCache("console"), StoreListCache("console")
    list_a.cache, list_b.cache = a.cache.namespace("admin"), b.cache.namespace("admin")
    calls = [0]

    async def load():
        calls[0] += 1
        return calls[0]

    await list_a.read("search:q", load)
    await list_b.read("search:q", load)
    assert calls[0] == 2
    assert await list_a.refresh("search") is True

    async def b_asks_again() -> bool:
        before = calls[0]
        await list_b.read("search:q", load)
        return calls[0] > before

    # B read from its own memory: after the announcement it asks the store again
    await until(b_asks_again)

    # the data explorer's schema: each copy reads its own source; a refresh on A makes B read again
    version = [0]

    class Provider:
        async def get_schema_async(self, options):
            version[0] += 1
            return DataExplorerSchemaResult(source="main", tables=[DataExplorerSchemaTable(name=f"t{version[0]}", type="table")])

    options = DataExplorerProviderOptions(name="main", description="d")
    reg_a, reg_b = DataExplorerRegistry(), DataExplorerRegistry()
    reg_a.schema_cache, reg_b.schema_cache = a.cache.namespace("data-explorer"), b.cache.namespace("data-explorer")
    provider = Provider()

    async def names(registry, refresh: bool = False) -> list[str]:
        return [t.name for t in (await registry.schema_of(DataExplorerRegistryEntry(provider, options), refresh=refresh)).tables]

    await names(reg_a)
    assert await names(reg_b) == ["t2"]
    assert await names(reg_a, True) == ["t3"]
    await until(lambda: _differs(names, reg_b, ["t2"]))


async def _differs(names, registry, old) -> bool:
    return await names(registry) != old


class FakeRedis(MemoryCacheStore):
    """What the hybrid needs of Redis, in memory and shared by the two copies."""

    shared = True

    async def write(self, key, entry) -> bool:
        had = await self.get(key) is not None
        await self.set(key, entry)
        return had

    async def lock(self, key, ms):
        return None


async def test_one_delete_on_a_hybrid_store_publishes_one_cache_invalidated_the_stores_none_from_the_cache_service(stack):
    hub, redis = Hub(), FakeRedis()
    copies = []
    for name in ("a", "b"):
        bus = CliEventBus(instance_id=name, transport=HubTransport(hub))
        await bus.start()
        cache = CliCache(HybridCacheStore(redis, MemoryCacheStore(max_entries=100)))
        await cache.start(name, bus.system_view("cache"), transport_shared=lambda: True)
        stack.push_async_callback(bus.stop)
        stack.push_async_callback(cache.stop)
        copies.append(Copy(cache, bus))
    a, b = copies
    await a.cache.set("x:k", 1)
    await b.cache.get("x:k")
    await a.cache.delete("x:k")
    await until(lambda: len(a.published) >= 1 and len(b.published) >= 1)
    # a second announcement (the cache service's own) would come before a marker published now
    await settle([a, b])
    assert a.published == [{"origin": "a", "namespace": "x", "keys": ["x:k"]}]
    assert b.published == [{"origin": "a", "namespace": "x", "keys": ["x:k"]}]


async def test_two_servers_on_a_shared_transport_a_delete_on_one_clears_the_other_declared_by_the_core_with_a_system_subscription(stack):
    hub = Hub()
    a, b = await open_copy(stack, hub), await open_copy(stack, hub)
    declared = a.event_catalog.find("cache:invalidated")
    assert declared.source == "core" and declared.audience == "internal" and declared.triggers is False and declared.history is False
    await a.cache.set("x:k", 1)
    await b.cache.set("x:k", 1)
    await a.cache.delete("x:k")
    await until(lambda: gone(b.cache, "x:k"))
    assert not any(e.type == "cache:invalidated" for e in a.event_bus.history())
    subs = [s for s in b.event_bus.subscriptions() if s["pattern"] == "cache:invalidated"]
    assert len(subs) == 1 and subs[0]["source"] == "cache" and subs[0].get("system") is True and subs[0]["title"]
    # a server on the memory transport announces nothing and subscribes to nothing
    solo = await open_copy(stack, hub, transport=False)
    assert [s for s in solo.event_bus.subscriptions() if s["pattern"] == "cache:invalidated"] == []


# --- a lost announcement is visible (contract 36) ---


async def broken_cache(stack, shared: bool = True):
    """A cache on the REAL bus, over a transport whose publish fails (the bus swallows that error for an ordinary publish)."""
    clock = {"now": 1_000_000.0}
    warnings: list[str] = []
    transport = HubTransport(Hub())
    bus = CliEventBus(instance_id="copy-a", transport=transport)
    await bus.start()
    stack.push_async_callback(bus.stop)
    cache = CliCache(MemoryCacheStore(), now=lambda: clock["now"], warn=warnings.append)
    await cache.start("copy-a", bus.system_view("cache"), transport_shared=lambda: shared)
    stack.push_async_callback(cache.stop)
    return cache, warnings, clock, transport, bus


async def test_every_announcement_that_could_not_be_published_is_counted_in_the_stats_and_warned_about_once_a_minute(stack):
    cache, warnings, clock, transport, bus = await broken_cache(stack)
    await cache.set("x:k", 1)
    await cache.delete("x:k")
    assert (await cache.statistics()).announce_failures == 0 and warnings == []
    transport.refuse = True
    await cache.delete("x:k")
    await cache.delete("x:k")
    await cache.delete_by_tag("x:t")
    stats = await cache.statistics()
    assert stats.announce_failures == 3 and stats.to_dict()["announceFailures"] == 3
    assert len(warnings) == 1 and "broker down" in warnings[0]
    clock["now"] += 61_000
    await cache.delete("x:k")
    assert len(warnings) == 2
    assert (await cache.statistics()).announce_failures == 4


async def test_a_failed_announcement_is_dropped_not_retried_when_the_transport_is_back(stack):
    cache, _, _, transport, bus = await broken_cache(stack)
    seen: list = []
    bus.subscribe("cache:invalidated", lambda e: seen.append(e.data))
    transport.refuse = True
    await cache.delete("x:k")
    transport.refuse = False
    await cache.delete("x:other")
    assert [d["keys"] for d in seen] == [["x:other"]]


async def test_a_copy_that_announces_nothing_counts_nothing(stack):
    cache, warnings, _, transport, _ = await broken_cache(stack, shared=False)
    transport.refuse = True
    await cache.delete("x:k")
    stats = await cache.statistics()
    assert stats.announce_failures == 0 and stats.to_dict()["announceFailures"] == 0 and warnings == []


# --- a store swapped while the copies run (review 8, finding 1) ---


class SwapBus:
    """A transport the copies share: every publish reaches every subscriber, the publisher's own too, delivered as tasks."""

    def __init__(self) -> None:
        self.subs: list = []
        self.published: list[dict] = []

    async def publish(self, type, data=None, audience=None, *, options=None):  # noqa: A002
        self.published.append(data)
        for pattern, handler in list(self.subs):
            if pattern == type:
                asyncio.get_running_loop().create_task(handler(SimpleNamespace(data=data)))

    def subscribe(self, pattern, handler, options=None):
        entry = (pattern, handler)
        self.subs.append(entry)
        return lambda: self.subs.remove(entry) if entry in self.subs else None


class SharedAnnouncingStore(MemoryCacheStore):
    """Stands for the Redis hybrid: shared, and it announces every key delete on the bus itself."""

    shared = True

    def __init__(self, bus: SwapBus, origin: str) -> None:
        super().__init__()
        self.bus, self.origin = bus, origin

    async def delete(self, key):
        existed = await super().delete(key)
        await self.bus.publish("cache:invalidated", {"origin": self.origin, "namespace": "ns", "keys": [key]})
        return existed


async def test_a_store_swapped_to_a_shared_one_while_the_copies_run_stops_listening_so_one_delete_is_not_echoed_forever():
    bus = SwapBus()
    a, b = CliCache(MemoryCacheStore()), CliCache(MemoryCacheStore())
    await a.start("A", bus, transport_shared=lambda: True)
    await b.start("B", bus, transport_shared=lambda: True)
    assert len(bus.subs) == 2
    a.use_store(SharedAnnouncingStore(bus, "A"))
    b.use_store(SharedAnnouncingStore(bus, "B"))
    assert bus.subs == [] and not a._announcing and not b._announcing
    bus.published.clear()
    await a.delete("ns:k")
    await asyncio.sleep(0.2)
    assert len(bus.published) == 1
    await a.stop()
    await b.stop()


async def test_a_store_swap_that_keeps_announcing_subscribes_once():
    bus = SwapBus()
    a = CliCache(MemoryCacheStore())
    await a.start("A", bus, transport_shared=lambda: True)
    a.use_store(MemoryCacheStore())
    a.use_store(MemoryCacheStore())
    assert len(bus.subs) == 1
    await a.stop()


def test_the_second_positional_argument_of_namespace_is_private_as_the_documented_protocol_says():
    """Review 8, finding 6: it was ``owner``, so ``cache.namespace("secrets", True)`` silently made a namespace that is not private."""
    cache = CliCache(MemoryCacheStore())
    cache.namespace("secrets", True)
    assert cache.is_private("secrets:k")
    cache.namespace("plain")
    assert not cache.is_private("plain:k")
    with pytest.raises(TypeError):
        cache.namespace("x", "owner", False)  # type: ignore[misc]
    assert cache.namespace("mine", owner="plugin-a")._owner == "plugin-a"
