"""The update check on the cache service (contract 35.5): one copy checks, the others read; the file stays as the cold start.
Ported from cli-server-node ``updates-cache.test.ts``."""

from __future__ import annotations

import asyncio
import json
from datetime import datetime, timezone
from typing import Any

from qodalis_cli.cache import CliCache
from qodalis_cli_admin import MarketplaceResponse, UpdateChecker, UpdateCheckerDeps, UpdateCheckOptions
from qodalis_cli_admin.services.update_checker import UPDATES_FILE
from qodalis_cli_server_abstractions.cache import MemoryCacheStore

from .cache_copies_helpers import until  # noqa: E402

PYPI = "https://pypi.test"
CORE = "qodalis-cli-server"
HOUR = 3600.0


class Clock:
    """Epoch seconds that only the test moves, for the checker and the cache alike."""

    def __init__(self) -> None:
        self.now = datetime(2026, 12, 26, 10, 0, tzinfo=timezone.utc).timestamp()

    def date(self) -> datetime:
        return datetime.fromtimestamp(self.now, tz=timezone.utc)

    def ms(self) -> float:
        return self.now * 1000


class SharedMemory(MemoryCacheStore):
    """A store both copies share, as Redis is."""

    shared = True

    def __init__(self, clock: Clock) -> None:
        super().__init__(now=clock.ms)
        self.now_ms = clock.ms
        #: key -> (expires at, token)
        self.held: dict[str, tuple[float, object]] = {}
        self.locks: list[tuple[str, float]] = []

    async def lock(self, key: str, ms: float):
        """The cross-copy lock a Redis store has: one holder at a time, released or expired."""
        self.locks.append((key, ms))
        current = self.held.get(key)
        if current is not None and current[0] > self.now_ms():
            return None
        token = object()
        self.held[key] = (self.now_ms() + ms, token)

        async def release() -> None:
            if self.held.get(key, (0, None))[1] is token:
                del self.held[key]

        return release


class Copy:
    def __init__(self, store: SharedMemory, clock: Clock, interval: float = 6 * HOUR, file: Any = None, cached: bool = True) -> None:
        self.calls: list[str] = []

        async def fetch(url: str, headers: Any, timeout: Any) -> MarketplaceResponse:
            self.calls.append(url)
            if url == f"{PYPI}/pypi/{CORE}/json":
                return MarketplaceResponse(200, json.dumps({"info": {"version": "1.0.0b99"}}).encode())
            return MarketplaceResponse(404, b"{}")

        self.cache = CliCache(store, now=clock.ms)
        view = self.cache.namespace("admin")
        self.checker = UpdateChecker(
            UpdateCheckerDeps(server_version=lambda: "1.0.0b33", fetch=fetch, pypi_url=PYPI, now=clock.date, file=file, cache=(lambda: view) if cached else None),
            UpdateCheckOptions(interval=interval),
        )


async def test_the_checking_copy_writes_admin_updates_for_twice_the_interval_another_copy_reads_it_without_asking_pypi():
    clock = Clock()
    store = SharedMemory(clock)
    a, b = Copy(store, clock), Copy(store, clock)
    done = await a.checker.check()
    assert done["server"]["latest"] == "1.0.0b99" and done["server"]["updateAvailable"] is True
    assert len(a.calls) == 1
    entry = await a.cache.entry("admin:updates")
    assert entry is not None
    ttl = datetime.fromisoformat(entry["expiresAt"].replace("Z", "+00:00")).timestamp() - clock.now
    assert 12 * HOUR - 60 < ttl <= 12 * HOUR
    # the other copy has never checked: it answers what A kept
    assert b.checker.result()["checkedAt"] is None
    read = await b.checker.current()
    assert read["checkedAt"] == done["checkedAt"] and read["server"]["latest"] == "1.0.0b99"
    assert b.calls == []


async def test_a_scheduled_check_is_skipped_when_the_kept_result_is_recent_and_runs_when_it_is_old_a_forced_check_always_runs():
    clock = Clock()
    store = SharedMemory(clock)
    a, b = Copy(store, clock), Copy(store, clock)
    await a.checker.check()
    await b.checker.check_if_due()
    assert b.calls == []
    clock.now += 5.7 * HOUR
    await b.checker.check_if_due()
    assert len(b.calls) == 1
    # A reads what B just wrote
    assert (await a.checker.current())["checkedAt"] == b.checker.result()["checkedAt"]
    clock.now += 2  # the one-second marker of B's check is gone: a forced check runs
    await a.checker.check()
    assert len(a.calls) == 2


