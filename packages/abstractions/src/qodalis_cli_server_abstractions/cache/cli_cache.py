"""The server's cache (contract 2026-12-25-events-transport-and-cache-design.md, section 11): JSON values under text keys, namespaces, tags, single-flight
``get_or_create`` with stale-while-revalidate, counters, invalidation by events.  The core's cache class does all of that over a store
(:class:`ICliCacheStore`); a plugin may replace the store (``cache-redis``)."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable, Optional, Protocol, runtime_checkable


class _CacheMiss:
    """The answer of ``get`` when the key is not there (``None`` is a value)."""

    _instance: Optional["_CacheMiss"] = None

    def __new__(cls) -> "_CacheMiss":
        if cls._instance is None:
            cls._instance = super().__new__(cls)
        return cls._instance

    def __repr__(self) -> str:
        return "CACHE_MISS"

    def __bool__(self) -> bool:
        return False


CACHE_MISS = _CacheMiss()

#: The plugin service holding the whole cache.
CACHE_SERVICE = "cache"
CACHE_MAX_KEY_LENGTH = 512
CACHE_MAX_TAGS = 16
DEFAULT_CACHE_TTL_SECONDS = 300
DEFAULT_CACHE_MAX_ENTRY_BYTES = 1_048_576
DEFAULT_CACHE_MAX_ENTRIES = 10_000
DEFAULT_CACHE_MAX_BYTES = 67_108_864
CACHE_INVALIDATED_EVENT = "cache:invalidated"

_CONTROL = re.compile(r"[\u0000-\u001f\u007f]")


def cache_key_problem(key: Any) -> Optional[str]:
    """Why a key is not valid, or ``None``: 1 to 512 characters without control characters."""
    if not isinstance(key, str) or len(key) < 1 or len(key) > CACHE_MAX_KEY_LENGTH:
        return "a cache key is 1 to 512 characters"
    if _CONTROL.search(key):
        return "a cache key has no control characters"
    return None


def cache_namespace_of(key: str) -> str:
    """The namespace of a key: its text up to the first ``:`` (``default`` without one)."""
    i = key.find(":")
    return key[:i] if i > 0 else "default"


@dataclass
class CliCacheOptions:
    #: Seconds; default the server's ``default_ttl`` (300).  0 or less: not stored.
    ttl: Optional[float] = None
    #: Seconds; every read moves the expiry, never beyond ``ttl`` from the write.
    sliding_ttl: Optional[float] = None
    tags: Optional[list] = None
    #: Seconds after the expiry in which ``get_or_create`` answers the old value and refreshes once.
    stale_while_revalidate: Optional[float] = None
    #: ``get_or_create`` only: seconds a factory may run (default 30); after that its callers fail with a timeout error and the key is free again.
    factory_timeout: Optional[float] = None
    #: ``get_or_create`` only: more tags, computed from the value the factory made (added to ``tags``).
    tags_from: Optional[Callable[[Any], list]] = None
    #: ``get_or_create`` only: seconds the cross-copy lock of a shared store is held for (default the cache's own, 10); for a factory that is slow
    #: and must run on one copy only.
    lock_seconds: Optional[float] = None


@dataclass
class CliLocalCacheRegistration:
    """A cache a plugin keeps in its own process (compiled graphs, parsed expressions, ...), made visible with ``cache.register_local`` (contract 35.4): the
    Cache tab, ``GET /cache/stats`` and the ``cache`` command show its numbers, and ``clear`` (when given) can be run by an administrator, on this copy only.
    Keys and values are never exposed.  ``name`` is ``<plugin>.<what>``, unique; ``stats()`` answers ``{"entries", "bytes"?, "hits"?, "misses"?}``; ``clear()`` may
    be a coroutine function."""

    name: str
    title: str
    stats: Callable[[], dict]
    clear: Optional[Callable[[], Any]] = None


@dataclass
class CliCacheStored:
    """What a store keeps for a key.  ``value`` is the JSON text.  Times are epoch milliseconds."""

    value: str
    written_at: float
    expires_at: float
    #: The entry is removed for good at this time; between ``expires_at`` and ``stale_until`` only ``get_or_create`` may answer it.
    stale_until: float
    sliding_ms: Optional[float] = None
    #: With a sliding expiry: the expiry never moves beyond this time (``ttl`` from the write).
    max_expires_at: Optional[float] = None
    tags: list = field(default_factory=list)

    def to_dict(self) -> dict:
        """The camelCase form the Node server writes (a Redis may hold entries of both)."""
        out: dict = {"value": self.value, "writtenAt": self.written_at, "expiresAt": self.expires_at, "staleUntil": self.stale_until, "tags": list(self.tags)}
        if self.sliding_ms:
            out["slidingMs"] = self.sliding_ms
            out["maxExpiresAt"] = self.max_expires_at
        return out

    @staticmethod
    def from_dict(d: dict) -> "CliCacheStored":
        return CliCacheStored(value=d["value"], written_at=d["writtenAt"], expires_at=d["expiresAt"], stale_until=d["staleUntil"], sliding_ms=d.get("slidingMs"),
                              max_expires_at=d.get("maxExpiresAt"), tags=list(d.get("tags") or []))


@dataclass
class CliCacheKeyInfo:
    key: str
    bytes: int
    expires_at: str
    tags: list = field(default_factory=list)

    def to_dict(self) -> dict:
        return {"key": self.key, "bytes": self.bytes, "expiresAt": self.expires_at, "tags": list(self.tags)}


@dataclass
class CliCacheStoreStats:
    entries: int = 0
    bytes: int = 0
    #: ``[{"name", "entries", "bytes"}]``
    namespaces: list = field(default_factory=list)


@dataclass
class CliCacheStoreHost:
    instance_id: str
    bus: Any


@runtime_checkable
class ICliCacheStore(Protocol):
    """A store under the cache: ``name`` (``memory``, ``redis``, ``hybrid``), ``shared`` (other copies see the same entries), ``lists`` (``keys`` and sizes are
    supported), ``limits`` (``(max_entries, max_bytes)`` of a memory store), ``eviction_listener`` (set by the cache), ``lock`` (optional)."""

    name: str
    shared: bool
    lists: bool

    async def get(self, key: str) -> Optional[CliCacheStored]: ...
    async def set(self, key: str, entry: CliCacheStored) -> None: ...
    async def delete(self, key: str) -> bool: ...
    async def delete_by_tag(self, tag: str, quiet: bool = False) -> int: ...
    async def delete_by_prefix(self, prefix: str, quiet: bool = False) -> int: ...
    async def keys(self, prefix: str, q: str, page: int, size: int) -> tuple: ...
    async def stats(self) -> CliCacheStoreStats: ...


@runtime_checkable
class ICliCache(Protocol):
    """``get`` answers :data:`CACHE_MISS` when the key is not there (``None`` is a cached value)."""

    async def get(self, key: str) -> Any: ...
    async def set(self, key: str, value: Any, options: Optional[CliCacheOptions] = None) -> None: ...
    async def delete(self, key: str) -> bool: ...
    async def get_or_create(self, key: str, factory: Callable[[], Awaitable[Any]], options: Optional[CliCacheOptions] = None) -> Any: ...
    async def delete_by_tag(self, tag: str) -> int: ...
    async def delete_by_prefix(self, prefix: str) -> int: ...
    def namespace(self, name: str, private: bool = False) -> "ICliCache":
        """A view whose keys, prefixes and tags are prefixed with ``name:``.  ``private=True`` declares the namespace private (contract 36): the Cache
        page, ``GET /cache/entry`` and the ``cache`` command show its entries' key, size, expiry and tags, never the value.  Use it for what holds secrets."""
        ...
    def invalidate_on(self, pattern: str, tags: Callable[[Any], list], title: Optional[str] = None) -> Callable[[], None]: ...
    def invalidate_prefix_on(self, pattern: str, prefixes: Callable[[Any], list], title: Optional[str] = None) -> Callable[[], None]: ...

    def register_local(self, registration: CliLocalCacheRegistration) -> Callable[[], None]:
        """Makes a cache the plugin keeps in its own process visible (contract 35.4); returns the function that unregisters it (the host also does when the plugin stops)."""
        ...

    @property
    def local(self) -> "ICliCache": ...


