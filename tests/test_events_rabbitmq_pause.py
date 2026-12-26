"""A pause on RabbitMQ lives in the broker (contract 32): a durable marker queue ``<exchange>.paused.<group>`` exists while the group is paused.  Every copy reads
it with a passive declare, so a pause holds on every host, after any restart, and two pauses of different groups cannot overwrite each other.  Needs a broker
(``QCLI_TEST_RABBITMQ``, see test_events_rabbitmq.py)."""

from __future__ import annotations

import asyncio

import pytest

from .test_events_rabbitmq import URL, Broker, event, until

pytestmark = [pytest.mark.xdist_group("events-rabbitmq"), pytest.mark.skipif(not URL, reason="QCLI_TEST_RABBITMQ is not set")]


@pytest.fixture
async def broker():
    b = Broker()
    yield b
    await b.close()


def track(broker: Broker, *groups: str) -> None:
    broker.queues += [f"{broker.exchange}.paused.{g}" for g in groups]


async def test_a_pause_holds_on_the_other_copy_and_after_a_restart_of_that_copy_and_the_answer_is_durable(broker):
    track(broker, "q.work")
    a = await broker.make("copy-a", state_refresh_ms=100)
    b = await broker.make("copy-b", state_refresh_ms=100)
    got: list = []
    await a.transport.add_group(broker.group("q.work", "t:*", lambda e: got.append(e.data["n"])))
    await b.transport.add_group(broker.group("q.work", "t:*", lambda e: got.append(e.data["n"])))
    assert await a.transport.set_group_state("q.work", "paused") == {"durable": True}
    await until(lambda: "q.work" in b.transport._paused)
    await asyncio.sleep(0.4)  # more than one refresh of b: the broker still says paused
    assert "q.work" in b.transport._paused
    await a.transport.publish([event("t:job", i) for i in range(3)])
    await asyncio.sleep(0.4)
    assert got == []
    await b.transport.stop()
    c = await broker.make("copy-c", state_refresh_ms=100)
    await c.transport.add_group(broker.group("q.work", "t:*", lambda e: got.append(e.data["n"])))
    await asyncio.sleep(0.5)
    assert got == [] and "q.work" in c.transport._paused
    assert next(g for g in (await c.transport.stats()).groups if g.group == "q.work").pause_durable is True
    await c.transport.set_group_state("q.work", "running")
    await until(lambda: sorted(got) == [0, 1, 2])


async def test_a_resume_on_one_copy_reaches_a_copy_that_missed_the_announcement_within_a_refresh(broker):
    track(broker, "q.work")
    a = await broker.make("copy-a", state_refresh_ms=150)
    b = await broker.make("copy-b", state_refresh_ms=150)
    got: list = []
    await b.transport.add_group(broker.group("q.work", "t:*", lambda e: got.append(e.data["n"])))
    await a.transport.add_group(broker.group("q.work", "t:*", lambda e: None, consume=False))
    await a.transport.set_group_state("q.work", "paused")
    await until(lambda: "q.work" in b.transport._paused)
    b.transport._paused.discard("q.work")  # as if the announcement had been lost: the refresh puts the broker's truth back
    await until(lambda: "q.work" in b.transport._paused)
    await a.transport.set_group_state("q.work", "running")
    await until(lambda: "q.work" not in b.transport._paused)


async def test_two_copies_pausing_different_groups_at_the_same_moment_both_hold(broker):
    track(broker, "q.one", "q.two")
    a = await broker.make("copy-a", state_refresh_ms=100)
    b = await broker.make("copy-b", state_refresh_ms=100)
    got: list = []
    for copy in (a, b):
        await copy.transport.add_group(broker.group("q.one", "t:*", lambda e: got.append(("one", e.data["n"]))))
        await copy.transport.add_group(broker.group("q.two", "t:*", lambda e: got.append(("two", e.data["n"]))))
    await asyncio.gather(a.transport.set_group_state("q.one", "paused"), b.transport.set_group_state("q.two", "paused"))
    await asyncio.sleep(0.5)
    for copy in (a, b):
        assert copy.transport._paused == {"q.one", "q.two"}
    await a.transport.publish([event("t:job", 1)])
    await asyncio.sleep(0.4)
    assert got == []


async def test_a_group_whose_state_could_not_be_read_is_not_consumed_until_it_is_known(broker):
    track(broker, "q.work")
    a = await broker.make("copy-a", state_refresh_ms=200)
    await a.transport.set_group_state("q.work", "paused")  # the marker exists in the broker
    b = await broker.make("copy-b", state_refresh_ms=200)
    real = b.transport._read_paused
    failing = {"on": True}

    async def read(name: str) -> bool:
        if failing["on"]:
            raise RuntimeError("the broker did not answer")
        return await real(name)

    b.transport._read_paused = read  # type: ignore[method-assign]
    got: list = []
    await b.transport.add_group(broker.group("q.work", "t:*", lambda e: got.append(e.data["n"])))
    await a.transport.publish([event("t:job", 1)])
    await asyncio.sleep(0.6)
    assert got == []  # unknown is not running
    failing["on"] = False
    await asyncio.sleep(0.5)
    assert got == [] and "q.work" in b.transport._paused
    await a.transport.set_group_state("q.work", "running")
    await until(lambda: got == [1])


async def test_a_rate_timer_that_would_fire_while_the_transport_stops_starts_nothing(broker):
    a = await broker.make("copy-a", stop_wait_ms=300)
    handled: list = []
    await a.transport.add_group(broker.group("q.rate", "t:*", lambda e: handled.append(e.data["n"]), rate_per_second=1))
    await a.transport.publish([event("t:job", i) for i in range(5)])
    await until(lambda: len(handled) >= 1)
    runtime = a.transport._groups["q.rate"]
    await until(lambda: runtime.rate_timer is not None)
    await a.transport.stop()
    assert runtime.rate_timer is None
    before = len(handled)
    waiting = len(runtime.rated)
    a.transport._start_rated(runtime)  # what a timer that fired late would call
    await asyncio.sleep(1.3)
    assert len(handled) == before and len(runtime.rated) == waiting and runtime.rate_timer is None


async def test_a_failed_check_of_the_delayed_events_table_is_tried_again_and_a_good_one_runs_once():
    from qodalis_cli_events_rabbitmq.plugin import until_it_works

    calls = {"n": 0}

    async def check() -> None:
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("the database is down")

    ready = until_it_works(check)
    with pytest.raises(RuntimeError):
        await ready()
    await ready()
    await ready()
    assert calls["n"] == 2


async def test_a_resumed_pause_does_not_come_back_after_a_reconnect(broker):
    track(broker, "q.work")
    a = await broker.make("copy-a", state_refresh_ms=100)
    await a.transport.add_group(broker.group("q.work", "t:*", lambda e: None))
    await a.transport.set_group_state("q.work", "paused")
    await a.transport.set_group_state("q.work", "running")
    await a.transport._connection.reconnect()
    await asyncio.sleep(0.5)
    assert await a.transport._read_paused("q.work") is False
