"""The default event transport: one process.  Groups deliver in memory with the contract's retries and dead letters; nothing survives a
restart.  ``publish`` resolves after the first delivery to every group (a synchronous handler is done then; later deliveries are retries on timers)."""

from __future__ import annotations

import asyncio
import inspect
import logging
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Callable, Optional

from qodalis_cli_server_abstractions.events import (
    DEFAULT_EVENT_ATTEMPTS,
    DEFAULT_EVENT_PARALLEL,
    EVENT_HANDLER_TIMEOUT_MS,
    CliEvent,
    CliEventDeadLetter,
    CliEventGroup,
    CliEventGroupStats,
    CliEventTransportHost,
    CliEventTransportStats,
    EventTokenBucket,
    cli_event_pattern_matches,
    event_retry_delay,
)

logger = logging.getLogger(__name__)

MAX_ERROR_CHARS = 2000
#: Dead letters kept per group, the oldest dropped (contract 4.5).
MAX_DEAD_LETTERS = 1000
#: Events kept for a group nobody consumes in this process.
MAX_HELD_EVENTS = 10_000
#: Deliveries a group holds for a slow handler (waiting or queued for a batch); beyond it the oldest becomes a dead letter.
MAX_PENDING_EVENTS = 100_000


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


@dataclass(eq=False)
class _Entry:
    event: CliEvent
    attempts: int = 0
    error: str = ""
    timer: Optional[asyncio.TimerHandle] = None


@dataclass
class _GroupState:
    name: str
    pattern: str
    source: str
    max_attempts: int
    #: None while this copy does not consume the group (unsubscribed; its pending events stay).
    group: Optional[CliEventGroup] = None
    pending: set = field(default_factory=set)
    #: Batch group: the events ready to be handed over, oldest first.
    queue: list = field(default_factory=list)
    batch_running: bool = False
    #: A plain group: the deliveries over its ``parallel`` limit wait here, oldest first.
    waiting: list = field(default_factory=list)
    #: Events of a group this copy does not consume: they wait without timers (at most 10,000, the oldest dropped).
    held: list = field(default_factory=list)
    in_flight: int = 0
    #: ``_pump`` is running (a handler that ends at once does not start another pump inside it).
    pumping: bool = False
    dead: dict = field(default_factory=dict)
    last_delivered_at: Optional[str] = None
    #: ``rate_per_second`` of the group this copy consumes: a delivery starts only with a token.
    bucket: Optional[EventTokenBucket] = None
    rate_timer: Optional[asyncio.TimerHandle] = None
    #: Paused: nothing new starts; what is running finishes, the rest waits (lost with a restart: memory).
    paused: bool = False


#: A full group is warned about at most this often.
FULL_WARN_SECONDS = 60.0


