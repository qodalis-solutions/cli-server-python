"""The cache store of mode ``redis`` (contract 11.1 and 20.4): every copy sharing the Redis sees the same entries.

Entry: ``<prefix><key>`` holds the stored entry as JSON with ``PX``.  A tag is the sorted set ``<prefix>~tag:<tag>`` of keys scored by the time their entry
ends (given the longest expiry of its members).  Every write removes the members whose time passed (``ZREMRANGEBYSCORE``); a delete by tag removes members in
batches of 500 and never runs one script over a whole set.  The scripts keep entry and sets in step: a write removes the key from the tags it no longer
has, a delete from all of them.  Everything the store itself keeps (sets, locks) starts with ``~`` after the prefix, which no cache key may.  Standalone Redis
only: the scripts touch keys beyond their arguments (no Redis Cluster)."""

from __future__ import annotations

import asyncio
import functools
import json
import re
import secrets
import time
from datetime import datetime, timezone
from typing import Any, AsyncIterator, Callable, Optional

import redis.asyncio as aioredis

from qodalis_cli_server_abstractions.cache import CliCacheKeyInfo, CliCacheStored, CliCacheStoreStats, cache_namespace_of

DEFAULT_REDIS_CACHE_KEY_PREFIX = "qcli:cache:"
#: Members a delete by tag removes per script run.
TAG_BATCH = 500
#: Connections one process opens to Redis at most; a call beyond them waits for a free one.
REDIS_POOL_CONNECTIONS = 100
#: Seconds a call waits for a free connection before it fails like any other Redis error.
REDIS_POOL_WAIT_SECONDS = 5
#: After a call failed because Redis could not be reached (a refused connection, a timeout), the store answers the next calls with an error at once for this long
#: instead of making each wait for its own timeout (a hung Redis cost a ``get_or_create`` read + lock + write = three timeouts, and every call a new connection).
REDIS_BREAKER_SECONDS = 1.0

SET_SCRIPT = """
local old = redis.call('GET', KEYS[1])
local replaced = 0
if old then
    replaced = 1
    local ok, decoded = pcall(cjson.decode, old)
    if ok and type(decoded) == 'table' and decoded.tags then
        local keep = {}
        for i = 2, #KEYS do keep[KEYS[i]] = true end
        for _, tag in ipairs(decoded.tags) do
            local tagKey = ARGV[4] .. tag
            if not keep[tagKey] then redis.call('ZREM', tagKey, ARGV[3]) end
        end
    end
end
redis.call('SET', KEYS[1], ARGV[1], 'PX', ARGV[2])
for i = 2, #KEYS do
    redis.call('ZREMRANGEBYSCORE', KEYS[i], '-inf', ARGV[5])
    redis.call('ZADD', KEYS[i], ARGV[6], ARGV[3])
    local ttl = redis.call('PTTL', KEYS[i])
    if ttl < tonumber(ARGV[2]) then redis.call('PEXPIRE', KEYS[i], ARGV[2]) end
end
return replaced
"""

DELETE_SCRIPT = """
local old = redis.call('GET', KEYS[1])
if not old then return 0 end
local ok, decoded = pcall(cjson.decode, old)
if ok and type(decoded) == 'table' and decoded.tags then
    for _, tag in ipairs(decoded.tags) do redis.call('ZREM', ARGV[2] .. tag, ARGV[1]) end
end
return redis.call('DEL', KEYS[1])
"""

#: One batch of a delete by tag: returns ``{ deleted, remaining }``.
DELETE_BY_TAG_SCRIPT = """
redis.call('ZREMRANGEBYSCORE', KEYS[1], '-inf', ARGV[4])
local members = redis.call('ZRANGE', KEYS[1], 0, tonumber(ARGV[3]) - 1)
local deleted = 0
for _, member in ipairs(members) do
    local entryKey = ARGV[1] .. member
    local old = redis.call('GET', entryKey)
    if old then
        local ok, decoded = pcall(cjson.decode, old)
        if ok and type(decoded) == 'table' and decoded.tags then
            for _, tag in ipairs(decoded.tags) do redis.call('ZREM', ARGV[2] .. tag, member) end
        end
        deleted = deleted + redis.call('DEL', entryKey)
    end
    redis.call('ZREM', KEYS[1], member)
end
return { deleted, redis.call('ZCARD', KEYS[1]) }
"""

UNLOCK_SCRIPT = """
if redis.call('GET', KEYS[1]) == ARGV[1] then return redis.call('DEL', KEYS[1]) end
return 0
"""


def _unreachable(err: BaseException) -> bool:
    """Redis did not answer in time: a call that waited for its timeout.  A refused connection is not one (it fails at once, so there is nothing to save by not asking:
    the next call may well connect), nor is a script or a value that is wrong."""
    return isinstance(err, (asyncio.TimeoutError, aioredis.TimeoutError))


