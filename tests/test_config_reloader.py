"""Settings catch up (contract 36): a failed reload is tried again with a backoff, and a copy compares its sections' versions with the store
on a timer.  Ported from cli-server-node ``config-reloader.test.ts``; the timers are a fake scheduler the test fires by hand."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any, Callable, Optional

from qodalis_cli.config.config_reloader import ConfigReloader, ConfigReloaderOptions
from qodalis_cli_server_abstractions.config import ICliConfigStore, InMemoryConfigStore


class FakeScheduler:
    """``call_later`` that records the timers; ``fire`` runs the oldest live one."""

    def __init__(self) -> None:
        self.timers: list[dict[str, Any]] = []

    def call_later(self, delay: float, fn: Callable[[], Any]) -> Any:
        timer: dict[str, Any] = {"delay": delay, "fn": fn, "cancelled": False}
        self.timers.append(timer)
        return SimpleNamespace(cancel=lambda: timer.__setitem__("cancelled", True))

    def live(self) -> list[dict[str, Any]]:
        return [t for t in self.timers if not t["cancelled"]]

    def fire(self, delay: Optional[float] = None) -> None:
        timer = next(t for t in self.live() if delay is None or t["delay"] == delay)
        timer["cancelled"] = True
        timer["fn"]()


def fake_provider(store: ICliConfigStore, held: dict[str, int], failures: Optional[dict[str, int]] = None):
    calls: list[str] = []

    class Provider:
        id = "billing"
        title = "Billing"

        async def get_sections(self, context: Any = None) -> list:
            return []

        def held_versions(self) -> dict[str, Any]:
            return {"store": store, "sections": [{"id": "invoices", "version": held["v"]}]}

        async def reload_section(self, section: str) -> bool:
            calls.append(section)
            if failures and failures["n"] > 0:
                failures["n"] -= 1
                raise RuntimeError("the store is down")
            fresh = await store.read("billing", section)
            if fresh.version == held["v"]:
                return False
            held["v"] = fresh.version
            return True

    return Provider(), calls


def rig(store: ICliConfigStore, held: dict[str, int], failures: Optional[dict[str, int]] = None):
    provider, calls = fake_provider(store, held, failures)
    health = SimpleNamespace(oks=0, failures=[])
    health.ok = lambda: setattr(health, "oks", health.oks + 1)
    health.failing = lambda message: health.failures.append(message)
    scheduler = FakeScheduler()
    registry = SimpleNamespace(providers=[provider], find=lambda _id: provider)
    reloader = ConfigReloader(ConfigReloaderOptions(
        registry=registry, instance_id="x", health=health, warn=lambda message: None, call_later=scheduler.call_later,
    ))
    return reloader, calls, health, scheduler


def event(section: str = "invoices") -> Any:
    return SimpleNamespace(data={"provider": "billing", "section": section, "origin": "other"})


async def test_a_failed_reload_is_tried_again_after_5_s_doubling_until_it_works_then_the_health_entry_clears():
    store = InMemoryConfigStore()
    await store.write("billing", "invoices", {"a": 1})
    held = {"v": 0}
    reloader, calls, health, scheduler = rig(store, held, {"n": 3})
    await reloader.handle(event(), "core")
    assert len(calls) == 1 and len(health.failures) == 1
    assert [t["delay"] for t in scheduler.live()] == [5.0]
    scheduler.fire()
    await reloader.join()
    assert len(calls) == 2
    assert [t["delay"] for t in scheduler.live()] == [10.0]
    scheduler.fire()
    await reloader.join()
    assert [t["delay"] for t in scheduler.live()] == [20.0]
    scheduler.fire()  # the fourth works
    await reloader.join()
    assert len(calls) == 4 and held["v"] == 1
    assert health.oks == 1
    assert scheduler.live() == []
    reloader.stop()


async def test_the_backoff_is_at_most_5_minutes():
    store = InMemoryConfigStore()
    await store.write("billing", "invoices", {"a": 1})
    reloader, calls, health, scheduler = rig(store, {"v": 0}, {"n": 1000})
    await reloader.handle(event(), "core")
    delays = []
    for _ in range(9):
        delays.append(scheduler.live()[0]["delay"])
        scheduler.fire()
        await reloader.join()
    assert delays == [5.0, 10.0, 20.0, 40.0, 80.0, 160.0, 300.0, 300.0, 300.0]
    reloader.stop()


async def test_a_new_event_for_a_section_waiting_for_a_retry_replaces_the_pending_retry():
    store = InMemoryConfigStore()
    await store.write("billing", "invoices", {"a": 1})
    reloader, calls, health, scheduler = rig(store, {"v": 0}, {"n": 1})
    await reloader.handle(event(), "core")
    assert len(scheduler.live()) == 1
    await reloader.handle(event(), "core")  # works now: the pending retry is gone
    assert scheduler.live() == []
    reloader.stop()


async def test_the_versions_are_compared_in_one_query_every_5_minutes_and_the_sections_behind_are_reloaded():
    store = InMemoryConfigStore()
    asked: list[Any] = []
    real = store.versions

    async def spy(sections: Any) -> Any:
        asked.append(list(sections))
        return await real(sections)

    store.versions = spy  # type: ignore[method-assign]
    await store.write("billing", "invoices", {"a": 1})
    held = {"v": 1}
    reloader, calls, health, scheduler = rig(store, held)
    reloader.start()
    assert [t["delay"] for t in scheduler.live()] == [300.0]
    scheduler.fire()
    await reloader.join()
    assert asked == [[("billing", "invoices")]]
    assert calls == []  # not behind: nothing reloaded
    await store.write("billing", "invoices", {"a": 2})  # an event was lost
    scheduler.fire()
    await reloader.join()
    assert calls == ["invoices"] and held["v"] == 2
    reloader.stop()


async def test_a_section_that_is_behind_raises_config_reload_until_it_is_caught_up():
    store = InMemoryConfigStore()
    await store.write("billing", "invoices", {"a": 1})
    held = {"v": 0}
    reloader, calls, health, scheduler = rig(store, held, {"n": 1})
    reloader.start()
    scheduler.fire(300.0)
    await reloader.join()
    assert any("behind" in m for m in health.failures)
    assert health.oks == 0
    scheduler.fire(5.0)  # the retry works
    await reloader.join()
    assert held["v"] == 1 and health.oks == 1
    reloader.stop()


async def test_a_store_without_versions_makes_every_section_be_read_again():
    class Plain(InMemoryConfigStore):
        versions = None  # type: ignore[assignment]

    store = Plain()
    await store.write("billing", "invoices", {"a": 1})
    reloader, calls, health, scheduler = rig(store, {"v": 1})
    reloader.start()
    scheduler.fire()
    await reloader.join()
    assert calls == ["invoices"]
    reloader.stop()


async def test_stop_ends_the_timers_and_no_check_or_retry_runs_afterwards():
    store = InMemoryConfigStore()
    await store.write("billing", "invoices", {"a": 1})
    reloader, calls, health, scheduler = rig(store, {"v": 0}, {"n": 1000})
    reloader.start()
    await reloader.handle(event(), "core")
    assert len(scheduler.live()) == 2  # the check and the retry
    reloader.stop()
    assert scheduler.live() == []
    assert len(calls) == 1


async def test_an_in_memory_store_answers_the_versions_of_the_sections_asked_for_0_for_none():
    store = InMemoryConfigStore()
    await store.write("p", "s", {"a": 1})
    await store.write("p", "s", {"a": 2})
    assert await store.versions([("p", "s"), ("p", "none")]) == [2, 0]


async def test_start_after_stop_compares_again():
    store = InMemoryConfigStore()
    reloader, calls, health, scheduler = rig(store, {"v": 0})
    reloader.start()
    reloader.stop()
    assert scheduler.live() == []
    reloader.start()
    assert [t["delay"] for t in scheduler.live()] == [300.0]
    reloader.stop()


async def test_a_store_that_counts_again_from_1_while_the_copy_holds_3_makes_the_section_behind():
    store = InMemoryConfigStore()
    await store.write("billing", "invoices", {"a": 1})
    held = {"v": 3}
    reloader, calls, health, scheduler = rig(store, held)
    reloader.start()
    scheduler.fire(300.0)
    await reloader.join()
    assert calls == ["invoices"] and held["v"] == 1
    assert any("behind" in m for m in health.failures)
    reloader.stop()
