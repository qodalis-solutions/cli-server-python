"""Saved queries kept in memory and in one JSON file."""

from __future__ import annotations

import asyncio
import json
import os
import time
from typing import Any, Callable, Optional

from .memory_store import MemorySavedQueryStore
from .store import SavedQuery, copy_query


def _is_record(value: Any) -> bool:
    return isinstance(value, dict)


def _record_of(v: Any) -> Optional[SavedQuery]:
    """A record from the file in the current shape, or ``None`` when it is not one (a damaged entry is dropped)."""
    if not _is_record(v):
        return None
    required = ("id", "name", "query", "language", "ownerId")
    if any(not isinstance(v.get(key), str) for key in required):
        return None
    if not isinstance(v.get("createdAt"), str) or not isinstance(v.get("updatedAt"), str):
        return None
    version = v.get("version")
    if isinstance(version, bool) or not isinstance(version, (int, float)):
        return None
    return SavedQuery(
        id=v["id"],
        name=v["name"],
        description=v["description"] if isinstance(v.get("description"), str) else "",
        source=v["source"] if isinstance(v.get("source"), str) else None,
        language=v["language"],
        query=v["query"],
        parameters=v["parameters"] if _is_record(v.get("parameters")) else None,
        shared=v.get("shared") is True,
        owner_id=v["ownerId"],
        owner_name=v["ownerName"] if isinstance(v.get("ownerName"), str) else "",
        created_at=v["createdAt"],
        updated_at=v["updatedAt"],
        version=int(version),
    )


class JsonSavedQueryStore(MemorySavedQueryStore):
    """Keeps saved queries in memory and in one JSON file, rewritten as a whole through a temp file and a rename after
    each change (writes are serialised).  A missing file is an empty store; a corrupt one is renamed to
    ``saved-queries.corrupt-<timestamp>.json`` and the store starts empty.  One server process owns the file."""

    kind = "json"

    def __init__(self, file: str, warn: Optional[Callable[[str], None]] = None) -> None:
        super().__init__()
        self._file = file
        self._lock: asyncio.Lock | None = None
        self._load(warn)

    def _load(self, warn: Optional[Callable[[str], None]]) -> None:
        if not os.path.exists(self._file):
            return
        try:
            with open(self._file, "r", encoding="utf-8") as handle:
                parsed = json.load(handle)
            entries = parsed.get("items") if isinstance(parsed, dict) else None
            if not isinstance(entries, list):
                raise ValueError("no items list")
            for entry in entries:
                record = _record_of(entry)
                if record is not None:
                    self._items[record.id] = record
        except Exception as err:  # noqa: BLE001 - a damaged file is moved aside
            self._items.clear()
            moved = os.path.join(os.path.dirname(self._file) or ".", f"saved-queries.corrupt-{int(time.time() * 1000)}.json")
            try:
                os.replace(self._file, moved)
                if warn:
                    warn(f"saved queries: {self._file} is not readable ({err}); moved to {moved}, starting empty")
            except OSError as move_err:
                if warn:
                    warn(f"saved queries: {self._file} is not readable and could not be moved aside ({move_err}); starting empty")

    def _write_file(self, text: str) -> None:
        os.makedirs(os.path.dirname(self._file) or ".", exist_ok=True)
        temp = f"{self._file}.{os.getpid()}.tmp"
        fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
        os.replace(temp, self._file)

    async def persist(self) -> None:
        if self._lock is None:
            self._lock = asyncio.Lock()
        async with self._lock:
            content = {"format": 1, "items": [copy_query(q).to_wire() for q in self._items.values()]}
            await asyncio.to_thread(self._write_file, json.dumps(content, indent=2, ensure_ascii=False))
