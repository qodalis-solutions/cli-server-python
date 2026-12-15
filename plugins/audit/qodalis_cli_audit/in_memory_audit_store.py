"""In-memory implementation of :class:`IAuditStore`.

Keeps the latest 1000 entries; failed sign-ins (``login_failed``) are capped
separately (the latest 200) so a flood of them cannot evict the rest.
"""

from __future__ import annotations

import itertools
from collections import deque

from qodalis_cli_server_abstractions.audit import AuditEntry, AuditQueryOptions, IAuditStore

MAX_ENTRIES = 1000
MAX_FAILED_LOGIN_ENTRIES = 200
#: The event of a failed sign-in (users plugin), kept apart from the rest.
FAILED_LOGIN_EVENT = "login_failed"


class InMemoryAuditStore(IAuditStore):
    def __init__(
        self,
        max_entries: int = MAX_ENTRIES,
        max_failed_login_entries: int = MAX_FAILED_LOGIN_ENTRIES,
    ) -> None:
        self.max_entries = max_entries if max_entries > 0 else MAX_ENTRIES
        self.max_failed_login_entries = (
            max_failed_login_entries if max_failed_login_entries > 0 else MAX_FAILED_LOGIN_ENTRIES
        )
        self._seq = itertools.count()
        self._entries: deque[tuple[int, AuditEntry]] = deque(maxlen=self.max_entries)
        self._failed: deque[tuple[int, AuditEntry]] = deque(maxlen=self.max_failed_login_entries)

    async def log(self, entry: AuditEntry) -> None:
        target = self._failed if entry.event == FAILED_LOGIN_EVENT else self._entries
        target.append((next(self._seq), entry))

    def _filtered(self, options: AuditQueryOptions | None) -> list[AuditEntry]:
        # Newest recorded first.
        merged = sorted([*self._entries, *self._failed], key=lambda item: item[0], reverse=True)
        result = [entry for _, entry in merged]
        if options:
            if options.event:
                event = options.event.lower()
                result = [e for e in result if e.event.lower() == event]
            if options.username:
                username = options.username.lower()
                result = [e for e in result if e.username.lower() == username]
            if options.actor:
                actor = options.actor.lower()
                result = [e for e in result if (e.actor or "").lower() == actor]
            start = getattr(options, "from_", None)
            if start is not None:
                result = [e for e in result if e.timestamp >= start]
            end = getattr(options, "to", None)
            if end is not None:
                result = [e for e in result if e.timestamp < end]
            needle = (getattr(options, "q", None) or "").strip().lower()
            if needle:
                result = [
                    e for e in result
                    if any(needle in (text or "").lower() for text in (e.event, e.username, e.actor, e.details, e.target))
                ]
        return result

    async def get_entries(self, options: AuditQueryOptions | None = None) -> list[AuditEntry]:
        result = self._filtered(options)
        if options:
            if options.offset is not None and options.offset > 0:
                result = result[options.offset:]
            if options.limit is not None and options.limit >= 0:
                result = result[: options.limit]
        return result

    async def stats(self, options: AuditQueryOptions | None, edges: list[int]) -> dict | None:
        total, by_event, by_actor = 0, {}, {}
        counts = [0] * (len(edges) - 1)
        bucket_events: list[dict] = [{} for _ in counts]
        oldest = newest = None
        for e in self._filtered(options):
            total += 1
            oldest = e.timestamp if oldest is None or e.timestamp < oldest else oldest
            newest = e.timestamp if newest is None or e.timestamp > newest else newest
            by_event[e.event] = by_event.get(e.event, 0) + 1
            if e.actor:
                by_actor[e.actor] = by_actor.get(e.actor, 0) + 1
            for i in range(len(counts)):
                if edges[i] <= e.timestamp < edges[i + 1]:
                    counts[i] += 1
                    bucket_events[i][e.event] = bucket_events[i].get(e.event, 0) + 1
                    break
        return {"total": total, "counts": counts, "byEvent": by_event, "byActor": by_actor,
                "bucketEvents": bucket_events, "oldest": oldest, "newest": newest}

    async def count(self, options: AuditQueryOptions | None = None) -> int | None:
        return len(self._filtered(options))

    async def prune(self, before: int) -> int:
        removed = 0
        for entries in (self._entries, self._failed):
            kept = [item for item in entries if item[1].timestamp >= before]
            removed += len(entries) - len(kept)
            entries.clear()
            entries.extend(kept)
        return removed

    async def clear(self) -> None:
        self._entries.clear()
        self._failed.clear()
