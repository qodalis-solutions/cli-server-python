"""Delayed events in memory (contract 28.1): lost with the process, at most 10,000; for the memory transport only."""

from __future__ import annotations

import time
import uuid
from datetime import datetime
from typing import Callable, Optional

from qodalis_cli_server_abstractions.events import (
    MAX_MEMORY_SCHEDULED,
    CliScheduledClaim,
    CliScheduledEvent,
    CliScheduledLimits,
    cli_event_pattern_matches,
    parse_iso_ms,
    scheduled_data_size,
)


class MemoryScheduledEventStore:
    """``ICliScheduledEventStore`` in memory."""

    durable = False
    limit = MAX_MEMORY_SCHEDULED

    def __init__(self, clock: Optional[Callable[[], float]] = None) -> None:
        #: epoch seconds, like the bus's clock
        self._clock = clock or time.time
        self._rows: dict[str, dict] = {}
        self._bytes = 0

    async def add(self, event: CliScheduledEvent, limits: CliScheduledLimits) -> str:
        # One synchronous step (no await between the checks and the insert), so concurrent callers cannot pass a cap together
        if event.id in self._rows:
            return "exists"
        size = scheduled_data_size(event.data)
        if len(self._rows) >= limits.max_rows or (limits.max_bytes is not None and self._bytes + size > limits.max_bytes):
            return "full"
        if event.requested_by:
            own = sum(1 for r in self._rows.values() if r["event"].requested_by == event.requested_by)
            if own >= limits.max_owner_rows:
                return "owner_full"
        self._rows[event.id] = {"event": event, "bytes": size, "token": None, "lease": 0.0}
        self._bytes += size
        return "added"

    def _drop(self, id: str) -> None:  # noqa: A002
        row = self._rows.pop(id, None)
        if row is not None:
            self._bytes -= row["bytes"]

    async def count(self) -> int:
        return len(self._rows)

    async def get(self, id: str) -> Optional[CliScheduledEvent]:  # noqa: A002
        row = self._rows.get(id)
        return row["event"] if row else None

    async def counts_by_type(self) -> dict:
        out: dict = {}
        for r in self._rows.values():
            out[r["event"].type] = out.get(r["event"].type, 0) + 1
        return out

    async def list(self, pattern: Optional[str], skip: int, take: int) -> tuple:
        every = [r["event"] for r in self._rows.values() if not pattern or cli_event_pattern_matches(r["event"].type, pattern)]
        every.sort(key=lambda e: (e.not_before, e.id))
        return every[skip:skip + take], len(every)

    async def cancel(self, id: str) -> bool:  # noqa: A002
        row = self._rows.get(id)
        if row is None or (row["token"] and row["lease"] > self._clock()):
            return False
        self._drop(id)
        return True

    async def claim_due(self, now: datetime, limit: int, claim_ms: int) -> list:
        now_s = now.timestamp()
        due = [
            r for r in self._rows.values()
            if (parse_iso_ms(r["event"].not_before) or 0) / 1000 <= now_s and not (r["token"] and r["lease"] > now_s)
        ]
        due.sort(key=lambda r: r["event"].not_before)
        claims = []
        for r in due[:limit]:
            r["token"] = str(uuid.uuid4())
            r["lease"] = now_s + claim_ms / 1000
            claims.append(CliScheduledClaim(event=r["event"], token=r["token"]))
        return claims

    async def complete(self, claim: CliScheduledClaim) -> None:
        row = self._rows.get(claim.event.id)
        if row is not None and row["token"] == claim.token:
            self._drop(claim.event.id)

    async def unclaim(self, claim: CliScheduledClaim) -> None:
        row = self._rows.get(claim.event.id)
        if row is not None and row["token"] == claim.token:
            row["token"] = None
            row["lease"] = 0.0
