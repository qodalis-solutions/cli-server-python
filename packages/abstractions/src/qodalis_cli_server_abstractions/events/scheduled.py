"""Delayed events (contract 28.1 and 30): the scheduled event, the store contract, and the pure rules shared as vectors with the Node and .NET servers."""

from __future__ import annotations

import calendar
import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Optional, Protocol, runtime_checkable

#: The farthest ahead an event may be delayed.
MAX_EVENT_DELAY_MS = 7 * 24 * 3_600_000
MAX_MEMORY_SCHEDULED = 10_000
MAX_DATABASE_SCHEDULED = 100_000
#: A delayed event's data is at most 16 KB (the immediate limit of 256 KB would let a few callers fill the memory), and one person or token holds at most 500 rows.
MAX_SCHEDULED_DATA_BYTES = 16 * 1024
MAX_SCHEDULED_PER_CALLER = 500
#: The memory store also holds at most this many bytes of event data.
MAX_MEMORY_SCHEDULED_BYTES = 16 * 1024 * 1024
#: A sweep takes pages of this size until one comes back short, and one claim covers at most this many rows (contract 30).
SCHEDULED_PAGE = 20
#: How often a copy looks for due scheduled events, and how long a claim on a row lasts.
SCHEDULED_SWEEP_MS = 5_000
SCHEDULED_CLAIM_MS = 60_000
#: A row is left to the next sweep when less than this is left of its claim.
SCHEDULED_CLAIM_MARGIN_MS = 10_000


@dataclass
class CliScheduledEvent:
    """A delayed event waiting for its time (contract 28.1): not on the transport until it is due."""

    id: str
    type: str
    data: dict
    audience: dict
    source: str
    hops: int
    #: ISO 8601 UTC: the event is released at or after this time.
    not_before: str
    #: ISO 8601 UTC: when the publish was asked for; the released event carries it as ``requestedAt``.
    requested_at: str
    correlation_id: Optional[str] = None
    causation_id: Optional[str] = None
    #: Who asked: the signed-in person or token's user name; unset for code that schedules (a plugin, a flow step), which only the store's caps limit.
    requested_by: Optional[str] = None

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "id": self.id, "type": self.type, "data": self.data, "audience": self.audience, "source": self.source, "hops": self.hops,
            "notBefore": self.not_before, "requestedAt": self.requested_at,
        }
        if self.correlation_id:
            out["correlationId"] = self.correlation_id
        if self.causation_id:
            out["causationId"] = self.causation_id
        if self.requested_by:
            out["requestedBy"] = self.requested_by
        return out


@dataclass(frozen=True)
class CliScheduledLimits:
    """The caps ``add`` enforces in the insert itself, never by counting first (contract 30)."""

    #: The most rows in the store.
    max_rows: int
    #: The most rows one ``requested_by`` holds; applies only to a row that has a ``requested_by``.
    max_owner_rows: int
    #: The most bytes of event data the store holds (memory store only; a database is bounded by its rows).
    max_bytes: Optional[int] = None


@dataclass
class CliScheduledClaim:
    """A row claimed for release; ``complete`` deletes it, ``unclaim`` puts it back (the publish failed)."""

    event: CliScheduledEvent
    token: str


#: What ``add`` answers (contract 30): ``added``, ``exists`` (the same id was stored already), ``full`` or ``owner_full`` (a cap stopped it).
CliScheduledAddResult = str


@runtime_checkable
class ICliScheduledEventStore(Protocol):
    """Where delayed events wait (contract 28.1): memory, or a table of the database transport / of the ``databases`` plugin."""

    #: Rows survive a restart.
    durable: bool
    #: The most rows the store holds (10,000 in memory, 100,000 in a database).
    limit: int

    async def add(self, event: CliScheduledEvent, limits: CliScheduledLimits) -> str:
        """Stores the row if the caps allow it, in one step (a conditional insert, never count-then-insert).  The same id again answers ``exists``."""
    async def count(self) -> int: ...
    async def get(self, id: str) -> Optional[CliScheduledEvent]:  # noqa: A002
        """One waiting row (claimed or not), or ``None``."""
    async def counts_by_type(self) -> dict:
        """Per exact type, for the numbers of contract 27."""
    async def list(self, pattern: Optional[str], skip: int, take: int) -> tuple:
        """``(items, total)``, oldest due first; ``pattern`` is a bus pattern (``*``, ``ns:*``, a type)."""
    async def cancel(self, id: str) -> bool:  # noqa: A002
        """True when the row was waiting (not claimed, not gone)."""
    async def claim_due(self, now: datetime, limit: int, claim_ms: int) -> list:
        """Claims up to ``limit`` rows due at ``now`` (a conditional update); a claim lasts ``claim_ms``, then another copy may take the row."""
    async def complete(self, claim: CliScheduledClaim) -> None: ...
    async def unclaim(self, claim: CliScheduledClaim) -> None: ...


