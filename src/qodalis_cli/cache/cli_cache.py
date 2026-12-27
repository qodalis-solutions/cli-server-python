"""The cache of the server (contract section 11 and 20): serialization, namespaces, single flight, stale-while-revalidate and counters over a store.  A store
that fails is never raised to the caller: the cache behaves as empty and the health entry ``cache`` fails."""

from __future__ import annotations

import asyncio
import copy
import json
import logging
import math
import re
import time
from datetime import datetime, timezone
from typing import Any, Awaitable, Callable, Optional

from qodalis_cli_server_abstractions.cache import (
    CACHE_INVALIDATED_EVENT,
    CACHE_MAX_TAGS,
    CACHE_MISS,
    DEFAULT_CACHE_MAX_ENTRY_BYTES,
    DEFAULT_CACHE_TTL_SECONDS,
    CliCacheKeyInfo,
    CliCacheNamespaceStats,
    CliCacheOptions,
    CliCacheStats,
    CliCacheStored,
    CliCacheStoreStats,
    CliLocalCacheRegistration,
    CacheChange,
    MemoryCacheStore,
    cache_invalidation_events,
    cache_invalidation_targets,
    cache_key_problem,
    cache_namespace_of,
)

logger = logging.getLogger("qodalis_cli.cache")


#: Namespaces only the named owners may take (the users plugin keeps who a caller is under ``users``; ``http`` is the response cache's).
RESERVED_NAMESPACES: dict[str, tuple] = {
    "users": ("users", "qodalis-cli-server-plugin-users", "qodalis_cli_users"),
    "http": (),
}

#: ``<plugin>.<what>``
_REGISTERED_NAME = re.compile(r"^[a-z0-9][a-z0-9_-]*\.[a-z0-9][a-z0-9._-]*$", re.IGNORECASE)

#: What a failed ``lock()`` answers (``None`` means another holder has it).
_LOCK_FAILED: Any = object()


def is_private_cache_key(key: str) -> bool:
    """An entry whose value is never shown, in any store (contracts 22 and 24.1): every entry of the ``users`` namespace (resolved principals) and an answer kept for one
    token (the public API's per-token response cache, key ``http:...|token:<id>``)."""
    # The public API keeps its answers in its own namespace (``public-api:http:...``), a host's own code under ``http:...``
    return key.startswith("users:") or re.match(r"^(?:[^:|]+:)?http:.*\|token:[^|]*$", key) is not None


def _now_ms() -> float:
    return time.time() * 1000


class _Counters:
    __slots__ = ("hits", "misses", "sets", "evictions", "rejected", "factory_count", "factory_ms")

    def __init__(self) -> None:
        self.hits = self.misses = self.sets = self.evictions = self.rejected = self.factory_count = 0
        self.factory_ms = 0.0