async def test_without_a_cache_or_when_the_file_is_the_only_memory_the_checker_works_as_before_the_file_is_the_cold_start(tmp_path):
    clock = Clock()
    file = str(tmp_path / UPDATES_FILE)
    (tmp_path / UPDATES_FILE).write_text(json.dumps({"checkedAt": "2026-12-20T10:00:00.000Z", "server": None, "consolePlugins": [], "serverPlugins": [], "codePlugins": [], "count": 0}))
    a = Copy(SharedMemory(clock), clock, file=file, cached=False)
    assert a.checker.result()["checkedAt"] == "2026-12-20T10:00:00.000Z"
    assert (await a.checker.current())["checkedAt"] == "2026-12-20T10:00:00.000Z"
    with_cache = Copy(SharedMemory(clock), clock, file=file)
    # nothing kept yet: the file's result stands
    assert (await with_cache.checker.current())["checkedAt"] == "2026-12-20T10:00:00.000Z"
    await with_cache.checker.check()
    assert (await with_cache.checker.current())["checkedAt"] != "2026-12-20T10:00:00.000Z"


async def test_shows_on_the_cache_stats_under_the_admin_namespace():
    clock = Clock()
    a = Copy(SharedMemory(clock), clock)
    await a.checker.check()
    stats = await a.cache.statistics()
    # the result, and the one-second marker the waiting copies take
    assert next(n for n in stats.namespaces if n.name == "admin").entries == 2
    assert await a.cache.entry("admin:updates") is not None


async def test_two_copies_that_tick_together_one_asks_pypi_both_end_with_the_result():
    clock = Clock()
    store = SharedMemory(clock)
    gate = asyncio.Event()
    a, b = Copy(store, clock), Copy(store, clock)
    for c in (a, b):
        inner = c.checker.deps.fetch

        async def slow(url, headers, timeout, inner=inner):
            await gate.wait()
            return await inner(url, headers, timeout)

        c.checker.deps.fetch = slow
    first = asyncio.ensure_future(a.checker.check_if_due())
    second = asyncio.ensure_future(b.checker.check_if_due())
    await until(lambda: any(k == "admin:updates-check" for k, _ in store.locks))
    gate.set()
    ra, rb = await asyncio.gather(first, second)
    assert len(a.calls) + len(b.calls) == 1
    assert ra["server"]["latest"] == "1.0.0b99" and rb["server"]["latest"] == "1.0.0b99"


async def test_the_check_takes_the_cache_lock_for_longer_than_its_requests_can_take_before_it_fetches_and_does_not_delete_the_kept_result_first():
    clock = Clock()
    store = SharedMemory(clock)
    a = Copy(store, clock)
    deleted: list[str] = []
    real_delete = a.cache.delete

    async def spy(key):
        deleted.append(key)
        return await real_delete(key)

    a.cache.delete = spy  # type: ignore[method-assign]
    await a.checker.check()
    clock.now += 2  # the one-second marker of the first check is gone
    await a.checker.check()
    assert len(a.calls) == 2
    assert store.locks[0] == ("admin:updates-check", 345_000)  # 21 requests of 15 s, and 30 s more
    assert deleted == []


async def test_a_copy_that_checks_late_reads_what_the_other_stored_instead_of_fetching():
    clock = Clock()
    store = SharedMemory(clock)
    a, b = Copy(store, clock), Copy(store, clock)
    await a.checker.check_if_due()
    read = await b.checker.check_if_due()
    assert b.calls == []
    assert read["server"]["latest"] == "1.0.0b99"


async def test_a_scheduled_check_whose_result_was_stored_while_it_waited_for_the_lock_takes_it():
    clock = Clock()
    store = SharedMemory(clock)
    a, b = Copy(store, clock), Copy(store, clock)
    await a.checker.check()
    clock.now += 2  # the marker is gone but the result is young
    read = await b.checker.check_if_due()
    assert b.calls == [] and read["server"]["latest"] == "1.0.0b99"


async def test_a_check_that_failed_is_not_stored():
    clock = Clock()
    store = SharedMemory(clock)
    a = Copy(store, clock)

    async def down(url, headers, timeout):
        raise RuntimeError("pypi is down")

    a.checker.deps.fetch = down
    result = await a.checker.check()
    assert result["error"]
    assert await a.cache.entry("admin:updates") is None


async def test_the_check_runs_under_a_factory_timeout_and_a_lock_that_cover_every_fetch_it_can_make():
    """Review 8, finding 3: the cache's 30 s default cut the check off when the Plugin store host stopped answering (15 s per request, many pages)."""
    clock = Clock()
    store = SharedMemory(clock)
    a = Copy(store, clock)
    seen: list = []
    real = a.cache.get_or_create

    async def spy(key, factory, options=None):
        seen.append(options)
        return await real(key, factory, options)

    a.cache.get_or_create = spy  # type: ignore[method-assign]
    await a.checker.check()
    options = seen[0]
    fetches = 2 * 10 + 1  # two stores of at most ten pages, and the package index
    assert options.factory_timeout is not None and options.factory_timeout >= fetches * 15
    assert options.lock_seconds > options.factory_timeout
    assert store.locks[0][1] == options.lock_seconds * 1000
