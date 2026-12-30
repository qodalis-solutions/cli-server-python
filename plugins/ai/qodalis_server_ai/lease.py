"""Who owns a running conversation (spec section 4.3, "Rules"): the copy of the server that started a turn holds the conversation with an ``ownerId`` and
a ``leaseUntil`` it renews while the turn runs.  Any copy takes over a ``running`` or ``restarting`` conversation whose lease ran out, at start and once
a minute.  Every write the lease makes carries ``expect.ownerId``, so a copy that lost the conversation can never write over the one that has it now."""

from __future__ import annotations

import asyncio
import uuid
from datetime import datetime, timedelta
from typing import Any, Awaitable, Callable, Optional, Protocol

from .ai_events import AI_DECIDED_EVENT, AI_EVENTS, AI_STOP_EVENT
from .budget import iso
from .store import AiStore

__all__ = ["AI_DECIDED_EVENT", "AI_EVENTS", "AI_STOP_EVENT", "AiLease", "AiLeaseHandlers", "EVENTS_KEPT_MS", "LEASE_MS", "RENEW_MS", "SCAN_MS"]

#: The lease lasts a minute, is renewed every 15 seconds, and the conversations whose lease ran out are looked at once a minute.
LEASE_MS = 60_000
RENEW_MS = 15_000
SCAN_MS = 60_000
#: Events of a conversation whose turn is over are kept a day.
EVENTS_KEPT_MS = 24 * 3_600_000


class AiLeaseHandlers(Protocol):
    """What the runner does with the conversations the lease gives it."""

    def running(self) -> list[str]: ...  # the conversations this copy runs a turn of

    def lost(self, conversation_id: str) -> None: ...  # the lease of a turn this copy runs now belongs to another copy: the turn stops without writing

    async def interrupted(self, conversation: dict[str, Any]) -> None: ...  # a turn a crash left running: end it as interrupted

    async def restarted(self, conversation: dict[str, Any]) -> None: ...  # a turn a graceful shutdown left restarting: go on with it or end it

    async def halt(self) -> None: ...  # graceful shutdown