@dataclass
class CliCacheNamespaceStats:
    name: str
    entries: int = 0
    bytes: int = 0
    hits: int = 0
    misses: int = 0
    sets: int = 0
    evictions: int = 0
    rejected: int = 0
    factory_count: int = 0
    factory_ms: float = 0

    def to_dict(self) -> dict:
        return {"name": self.name, "entries": self.entries, "bytes": self.bytes, "hits": self.hits, "misses": self.misses, "sets": self.sets, "evictions": self.evictions,
                "rejected": self.rejected, "factoryCount": self.factory_count, "factoryMs": self.factory_ms}


@dataclass
class CliCacheStats:
    backend: str
    shared: bool
    lists: bool
    entries: int
    bytes: int
    default_ttl: float
    namespaces: list
    max_entries: Optional[int] = None
    max_bytes: Optional[int] = None
    #: The caches the server holds (``main``, ``memory``, ``local``); ``None`` for a store that does not report them.
    stores: Optional[list] = None
    store: str = "main"
    #: Announcements of deletes (``cache:invalidated``) that could not be published since this copy started: the other copies kept those entries until
    #: they expired (contract 36).
    announce_failures: int = 0

    def to_dict(self) -> dict:
        out = {"backend": self.backend, "shared": self.shared, "lists": self.lists, "entries": self.entries, "bytes": self.bytes}
        if self.max_entries is not None:
            out["maxEntries"] = self.max_entries
            out["maxBytes"] = self.max_bytes
        out["defaultTtl"] = self.default_ttl
        out["namespaces"] = [n.to_dict() for n in self.namespaces]
        out["announceFailures"] = self.announce_failures
        if self.stores is not None:
            out["store"] = self.store
            out["stores"] = self.stores
        return out