class CliCache:
    """``ICliCache`` over a store.  ``local`` is always this process's memory (5,000 entries, 16 MB), whatever the store (contract 20.1)."""

    def __init__(self, store: Any, *, default_ttl: float = DEFAULT_CACHE_TTL_SECONDS, max_entry_bytes: int = DEFAULT_CACHE_MAX_ENTRY_BYTES, now: Callable[[], float] = _now_ms,
                 health_ok: Optional[Callable[[], None]] = None, health_failing: Optional[Callable[[str], None]] = None, lock_ms: float = 10_000, make_local: bool = True,
                 warn: Optional[Callable[[str], None]] = None, probe_seconds: tuple = (5,)) -> None:
        self.default_ttl = default_ttl
        self.max_entry_bytes = max_entry_bytes
        self._now = now
        self._health_ok, self._health_failing = health_ok, health_failing
        self._lock_ms = lock_ms
        self._counters: dict[str, _Counters] = {}
        self._flights: dict[str, "asyncio.Future"] = {}
        self._flight_generations: dict[str, str] = {}
        self._refreshing: set[str] = set()
        #: Until when a failed stale-while-revalidate refresh of a key is not tried again.
        self._refresh_backoff: dict[str, float] = {}
        self._bus: Any = None
        #: This copy's id and whether it announces its deletes: a store that is not shared, on an event transport the copies share (contract 35.3).
        self._origin = ""
        self._announcing = False
        #: Announcements (``cache:invalidated``) that could not be published, and when the last warning was logged (contract 36).
        self._announce_failures = 0
        self._last_announce_warning = float("-inf")
        self._warn = warn or (lambda message: logging.getLogger("qodalis_cli.cache").warning("%s", message))
        self._transport_shared: Optional[Callable[[], bool]] = None
        self._off_announce: Optional[Callable[[], None]] = None
        self._subscriptions: list[dict] = []
        self._failing = False
        #: While the store is failing: the task that pings it until it answers, and the waits between its pings (the last one repeats).
        self._probe_task: Optional["asyncio.Task"] = None
        self._probe_seconds = probe_seconds
        #: Raised by every delete, tag delete, prefix delete and clear: a value read before a change is not stored after it (contract 20.1).
        self._generations: dict[str, int] = {}
        self._global_generation = 0
        self._namespace_owners: dict[str, str] = {}
        #: The caches plugins keep in their own process and registered (contract 35.4), by name: ``(registration, owner)``; one table for the cache and its ``local``
        self._registrations: dict[str, tuple] = {}
        #: The key prefixes (``name:``) of the namespaces declared private (contract 36); one set for the cache, its ``local`` and the views of its stores.
        self._private_prefixes: set[str] = {"flows.steps:", "flows.steps-key:"}
        self._tasks: set = set()
        self.local: Optional["CliCache"] = (
            CliCache(MemoryCacheStore(max_entries=5000, max_bytes=16 * 1024 * 1024, now=now), default_ttl=default_ttl, max_entry_bytes=max_entry_bytes, now=now, make_local=False) if make_local else None
        )
        if self.local is not None:
            self.local._registrations = self._registrations
            self.local._private_prefixes = self._private_prefixes
        self.store = store
        store.eviction_listener = self._on_eviction

    def _on_eviction(self, key: str) -> None:
        self._count(key).evictions += 1

    def use_store(self, store: Any) -> None:
        """Replaces the store (a plugin's, while mounting).  A store set after the cache started (a plugin installed while the server runs) is started here."""
        self.store = store
        store.eviction_listener = self._on_eviction
        if getattr(self, "_host", None) is not None:
            self._decide_announcing()
        host = getattr(self, "_host", None)
        start = getattr(store, "start", None)
        if host is not None and start is not None:
            task = asyncio.ensure_future(start(host))
            self._tasks.add(task)
            task.add_done_callback(self._tasks.discard)

    # ------------------------------------------------------------------ plumbing

    def _count(self, key: str) -> _Counters:
        ns = cache_namespace_of(key)
        c = self._counters.get(ns)
        if c is None:
            c = self._counters[ns] = _Counters()
        return c

    def _ok(self) -> None:
        if self._failing:
            self._failing = False
            if self._health_ok:
                self._health_ok()

    def _fail(self, err: BaseException) -> None:
        if not self._failing:
            self._failing = True
            message = f"the cache store {self.store.name} failed: {err}"
            logger.warning(message)
            if self._health_failing:
                self._health_failing(message)
            self._start_probe()

    def _start_probe(self) -> None:
        """A store that failed is pinged every 5 seconds until it answers, so a server with no cache call in between is ``ok`` again when Redis is back
        (contracts 38 and 40)."""
        ping = getattr(self.store, "ping", None)
        if ping is None or (self._probe_task is not None and not self._probe_task.done()):
            return

        async def probe() -> None:
            attempt = 0
            while self._failing:
                await asyncio.sleep(self._probe_seconds[min(attempt, len(self._probe_seconds) - 1)])
                attempt += 1
                if not self._failing:
                    return
                try:
                    await ping()
                except asyncio.CancelledError:
                    raise
                except Exception:  # noqa: BLE001
                    continue
                self._ok()

        try:
            self._probe_task = asyncio.get_running_loop().create_task(probe())
        except RuntimeError:
            self._probe_task = None

    async def _guard(self, call: Callable[[], Awaitable[Any]], fallback: Any) -> Any:
        """One store call; a failure is reported and answers ``fallback``."""
        try:
            result = await call()
            if getattr(self.store, "answered_without_redis", False):
                # The memory in front answered: Redis was not asked, so this is no proof that it is back
                self.store.answered_without_redis = False
            else:
                self._ok()
            return result
        except asyncio.CancelledError:
            raise
        except Exception as err:  # noqa: BLE001
            self._fail(err)
            return fallback

    @staticmethod
    def _check(key: str) -> None:
        problem = cache_key_problem(key)
        if problem:
            raise ValueError(problem)

    def attach_bus(self, bus: Any) -> None:
        """Called when the server starts: the subscriptions of ``invalidate_on`` made before attach now."""
        self._bus = bus
        if self.local is not None:
            self.local.attach_bus(bus)
        for sub in self._subscriptions:
            if sub.get("off") is None:
                sub["off"] = self._listen(bus, sub)

    def _spawn(self, coroutine: Any) -> None:
        try:
            task = asyncio.get_running_loop().create_task(coroutine)
        except RuntimeError:
            coroutine.close()
            return
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    # ------------------------------------------------------------------ reading

    async def _read(self, key: str) -> Optional[CliCacheStored]:
        return await self._guard(lambda: self.store.get(key), None)

    async def _fresh(self, key: str, stored: CliCacheStored) -> Any:
        """A fresh entry's value; a read of a sliding entry moves its expiry."""
        if stored.sliding_ms:
            now = self._now()
            moved = min(now + stored.sliding_ms, stored.max_expires_at if stored.max_expires_at is not None else float("inf"))
            if moved > stored.expires_at:
                extended = CliCacheStored(stored.value, stored.written_at, moved, stored.stale_until + (moved - stored.expires_at), stored.sliding_ms, stored.max_expires_at, list(stored.tags))
                generation = self._generation_of(cache_namespace_of(key))
                # An entry deleted while this read moved its expiry must not come back: the rewrite is skipped when a delete ran since the read began
                if await self._guard(lambda: self.store.get(key), None) is not None and self._generation_of(cache_namespace_of(key)) == generation:
                    await self._guard(lambda: self.store.set(key, extended), None)
        return json.loads(stored.value)

    async def get(self, key: str) -> Any:
        self._check(key)
        stored = await self._read(key)
        counters = self._count(key)
        if stored is None or self._now() >= stored.expires_at:
            counters.misses += 1
            return CACHE_MISS
        counters.hits += 1
        return await self._fresh(key, stored)

    # ------------------------------------------------------------------ writing

    async def set(self, key: str, value: Any, options: Optional[CliCacheOptions] = None) -> None:
        self._check(key)
        options = options or CliCacheOptions()
        self._check_tags(options.tags or [])
        await self._put_json(key, self._to_json(value), options)

    @staticmethod
    def _check_tags(tags: list) -> None:
        """More than 16 tags, or an invalid one, raises: nothing is cut silently (contract 20.3)."""
        if len(tags) > CACHE_MAX_TAGS:
            raise ValueError(f"a cache entry has at most {CACHE_MAX_TAGS} tags")
        for tag in tags:
            problem = cache_key_problem(tag)
            if problem:
                raise ValueError(f"tag: {problem}")

    @staticmethod
    def _to_json(value: Any) -> str:
        try:
            return json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
        except (TypeError, ValueError) as err:
            raise ValueError(f"the value cannot be cached: {err}") from None

    async def _put_json(self, key: str, json_text: str, options: CliCacheOptions) -> None:
        ttl = options.ttl if options.ttl is not None else self.default_ttl
        if not ttl > 0:
            return
        counters = self._count(key)
        size = len(json_text.encode("utf-8"))
        limits = getattr(self.store, "limits", None)
        if size > self.max_entry_bytes or (limits is not None and size > limits[1]):
            counters.rejected += 1
            return
        now = self._now()
        hard_end = now + ttl * 1000
        sliding = options.sliding_ttl * 1000 if options.sliding_ttl and options.sliding_ttl > 0 else None
        expires_at = min(now + sliding, hard_end) if sliding else hard_end
        stored = CliCacheStored(
            value=json_text, written_at=now, expires_at=expires_at, stale_until=expires_at + max(0, options.stale_while_revalidate or 0) * 1000,
            sliding_ms=sliding, max_expires_at=hard_end if sliding else None, tags=list(dict.fromkeys(options.tags or [])),
        )

        async def put() -> bool:
            await self.store.set(key, stored)
            return True

        if await self._guard(put, False):
            counters.sets += 1

    def _generation_of(self, namespace: str) -> str:
        return f"{self._global_generation}:{self._generations.get(namespace, 0)}"

    def _bump(self, namespace: Optional[str]) -> None:
        if namespace is None:
            self._global_generation += 1
        else:
            self._generations[namespace] = self._generations.get(namespace, 0) + 1

    async def _invalidating(self, namespace: Optional[str], call: Callable[[], Awaitable[Any]]) -> Any:
        """Raises the counter of a namespace (every namespace for ``None``), around a delete: before it starts and after it ends."""
        self._bump(namespace)
        try:
            return await call()
        finally:
            self._bump(namespace)

    async def delete(self, key: str) -> bool:
        self._check(key)
        existed = await self._invalidating(cache_namespace_of(key), lambda: self._guard(lambda: self.store.delete(key), False))
        await self._announce(CacheChange(keys=[key]))
        return existed

    def _decide_announcing(self) -> None:
        """Announces only when the store is not shared and the event transport is (decided at start, and again when a plugin replaces the store)."""
        shared = self._transport_shared
        announcing = not getattr(self.store, "shared", False) and shared is not None and shared() is True
        if announcing and self._off_announce is None and self._bus is not None:
            self._off_announce = self._bus.subscribe(CACHE_INVALIDATED_EVENT, self._apply_announced, self._announce_options())
        elif not announcing and self._off_announce is not None:
            # A shared store announces its own deletes: still listening, a copy would delete (and the store announce) what it just heard, forever
            self._off_announce()
            self._off_announce = None
        self._announcing = announcing

    @staticmethod
    def _announce_options() -> Any:
        from qodalis_cli_server_abstractions.events import CliEventSubscribeOptions

        return CliEventSubscribeOptions(title="Drops the entries another copy deleted")

    async def _announce(self, change: CacheChange) -> None:
        """Tells the other copies what this one deleted (contract 35.3).  A store that announces its own deletes (the Redis hybrid) is shared, so this does
        nothing for it.  A refused or failed publish never fails the delete."""
        if not self._announcing or self._bus is None:
            return
        # The bus's own publish swallows a transport failure: the host's view has a call that raises it, so a lost announcement can be counted (a bus
        # without it, a test's, is published to as before).  Nothing is kept for a retry: an announcement that could not be sent is dropped.
        publish = getattr(self._bus, "publish_reporting", None) or self._bus.publish
        for data in cache_invalidation_events(self._origin, change):
            try:
                await publish(CACHE_INVALIDATED_EVENT, data)
            except Exception as err:  # noqa: BLE001
                self._announce_failed(err)

    def _announce_failed(self, err: BaseException) -> None:
        """A lost announcement leaves other copies serving the entry until it expires: counted (``announce_failures``) and warned about once a minute (contract 36)."""
        self._announce_failures += 1
        now = self._now()
        if now - self._last_announce_warning < 60_000:
            return
        self._last_announce_warning = now
        self._warn(f"[cache] could not announce a delete to the other copies ({self._announce_failures} so far), they keep the entry until it expires: {err}")

    async def _apply_announced(self, event: Any) -> None:
        """What another copy announced: removes it here (never announced again)."""
        data = event.data or {}
        if data.get("origin") == self._origin:
            return
        keys, tags, prefixes = cache_invalidation_targets(data)
        for key in keys:
            await self._invalidating(cache_namespace_of(key), lambda key=key: self._guard(lambda: self.store.delete(key), False))
        for tag in tags:
            await self._quiet(self._delete_tag(tag, True))
        for prefix in prefixes:
            await self._quiet(self._delete_prefix(prefix, True))

    async def delete_by_tag(self, tag: str) -> int:
        n = await self._delete_tag(tag, False)
        await self._announce(CacheChange(tags=[tag]))
        return n

    async def _delete_tag(self, tag: str, quiet: bool) -> int:
        """``quiet``: the delete follows an event every copy received (``invalidate_on``): a store that announces its deletes does not."""
        problem = cache_key_problem(tag)
        if problem:
            raise ValueError(f"tag: {problem}")
        # A tag is prefixed with its namespace by the views; a bare tag is in ``default``
        return await self._invalidating(cache_namespace_of(tag), lambda: self._guard(lambda: self.store.delete_by_tag(tag, quiet), 0))

    async def delete_by_prefix(self, prefix: str) -> int:
        n = await self._delete_prefix(prefix, False)
        await self._announce(CacheChange(prefixes=[prefix]))
        return n

    async def _delete_prefix(self, prefix: str, quiet: bool) -> int:
        if not isinstance(prefix, str):
            raise ValueError("a prefix is text")
        # A prefix inside one namespace (``ns:...``) raises that namespace; a shorter one may cover several
        colon = prefix.find(":")
        return await self._invalidating(prefix[:colon] if colon > 0 else None, lambda: self._guard(lambda: self.store.delete_by_prefix(prefix, quiet), 0))

    # ------------------------------------------------------------------ get_or_create

    async def get_or_create(self, key: str, factory: Callable[[], Awaitable[Any]], options: Optional[CliCacheOptions] = None) -> Any:
        self._check(key)
        options = options or CliCacheOptions()
        stored = await self._read(key)
        now = self._now()
        counters = self._count(key)
        if stored is not None and now < stored.expires_at:
            counters.hits += 1
            return await self._fresh(key, stored)
        if stored is not None and now < stored.stale_until:
            # The old value at once; one refresh in the background (a failed refresh keeps the old value until the window ends, and is not tried again for
            # 30 seconds or the rest of the window, if shorter)
            counters.hits += 1
            if key not in self._refreshing and now >= self._refresh_backoff.get(key, 0):
                self._refreshing.add(key)
                self._spawn(self._refresh(key, factory, options, stored.stale_until))
            return json.loads(stored.value)
        counters.misses += 1
        # Every caller of one flight gets its own copy: the JSON rule holds for concurrent callers too
        return json.loads(await self._flight(key, factory, options, True))

    async def _refresh(self, key: str, factory: Callable[[], Awaitable[Any]], options: CliCacheOptions, stale_until: float) -> None:
        try:
            await self._flight(key, factory, options, False)
            self._refresh_backoff.pop(key, None)
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001
            self._refresh_backoff[key] = min(self._now() + 30_000, stale_until)
        finally:
            self._refreshing.discard(key)

    async def _flight(self, key: str, factory: Callable[[], Awaitable[Any]], options: CliCacheOptions, reread_after_wait: bool) -> str:
        """One run of the factory per key in this process: concurrent callers share it (and its error); it resolves to the value's JSON."""
        generation = self._generation_of(cache_namespace_of(key))
        existing = self._flights.get(key)
        # A caller that joins after an invalidation must not get a value read before it: when the counter changed while the flight ran, it starts a new
        # one (contract 22)
        if existing is not None and self._flight_generations.get(key) == generation:
            return await asyncio.shield(existing)
        task = asyncio.ensure_future(self._produce(key, factory, options, reread_after_wait))
        self._flights[key] = task
        self._flight_generations[key] = generation

        def done(t: "asyncio.Future") -> None:
            if self._flights.get(key) is t:
                del self._flights[key]
                self._flight_generations.pop(key, None)
            if not t.cancelled():
                t.exception()  # retrieved: a failure belongs to the callers, never to the loop's handler

        task.add_done_callback(done)
        return await asyncio.shield(task)

    async def _produce(self, key: str, factory: Callable[[], Awaitable[Any]], options: CliCacheOptions, reread_after_wait: bool) -> str:
        release: Optional[Callable[[], Awaitable[None]]] = None
        lock = getattr(self.store, "lock", None)
        lock_ms = math.ceil(options.lock_seconds * 1000) if options.lock_seconds is not None and options.lock_seconds > 0 else self._lock_ms
        if getattr(self.store, "shared", False) and lock is not None:
            release = await self._guard(lambda: lock(key, lock_ms), _LOCK_FAILED)
            # A store that cannot be reached is not a held lock (contract 23): the factory runs at once and the caller is served uncached
            if release is _LOCK_FAILED:
                release = None
            elif release is None and reread_after_wait:
                # Another copy is producing it: wait for its entry (up to the lock's time), then produce it ourselves
                end = self._now() + lock_ms
                while self._now() < end:
                    await asyncio.sleep(0.025)
                    stored = await self._read(key)
                    if stored is not None and self._now() < stored.expires_at:
                        return stored.value
                    release = await self._guard(lambda: lock(key, lock_ms), _LOCK_FAILED)
                    if release is _LOCK_FAILED:
                        release = None
                        break
                    if release is not None:
                        break
            if release is not None:
                # Taken the lock: another copy may have filled the key meanwhile
                stored = await self._read(key)
                if stored is not None and self._now() < stored.expires_at and reread_after_wait:
                    await self._release(release)
                    return stored.value
        counters = self._count(key)
        started = time.time()
        # What is read for the value happens after this: a delete in the meantime means the value may be old, so it is returned but not kept
        generation = self._generation_of(cache_namespace_of(key))
        seconds = options.factory_timeout if options.factory_timeout is not None else 30
        try:
            try:
                value = await asyncio.wait_for(factory(), timeout=seconds)
            except asyncio.TimeoutError:
                raise TimeoutError(f"the cache factory of {key} did not finish in {seconds:g} seconds") from None
            counters.factory_count += 1
            counters.factory_ms += (time.time() - started) * 1000
            text = self._to_json(value)
            if self._generation_of(cache_namespace_of(key)) == generation:
                more = options.tags_from(value) if options.tags_from else []
                merged = options
                if more:
                    merged = CliCacheOptions(options.ttl, options.sliding_ttl, [*(options.tags or []), *more], options.stale_while_revalidate, options.factory_timeout, options.tags_from, options.lock_seconds)
                self._check_tags(merged.tags or [])
                await self._put_json(key, text, merged)
            return text
        except asyncio.CancelledError:
            raise
        except BaseException:
            counters.factory_count += 1
            counters.factory_ms += (time.time() - started) * 1000
            raise
        finally:
            if release is not None:
                await self._release(release)

    @staticmethod
    async def _release(release: Callable[[], Awaitable[None]]) -> None:
        try:
            await release()
        except Exception:  # noqa: BLE001
            pass

    # ------------------------------------------------------------------ views and invalidation

    def namespace_for(self, name: str, owner: str) -> "ICliCacheView":
        """The namespace of a plugin: one owner each (contract 20.1).  A second owner of the same name is a mount error naming both."""
        # The server's own namespaces belong to the server's own plugins, whoever asks (contract 23)
        allowed = RESERVED_NAMESPACES.get(name)
        if allowed is not None and owner not in allowed:
            raise ValueError(f"the cache namespace {name} is reserved for the server: {owner} cannot use it")
        current = self._namespace_owners.get(name)
        if current is not None and current != owner:
            raise ValueError(f"the cache namespace {name} is used by {current} and {owner}: give one of the plugins another id")
        self._namespace_owners[name] = owner
        return self.namespace(name, owner=owner)

    def namespace(self, name: str, private: bool = False, *, owner: Optional[str] = None) -> "CliCacheView":
        if cache_key_problem(name) or ":" in name:
            raise ValueError("a namespace is text without `:` or control characters")
        if private:
            self._private_prefixes.add(f"{name}:")
        return CliCacheView(self, f"{name}:", owner)

    def declare_private(self, prefix: str) -> None:
        """Declares a namespace (a prefix ending in ``:``) private; used by the views for nested namespaces."""
        self._private_prefixes.add(prefix)

    def is_private(self, key: str) -> bool:
        """Whether the entry's value is never shown: a private namespace (or one inside it), or what :func:`is_private_cache_key` says."""
        return is_private_cache_key(key) or any(key.startswith(prefix) for prefix in self._private_prefixes)

    # ------------------------------------------------------------------ registered local caches (contract 35.4)

    def register_local(self, registration: CliLocalCacheRegistration, owner: Optional[str] = None) -> Callable[[], None]:
        """A cache a plugin keeps in its own process.  ``owner`` (the plugin's source) lets the host drop its registrations when the plugin stops."""
        name = registration.name
        if not isinstance(name, str) or not _REGISTERED_NAME.match(name):
            raise ValueError("the name of a registered cache is <plugin>.<what>")
        if name in self._registrations:
            raise ValueError(f"the cache {name} is already registered")
        entry = (registration, owner)
        self._registrations[name] = entry

        def unregister() -> None:
            if self._registrations.get(name) is entry:
                del self._registrations[name]

        return unregister

    def unregister_owner(self, owner: str) -> None:
        """Drops what a plugin registered (it stopped)."""
        for name, (_, o) in list(self._registrations.items()):
            if o == owner:
                del self._registrations[name]

    def registered(self, name: str) -> Optional[CliLocalCacheRegistration]:
        found = self._registrations.get(name)
        return found[0] if found else None

    def registered_stats(self) -> list:
        """The numbers of the registered caches, sorted by name; one whose ``stats()`` raises is listed with zeros.  Never keys or values."""

        def count(n: Any) -> int:
            return int(n) if isinstance(n, (int, float)) and not isinstance(n, bool) and n == n and n not in (float("inf"),) and n >= 0 else 0

        out = []
        for name, (r, _) in sorted(self._registrations.items()):
            try:
                numbers = r.stats()
                if not isinstance(numbers, dict):
                    numbers = None
            except Exception:  # noqa: BLE001
                numbers = None
            row = {"id": r.name, "kind": "registered", "title": r.title, "plugin": name[:name.index(".")], "shared": False, "lists": False,
                   "entries": count((numbers or {}).get("entries")), "bytes": count((numbers or {}).get("bytes")), "hits": count((numbers or {}).get("hits")),
                   "misses": count((numbers or {}).get("misses")), "evictions": 0, "canClear": callable(r.clear)}
            if numbers is None:
                row["unavailable"] = True
            out.append(row)
        return out

    @staticmethod
    def _listen(bus: Any, sub: dict) -> Callable[[], None]:
        """Subscribes through the bus the cache got; its title says what it does in ``GET /events/subscribers`` (a bus without options is called plainly)."""
        from qodalis_cli_server_abstractions.events import CliEventSubscribeOptions

        try:
            return bus.subscribe(sub["pattern"], sub["handler"], CliEventSubscribeOptions(title=sub["title"]))
        except TypeError:
            return bus.subscribe(sub["pattern"], sub["handler"])

    def _subscribe(self, pattern: str, handler: Callable[[Any], None], title: Optional[str], under: str) -> Callable[[], None]:
        sub: dict = {"pattern": pattern, "handler": handler, "off": None,
                     "title": title or f"Drops cached entries{f' of {under[:-1]}' if under else ''} when this event happens"}
        if self._bus is not None:
            sub["off"] = self._listen(self._bus, sub)
        self._subscriptions.append(sub)

        def unsubscribe() -> None:
            if sub["off"] is not None:
                sub["off"]()
                sub["off"] = None
            if sub in self._subscriptions:
                self._subscriptions.remove(sub)

        return unsubscribe

    def invalidate_on(self, pattern: str, tags: Callable[[Any], list], prefix: str = "", title: Optional[str] = None) -> Callable[[], None]:
        """Deletes tags when an event arrives (a broadcast subscription); ``title`` says what it does in ``GET /events/subscribers``."""
        def handler(event: Any) -> None:
            try:
                names = tags(event)
            except Exception:  # noqa: BLE001
                return
            for tag in names:
                self._spawn(self._quiet(self._delete_tag(f"{prefix}{tag}", True)))

        return self._subscribe(pattern, handler, title, prefix)

    def invalidate_prefix_on(self, pattern: str, prefixes: Callable[[Any], list], base: str = "", title: Optional[str] = None) -> Callable[[], None]:
        """Deletes the entries under the prefixes an event names (the views prepend their own)."""
        def handler(event: Any) -> None:
            try:
                names = prefixes(event)
            except Exception:  # noqa: BLE001
                return
            for p in names:
                self._spawn(self._quiet(self._delete_prefix(f"{base}{p}", True)))

        return self._subscribe(pattern, handler, title, base)

    @staticmethod
    async def _quiet(awaitable: Awaitable[Any]) -> None:
        try:
            await awaitable
        except Exception:  # noqa: BLE001
            pass

    # ------------------------------------------------------------------ for the API and the commands

    @staticmethod
    def _namespace_rows(cache: "CliCache", suffix: str, sizes: list) -> list:
        names = sorted({*[n["name"] for n in sizes], *cache._counters.keys()})
        rows = []
        for name in names:
            size = next((n for n in sizes if n["name"] == name), None)
            c = cache._counters.get(name)
            rows.append(CliCacheNamespaceStats(
                name=name + suffix, entries=size["entries"] if size else 0, bytes=size["bytes"] if size else 0, hits=c.hits if c else 0, misses=c.misses if c else 0,
                sets=c.sets if c else 0, evictions=c.evictions if c else 0, rejected=c.rejected if c else 0, factory_count=c.factory_count if c else 0, factory_ms=c.factory_ms if c else 0))
        return rows

    def _memory_level(self) -> Any:
        return getattr(self.store, "front", None)

    def store_ids(self) -> list:
        """The caches of this server by id: ``main`` (this), ``memory`` (two-level mode only) and ``local``."""
        return ["main", *(["memory"] if self._memory_level() is not None else []), *(["local"] if self.local is not None else [])]

    def for_store(self, store_id: str) -> Optional["CliCache"]:
        if store_id == "main":
            return self
        if store_id == "local":
            return self.local
        level = self._memory_level() if store_id == "memory" else None
        if level is None:
            return None
        view = getattr(self, "_memory_view", None)
        if view is None or view.store is not level:
            view = CliCache(level, default_ttl=self.default_ttl, max_entry_bytes=self.max_entry_bytes, now=self._now, make_local=False)
            view._private_prefixes = self._private_prefixes
            self._memory_view = view
        return view

    async def stores_stats(self) -> list:
        out = []
        for store_id in self.store_ids():
            cache = self.for_store(store_id)
            store = cache.store
            stored: CliCacheStoreStats = await cache._guard(lambda store=store: store.stats(), CliCacheStoreStats())
            hits = sum(c.hits for c in cache._counters.values())
            misses = sum(c.misses for c in cache._counters.values())
            evictions = sum(c.evictions for c in cache._counters.values())
            if store_id == "memory":
                hits, misses = getattr(self.store, "front_hits", 0), getattr(self.store, "front_misses", 0)
            kind = "memory" if store.name == "memory" else "redis" if store.name in ("redis", "hybrid") else "distributed"
            limits = getattr(store, "limits", None)
            row = {"id": store_id, "kind": kind, "shared": store.shared, "lists": store.lists, "entries": stored.entries, "bytes": stored.bytes}
            if limits:
                row["maxEntries"], row["maxBytes"] = limits[0], limits[1]
            out.append({**row, "hits": hits, "misses": misses, "evictions": evictions})
        return [*out, *self.registered_stats()]

    async def statistics(self) -> CliCacheStats:
        stored: CliCacheStoreStats = await self._guard(lambda: self.store.stats(), CliCacheStoreStats())
        namespaces = self._namespace_rows(self, "", stored.namespaces)
        limits = getattr(self.store, "limits", None)
        return CliCacheStats(backend=self.store.name, shared=self.store.shared, lists=self.store.lists, entries=stored.entries, bytes=stored.bytes, default_ttl=self.default_ttl,
                             namespaces=namespaces, max_entries=limits[0] if limits else None, max_bytes=limits[1] if limits else None, announce_failures=self._announce_failures,
                             stores=await self.stores_stats() if self.local is not None else None)

    async def keys(self, namespace: Optional[str], q: str, page: int, size: int) -> tuple:
        """The keys of a namespace (all when omitted), sorted, filtered by text, paged; empty when the store cannot list."""
        if not self.store.lists:
            return [], 0
        if namespace == "default":
            # Keys without a ``:``: the store filters by prefix only, so read them all and cut here
            items, _ = await self._guard(lambda: self.store.keys("", q, 1, 2**53), ([], 0))
            own = [k for k in items if ":" not in k.key]
            start = max(0, (page - 1) * size)
            return own[start:start + size], len(own)
        return await self._guard(lambda: self.store.keys(f"{namespace}:" if namespace else "", q, page, size), ([], 0))

    async def entry(self, key: str) -> Optional[dict]:
        """One entry with its value text; ``None`` when not there."""
        self._check(key)
        stored = await self._read(key)
        if stored is None or self._now() >= stored.stale_until:
            return None
        return {"key": key, "bytes": len(stored.value.encode("utf-8")), "expiresAt": datetime.fromtimestamp(stored.expires_at / 1000, tz=timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z"),
                "tags": stored.tags, "value": stored.value}

    async def clear_namespace(self, namespace: str) -> int:
        """Deletes a namespace; answers how many entries went."""
        if namespace == "default":
            n = 0
            items, _ = await self.keys("default", "", 1, 2**53)
            for k in items:
                if await self.delete(k.key):
                    n += 1
            return n
        return await self.delete_by_prefix(f"{namespace}:")

    async def clear_all(self) -> int:
        return await self.delete_by_prefix("")

    async def start(self, instance_id: str, bus: Any, transport_shared: Optional[Callable[[], bool]] = None) -> None:
        from qodalis_cli_server_abstractions.cache import CliCacheStoreHost

        self.attach_bus(bus)
        self._origin = instance_id
        self._transport_shared = transport_shared
        self._decide_announcing()
        host = CliCacheStoreHost(instance_id=instance_id, bus=bus)
        self._host = host
        start = getattr(self.store, "start", None)
        if start is not None:
            await start(host)
        if self.local is not None:
            local_start = getattr(self.local.store, "start", None)
            if local_start is not None:
                await local_start(host)

    async def verify(self) -> bool:
        """Contacts a store that connects lazily (``ping``: Redis, the hybrid) and reports the result to the health entry: failing when it does not answer,
        ok when it does (contract 38).  A store without ``ping`` (memory) is up once started.  Never raises."""
        ping = getattr(self.store, "ping", None)
        if ping is None:
            return True
        try:
            await ping()
        except Exception as err:  # noqa: BLE001
            self._fail(err)
            return False
        self._ok()
        return True

    async def stop(self) -> None:
        if self._off_announce is not None:
            self._off_announce()
            self._off_announce = None
        self._announcing = False
        if self.local is not None:
            await self.local.stop()
        for sub in self._subscriptions:
            if sub["off"] is not None:
                sub["off"]()
                sub["off"] = None
        for task in list(self._tasks):
            task.cancel()
        if self._probe_task is not None:
            self._probe_task.cancel()
            self._probe_task = None
        stop = getattr(self.store, "stop", None)
        if stop is not None:
            await stop()


class CliCacheView:
    """A namespace of the cache: its keys, prefixes and tags carry ``name:`` in front."""

    def __init__(self, root: CliCache, prefix: str, owner: Optional[str] = None) -> None:
        self._root, self._prefix, self._owner = root, prefix, owner

    def _options(self, options: Optional[CliCacheOptions]) -> Optional[CliCacheOptions]:
        if options is None or (not options.tags and not options.tags_from):
            return options
        out = copy.copy(options)
        if options.tags:
            out.tags = [self._prefix + t for t in options.tags]
        if options.tags_from:
            from_ = options.tags_from
            out.tags_from = lambda v: [self._prefix + t for t in from_(v)]
        return out

    async def get(self, key: str) -> Any:
        return await self._root.get(self._prefix + key)

    async def set(self, key: str, value: Any, options: Optional[CliCacheOptions] = None) -> None:
        await self._root.set(self._prefix + key, value, self._options(options))

    async def delete(self, key: str) -> bool:
        return await self._root.delete(self._prefix + key)

    async def get_or_create(self, key: str, factory: Callable[[], Awaitable[Any]], options: Optional[CliCacheOptions] = None) -> Any:
        return await self._root.get_or_create(self._prefix + key, factory, self._options(options))

    async def delete_by_tag(self, tag: str) -> int:
        return await self._root.delete_by_tag(self._prefix + tag)

    async def delete_by_prefix(self, prefix: str) -> int:
        return await self._root.delete_by_prefix(self._prefix + prefix)

    def declare_private(self) -> None:
        """Declares this whole view's namespace private: the Cache page and the ``cache`` command show its keys, sizes and tags, never its values."""
        self._root.declare_private(self._prefix)

    def namespace(self, name: str, private: bool = False) -> "CliCacheView":
        if private:
            self._root.declare_private(f"{self._prefix}{name}:")
        return CliCacheView(self._root, f"{self._prefix}{name}:", self._owner)

    def invalidate_on(self, pattern: str, tags: Callable[[Any], list], title: Optional[str] = None) -> Callable[[], None]:
        return self._root.invalidate_on(pattern, tags, self._prefix, title)

    def invalidate_prefix_on(self, pattern: str, prefixes: Callable[[Any], list], title: Optional[str] = None) -> Callable[[], None]:
        return self._root.invalidate_prefix_on(pattern, prefixes, self._prefix, title)

    @property
    def local(self) -> "CliCacheView":
        return CliCacheView(self._root.local, self._prefix, self._owner)

    def register_local(self, registration: CliLocalCacheRegistration) -> Callable[[], None]:
        return self._root.register_local(registration, self._owner)


ICliCacheView = CliCacheView


class CliCachePluginService:
    """The cache as the plugin service ``cache`` shows it to plugins: the shared cache without ``local`` and without the server's own namespaces.  A plugin
    keeps its own entries in the namespace it was given (``context.cache``); this is for what plugins share."""

    def __init__(self, root: CliCache) -> None:
        self._root = root

    local = None

    @staticmethod
    def _check(key: str) -> None:
        namespace = cache_namespace_of(key)
        if namespace in RESERVED_NAMESPACES:
            raise ValueError(f"the cache namespace {namespace} is reserved for the server")

    async def get(self, key: str) -> Any:
        self._check(key)
        return await self._root.get(key)

    async def set(self, key: str, value: Any, options: Optional[CliCacheOptions] = None) -> None:
        self._check(key)
        await self._root.set(key, value, options)

    async def delete(self, key: str) -> bool:
        self._check(key)
        return await self._root.delete(key)

    async def get_or_create(self, key: str, factory: Callable[[], Awaitable[Any]], options: Optional[CliCacheOptions] = None) -> Any:
        self._check(key)
        return await self._root.get_or_create(key, factory, options)

    async def delete_by_tag(self, tag: str) -> int:
        self._check(tag)
        return await self._root.delete_by_tag(tag)

    async def delete_by_prefix(self, prefix: str) -> int:
        self._check(prefix if ":" in prefix else prefix + ":")
        return await self._root.delete_by_prefix(prefix)

    def namespace(self, name: str, private: bool = False) -> "CliCacheView":
        if name in RESERVED_NAMESPACES:
            raise ValueError(f"the cache namespace {name} is reserved for the server")
        return self._root.namespace(name, private=private)

    def register_local(self, registration: CliLocalCacheRegistration) -> Callable[[], None]:
        return self._root.register_local(registration)
