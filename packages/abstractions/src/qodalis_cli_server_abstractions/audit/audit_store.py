"""The audit log's store contract."""

from __future__ import annotations

from abc import ABC, abstractmethod

from .audit_entry import AuditEntry, AuditQueryOptions


class IAuditStore(ABC):
    """Persistence of the audit log.  The audit plugin
    (``qodalis-cli-server-plugin-audit``) keeps it in memory by default; a
    host keeps it elsewhere by implementing this and setting it on the plugin
    (or on the users plugin, which does the same)."""

    @abstractmethod
    async def log(self, entry: AuditEntry) -> None:
        """Records an entry."""

    @abstractmethod
    async def get_entries(self, options: AuditQueryOptions | None = None) -> list[AuditEntry]:
        """Entries newest first, filtered and paged by ``options``."""

    async def count(self, options: AuditQueryOptions | None = None) -> int | None:
        """How many entries match the filters of ``options`` (ignoring ``limit`` and ``offset``), for a paged answer; ``None``
        when the store cannot count (the plugin then reads in chunks).  A store that counts also honours ``options.q``."""
        return None

    async def stats(self, options: AuditQueryOptions | None, edges: list[int]) -> dict | None:
        """Counts over every entry matching ``options`` (its ``from_``/``to``/``q`` and the other filters; ``limit`` and ``offset``
        ignored): ``{"total": n, "counts": [...], "byEvent": {event: n}, "byActor": {actor: n}}`` (entries without an actor are not in ``byActor``), ``"bucketEvents": [{event: n}, ...]`` (one per bucket) and ``"oldest"`` /
        ``"newest"`` (the timestamps of the first and last matching entry, ``None`` when none), where ``counts[i]`` is the number of entries recorded in
        ``[edges[i], edges[i + 1])``.  ``None`` when the store cannot count (the plugin then reads in chunks)."""
        return None

    @abstractmethod
    async def clear(self) -> None:
        """Deletes every entry."""

    async def prune(self, before: int) -> int:
        """Deletes the entries recorded before ``before`` (Unix time in ms);
        returns how many.  Run it on a schedule to keep the log bounded.  The
        default keeps everything and returns 0."""
        return 0
