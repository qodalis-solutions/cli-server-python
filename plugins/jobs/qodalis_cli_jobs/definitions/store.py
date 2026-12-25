"""Where the definitions of runtime jobs are kept: in memory, in a JSON file (``<dataDir>/jobs/definitions.json``) or in a database (``sql_store.py``).
Run history is the scheduler's, not the store's.  A record is ``{name, definition, revision, version, createdAt, createdBy, updatedAt, updatedBy}``,
a version ``{name, version, definition, savedAt, savedBy, note}``."""

from __future__ import annotations

import asyncio
import copy
import json
import os
from typing import Any, Optional

Record = dict[str, Any]

__all__ = ["JsonJobDefinitionStore", "MemoryJobDefinitionStore", "Record"]


class MemoryJobDefinitionStore:
    """Definitions in memory (the default without a data directory; lost on a restart).  Every method is async, as a database's are."""

    kind = "memory"

    def __init__(self) -> None:
        self.records: dict[str, Record] = {}
        self.versions: dict[str, list[Record]] = {}

    async def ready(self) -> None:
        return None

    async def close(self) -> None:
        return None

    async def _changed(self) -> None:
        """Called after each change (the JSON store writes its file)."""

    async def list(self) -> list[Record]:
        return [copy.deepcopy(self.records[n]) for n in sorted(self.records)]

    async def get(self, name: str) -> Optional[Record]:
        found = self.records.get(name)
        return copy.deepcopy(found) if found else None

    async def insert(self, record: Record, version: Record) -> bool:
        """False when the name exists.  Inserts the first version too."""
        if record["name"] in self.records:
            return False
        self.records[record["name"]] = copy.deepcopy(record)
        self.versions[record["name"]] = [copy.deepcopy(version)]
        await self._changed()
        return True

    async def update(self, record: Record, expected_revision: int, version: Record) -> bool:
        """Replaces the record when its revision is ``expected_revision`` (the new one is ``record["revision"]``) and adds the version."""
        current = self.records.get(record["name"])
        if current is None or current["revision"] != expected_revision:
            return False
        self.records[record["name"]] = {**copy.deepcopy(record), "createdAt": current["createdAt"], "createdBy": current["createdBy"]}
        self.versions.setdefault(record["name"], []).append(copy.deepcopy(version))
        await self._changed()
        return True

    async def remove(self, name: str) -> None:
        """Deletes the definition and its versions."""
        self.records.pop(name, None)
        self.versions.pop(name, None)
        await self._changed()

    async def list_versions(self, name: str, skip: int = 0, size: int = 20) -> dict[str, Any]:
        """Newest first: ``{items, total}`` (items without the definition)."""
        rows = sorted(self.versions.get(name, []), key=lambda v: -v["version"])
        return {"items": [{k: v for k, v in row.items() if k != "definition"} for row in rows[skip:skip + size]], "total": len(rows)}

    async def get_version(self, name: str, version: int) -> Optional[Record]:
        found = next((v for v in self.versions.get(name, []) if v["version"] == version), None)
        return copy.deepcopy(found) if found else None


class JsonJobDefinitionStore(MemoryJobDefinitionStore):
    """Definitions in a JSON file: loaded once, written after every change through a temp file and a rename (the file is never half written).
    Revisions are checked in memory, so one server instance owns the file."""

    kind = "json"

    def __init__(self, data_dir: str) -> None:
        super().__init__()
        self.file = os.path.join(data_dir, "jobs", "definitions.json")
        self._loaded = False
        self._write_lock: Optional[asyncio.Lock] = None

    async def ready(self) -> None:
        if self._loaded:
            return
        await asyncio.to_thread(self._load)
        self._loaded = True

    def _load(self) -> None:
        try:
            with open(self.file, "r", encoding="utf-8") as f:
                text = f.read()
        except FileNotFoundError:
            return
        try:
            parsed = json.loads(text)
        except ValueError as err:
            raise RuntimeError(f"{self.file} is not valid JSON: {err}") from None
        for record in parsed.get("definitions") or []:
            self.records[record["name"]] = record
        for version in parsed.get("versions") or []:
            self.versions.setdefault(version["name"], []).append(version)

    async def _changed(self) -> None:
        body = json.dumps({"definitions": list(self.records.values()), "versions": [v for vs in self.versions.values() for v in vs]}, indent=2, ensure_ascii=False)
        if self._write_lock is None:
            self._write_lock = asyncio.Lock()

        def write() -> None:
            os.makedirs(os.path.dirname(self.file), exist_ok=True)
            temp = f"{self.file}.{os.getpid()}.tmp"
            with open(temp, "w", encoding="utf-8") as f:
                f.write(body)
            os.replace(temp, self.file)

        async with self._write_lock:
            await asyncio.to_thread(write)
