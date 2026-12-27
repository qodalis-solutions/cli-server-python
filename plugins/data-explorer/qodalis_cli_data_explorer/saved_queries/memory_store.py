"""Saved queries kept in memory (lost on a restart); the JSON file store extends it."""

from __future__ import annotations

import uuid
from datetime import datetime, timezone
from typing import Optional

from .store import (
    DataExplorerSavedQueryStore,
    SavedQuery,
    SavedQueryFilter,
    SavedQueryInput,
    SavedQueryOwner,
    SavedQueryUpdate,
    compare_key,
    copy_query,
    matches_filter,
)


def now_iso() -> str:
    """The current time as ISO 8601 UTC text with milliseconds (``2026-12-26T10:00:00.000Z``)."""
    now = datetime.now(timezone.utc)
    return now.strftime("%Y-%m-%dT%H:%M:%S.") + f"{now.microsecond // 1000:03d}Z"


class MemorySavedQueryStore(DataExplorerSavedQueryStore):
    """Keeps saved queries in memory (lost on a restart).  The JSON file store extends it: every change calls ``persist``,
    and a change whose ``persist`` fails is undone."""

    kind = "memory"

    def __init__(self) -> None:
        self._items: dict[str, SavedQuery] = {}

    async def persist(self) -> None:
        """Writes the current state somewhere (nothing in memory)."""

    async def list(self, filter: SavedQueryFilter) -> tuple[list[SavedQuery], int]:
        await self.ready()
        everything = sorted((q for q in self._items.values() if matches_filter(q, filter)), key=compare_key)
        skip = (filter.page - 1) * filter.size
        return [copy_query(q) for q in everything[skip : skip + filter.size]], len(everything)

    async def get(self, id: str) -> Optional[SavedQuery]:
        await self.ready()
        found = self._items.get(id)
        return copy_query(found) if found else None

    async def create(self, input: SavedQueryInput, owner: SavedQueryOwner) -> SavedQuery:
        await self.ready()
        now = now_iso()
        record = SavedQuery(
            id=str(uuid.uuid4()),
            name=input.name,
            description=input.description,
            source=input.source,
            language=input.language,
            query=input.query,
            parameters=input.parameters or None,
            shared=input.shared,
            owner_id=owner.id,
            owner_name=owner.name,
            created_at=now,
            updated_at=now,
            version=1,
        )
        self._items[record.id] = record
        try:
            await self.persist()
        except BaseException:
            self._items.pop(record.id, None)
            raise
        return copy_query(record)

    async def update(self, id: str, input: SavedQueryInput, expected_version: int) -> SavedQueryUpdate:
        await self.ready()
        current = self._items.get(id)
        if current is None:
            return SavedQueryUpdate(ok=False, reason="missing")
        if current.version != expected_version:
            return SavedQueryUpdate(ok=False, reason="conflict", current=copy_query(current))
        following = SavedQuery(
            id=current.id,
            name=input.name,
            description=input.description,
            source=input.source,
            language=input.language,
            query=input.query,
            parameters=input.parameters or None,
            shared=input.shared,
            owner_id=current.owner_id,
            owner_name=current.owner_name,
            created_at=current.created_at,
            updated_at=now_iso(),
            version=current.version + 1,
        )
        self._items[id] = following
        try:
            await self.persist()
        except BaseException:
            self._items[id] = current
            raise
        return SavedQueryUpdate(ok=True, query=copy_query(following))

    async def delete(self, id: str) -> bool:
        await self.ready()
        current = self._items.get(id)
        if current is None:
            return False
        del self._items[id]
        try:
            await self.persist()
        except BaseException:
            self._items[id] = current
            raise
        return True

    async def count_by_owner(self, owner_id: str) -> int:
        await self.ready()
        return sum(1 for q in self._items.values() if q.owner_id == owner_id)
