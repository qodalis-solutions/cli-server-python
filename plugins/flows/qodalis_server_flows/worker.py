"""The worker (contract section 9, "The worker"): claims runs that are due and advances them, at most ``maxParallelRuns`` at a time,
only as many claims as there are free slots, one claim query per tick.  A waiting run holds no slot and no timer.  It is an
asyncio task family: the poll timer, the claim and one task per run in flight; nothing blocks the event loop."""

from __future__ import annotations

import asyncio
import uuid
from dataclasses import dataclass
from datetime import timedelta
from typing import Any, Callable, Optional

from .clock import REAL_TIMER, FlowTimer, iso_utc, spawn
from .engine import LEASE_MS, FlowEngine
from .store import FlowsStore, Record

__all__ = ["FlowWorker", "MAX_CLAIM_PER_TICK"]

MAX_CLAIM_PER_TICK = 10


@dataclass
class _InFlight:
    run_id: str
    token: str
    abort: asyncio.Event
    done: "asyncio.Task[None]"


class FlowWorker:
    """``settings``: ``workerIntervalMs``, ``maxParallelRuns``.  ``limits(flow_id)``: ``maxConcurrentRuns`` of a flow."""

    def __init__(self, store: FlowsStore, engine: FlowEngine, clock: Callable[[], Any], settings: dict[str, Any], limits: Callable[[str], int],
                 logger: Any = None, timer: Optional[FlowTimer] = None) -> None:
        self.store = store
        self.engine = engine
        self.clock = clock
        self.settings = {"workerIntervalMs": 2000, "maxParallelRuns": 10, **settings}
        self.limits = limits
        self.logger = logger
        self.timer = timer or REAL_TIMER
        self._in_flight: dict[str, _InFlight] = {}
        self._interval: Any = None
        self._wake_handle: Any = None
        #: When the pending wake-up fires (ms): a later request never replaces a nearer one.
        self._wake_at_ms = float("inf")
        self._started = False
        self._draining = False
        self._ticking = False
        self._tick_done: Optional[asyncio.Future] = None
        #: The last claim filled its batch: more runs are probably due, so the next claim does not wait for the poll.
        self._backlog = False

    @property
    def running(self) -> int:
        return len(self._in_flight)

    @property
    def is_started(self) -> bool:
        """The worker's loop is on: this copy runs the flows (contract 29.1)."""
        return self._started and not self._draining

    def start(self) -> None:
        if self._started:
            return
        self._started = True
        self._draining = False

        def loop() -> None:
            def fire() -> None:
                spawn(self.tick(), self._log_error)
                if self._started:
                    loop()

            self._interval = self.timer.set(fire, self.settings["workerIntervalMs"])

        loop()

    def wake(self, after_ms: float = 0) -> None:
        """Looks for work now (after ``after_ms``): a run was queued, or a wait is due soon.  Coalesced."""
        if not self._started or self._draining:
            return
        at = self.clock().timestamp() * 1000 + after_ms
        if self._wake_handle is not None:
            # A wake-up that is already pending and no later than this one stays; a nearer request replaces it
            if self._wake_at_ms <= at:
                return
            self.timer.clear(self._wake_handle)
        self._wake_at_ms = at

        def fire() -> None:
            self._wake_handle = None
            self._wake_at_ms = float("inf")
            spawn(self.tick(), self._log_error)

        self._wake_handle = self.timer.set(fire, after_ms)

    async def tick(self) -> int:
        """Claims what is due and starts advancing it; answers how many runs it claimed.  Does not wait for them (see :meth:`settle`)."""
        if self._draining or self._ticking:
            return 0
        free = self.settings["maxParallelRuns"] - len(self._in_flight)
        if free <= 0:
            return 0
        self._ticking = True
        self._tick_done = asyncio.get_running_loop().create_future()
        try:
            now = self.clock()
            token = str(uuid.uuid4())
            wanted = min(free, MAX_CLAIM_PER_TICK)
            claimed = await self.store.claim_runs(iso_utc(now), wanted, token, iso_utc(now + timedelta(milliseconds=LEASE_MS)), self.limits)
            if self._draining:
                # Shutdown began while the claim was out: nothing of it is started, the claims go back
                for run in claimed:
                    try:
                        await self.store.release_claim(run["id"], token)
                    except Exception as err:  # noqa: BLE001
                        self._log_error(err, run["id"])
                return 0
            for run in claimed:
                self._launch(run, token)
            self._backlog = len(claimed) >= wanted
            # A full batch with slots still free: claim again at once instead of waiting for the poll
            if self._backlog and free - len(claimed) > 0:
                self.wake(0)
            return len(claimed)
        finally:
            self._ticking = False
            if self._tick_done is not None and not self._tick_done.done():
                self._tick_done.set_result(None)

    def _launch(self, run: Record, token: str) -> None:
        abort = asyncio.Event()

        async def advance() -> None:
            try:
                await self.engine.advance(run, token, abort)
            except Exception as err:  # noqa: BLE001
                self._log_error(err, run["id"])
            finally:
                self._in_flight.pop(f"{token}:{run['id']}", None)
                # A slot is free and the last claim found more work than it could take: refill it without waiting for the poll
                if self._backlog:
                    self.wake(0)

        task = spawn(advance())
        self._in_flight[f"{token}:{run['id']}"] = _InFlight(run["id"], token, abort, task)

    async def settle(self) -> None:
        """Resolves when the runs in flight have stopped (tests and shutdown)."""
        while self._in_flight:
            await asyncio.gather(*[f.done for f in list(self._in_flight.values())], return_exceptions=True)

    async def drain(self) -> None:
        """Shutdown: running steps get the abort signal, the claims are released, the loops are awaited; no timer is left."""
        self._draining = True
        self._started = False
        self.timer.clear(self._interval)
        self._interval = None
        if self._wake_handle is not None:
            self.timer.clear(self._wake_handle)
        self._wake_handle = None
        self._wake_at_ms = float("inf")
        if self._ticking and self._tick_done is not None:
            # A claim in flight finishes first (it releases what it claimed); only then are the runs in flight known
            try:
                await asyncio.shield(self._tick_done)
            except Exception:  # noqa: BLE001
                pass
        flights = list(self._in_flight.values())
        for flight in flights:
            flight.abort.set()
        await asyncio.gather(*[f.done for f in flights], return_exceptions=True)
        for flight in flights:
            try:
                await self.store.release_claim(flight.run_id, flight.token)
            except Exception as err:  # noqa: BLE001
                self._log_error(err, flight.run_id)

    def _log_error(self, err: BaseException, run_id: Optional[str] = None) -> None:
        if self.logger is not None:
            self.logger.error("flows: %s: %s", f"run {run_id}" if run_id else "worker", err)
