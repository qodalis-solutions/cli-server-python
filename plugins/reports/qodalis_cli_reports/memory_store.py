from __future__ import annotations

import copy
from typing import Any, Dict, List, Optional, Set, Tuple

from .store import Record, ReportsStore


class MemoryReportsStore(ReportsStore):
    """Keeps everything in memory (lost on a restart)."""

    kind = "memory"

    def __init__(self) -> None:
        self._definitions: Dict[str, Record] = {}
        self._runs: Dict[str, Record] = {}
        self._schedules: Dict[str, Record] = {}
        self._favorites: Dict[str, Set[str]] = {}
        self._workers: Dict[str, Record] = {}
        self._claims: Dict[str, str] = {}

    async def list_definitions(self) -> List[Record]:
        return [copy.deepcopy(d) for d in self._definitions.values()]

    async def get_definition(self, id_: str) -> Optional[Record]:
        d = self._definitions.get(id_)
        return copy.deepcopy(d) if d else None

    async def save_definition(self, definition: Record, expected_version: Optional[int] = None) -> bool:
        current = self._definitions.get(definition["id"])
        if (current is not None) if expected_version is None else (current is None or current["version"] != expected_version):
            return False
        self._definitions[definition["id"]] = copy.deepcopy(definition)
        return True

    async def delete_definition(self, id_: str) -> bool:
        return self._definitions.pop(id_, None) is not None

    async def save_run(self, run: Record) -> None:
        self._runs[run["id"]] = copy.deepcopy(run)

    async def update_run(self, id_: str, files: Optional[List[Record]] = None, data: Any = ...) -> None:
        r = self._runs.get(id_)
        if r is None:
            return
        if files is not None:
            r["files"] = copy.deepcopy(files)
        if data is not ...:
            r["data"] = copy.deepcopy(data)

    async def replace_run(self, run: Record) -> None:
        if run["id"] in self._runs:
            self._runs[run["id"]] = copy.deepcopy(run)

    async def list_work(self, statuses: List[str], limit: int) -> List[Record]:
        found = sorted((r for r in self._runs.values() if r["status"] in statuses), key=lambda r: (r["startedAt"], r["id"]))
        return [copy.deepcopy(r) for r in found[:limit]]

    async def claim_run(self, id_: str, worker: str) -> bool:
        r = self._runs.get(id_)
        if r is None or r["status"] != "queued":
            return False
        r["status"] = "running"
        self._claims[id_] = worker
        return True

    async def save_worker(self, worker: Record) -> None:
        self._workers[worker["id"]] = copy.deepcopy(worker)

    async def delete_worker(self, id_: str) -> None:
        self._workers.pop(id_, None)

    async def list_workers(self) -> List[Record]:
        return [copy.deepcopy(w) for w in self._workers.values()]

    async def get_run(self, id_: str) -> Optional[Record]:
        r = self._runs.get(id_)
        return copy.deepcopy(r) if r else None

    async def list_runs(self, report_id: str, skip: int, take: int) -> Tuple[List[Record], int]:
        all_ = sorted((r for r in self._runs.values() if r["reportId"] == report_id), key=lambda r: r["startedAt"], reverse=True)
        return [copy.deepcopy(r) for r in all_[skip:skip + take]], len(all_)

    async def delete_runs(self, before: Optional[str] = None, report_id: Optional[str] = None) -> List[str]:
        ids = [r["id"] for r in self._runs.values() if (before is not None and r["startedAt"] < before) or (report_id is not None and r["reportId"] == report_id)]
        for i in ids:
            del self._runs[i]
        return ids

    async def list_schedules(self, report_id: Optional[str] = None) -> List[Record]:
        return [copy.deepcopy(s) for s in sorted((s for s in self._schedules.values() if report_id is None or s["reportId"] == report_id), key=lambda s: s["createdAt"])]

    async def get_schedule(self, id_: str) -> Optional[Record]:
        s = self._schedules.get(id_)
        return copy.deepcopy(s) if s else None

    async def save_schedule(self, schedule: Record) -> None:
        self._schedules[schedule["id"]] = copy.deepcopy(schedule)

    async def delete_schedule(self, id_: str) -> bool:
        return self._schedules.pop(id_, None) is not None

    async def list_favorites(self, user_id: str) -> List[str]:
        return list(self._favorites.get(user_id, ()))

    async def set_favorite(self, user_id: str, report_id: str, favorite: bool) -> None:
        s = self._favorites.setdefault(user_id, set())
        (s.add if favorite else s.discard)(report_id)

    async def delete_favorites(self, report_id: str) -> None:
        for s in self._favorites.values():
            s.discard(report_id)
