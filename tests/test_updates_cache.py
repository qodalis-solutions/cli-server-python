"""The update check on the cache service (contract 35.5): one copy checks, the others read; the file stays as the cold start.
Ported from cli-server-node ``updates-cache.test.ts``."""

from __future__ import annotations

import json
from datetime import datetime, timezone
from typing import Any

from qodalis_cli.cache import CliCache
from qodalis_cli_admin import MarketplaceResponse, UpdateChecker, UpdateCheckerDeps, UpdateCheckOptions
from qodalis_cli_admin.services.update_checker import UPDATES_FILE
from qodalis_cli_server_abstractions.cache import MemoryCacheStore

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
    assert next(n for n in stats.namespaces if n.name == "admin").entries == 1
