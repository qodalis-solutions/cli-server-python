"""The reports plugin's storage: in memory (default) or a database's tables (``QcliReport*``, contract section 9). Records are
the wire's dicts: definitions, stored runs (:func:`~.records.to_stored_run`) and schedules."""

from __future__ import annotations

from abc import ABC, abstractmethod
from typing import Any, Dict, List, Optional, Tuple

Record = Dict[str, Any]


class ReportsStore(ABC):
    kind: str = "memory"

    async def ready(self) -> None:
        """Returns once the store is usable (the tables exist)."""

    async def shared_setting(self, key: str, candidate: str) -> Optional[str]:
        """The value kept under ``key`` shared by every process on this store: inserts ``candidate`` when there is none (atomic, so
        processes starting together agree) and returns the stored value. None: this store is not shared (memory)."""
        return None

    # UI report definitions
    @abstractmethod
    async def list_definitions(self) -> List[Record]: ...

    @abstractmethod
    async def get_definition(self, id_: str) -> Optional[Record]: ...

    @abstractmethod
    async def save_definition(self, definition: Record, expected_version: Optional[int] = None) -> bool:
        """Inserts (``expected_version`` None) or updates when the stored version is ``expected_version``; False when it is
        not (stale) or the id exists on insert."""

    @abstractmethod
    async def delete_definition(self, id_: str) -> bool: ...

    # Runs
    @abstractmethod
    async def save_run(self, run: Record) -> None: ...

    @abstractmethod
    async def update_run(self, id_: str, files: Optional[List[Record]] = None, data: Any = ...) -> None:
        """Replaces the files list of a stored run (and its rows when ``data`` is given)."""

    @abstractmethod
    async def get_run(self, id_: str) -> Optional[Record]: ...

    @abstractmethod
    async def list_runs(self, report_id: str, skip: int, take: int) -> Tuple[List[Record], int]:
        """A report's runs, newest first, and the total."""

    @abstractmethod
    async def delete_runs(self, before: Optional[str] = None, report_id: Optional[str] = None) -> List[str]:
        """Deletes the runs started before ``before`` (or all of a report's); returns their ids (for their files)."""

    @abstractmethod
    async def replace_run(self, run: Record) -> None:
        """Overwrites a stored run (a run handed to a worker finishing: status, summary, rows, files); nothing when it is gone."""

    @abstractmethod
    async def list_work(self, statuses: List[str], limit: int) -> List[Record]:
        """The runs handed to workers in these statuses (``queued``, ``running``), oldest first."""

    @abstractmethod
    async def claim_run(self, id_: str, worker: str) -> bool:
        """Takes a ``queued`` run for ``worker``; True when this call took it (atomic: two workers never both win)."""

    # Workers (the heartbeat of the processes that run the background work)
    @abstractmethod
    async def save_worker(self, worker: Record) -> None: ...

    @abstractmethod
    async def delete_worker(self, id_: str) -> None: ...

    @abstractmethod
    async def list_workers(self) -> List[Record]: ...

    # Schedules
    @abstractmethod
    async def list_schedules(self, report_id: Optional[str] = None) -> List[Record]: ...

    @abstractmethod
    async def get_schedule(self, id_: str) -> Optional[Record]: ...

    @abstractmethod
    async def save_schedule(self, schedule: Record) -> None: ...

    @abstractmethod
    async def delete_schedule(self, id_: str) -> bool: ...

    # Favorites
    @abstractmethod
    async def list_favorites(self, user_id: str) -> List[str]: ...

    @abstractmethod
    async def set_favorite(self, user_id: str, report_id: str, favorite: bool) -> None: ...

    @abstractmethod
    async def delete_favorites(self, report_id: str) -> None: ...