_ISO_WITH_ZONE = re.compile(r"^(\d{4})-(\d{2})-(\d{2})T(\d{2}):(\d{2}):(\d{2})(\.\d{1,9})?(Z|[+-](\d{2}):(\d{2}))$")


def _parse_real_iso_ms(text: str) -> Optional[int]:
    """Epoch milliseconds of a real calendar time in the ISO form with an offset or ``Z``; ``None`` for anything else (``2026-02-30...``, hour 24, offset 24h)."""
    m = _ISO_WITH_ZONE.match(text)
    if not m:
        return None
    year, month, day, hour, minute, second = (int(m.group(i)) for i in range(1, 7))
    if month < 1 or month > 12 or hour > 23 or minute > 59 or second > 59 or year < 1:
        return None
    if m.group(9) is not None and (int(m.group(9)) > 23 or int(m.group(10)) > 59):
        return None
    if day < 1 or day > calendar.monthrange(year, month)[1]:
        return None
    frac_ms = int((m.group(7) or ".0")[1:4].ljust(3, "0"))
    offset = 0
    if m.group(8) != "Z":
        offset = (int(m.group(9)) * 60 + int(m.group(10))) * 60 * (1 if m.group(8)[0] == "+" else -1)
    try:
        base = datetime(year, month, day, hour, minute, second, tzinfo=timezone.utc)
    except ValueError:
        return None
    return int(calendar.timegm(base.utctimetuple())) * 1000 + frac_ms - offset * 1000


def parse_iso_ms(text: Any) -> Optional[int]:
    """Epoch milliseconds of a real calendar ISO time with a zone, else ``None``."""
    return _parse_real_iso_ms(text) if isinstance(text, str) and len(text) <= 40 else None


def scheduled_data_size(data: Any) -> int:
    """The size of an event's data the caps count: the characters of its compact JSON (what the Node server counts)."""
    import json

    return len(json.dumps(data if data is not None else {}, ensure_ascii=False, separators=(",", ":"), default=str))


def iso_from_ms(ms: float) -> str:
    """ISO 8601 UTC with milliseconds from epoch milliseconds."""
    d = datetime(1970, 1, 1, tzinfo=timezone.utc) + timedelta(milliseconds=int(round(ms)))
    return d.strftime("%Y-%m-%dT%H:%M:%S.") + f"{d.microsecond // 1000:03d}Z"


def resolve_event_delay(not_before: Any = None, delay_seconds: Any = None, now_ms: float = 0) -> dict[str, Any]:
    """The time a delayed publish is due (contract 28.1), from ``not_before`` (an ISO 8601 time with a zone) or ``delay_seconds`` (a number, fractions
    allowed), never both.  At most 7 days ahead; a time that is not after ``now_ms`` (and a delay of 0) means "publish at once" and the answer has no
    ``notBefore``.  Answers ``{"ok": True, "notBefore"?}`` or ``{"ok": False, "code": "invalid_event", "message"}``.  Shared as vectors."""

    def bad(message: str) -> dict[str, Any]:
        return {"ok": False, "code": "invalid_event", "message": message}

    has_time = not_before is not None
    has_delay = delay_seconds is not None
    if has_time and has_delay:
        return bad("give notBefore or delaySeconds, not both")
    if has_delay:
        seconds = delay_seconds
        if isinstance(seconds, bool) or not isinstance(seconds, (int, float)) or seconds != seconds or seconds in (float("inf"), float("-inf")) or seconds < 0:
            return bad("delaySeconds is a number of seconds, 0 or more")
        if seconds * 1000 > MAX_EVENT_DELAY_MS:
            return bad("an event can be delayed by at most 7 days")
        due_ms = now_ms + round(seconds * 1000)
    elif has_time:
        text = not_before
        parsed = _parse_real_iso_ms(text) if isinstance(text, str) and len(text) <= 40 else None
        if parsed is None:
            return bad("notBefore is an ISO 8601 time with a time zone, such as 2026-12-26T18:00:00Z")
        due_ms = parsed
        if due_ms - now_ms > MAX_EVENT_DELAY_MS:
            return bad("an event can be delayed by at most 7 days")
    else:
        return {"ok": True}
    return {"ok": True} if due_ms <= now_ms else {"ok": True, "notBefore": iso_from_ms(due_ms)}


def release_scheduled_event(row: CliScheduledEvent, now_iso: str) -> dict[str, Any]:
    """The event a due row becomes (contract 28.1): the same id, ``timestamp`` the release time, ``requestedAt`` the time it was asked for."""
    out: dict[str, Any] = {
        "id": row.id, "type": row.type, "timestamp": now_iso, "requestedAt": row.requested_at, "data": row.data, "audience": row.audience,
        "source": row.source, "hops": row.hops,
    }
    if row.correlation_id:
        out["correlationId"] = row.correlation_id
    if row.causation_id:
        out["causationId"] = row.causation_id
    return out
