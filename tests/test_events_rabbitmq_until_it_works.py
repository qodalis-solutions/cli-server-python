"""``until_it_works`` shares one task: a caller that is cancelled does not cancel it for the others (no broker needed)."""

from __future__ import annotations

import asyncio

from qodalis_server_events_rabbitmq.plugin import until_it_works


async def test_one_cancelled_caller_does_not_cancel_the_shared_run_for_the_others():
    runs = 0

    async def slow() -> None:
        nonlocal runs
        runs += 1
        await asyncio.sleep(0.2)

    ready = until_it_works(slow)
    first = asyncio.ensure_future(ready())
    second = asyncio.ensure_future(ready())
    await asyncio.sleep(0.03)
    first.cancel()
    await second  # would raise CancelledError without the shield
    await ready()
    assert runs == 1


async def test_a_failed_run_is_tried_again_by_the_next_call():
    attempts = 0

    async def flaky() -> None:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise RuntimeError("down")

    ready = until_it_works(flaky)
    try:
        await ready()
        raise AssertionError("should have failed")
    except RuntimeError:
        pass
    await ready()
    assert attempts == 2
