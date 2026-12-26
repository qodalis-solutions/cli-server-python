"""Mode ``hybrid`` (contract 11.1 and 20.4): a memory store in front (2,000 entries, each at most 30 seconds there) and Redis behind.

Reads try memory, then Redis (filling memory, unless a delete happened while the read was in flight).  A delete drops this copy's memory first, then Redis,
then announces: the event ``cache:invalidated`` ``{origin, keys?, tags?, prefixes?}`` (internal, never in the history) tells every other copy to drop those from
its memory.  Announced are deletes and writes that replaced an entry, never a new key, and never a delete that answers an event every copy received.  When
Redis refuses a delete, the keys, tags or prefixes stay pending: reads of them miss, the delete is retried with backoff until it succeeds, and the
announcement goes out all the same.  With the memory event transport other copies learn nothing and their memory is stale for 30 seconds at most."""

from __future__ import annotations

import asyncio
import contextvars
import time
from dataclasses import replace
from typing import Any, Awaitable, Callable, Optional

from qodalis_cli_server_abstractions.cache import (
    CACHE_INVALIDATED_EVENT,
    CacheChange,
    CliCacheStored,
    CliCacheStoreHost,
    CliCacheStoreStats,
    cache_invalidation_events,
    cache_invalidation_targets,
)
from qodalis_cli_server_abstractions.events import CliEventSubscribeOptions

from .redis_store import RedisCacheStore

#: Entries the memory in front holds at most.
HYBRID_FRONT_ENTRIES = 2000
#: Seconds an entry lives in the memory in front at most.
HYBRID_FRONT_SECONDS = 30
#: Waits between the retries of a delete Redis refused, in seconds (the last one repeats).
HYBRID_RETRY_SECONDS = (1, 2, 5, 10, 30)


#: How long another copy's failed Redis delete is treated as missing here (contract 25).
PENDING_REMOTE_MS = 60_000


#: Set by a call the memory (or a pending delete) answered without Redis answering: the cache does not take it as proof that Redis works.  Per task, because a
#: delete awaits its announcement between the answer and the cache reading this, and another call's must not clear it.
_ANSWERED_WITHOUT_REDIS: contextvars.ContextVar[bool] = contextvars.ContextVar("qcli_cache_answered_without_redis", default=False)