class MemoryEventTransport:
    """``ICliEventTransport`` for one process."""

    name = "memory"
    durable = False

    def __init__(self, *, retry_delay: Optional[Callable[[int], int]] = None, handler_timeout_ms: Optional[int] = None, stop_wait_ms: int = 10_000,
                 max_pending: Optional[int] = None, monotonic: Optional[Callable[[], float]] = None) -> None:
        #: The most deliveries of one group that wait in memory (default 100,000); tests lower it.
        self._max_pending = max_pending if max_pending is not None else MAX_PENDING_EVENTS
        #: Seconds on a clock that never goes back: the token bucket's time (tests move it).
        self._monotonic = monotonic or time.monotonic
        self._retry_delay = retry_delay or event_retry_delay
        self._handler_timeout_ms = handler_timeout_ms if handler_timeout_ms is not None else EVENT_HANDLER_TIMEOUT_MS
        self._stop_wait_ms = stop_wait_ms
        self._groups: dict[str, _GroupState] = {}
        self._running: set = set()
        self._host: Optional[CliEventTransportHost] = None
        self._stopped = False
        #: When each full group was last warned about (monotonic seconds).
        self._full_warned: dict[str, float] = {}

    async def start(self, host: CliEventTransportHost) -> None:
        self._host = host
        self._stopped = False
        host.health_ok()

    async def stop(self) -> None:
        self._stopped = True
        for state in self._groups.values():
            for entry in state.pending:
                if entry.timer:
                    entry.timer.cancel()
            if state.rate_timer is not None:
                state.rate_timer.cancel()
                state.rate_timer = None
        running = [t for t in self._running if not t.done()]
        if running:
            _, still = await asyncio.wait(running, timeout=self._stop_wait_ms / 1000)
            for task in still:
                task.cancel()
            if still:
                await asyncio.gather(*still, return_exceptions=True)

    async def publish(self, events: list) -> None:
        # A publish that was not taken fails (contract 22)
        if self._stopped:
            raise RuntimeError("the events memory transport is stopped")
        # A paused or rate-limited group that is full takes nothing more, and only that group's delivery fails: the event still reaches the other groups
        # and the broadcast subscribers, and the group is reported (once a minute) instead of dead-lettering events nobody attempted (contract 30 and 32)
        full = self._full_groups(events)
        touched: list = []
        for event in events:
            for state in list(self._groups.values()):
                if not cli_event_pattern_matches(event.type, state.pattern):
                    continue
                if state.name in full:
                    continue
                if state.group is None:
                    # Nobody consumes the group here (unsubscribed): the event waits for a subscriber, as it does on a durable transport
                    self._hold(state, _Entry(event))
                    continue
                if state.group.batch is not None:
                    state.queue.append(_Entry(event))
                    self._limit_pending(state, state.queue)
                    if state not in touched:
                        touched.append(state)
                    continue
                # A synchronous handler is done when ``publish`` resolves; an asynchronous one goes on in the background
                self._deliver(state, _Entry(event))
        # A batch group gets what is queued for it now, in one call (a synchronous handler is done when publish resolves)
        for state in touched:
            self._drain_batch(state)

    def _full_groups(self, events: list) -> set:
        """The names of the paused or rate-limited groups that hold ``max_pending`` events and match one of ``events``; each is warned about once a minute."""
        full: set = set()
        for state in self._groups.values():
            if state.group is None or not (state.paused or state.bucket is not None):
                continue
            waiting = len(state.waiting) + len(state.queue)
            if waiting < self._max_pending or not any(cli_event_pattern_matches(e.type, state.pattern) for e in events):
                continue
            full.add(state.name)
            now = self._monotonic()
            if self._host and now - self._full_warned.get(state.name, -FULL_WARN_SECONDS) >= FULL_WARN_SECONDS:
                self._full_warned[state.name] = now
                why = "paused" if state.paused else "rate limited"
                self._host.log_warn(f"the event group {state.name} is {why} and {waiting:,} events wait for it: its deliveries are refused until it is resumed or drained")
        return full

    async def idle(self) -> None:
        while True:
            running = [t for t in self._running if not t.done()]
            if not running:
                return
            await asyncio.wait(running)

    async def add_group(self, group: CliEventGroup) -> None:
        self.add_group_now(group)

    def add_group_now(self, group: CliEventGroup) -> None:
        """The synchronous body of :meth:`add_group`: a plugin subscribes while mounting, before any event loop runs."""
        known = self._groups.get(group.name)
        # Registered without consuming (contract 28.2): the group is known and listed, its events wait for a copy that consumes it
        consume = group.consume is not False
        if known is not None:
            if known.pattern != group.pattern and self._host:
                self._host.log_warn(f"event group {group.name} is subscribed with the pattern {group.pattern} here and {known.pattern} before")
            if not consume:
                return
            known.group = group
            known.bucket = EventTokenBucket(group.rate_per_second, self._monotonic() * 1000) if group.rate_per_second else None
            self._release(known)
            self._pump(known)
            self._drain_batch(known)
            known.pattern = group.pattern
            known.source = group.source
            known.max_attempts = group.max_attempts
            return
        self._groups[group.name] = _GroupState(
            name=group.name, pattern=group.pattern, source=group.source, max_attempts=group.max_attempts or DEFAULT_EVENT_ATTEMPTS,
            group=group if consume else None,
            bucket=EventTokenBucket(group.rate_per_second, self._monotonic() * 1000) if consume and group.rate_per_second else None,
        )

    async def remove_group(self, name: str) -> None:
        self.remove_group_now(name)

    def remove_group_now(self, name: str) -> None:
        state = self._groups.get(name)
        if state is None:
            return
        state.group = None
        # What waited for a free slot waits for a subscriber now
        state.held.extend(state.waiting)
        state.waiting.clear()
        if len(state.held) > MAX_HELD_EVENTS:
            del state.held[: len(state.held) - MAX_HELD_EVENTS]

    async def set_group_state(self, name: str, state: str) -> dict:
        """Pauses or resumes a group of this copy (contract 28.2); the state is lost with the process."""
        group = self._groups.get(name)
        if group is None:
            return {"durable": False}
        group.paused = state == "paused"
        if not group.paused:
            self._pump(group)
            self._drain_batch(group)
        return {"durable": False}

    async def purge_group(self, name: str) -> int:
        """Drops the group's pending deliveries of this copy: waiting, queued, held and waiting for a retry.  In flight and dead letters stay."""
        state = self._groups.get(name)
        if state is None:
            return 0
        purged = len(state.waiting) + len(state.queue) + len(state.held) + len(state.pending)
        for entry in state.pending:
            if entry.timer:
                entry.timer.cancel()
        state.pending.clear()
        state.waiting.clear()
        state.queue.clear()
        state.held.clear()
        return purged

    async def stats(self) -> CliEventTransportStats:
        groups = [
            CliEventGroupStats(
                group=s.name, pattern=s.pattern, source=s.source, pending=len(s.pending) + len(s.queue) + len(s.waiting) + len(s.held),
                in_flight=s.in_flight, dead=len(s.dead), last_delivered_at=s.last_delivered_at,
                max_attempts=s.max_attempts, state="paused" if s.paused else None, pause_durable=False,
            )
            for s in sorted(self._groups.values(), key=lambda g: g.name)
        ]
        return CliEventTransportStats(name=self.name, durable=self.durable, instances=1, groups=groups)

    async def dead_letters(self, group: str, page: int, size: int) -> tuple:
        state = self._groups.get(group)
        every = sorted(state.dead.values() if state else [], key=lambda d: d.failed_at, reverse=True)
        start = (max(page, 1) - 1) * size
        return every[start:start + size], len(every)

    @staticmethod
    def _chosen(state: _GroupState, ids: Optional[list], limit: Optional[int], before: Optional[str]) -> list:
        chosen = [d for d in state.dead.values() if (ids is None or d.id in ids) and (before is None or d.failed_at < before)]
        return chosen if limit is None else chosen[:limit]

    async def replay(self, group: str, ids: Optional[list] = None, limit: Optional[int] = None, before: Optional[str] = None) -> int:
        state = self._groups.get(group)
        if state is None:
            return 0
        chosen = self._chosen(state, ids, limit, before)
        for letter in chosen:
            del state.dead[letter.id]
            # Delivered again from the first attempt, outside this call
            if state.group is not None and state.group.batch is not None:
                state.queue.append(_Entry(letter.event))
                self._drain_batch(state)
            else:
                self._deliver(state, _Entry(letter.event))
        return len(chosen)

    async def discard(self, group: str, ids: Optional[list] = None, limit: Optional[int] = None, before: Optional[str] = None) -> int:
        state = self._groups.get(group)
        if state is None:
            return 0
        chosen = self._chosen(state, ids, limit, before)
        for letter in chosen:
            del state.dead[letter.id]
        return len(chosen)

    # ---------------------------------------------------------------- deliveries

    def _observe(self, state: _GroupState, outcome: str, event: CliEvent, error: Optional[str] = None) -> None:
        """Tells the bus what happened to a delivery (the event stats, contract 27.1); never waits and never fails a delivery."""
        observe = self._host.observe if self._host else None
        if observe is None:
            return
        try:
            observe(state.name, outcome, event, error)
        except Exception:  # noqa: BLE001
            pass

    def _track(self, task: "asyncio.Task") -> None:
        self._running.add(task)
        task.add_done_callback(self._running.discard)

    async def _with_timeout(self, awaitable: Any) -> None:
        timeout = self._handler_timeout_ms / 1000
        try:
            await asyncio.wait_for(awaitable, timeout)
        except asyncio.TimeoutError:
            raise RuntimeError(f"the handler took more than {timeout:g} seconds") from None

    def _deliver(self, state: _GroupState, entry: _Entry, from_pump: bool = False) -> None:
        """One delivery.  A handler that finishes synchronously is done when this returns (so ``publish`` resolves after it); an asynchronous
        one goes on in a background task, retried if it fails or runs over the limit."""
        group = state.group
        if group is None:
            # Not consumed here: it waits, without a timer, until a subscriber comes (another copy, or this one after a restart, continues)
            self._hold(state, entry)
            return
        # ``parallel`` deliveries of the group at once; the rest wait their turn
        if state.in_flight >= (group.parallel or DEFAULT_EVENT_PARALLEL):
            state.waiting.append(entry)
            self._limit_pending(state, state.waiting)
            return
        # A paused group starts nothing new; the delivery waits for the resume (a held one waits for a subscriber, above)
        if state.paused:
            state.waiting.append(entry)
            self._limit_pending(state, state.waiting)
            return
        # A rate-limited group starts a delivery only with a token, and never ahead of the ones that already wait for one
        if state.bucket is not None and ((not from_pump and state.waiting) or state.bucket.take(1, self._monotonic() * 1000) == 0):
            state.waiting.append(entry)
            self._limit_pending(state, state.waiting)
            self._arm_rate(state)
            return
        state.in_flight += 1

        def succeeded() -> None:
            state.last_delivered_at = _now()
            self._observe(state, "delivered", entry.event)

        def failed(err: BaseException) -> None:
            entry.attempts += 1
            entry.error = (str(err) or err.__class__.__name__)[:MAX_ERROR_CHARS]
            self._observe(state, "failed", entry.event, entry.error)
            if entry.attempts >= state.max_attempts:
                self._bury(state, entry)
            elif not self._stopped:
                self._observe(state, "retried", entry.event)
                self._schedule(state, entry, self._retry_delay(entry.attempts))

        try:
            result = group.handler(entry.event)
        except Exception as err:  # noqa: BLE001 - a failing handler is a failed delivery
            failed(err)
            state.in_flight -= 1
            self._pump(state)
            return
        if not inspect.isawaitable(result):
            succeeded()
            state.in_flight -= 1
            self._pump(state)
            return

        async def run() -> None:
            try:
                await self._with_timeout(result)
                succeeded()
            except asyncio.CancelledError:
                # Cut by a stop: the event is delivered again later (a durable transport keeps it; this one lives in memory)
                raise
            except Exception as err:  # noqa: BLE001
                failed(err)
            finally:
                state.in_flight -= 1
                self._pump(state)

        self._track(asyncio.get_running_loop().create_task(run()))

    def _drain_batch(self, state: _GroupState) -> None:
        """One call of a batch group's handler with what is queued (at most ``max_batch``); one at a time, the next starts when it ends."""
        group = state.group
        if group is None or group.batch is None or state.batch_running or not state.queue or self._stopped or state.paused:
            return
        max_batch, batch_handler = group.batch
        # A rate-limited batch group takes only as many events as it has tokens (a token is one event)
        allowed = state.bucket.take(min(max_batch, len(state.queue)), self._monotonic() * 1000) if state.bucket is not None else max_batch
        if allowed == 0:
            self._arm_rate(state)
            return
        take = state.queue[:allowed]
        del state.queue[:allowed]
        state.batch_running = True
        state.in_flight += len(take)

        def finish() -> None:
            state.batch_running = False
            state.in_flight -= len(take)
            self._drain_batch(state)

        def succeeded() -> None:
            state.last_delivered_at = _now()
            for entry in take:
                self._observe(state, "delivered", entry.event)

        def failed(err: BaseException) -> None:
            # Every event of the call is delivered again by the group's rules, each counting an attempt
            for entry in take:
                entry.attempts += 1
                entry.error = (str(err) or err.__class__.__name__)[:MAX_ERROR_CHARS]
                self._observe(state, "failed", entry.event, entry.error)
                if entry.attempts >= state.max_attempts:
                    self._bury(state, entry)
                elif not self._stopped:
                    self._observe(state, "retried", entry.event)
                    self._schedule_batch_retry(state, entry, self._retry_delay(entry.attempts))

        try:
            result = batch_handler([e.event for e in take])
        except Exception as err:  # noqa: BLE001
            failed(err)
            finish()
            return
        if not inspect.isawaitable(result):
            succeeded()
            finish()
            return

        async def run() -> None:
            try:
                await self._with_timeout(result)
                succeeded()
            except asyncio.CancelledError:
                raise
            except Exception as err:  # noqa: BLE001
                failed(err)
            finally:
                finish()

        self._track(asyncio.get_running_loop().create_task(run()))

    def _bury(self, state: _GroupState, entry: _Entry) -> None:
        """A failed event out of attempts becomes a dead letter; a group keeps at most 1,000, the oldest dropped."""
        state.dead[entry.event.id] = CliEventDeadLetter(
            id=entry.event.id, group=state.name, event=entry.event, attempts=entry.attempts, error=entry.error, failed_at=_now(),
        )
        while len(state.dead) > MAX_DEAD_LETTERS:
            del state.dead[next(iter(state.dead))]
        self._observe(state, "dead", entry.event)
        if self._host:
            self._host.log_error(f"event {entry.event.type} ({entry.event.id}) is a dead letter of {state.name}: {entry.error}")

    def _limit_pending(self, state: _GroupState, queue: list) -> None:
        """A handler slower than the publishers must not grow memory for ever: past the bound the oldest delivery is dead-lettered."""
        while len(queue) > self._max_pending:
            entry = queue.pop(0)
            entry.error = "the group's queue is full: the handler is slower than the events"
            self._bury(state, entry)

    def _pump(self, state: _GroupState) -> None:
        """Starts the waiting deliveries of a plain group while it has room under ``parallel``.  Not re-entered: a handler that ends at once would otherwise
        nest one call per waiting entry (a ``RecursionError`` past a few hundred)."""
        if state.pumping:
            return
        state.pumping = True
        try:
            self._pump_waiting(state)
        finally:
            state.pumping = False

    def _pump_waiting(self, state: _GroupState) -> None:
        limit = (state.group.parallel if state.group else None) or DEFAULT_EVENT_PARALLEL
        while not self._stopped and state.group is not None and state.group.batch is None and not state.paused and state.waiting and state.in_flight < limit:
            # Without a token the entry stays where it is; the timer comes back for it
            if state.bucket is not None and state.bucket.available(self._monotonic() * 1000) < 1:
                self._arm_rate(state)
                break
            self._deliver(state, state.waiting.pop(0), True)

    def _arm_rate(self, state: _GroupState) -> None:
        """Comes back when the bucket has a token again: a plain group's waiting deliveries start, a batch group drains what is queued."""
        if state.bucket is None or state.rate_timer is not None or self._stopped:
            return

        def fire() -> None:
            state.rate_timer = None
            self._pump(state)
            self._drain_batch(state)

        state.rate_timer = asyncio.get_running_loop().call_later(max(1, state.bucket.ms_until_token(self._monotonic() * 1000)) / 1000, fire)

    def _hold(self, state: _GroupState, entry: _Entry) -> None:
        """An event of a group nobody consumes here waits for a subscriber; at most 10,000 wait, the oldest dropped."""
        state.held.append(entry)
        if len(state.held) > MAX_HELD_EVENTS:
            del state.held[: len(state.held) - MAX_HELD_EVENTS]

    def _release(self, state: _GroupState) -> None:
        """A subscriber came back: what waited for it is delivered."""
        held, state.held = state.held, []
        for entry in held:
            if state.group is not None and state.group.batch is not None:
                state.queue.append(entry)
            else:
                self._deliver(state, entry)

    def _schedule_batch_retry(self, state: _GroupState, entry: _Entry, delay_ms: float) -> None:
        state.pending.add(entry)

        def fire() -> None:
            state.pending.discard(entry)
            if self._stopped:
                return
            state.queue.append(entry)
            self._drain_batch(state)

        entry.timer = asyncio.get_running_loop().call_later(delay_ms / 1000, fire)

    def _schedule(self, state: _GroupState, entry: _Entry, delay_ms: float) -> None:
        state.pending.add(entry)

        def fire() -> None:
            state.pending.discard(entry)
            if not self._stopped:
                self._deliver(state, entry)

        entry.timer = asyncio.get_running_loop().call_later(delay_ms / 1000, fire)
