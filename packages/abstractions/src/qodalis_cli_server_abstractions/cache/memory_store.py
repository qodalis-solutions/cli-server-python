"""The default store (contract 11.1): least recently used first out, bounded by entries and by bytes of values; expired entries are removed on read and by a
sweep; a tag index.  No namespace holds more than half of the store (contract 20.2): it evicts its own least recently used entries first."""

from __future__ import annotations

import asyncio
import time
from collections import OrderedDict
from datetime import datetime, timezone
from typing import Callable, Optional

from .cli_cache import CliCacheKeyInfo, CliCacheStored, CliCacheStoreStats, cache_namespace_of


class MemoryCacheStore:
    name = "memory"
    shared = False
    lists = True

    def __init__(self, max_entries: int = 10_000, max_bytes: int = 67_108_864, now: Optional[Callable[[], float]] = None, sweep_ms: float = 30_000) -> None:
        self.limits = (max_entries, max_bytes)
        self.eviction_listener: Optional[Callable[[str], None]] = None
        self._now = now or (lambda: time.time() * 1000)
        self._sweep_ms = sweep_ms
        self._items: "OrderedDict[str, tuple[CliCacheStored, int]]" = OrderedDict()
        self._tags: dict[str, set] = {}
        self._bytes = 0
        self._shares: dict[str, list] = {}
        self._task: Optional["asyncio.Task"] = None

    async def start(self, host: object = None) -> None:
        if self._task is not None:
            return
        self._task = asyncio.get_running_loop().create_task(self._sweeper())

    async def _sweeper(self) -> None:
        while True:
            await asyncio.sleep(self._sweep_ms / 1000)
            self.sweep()

    async def stop(self) -> None:
        task, self._task = self._task, None
        if task is not None:
            task.cancel()
            try:
                await task
            except (asyncio.CancelledError, Exception):  # noqa: BLE001
                pass

    def sweep(self) -> int:
        """Removes the entries whose time is up; answers how many."""
        now = self._now()
        gone = [k for k, (s, _) in self._items.items() if now >= s.stale_until]
        for k in gone:
            self._remove(k)
        return len(gone)

    def _remove(self, key: str) -> bool:
        item = self._items.pop(key, None)
        if item is None:
            return False
        stored, size = item
        self._bytes -= size
        ns = cache_namespace_of(key)
        share = self._shares.get(ns)
        if share is not None:
            share[0] -= 1
            share[1] -= size
            if share[0] <= 0:
                del self._shares[ns]
        for tag in stored.tags:
            members = self._tags.get(tag)
            if members is not None:
                members.discard(key)
                if not members:
                    del self._tags[tag]
        return True

    def _evicted(self, key: str) -> None:
        if self.eviction_listener:
            self.eviction_listener(key)

    async def get(self, key: str) -> Optional[CliCacheStored]:
        item = self._items.get(key)
        if item is None:
            return None
        if self._now() >= item[0].stale_until:
            self._remove(key)
            return None
        self._items.move_to_end(key)  # most recently used goes last
        return item[0]

    async def set(self, key: str, entry: CliCacheStored) -> None:
        self._remove(key)
        size = len(entry.value.encode("utf-8"))
        max_entries, max_bytes = self.limits
        if size > max_bytes:
            return
        self._items[key] = (entry, size)
        self._bytes += size
        ns = cache_namespace_of(key)
        share = self._shares.setdefault(ns, [0, 0])
        share[0] += 1
        share[1] += size
        half_entries, half_bytes = max(1, max_entries // 2), max(1, max_bytes // 2)
        if share[0] > half_entries or share[1] > half_bytes:
            for other in list(self._items.keys()):
                if share[0] <= half_entries and share[1] <= half_bytes:
                    break
                if other == key or cache_namespace_of(other) != ns:
                    continue
                self._remove(other)
                self._evicted(other)
        for tag in entry.tags:
            self._tags.setdefault(tag, set()).add(key)
        while len(self._items) > max_entries or self._bytes > max_bytes:
            oldest = next(iter(self._items))
            if oldest == key:
                break
            self._remove(oldest)
            self._evicted(oldest)

    async def delete(self, key: str) -> bool:
        return self._remove(key)

    async def delete_by_tag(self, tag: str, quiet: bool = False) -> int:
        return sum(1 for key in list(self._tags.get(tag, ())) if self._remove(key))

    async def delete_by_prefix(self, prefix: str, quiet: bool = False) -> int:
        return sum(1 for key in list(self._items.keys()) if key.startswith(prefix) and self._remove(key))

    async def keys(self, prefix: str, q: str, page: int, size: int) -> tuple:
        now = self._now()
        needle = q.lower()
        matching = sorted(((k, it) for k, it in self._items.items() if k.startswith(prefix) and now < it[0].stale_until and (not needle or needle in k.lower())), key=lambda kv: kv[0])
        start = max(0, (page - 1) * size)
        items = [CliCacheKeyInfo(key=k, bytes=sz, expires_at=_iso(s.expires_at), tags=list(s.tags)) for k, (s, sz) in matching[start:start + size]]
        return items, len(matching)

    async def stats(self) -> CliCacheStoreStats:
        by_ns: dict[str, list] = {}
        for k, (_, sz) in self._items.items():
            row = by_ns.setdefault(cache_namespace_of(k), [0, 0])
            row[0] += 1
            row[1] += sz
        return CliCacheStoreStats(entries=len(self._items), bytes=self._bytes, namespaces=[{"name": n, "entries": v[0], "bytes": v[1]} for n, v in sorted(by_ns.items())])


def _iso(ms: float) -> str:
    return datetime.fromtimestamp(ms / 1000, tz=timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")
