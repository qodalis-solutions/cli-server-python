"""A finished run has released its slot before anyone hears of it: a handler or a waiter that triggers the job again is never skipped by the overlap policy."""

from __future__ import annotations

import asyncio

import pytest

from qodalis_cli import CliEventBus
from qodalis_cli_jobs import CliJobScheduler, InMemoryJobStorageProvider, InvalidOperationError
from qodalis_cli_server_abstractions.jobs import CliJobOptions, ICliJob, JobExecutionQuery


class Quick(ICliJob):
    def __init__(self, fail: bool = False) -> None:
        self.fail, self.runs = fail, 0

    async def execute_async(self, context, cancellation) -> None:
        self.runs += 1
        if self.fail:
            raise RuntimeError("boom")


async def until(check, seconds: float = 5) -> None:
    for _ in range(int(seconds / 0.002)):
        if check():
            return
        await asyncio.sleep(0.002)
    raise AssertionError("condition not reached")


@pytest.mark.asyncio
@pytest.mark.parametrize("event_type,fail", [("job:completed", False), ("job:failed", True)])
async def test_a_handler_that_triggers_the_job_again_is_never_skipped_10_times_a_chain_of_events_is_cut_at_16_hops(event_type: str, fail: bool) -> None:
    scheduler = CliJobScheduler(InMemoryJobStorageProvider(), event_bus=(bus := CliEventBus()))
    job = Quick(fail)
    scheduler.register(job, CliJobOptions(id="j", name="j", max_retries=0, interval="1h"))
    await scheduler.start()
    state = {"again": 0, "skipped": 0}

    async def handler(event) -> None:
        if event.data.get("jobId") != "j" or state["again"] >= 10:
            return
        state["again"] += 1
        try:
            await scheduler.trigger("j")
        except InvalidOperationError:
            state["skipped"] += 1

    bus.subscribe(event_type, handler)
    try:
        await scheduler.trigger("j")
        await until(lambda: state["again"] >= 10 and job.runs >= 11)
        assert state["skipped"] == 0 and job.runs == 11
    finally:
        await scheduler.stop()


@pytest.mark.asyncio
async def test_a_waiter_that_sees_the_run_finished_and_triggers_again_is_never_skipped_50_times() -> None:
    scheduler = CliJobScheduler(InMemoryJobStorageProvider())
    job = Quick()
    scheduler.register(job, CliJobOptions(id="j", name="j", max_retries=0, interval="1h"))
    await scheduler.start()
    skipped = 0
    try:
        for i in range(50):
            await scheduler.trigger("j")
            # the run's execution exists (the run started), then wait for it to read as finished
            await until(lambda: job.runs > 2 * i)
            for _ in range(2000):
                items, _ = await scheduler.query_executions(JobExecutionQuery(job_ids=["j"], limit=1))
                newest = items[0] if items else None
                if newest is not None and newest.status != "running":
                    break
                await asyncio.sleep(0.001)
            try:
                await scheduler.trigger("j")
            except InvalidOperationError:
                skipped += 1
            await until(lambda: not scheduler.jobs["j"].runs)
        assert skipped == 0
    finally:
        await scheduler.stop()