def _gated(method: Callable[..., Any]) -> Callable[..., Any]:
    """The store's calls to Redis: while the window after an unreachable Redis is open the call fails at once (``ConnectionError``), without asking."""

    @functools.wraps(method)
    async def wrapper(self: "RedisCacheStore", *args: Any, **kwargs: Any) -> Any:
        if self._open_until and self._open_until > time.monotonic():
            raise ConnectionError("Redis did not answer a moment ago: not asked again for a second")
        try:
            return await method(self, *args, **kwargs)
        except Exception as err:
            if self._breaker_seconds and _unreachable(err):
                self._open_until = time.monotonic() + self._breaker_seconds
            raise

    return wrapper


def _glob_escape(text: str) -> str:
    return re.sub(r"([\\*?\[\]])", r"\\\1", text)


def _iso(ms: float) -> str:
    return datetime.fromtimestamp(ms / 1000, tz=timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


class RedisCacheStore:
    name = "redis"
    shared = True
    lists = True

    def __init__(self, *, client: Any = None, url: Optional[str] = None, key_prefix: str = DEFAULT_REDIS_CACHE_KEY_PREFIX + "default:", now: Optional[Callable[[], float]] = None,
                 max_connections: int = REDIS_POOL_CONNECTIONS, breaker_seconds: Optional[float] = None) -> None:
        if client is not None:
            self.client, self._owns_client = client, False
        elif url:
            # Connects on the first command; errors surface on the commands.  The pool waits for a free connection (up to ``REDIS_POOL_WAIT_SECONDS``): redis-py's
            # default pool raises at its 101st connection, so a server with more calls in flight than that lost them (reads missed, locks failed, health flapped)
            pool = aioredis.BlockingConnectionPool.from_url(url, decode_responses=True, socket_timeout=2, socket_connect_timeout=2, max_connections=max_connections, timeout=REDIS_POOL_WAIT_SECONDS)
            self.client, self._owns_client = aioredis.Redis.from_pool(pool), True
        else:
            raise ValueError("RedisCacheStore needs a client or a url")
        #: The window after an unreachable Redis (``REDIS_BREAKER_SECONDS``; none for a client the host gave: it manages its own retries) and when it ends (monotonic).
        self._breaker_seconds = breaker_seconds if breaker_seconds is not None else (REDIS_BREAKER_SECONDS if url and client is None else 0)
        self._open_until = 0.0
        self.key_prefix = key_prefix
        self._now = now or (lambda: time.time() * 1000)
        self.eviction_listener: Optional[Callable[[str], None]] = None

    def _entry_key(self, key: str) -> str:
        return self.key_prefix + key

    @property
    def _tag_prefix(self) -> str:
        return f"{self.key_prefix}~tag:"

    async def ping(self) -> None:
        """Contacts Redis (the client connects on the first command): raises when it does not answer.  The server calls it at start for the health entry."""
        await self.client.ping()
        self._open_until = 0.0  # it answered

    async def stop(self) -> None:
        if self._owns_client:
            try:
                await self.client.aclose()
            except Exception:  # noqa: BLE001
                pass

    @staticmethod
    def _internal(key: str) -> bool:
        """Keys that start with ``~`` are the store's own (tag sets, locks): no operation touches them."""
        return key.startswith("~")

    @_gated
    async def get(self, key: str) -> Optional[CliCacheStored]:
        if self._internal(key):
            return None
        text = await self.client.get(self._entry_key(key))
        if text is None:
            return None
        stored = CliCacheStored.from_dict(json.loads(text))
        return None if self._now() >= stored.stale_until else stored

    async def set(self, key: str, entry: CliCacheStored) -> None:
        await self.write(key, entry)

    @_gated
    async def write(self, key: str, entry: CliCacheStored) -> bool:
        """Writes the entry; answers whether it replaced one (the two-level mode announces only those)."""
        if self._internal(key):
            raise ValueError("a cache key cannot start with ~ in the Redis store")
        now = self._now()
        px = max(1, int(-(-(entry.stale_until - now) // 1)))
        tags = list(dict.fromkeys(entry.tags))
        keys = [self._entry_key(key), *[self._tag_prefix + t for t in tags]]
        replaced = await self.client.eval(SET_SCRIPT, len(keys), *keys, json.dumps(entry.to_dict(), separators=(",", ":"), ensure_ascii=False), px, key, self._tag_prefix, int(now), int(entry.stale_until))
        return int(replaced) == 1

    @_gated
    async def delete(self, key: str) -> bool:
        if self._internal(key):
            return False
        n = await self.client.eval(DELETE_SCRIPT, 1, self._entry_key(key), key, self._tag_prefix)
        return int(n) > 0

    @_gated
    async def delete_by_tag(self, tag: str, quiet: bool = False) -> int:
        if self._internal(tag):
            return 0
        deleted = 0
        while True:
            done, remaining = await self.client.eval(DELETE_BY_TAG_SCRIPT, 1, self._tag_prefix + tag, self.key_prefix, self._tag_prefix, TAG_BATCH, int(self._now()))
            deleted += int(done)
            if int(remaining) == 0:
                return deleted

    async def _scan_keys(self, prefix: str) -> AsyncIterator[list]:
        """The cache keys under ``prefix`` (SCAN; internal keys left out), in pages as the server answers them."""
        cursor: Any = 0
        match = f"{_glob_escape(self.key_prefix + prefix)}*"
        internal = f"{self.key_prefix}~"
        while True:
            cursor, batch = await self.client.scan(cursor, match=match, count=500)
            keys = [k[len(self.key_prefix):] for k in dict.fromkeys(batch) if not k.startswith(internal)]
            if keys:
                yield keys
            if int(cursor) == 0:
                return

    @_gated
    async def delete_by_prefix(self, prefix: str, quiet: bool = False) -> int:
        if self._internal(prefix):
            return 0
        deleted = 0
        async for keys in self._scan_keys(prefix):
            pipe = self.client.pipeline()
            for key in keys:
                pipe.eval(DELETE_SCRIPT, 1, self._entry_key(key), key, self._tag_prefix)
            results = await pipe.execute(raise_on_error=False)
            deleted += len([n for n in results if not isinstance(n, Exception) and int(n) > 0])
        if prefix == "":
            # Everything: also the tag sets left behind
            cursor: Any = 0
            while True:
                cursor, batch = await self.client.scan(cursor, match=f"{_glob_escape(self._tag_prefix)}*", count=500)
                if batch:
                    await self.client.delete(*batch)
                if int(cursor) == 0:
                    break
        return deleted

    async def _entries(self, prefix: str) -> list:
        """Every entry under ``prefix`` with its size, expiry and tags (one GET each, in batches)."""
        out: list = []
        now = self._now()
        async for keys in self._scan_keys(prefix):
            pipe = self.client.pipeline()
            for key in keys:
                pipe.get(self._entry_key(key))
            results = await pipe.execute(raise_on_error=False)
            for key, text in zip(keys, results):
                if isinstance(text, str):
                    stored = CliCacheStored.from_dict(json.loads(text))
                    if now < stored.stale_until:
                        out.append((key, stored))
        return out

    async def _names(self, prefix: str) -> list:
        """The key names under ``prefix`` (a scan: no value is read)."""
        out: list = []
        async for keys in self._scan_keys(prefix):
            out.extend(keys)
        return out

    @_gated
    async def keys(self, prefix: str, q: str, page: int, size: int) -> tuple:
        if self._internal(prefix):
            return [], 0
        needle = q.lower()
        names = sorted({k for k in await self._names(prefix) if not needle or needle in k.lower()})
        start = max(0, (page - 1) * size)
        # Only the rows of the page are read
        pipe = self.client.pipeline()
        wanted = names[start:start + size]
        for key in wanted:
            pipe.get(self._entry_key(key))
        results = await pipe.execute(raise_on_error=False)
        now = self._now()
        items = []
        for key, text in zip(wanted, results):
            if isinstance(text, str):
                stored = CliCacheStored.from_dict(json.loads(text))
                if now < stored.stale_until:
                    items.append(CliCacheKeyInfo(key=key, bytes=len(stored.value.encode("utf-8")), expires_at=_iso(stored.expires_at), tags=list(stored.tags)))
        return items, len(names)

    @_gated
    async def stats(self) -> CliCacheStoreStats:
        """Entries and bytes by namespace from the key names and ``STRLEN`` (the size of the stored text): no value is sent to this process."""
        by_ns: dict[str, list] = {}
        entries = total = 0
        async for keys in self._scan_keys(""):
            pipe = self.client.pipeline()
            for key in keys:
                pipe.strlen(self._entry_key(key))
            sizes = await pipe.execute(raise_on_error=False)
            for key, size in zip(keys, sizes):
                if isinstance(size, Exception) or not size:
                    continue
                entries += 1
                total += int(size)
                row = by_ns.setdefault(cache_namespace_of(key), [0, 0])
                row[0] += 1
                row[1] += int(size)
        return CliCacheStoreStats(entries=entries, bytes=total, namespaces=[{"name": n, "entries": v[0], "bytes": v[1]} for n, v in sorted(by_ns.items())])

    @_gated
    async def lock(self, key: str, ms: float) -> Optional[Callable[[], Any]]:
        """``SET NX PX``, released by compare-and-delete; ``None`` when another holder has it."""
        if self._internal(key):
            return None
        lock_key = f"{self.key_prefix}~lock:{key}"
        token = secrets.token_hex(16)
        got = await self.client.set(lock_key, token, px=max(1, int(ms)), nx=True)
        if not got:
            return None

        async def release() -> None:
            await self.client.eval(UNLOCK_SCRIPT, 1, lock_key, token)

        return release
