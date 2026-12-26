"""The key of the step cache (contract 39): one random key in the private namespace flows.steps-key, read once per process, dropped by a cache:invalidated that covers it."""

from __future__ import annotations

import asyncio
import base64
import time
from typing import Any

import pytest

from qodalis_cli.cache import CliCache, CliCachePluginService
from qodalis_cli_flows.steps.step_cache_key import STEP_KEY_ENTRY, STEP_KEY_NAMESPACE, StepCacheKey, invalidation_covers_step_key
from qodalis_cli_server_abstractions.cache import CACHE_MISS, CliCacheOptions, MemoryCacheStore

FULL = f"{STEP_KEY_NAMESPACE}:{STEP_KEY_ENTRY}"


class SharedStore(MemoryCacheStore):
    """What a store shared by several copies needs for the tests: the flag and a cross-copy lock held in memory."""

    shared = True

    def __init__(self) -> None:
        super().__init__()
        self.held: set[str] = set()

    async def lock(self, key: str, ms: float) -> Any:
        if key in self.held:
            return None
        self.held.add(key)

        async def release() -> None:
            self.held.discard(key)

        return release


def holder_on(cache: CliCache) -> StepCacheKey:
    service = CliCachePluginService(cache)
    return StepCacheKey(lambda: service.namespace(STEP_KEY_NAMESPACE, private=True))


async def test_32_random_bytes_as_base64_under_the_private_key_with_no_expiry_in_practice_read_once_per_process():
    store = MemoryCacheStore()
    cache = CliCache(store)
    holder = holder_on(cache)
    key = await holder.get()
    assert isinstance(key, bytes) and len(key) == 32
    stored = await cache.get(FULL)
    assert stored == base64.b64encode(key).decode() and len(base64.b64decode(stored, validate=True)) == 32
    entry = await store.get(FULL)
    assert entry.expires_at - time.time() * 1000 > 5 * 365 * 86_400_000
    assert cache.is_private(FULL)
    # read once: the entry may vanish, the process keeps what it read
    await cache.delete(FULL)
    assert await holder.get() == key
    assert await cache.get(FULL) is CACHE_MISS


async def test_two_keys_are_never_the_same_and_concurrent_first_uses_make_one_key():
    one, other = holder_on(CliCache(MemoryCacheStore())), holder_on(CliCache(MemoryCacheStore()))
    assert await one.get() != await other.get()
    holder = holder_on(CliCache(MemoryCacheStore()))
    a, b, c = await asyncio.gather(holder.get(), holder.get(), holder.get())
    assert a == b == c


async def test_without_a_cache_service_there_is_no_key():
    assert await StepCacheKey(lambda: None).get() is None


async def test_two_flows_services_on_one_shared_store_get_the_same_key_on_stores_that_are_not_shared_each_has_its_own():
    shared = SharedStore()
    a, b = holder_on(CliCache(shared)), holder_on(CliCache(shared))
    ka, kb = await asyncio.gather(a.get(), b.get())
    assert ka == kb
    assert await holder_on(CliCache(shared)).get() == ka
    assert await holder_on(CliCache(MemoryCacheStore())).get() != await holder_on(CliCache(MemoryCacheStore())).get()


@pytest.mark.parametrize("stored", ["short", "AAECAwQFBgcICQoLDA0ODxAREhMUFRYXGBkaGxwdHh8", 12, "AAECAwQFBgcICQoLDA0ODxAREhMUFRYXGBkaGxwdHh8==", "not base64 !!"])
async def test_an_entry_that_is_not_32_bytes_of_base64_is_replaced_not_used(stored):
    cache = CliCache(MemoryCacheStore())
    await cache.set(FULL, stored, CliCacheOptions(ttl=60))
    key = await holder_on(cache).get()
    assert len(key) == 32
    assert await cache.get(FULL) == base64.b64encode(key).decode()


COVERING = [
    ("the key", {"origin": "b", "namespace": STEP_KEY_NAMESPACE, "keys": [FULL]}),
    ("the namespace as all", {"origin": "b", "namespace": STEP_KEY_NAMESPACE, "all": True}),
    ("everything", {"origin": "b", "all": True}),
    ("the empty prefix", {"origin": "b", "prefixes": [""]}),
    ("the prefix of the namespace", {"origin": "b", "namespace": STEP_KEY_NAMESPACE, "prefixes": [f"{STEP_KEY_NAMESPACE}:"]}),
    ("the key among others", {"origin": "b", "namespace": STEP_KEY_NAMESPACE, "keys": ["flows.steps-key:other", FULL]}),
]
OTHER = [
    ("the namespace flows.steps", {"origin": "b", "namespace": "flows.steps", "all": True}),
    ("a key of flows.steps", {"origin": "b", "namespace": "flows.steps", "keys": ["flows.steps:f1:1:n:abc"]}),
    ("another key of the namespace", {"origin": "b", "namespace": STEP_KEY_NAMESPACE, "keys": ["flows.steps-key:other"]}),
    ("a tag", {"origin": "b", "namespace": "flows.steps", "tags": ["flows.steps:flow:f1"]}),
    ("a prefix of flows.steps", {"origin": "b", "prefixes": ["flows.steps:"]}),
    ("another namespace", {"origin": "b", "namespace": "users", "all": True}),
    ("nothing", {}),
]


@pytest.mark.parametrize("name,data", COVERING, ids=[n for n, _ in COVERING])
async def test_a_covering_cache_invalidated_drops_the_kept_copy_the_next_use_reads_the_store_again(name, data):
    assert invalidation_covers_step_key(data) is True
    cache = CliCache(MemoryCacheStore())
    holder = holder_on(cache)
    first = await holder.get()
    await cache.delete(FULL)
    holder.invalidated(data)
    second = await holder.get()
    assert second != first
    assert await cache.get(FULL) == base64.b64encode(second).decode()


@pytest.mark.parametrize("name,data", OTHER, ids=[n for n, _ in OTHER])
async def test_another_cache_invalidated_leaves_the_kept_copy(name, data):
    assert invalidation_covers_step_key(data) is False
    cache = CliCache(MemoryCacheStore())
    holder = holder_on(cache)
    first = await holder.get()
    await cache.delete(FULL)
    holder.invalidated(data)
    assert await holder.get() == first


async def test_a_copy_that_picks_up_the_key_another_copy_made_reads_it_from_the_shared_store():
    shared = SharedStore()
    a, b = holder_on(CliCache(shared)), holder_on(CliCache(shared))
    first = await a.get()
    assert await b.get() == first
    # the key is lost and made again by b; a drops its copy on the event and reads b's
    await shared.delete(FULL)
    b.invalidated({"origin": "a", "all": True})
    second = await b.get()
    assert second != first
    a.invalidated({"origin": "b", "all": True})
    assert await a.get() == second


async def test_a_drop_while_the_key_is_being_read_is_not_undone_by_the_late_answer():
    cache = CliCache(MemoryCacheStore())
    holder = holder_on(cache)
    pending = asyncio.ensure_future(holder.get())
    await asyncio.sleep(0)
    holder.invalidated({"origin": "b", "all": True})
    late = await pending
    await cache.delete(FULL)
    assert await holder.get() != late
