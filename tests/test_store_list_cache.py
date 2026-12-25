"""The Plugin store's lists and details are kept in the server's cache for 300 seconds; refresh=1 forgets them, at most once every 10 seconds per entry."""

from __future__ import annotations

import pytest

from qodalis_cli.cache import CliCache
from qodalis_cli_admin.services.store_list_cache import STORE_LIST_CACHE_SECONDS, StoreListCache
from qodalis_cli_server_abstractions.cache import MemoryCacheStore

pytestmark = pytest.mark.asyncio


async def test_a_list_is_read_once_per_300_seconds_and_a_refresh_forgets_it_at_most_once_every_10_seconds():
    cache = CliCache(MemoryCacheStore())
    lists = StoreListCache("console")
    lists.cache = cache.namespace("admin")
    calls = {"n": 0}

    async def load():
        calls["n"] += 1
        return {"items": [calls["n"]]}

    assert STORE_LIST_CACHE_SECONDS == 300
    assert await lists.read("search:q=a", load) == {"items": [1]} and await lists.read("search:q=a", load) == {"items": [1]}
    assert calls["n"] == 1
    assert await lists.read("search:q=b", load) == {"items": [2]}
    assert await lists.refresh("search") is True
    assert await lists.read("search:q=a", load) == {"items": [3]}
    assert await lists.refresh("search") is False  # at most once every 10 seconds
    assert await lists.read("search:q=a", load) == {"items": [3]}
    # keys carry only a hash of the caller's text, under the plugin's namespace, tagged
    keys, _ = await cache.keys("admin", "", 1, 10)
    assert all(k.key.startswith("admin:marketplace:console:search:") and k.tags == ["admin:marketplace"] for k in keys) and len(keys) == 1


async def test_an_answer_of_none_is_kept_and_without_a_cache_every_call_asks():
    lists = StoreListCache("server")
    n = {"v": 0}

    async def load():
        n["v"] += 1
        return None

    assert await lists.read("details:x", load) is None and await lists.read("details:x", load) is None and n["v"] == 2
    lists.cache = CliCache(MemoryCacheStore()).namespace("admin")
    assert await lists.read("details:x", load) is None and await lists.read("details:x", load) is None and n["v"] == 3