class AiLease:
    def __init__(self, *, store: AiStore, now: Callable[[], datetime], owner_id: Optional[str] = None, retention_days: Optional[Callable[[], int]] = None,
                 logger: Any = None) -> None:
        self.owner_id = owner_id or str(uuid.uuid4())
        self._store = store
        self._now = now
        self._retention_days = retention_days
        self._logger = logger
        self._held: dict[str, asyncio.Task[None]] = {}
        self._handlers: Optional[AiLeaseHandlers] = None
        self._scan_task: Optional[asyncio.Task[None]] = None
        self._scanning: Optional[asyncio.Task[None]] = None
        self._shutting_down = False

    @property
    def closing(self) -> bool:
        """True once a graceful shutdown began: nothing takes a conversation over and no run starts."""
        return self._shutting_down

    def bind(self, handlers: AiLeaseHandlers) -> None:
        self._handlers = handlers

    def fields(self) -> dict[str, str]:
        """The owner and the end of the lease a conversation gets when this copy starts a turn on it."""
        return {"ownerId": self.owner_id, "leaseUntil": iso(self._now() + timedelta(milliseconds=LEASE_MS))}

    def expect(self) -> dict[str, Any]:
        """What a write must find: the conversation is this copy's."""
        return {"ownerId": self.owner_id}

    def expired(self) -> dict[str, Any]:
        """The fields of a conversation this copy lets go of while its lease is already over (``restarting``: the next copy takes it at once)."""
        return {"ownerId": None, "leaseUntil": iso(self._now() - timedelta(milliseconds=1))}

    def hold(self, conversation_id: str) -> Callable[[], None]:
        """Renews the lease of a conversation every ``RENEW_MS`` until the returned function is called.  Holding it again replaces the earlier hold."""
        previous = self._held.get(conversation_id)
        if previous is not None:
            previous.cancel()

        async def loop() -> None:
            while True:
                await asyncio.sleep(RENEW_MS / 1000)
                await self._renew(conversation_id)

        task = asyncio.ensure_future(loop())
        self._held[conversation_id] = task

        def release() -> None:
            if self._held.get(conversation_id) is not task:
                return
            task.cancel()
            del self._held[conversation_id]

        return release

    async def renew_all(self) -> None:
        """Renews the lease of every held conversation now (what the timers do; the tests call it)."""
        await asyncio.gather(*(self._renew(i) for i in list(self._held)))

    async def _renew(self, conversation_id: str) -> None:
        try:
            kept = await self._store.conversations.update(conversation_id, {"leaseUntil": self.fields()["leaseUntil"]}, {"ownerId": self.owner_id})
            # Not ours any more (a copy took it over while this one was stalled): the turn must stop without writing
            if not kept and self._handlers is not None:
                self._handlers.lost(conversation_id)
        except Exception as error:  # noqa: BLE001
            self._error(f"ai: the lease of conversation {conversation_id} could not be renewed: {error}")

    def _error(self, message: str) -> None:
        if self._logger is not None:
            self._logger.error(message)

    async def take_over(self) -> None:
        """Takes over the ``running`` and ``restarting`` conversations whose lease ran out and are not this copy's."""
        handlers = self._handlers
        if handlers is None or self._shutting_down:
            return
        candidates = await self._store.conversations.take_over_candidates(iso(self._now()))
        for c in candidates:
            if self._shutting_down:
                return
            if c["id"] in handlers.running():
                continue
            mine = self.fields()
            # Only one copy wins: the write finds the conversation as it was read
            if not await self._store.conversations.update(c["id"], mine, {"status": c["status"], "ownerId": c.get("ownerId")}):
                continue
            release = self.hold(c["id"])
            try:
                taken = {**c, **mine}
                await (handlers.restarted(taken) if c["status"] == "restarting" else handlers.interrupted(taken))
            except Exception as error:  # noqa: BLE001
                self._error(f"ai: taking over conversation {c['id']} failed: {error}")
            finally:
                release()

    async def maintain(self) -> None:
        """What the minute timer does: takes over, deletes the conversations past their retention (never a running one) and the events of finished turns
        older than a day."""
        await self.take_over()
        now = self._now()
        days = self._retention_days() if self._retention_days else 0
        if days > 0:
            await self._store.conversations.delete_older_than(iso(now - timedelta(days=days)))
        await self._store.events.prune(iso(now - timedelta(milliseconds=EVENTS_KEPT_MS)))

    def start(self) -> None:
        """Looks at once, then every ``SCAN_MS``.  The timer never keeps the process alive."""
        if self._scan_task is not None:
            return

        async def scan() -> None:
            try:
                await self.maintain()
            except Exception as error:  # noqa: BLE001
                self._error(f"ai: the scan of the conversations failed: {error}")
            finally:
                self._scanning = None

        def begin() -> Optional[asyncio.Task[None]]:
            if self._scanning is None:
                self._scanning = asyncio.ensure_future(scan())
            return self._scanning

        async def loop() -> None:
            begin()
            while True:
                await asyncio.sleep(SCAN_MS / 1000)
                begin()

        self._scan_task = asyncio.ensure_future(loop())

    async def shutdown(self) -> None:
        """Graceful shutdown: the turns this copy owns become ``restarting`` for the copy that takes them over, then nothing of the lease runs."""
        # First of all: no scan takes a conversation (this copy's own restarting ones included) and no request starts a run
        self._shutting_down = True
        if self._scan_task is not None:
            self._scan_task.cancel()
            self._scan_task = None
        if self._handlers is not None:
            await self._handlers.halt()
        if self._scanning is not None:
            await asyncio.wait({self._scanning})
        self.dispose()

    def dispose(self) -> None:
        """Stops every timer without touching a conversation."""
        if self._scan_task is not None:
            self._scan_task.cancel()
            self._scan_task = None
        for task in self._held.values():
            task.cancel()
        self._held.clear()