class HybridCacheStore:
    name = "hybrid"
    shared = True
    lists = True

    @property
    def answered_without_redis(self) -> bool:
        return _ANSWERED_WITHOUT_REDIS.get()

    @answered_without_redis.setter
    def answered_without_redis(self, value: bool) -> None:
        _ANSWERED_WITHOUT_REDIS.set(value)

    def __init__(self, back: RedisCacheStore, front: Any, now: Callable[[], float] = lambda: time.time() * 1000, retry_seconds: tuple = HYBRID_RETRY_SECONDS) -> None:
        self.back, self.front, self._now, self._retry = back, front, now, retry_seconds
        #: Reads the memory in front answered / did not answer (the Console's ``memory`` store).
        self.front_hits = self.front_misses = 0
        self.eviction_listener: Optional[Callable[[str], None]] = None
        self._bus: Any = None
        self._instance_id = ""
        self._off: Optional[Callable[[], None]] = None
        #: Raised by every drop of this copy's memory: a read that started before cannot fill the memory after.
        self._drops = 0
        #: Deletes in progress (memory dropped, Redis not yet answered): a read meanwhile does not fill the memory.
        self._deleting = 0
        self.pending: dict[str, set] = {"keys": set(), "tags": set(), "prefixes": set()}
        #: Targets another copy's failed Redis delete announced (``pending: true``): missing here for 60 seconds or until the follow-up announcement (contract 25).
        self._remote_pending: dict[str, dict[str, float]] = {"keys": {}, "tags": {}, "prefixes": {}}
        self._retry_task: Optional["asyncio.Task"] = None
        self._attempts = 0

    async def ping(self) -> None:
        """Contacts Redis, the store behind the memory (raises when it does not answer)."""
        await self.back.ping()

    async def start(self, host: CliCacheStoreHost) -> None:
        self._bus, self._instance_id = host.bus, host.instance_id
        start = getattr(self.front, "start", None)
        if start is not None:
            await start(host)

        async def on_invalidated(event: Any) -> None:
            if event.data.get("origin") == self._instance_id:
                return

            # The same reading of the event as the cache service's: keys, tags and prefixes (``all`` is the namespace's prefix)
            keys, tags, prefixes = cache_invalidation_targets(event.data)
            self._drops += 1
            pending = event.data.get("pending") is True
            until = self._now() + PENDING_REMOTE_MS

            def note(kind: str, target: str) -> None:
                if pending:
                    self._remote_pending[kind][target] = until
                else:
                    self._remote_pending[kind].pop(target, None)

            for key in keys:
                note("keys", key)
                await self.front.delete(key)
            for tag in tags:
                note("tags", tag)
                await self.front.delete_by_tag(tag)
            for prefix in prefixes:
                note("prefixes", prefix)
                await self.front.delete_by_prefix(prefix)
            self._drops += 1

        self._off = host.bus.subscribe(CACHE_INVALIDATED_EVENT, on_invalidated, CliEventSubscribeOptions(source="cache-redis", title="Drops the entries another copy invalidated"))

    async def stop(self) -> None:
        task, self._retry_task = self._retry_task, None
        if task is not None:
            task.cancel()
        if self._off is not None:
            self._off()
            self._off = None
        stop = getattr(self.front, "stop", None)
        if stop is not None:
            await stop()
        await self.back.stop()

    async def _announce(self, **change: Any) -> None:
        if self._bus is not None:
            for data in cache_invalidation_events(self._instance_id, CacheChange(**change)):
                try:
                    await self._bus.publish(CACHE_INVALIDATED_EVENT, data)
                except Exception:  # noqa: BLE001
                    pass

    def _is_pending(self, key: str, tags: Optional[list] = None) -> bool:
        if key in self.pending["keys"] or any(t in self.pending["tags"] for t in (tags or [])):
            return True
        if any(key.startswith(p) for p in self.pending["prefixes"]):
            return True
        # What another copy could not delete in Redis is missing here too, for a while
        now = self._now()

        def live(kind: str, target: str) -> bool:
            until = self._remote_pending[kind].get(target)
            if until is None:
                return False
            if until <= now:
                self._remote_pending[kind].pop(target, None)
                return False
            return True

        if live("keys", key) or any(live("tags", t) for t in (tags or [])):
            return True
        return any(key.startswith(p) and live("prefixes", p) for p in list(self._remote_pending["prefixes"]))

    def _schedule_retry(self) -> None:
        if self._retry_task is not None:
            return
        wait = self._retry[min(self._attempts, len(self._retry) - 1)]
        self._attempts += 1

        async def later() -> None:
            await asyncio.sleep(wait)
            self._retry_task = None
            await self._retry_pending()

        try:
            self._retry_task = asyncio.get_running_loop().create_task(later())
        except RuntimeError:
            pass

    @staticmethod
    async def _ok(call: Awaitable[Any]) -> bool:
        try:
            await call
            return True
        except Exception:  # noqa: BLE001
            return False

    async def _retry_pending(self) -> None:
        # A delete that went through is announced again without ``pending``: the other copies read the target from Redis again
        for key in list(self.pending["keys"]):
            if await self._ok(self.back.delete(key)):
                self.pending["keys"].discard(key)
                await self._announce(keys=[key])
        for tag in list(self.pending["tags"]):
            if await self._ok(self.back.delete_by_tag(tag)):
                self.pending["tags"].discard(tag)
                await self._announce(tags=[tag])
        for prefix in list(self.pending["prefixes"]):
            if await self._ok(self.back.delete_by_prefix(prefix)):
                self.pending["prefixes"].discard(prefix)
                await self._announce(prefixes=[prefix])
        if sum(len(v) for v in self.pending.values()) > 0:
            self._schedule_retry()
        else:
            self._attempts = 0

    async def get(self, key: str) -> Optional[CliCacheStored]:
        self.answered_without_redis = False
        if self._is_pending(key):
            self.answered_without_redis = True
            return None
        near = await self.front.get(key)
        if near is not None:
            self.front_hits += 1
            self.answered_without_redis = True
            return near
        self.front_misses += 1
        drops_before = self._drops
        stored = await self.back.get(key)
        if stored is None or self._is_pending(key, stored.tags):
            return None
        # At most 30 seconds in memory, whatever the entry's own time; not at all when a delete happened while Redis was being read
        if drops_before == self._drops and self._deleting == 0:
            await self.front.set(key, replace(stored, stale_until=min(stored.stale_until, self._now() + HYBRID_FRONT_SECONDS * 1000)))
        return stored

    async def set(self, key: str, entry: CliCacheStored) -> None:
        replaced = await self.back.write(key, entry)
        self._drops += 1
        await self.front.delete(key)
        self._drops += 1
        # A key already in Redis can be in other copies' memory: they drop it.  A new key is in nobody's
        if replaced:
            await self._announce(keys=[key])

    async def _drop(self, local: Callable[[], Awaitable[Any]], remote: Callable[[], Awaitable[Any]], fallback: Any, pend: Callable[[], None]) -> Any:
        """Memory of this copy first, then Redis; a refusal keeps the target pending and retried."""
        self._drops += 1
        self._deleting += 1
        await local()
        try:
            return await remote()
        except Exception:  # noqa: BLE001
            pend()
            self._schedule_retry()
            self.answered_without_redis = True  # the error stays here: the call answers, but Redis did not
            return fallback
        finally:
            # Raised again once Redis answered: a read that started while it was still deleting cannot refill the memory with the old value
            self._deleting -= 1
            self._drops += 1

    async def delete(self, key: str) -> bool:
        existed = await self._drop(lambda: self.front.delete(key), lambda: self.back.delete(key), False, lambda: self.pending["keys"].add(key))
        await self._announce(keys=[key], **({"pending": True} if key in self.pending["keys"] else {}))
        return existed

    async def delete_by_tag(self, tag: str, quiet: bool = False) -> int:
        n = await self._drop(lambda: self.front.delete_by_tag(tag), lambda: self.back.delete_by_tag(tag), 0, lambda: self.pending["tags"].add(tag))
        failed = tag in self.pending["tags"]
        if not quiet or failed:
            await self._announce(tags=[tag], **({"pending": True} if failed else {}))
        return n

    async def delete_by_prefix(self, prefix: str, quiet: bool = False) -> int:
        n = await self._drop(lambda: self.front.delete_by_prefix(prefix), lambda: self.back.delete_by_prefix(prefix), 0, lambda: self.pending["prefixes"].add(prefix))
        failed = prefix in self.pending["prefixes"]
        if not quiet or failed:
            await self._announce(prefixes=[prefix], **({"pending": True} if failed else {}))
        return n

    async def keys(self, prefix: str, q: str, page: int, size: int) -> tuple:
        return await self.back.keys(prefix, q, page, size)

    async def stats(self) -> CliCacheStoreStats:
        return await self.back.stats()

    async def lock(self, key: str, ms: float) -> Any:
        return await self.back.lock(key, ms)
