"""Where projects, tasks and their people live: :class:`TasksStore` (an ABC) with a memory and a SQL implementation that pass one test suite.
The service decides, the store writes (every write that touches several rows is one transaction in the SQL store).  Records (see ``model``)
and everything below are plain dicts with the camelCase keys of the Node interfaces; times are ISO 8601 UTC text
(``2026-12-24T10:00:00.000Z``, fixed width, so they sort and compare as text):

* access scope: ``{"all": True}`` (every project: ``tasks:admin``, the system) or ``{"userId", "groups"}`` (those a user can see);
* page: ``{"items", "total"}``; a write guarded by a version (``Updated``): ``{"ok": True, "value"}``, ``{"ok": False, "reason": "not_found"}`` or
  ``{"ok": False, "reason": "conflict", "current"}``;
* project list query: ``scope, archived ('true'|'false'|'all'), q?, paging``; project row: a project plus ``taskCount, openCount``;
* task query: ``scope, projectId?, statusId?, statusName?, category? (todo|active|done|open), assigneeId?, reporterId?, labelId?, labelName?,
  priority?, due? (overdue|today|week|none), dueFrom?, dueTo?, parentId? (an id or 'none'), q?, qRef? {key, number}, sort {field, desc}, paging,
  startOfToday, endOfToday, endOfWeek`` (the three boundaries are stored days, ``YYYY-MM-DDT00:00:00.000Z``);
* task row: a task without ``description`` plus ``subtaskCount, parentNumber``; board column: ``{statusId, total, items}``;
* task change (``update_task``): ``expectedVersion?, set {title, description, statusId, priority, parentId, dueAt, startAt, rank, completedAt}
  (any subset), assignees?, labels?, activity, watchers, mentions, renumberColumn?, place? {statusId, before?, after?}, projectId? (the task's project, so
  the status row can be locked before any plain read), now``;
* new task (``create_task``): a task record without ``number, version, deletedAt, updatedAt, rank`` plus an optional ``rank``, ``activity,
  watchers, mentions``;
* my work query: ``userId, scope, limit, dueBefore``; my work row: ``{kind, task (a task row), at}``; counts: ``{assigned, due, mentioned, watching}``;
* moved task (``delete_status``): ``{id, number, version}``; completed effect: ``'set' | 'clear' | 'keep'`` (``update_status`` also ``'bump'``: a category change
  that is not into or out of done, which only bumps the versions).

``kind`` of a store is ``'memory'`` or ``'sql'``."""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass
from typing import Any, Callable, Optional

__all__ = [
    "KeyTakenError",
    "MY_WORK_KINDS",
    "PageRequest",
    "Record",
    "StatusGoneError",
    "TASK_SORT_FIELDS",
    "TasksStore",
    "compare_task_rows",
]

Record = dict[str, Any]

TASK_SORT_FIELDS = ("created", "updated", "due", "priority", "title", "number")
MY_WORK_KINDS = ("assigned", "due", "mentioned", "watching")


@dataclass
class PageRequest:
    page: int = 1
    size: int = 20
    skip: int = 0

    @staticmethod
    def of(page: int = 1, size: int = 20) -> "PageRequest":
        return PageRequest(page, size, (page - 1) * size)


class KeyTakenError(Exception):
    """A project key is in use."""

    def __init__(self, key: str) -> None:
        super().__init__(f"the project key {key} is taken")
        self.key = key


class StatusGoneError(Exception):
    """A task was written into a status that does not exist (any more) in its project: the write is refused and rolled back."""

    def __init__(self, status_id: str) -> None:
        super().__init__(f"the status {status_id} does not exist")
        self.status_id = status_id


class TasksStore(ABC):
    kind: str = "memory"

    @abstractmethod
    async def ready(self) -> None: ...

    @abstractmethod
    async def close(self) -> None: ...

    # ---- projects
    @abstractmethod
    async def create_project(self, project: Record, statuses: list[Record], members: list[Record]) -> None:
        """Inserts a project with its first statuses and members; raises :class:`KeyTakenError` for a key in use."""

    @abstractmethod
    async def get_project(self, by: Record) -> Optional[Record]:
        """``by`` is ``{"id": ...}`` or ``{"key": ...}``."""

    @abstractmethod
    async def get_projects(self, ids: list[str]) -> list[Record]: ...

    @abstractmethod
    async def list_projects(self, query: Record) -> Record: ...

    @abstractmethod
    async def update_project(self, id: str, expected_version: Optional[int], patch: Record, now: str) -> Record:
        """``patch``: any of ``name, description, private, archivedAt``.  Returns an ``Updated``."""

    @abstractmethod
    async def delete_project(self, id: str) -> None:
        """Deletes the project and everything in it."""

    @abstractmethod
    async def get_members(self, project_id: str) -> list[Record]: ...

    @abstractmethod
    async def get_members_of(self, project_ids: list[str]) -> list[Record]: ...

    @abstractmethod
    async def replace_members(self, project_id: str, members: list[Record], now: str) -> None: ...

    @abstractmethod
    async def remove_members_of(self, kind: str, subject_id: str) -> list[str]:
        """Removes a subject (a deleted flow) from the members of every project; answers the ids of the projects that had it."""

    @abstractmethod
    async def flow_member_ids(self) -> list[str]:
        """The ids of every flow that is a member of some project (each once, sorted)."""

    @abstractmethod
    async def memberships_of(self, kind: str, subject_id: str) -> list[Record]:
        """Every membership of a subject (the projects a flow is a member of, and its role there)."""

    # ---- workflow
    @abstractmethod
    async def list_statuses(self, project_id: str) -> list[Record]: ...

    @abstractmethod
    async def get_statuses(self, ids: list[str]) -> list[Record]: ...

    @abstractmethod
    async def insert_status(self, status: Record, now: str) -> None: ...

    @abstractmethod
    async def update_status(self, status: Record, completed: str, now: str) -> None:
        """Saves the name, category and color; ``completed`` says what the change does to the ``completedAt`` of its tasks (``set`` or ``clear``) or
        that the category changed without it (``bump``); in all three their versions go up by one."""

    @abstractmethod
    async def reorder_statuses(self, project_id: str, ids: list[str], now: str) -> None: ...

    @abstractmethod
    async def delete_status(self, project_id: str, id: str, move_to: str, completed: str, now: str) -> list[Record]:
        """Moves the tasks to ``move_to`` (after its last task, in their order, with ``completedAt`` as ``completed`` says) and deletes the
        status.  Every task moved gets a new version.  Returns the tasks moved that are not deleted (``{id, number, version}``)."""

    # ---- labels
    @abstractmethod
    async def list_labels(self, project_id: str) -> list[Record]: ...

    @abstractmethod
    async def get_labels(self, ids: list[str]) -> list[Record]: ...

    @abstractmethod
    async def insert_label(self, label: Record, now: str) -> None: ...

    @abstractmethod
    async def update_label(self, label: Record, now: str) -> None: ...

    @abstractmethod
    async def delete_label(self, project_id: str, id: str) -> None: ...

    # ---- tasks
    @abstractmethod
    async def create_task(self, task: Record, now: str, once: bool = False) -> Record:
        """Inserts a task with the next number of its project, taken in the same transaction (a failed insert takes none), with its activity,
        watchers and mentions.  Raises :class:`StatusGoneError` when its status does not exist in the project at that moment.  With ``once`` (a step's own ``tasks.create``, key ``<runId>:<nodeId>:<visit>``; a command or tool of a step is never looked up), when the task is made by a
        flow (``source`` ``flows``) and has a ``sourceRef``, and the project already has a live task with the same source and reference, nothing is
        written and that task comes back with ``"existed": True``."""

    @abstractmethod
    async def count_flow_tasks(self, by: Record) -> int:
        """How many tasks flows made: of one run (``{"runId"}``: ``sourceRef`` is the id or starts with ``<runId>:``, so a run id that begins another's does not count its tasks; ``{"sourceRef"}`` is one exact key, ``<runId>:<nodeId>:<visit>``), or by one flow actor since a time (``{"reporterId", "since"}``).  Deleted
        tasks count: a limit is about what a flow did, not what is left."""

    @abstractmethod
    async def get_task(self, by: Record) -> Optional[Record]:
        """``by`` is ``{"id": ...}`` or ``{"projectId": ..., "number": ...}``; a deleted task is not found."""

    @abstractmethod
    async def list_tasks(self, query: Record) -> Record: ...

    @abstractmethod
    async def board(self, project_id: str, per_status: int) -> list[Record]:
        """The first ``per_status`` tasks of every status of the project, by rank, with each status's total."""

    @abstractmethod
    async def board_page(self, project_id: str, status_id: str, paging: PageRequest) -> Record: ...

    @abstractmethod
    async def update_task(self, id: str, change: Record) -> Record:
        """Writes the change under the task's row lock.  Raises :class:`StatusGoneError` when ``set.statusId`` is not a status of the task's
        project at that moment (checked inside the transaction, with the status row locked).  Returns an ``Updated``."""

    @abstractmethod
    async def count_subtasks(self, task_id: str) -> int: ...

    @abstractmethod
    async def soft_delete_task(self, id: str, expected_version: Optional[int], activity: Record, now: str) -> Record:
        """Soft-deletes the task and its subtasks (``deletedAt``), with the activity row; guarded by the version when given.  An ``Updated``."""

    @abstractmethod
    async def purge_deleted(self, before: str) -> int:
        """Removes for good the tasks deleted before ``before``, with their comments, activity, watchers, mentions and links.  Returns the tasks removed."""

    # ---- the place of a task in a column
    @abstractmethod
    async def column_window(self, status_id: str, exclude_id: Optional[str], before: Optional[str], after: Optional[str]) -> Record:
        """What a move needs to know of the target status (without the moving task): ``{last, before?, after?}`` (see ``model.plan_move``)."""

    @abstractmethod
    async def renumber_column(self, status_id: str, now: str) -> None:
        """Gives the tasks of the status new, evenly spread ranks in their order (one transaction)."""

    @abstractmethod
    async def last_rank(self, status_id: str) -> Optional[Record]: ...

    # ---- comments, activity, watchers, mentions
    @abstractmethod
    async def insert_comment(self, comment: Record, activity: Record, mentions: list[Record], watchers: list[str]) -> Optional[Record]:
        """Inserts the comment; when it has a ``sourceRef`` and the task already has a live comment with it, writes nothing and answers that comment."""

    @abstractmethod
    async def get_comment(self, id: str) -> Optional[Record]: ...

    @abstractmethod
    async def update_comment(self, id: str, patch: Record, activity: Record, mentions: list[Record], now: str) -> Optional[Record]:
        """``patch``: any of ``body, editedAt, deletedAt``."""

    @abstractmethod
    async def list_comments(self, task_id: str, paging: PageRequest) -> Record: ...

    @abstractmethod
    async def list_activity(self, task_id: str, paging: PageRequest) -> Record: ...

    @abstractmethod
    async def add_watchers(self, task_id: str, user_ids: list[str], now: str) -> None: ...

    @abstractmethod
    async def remove_watcher(self, task_id: str, user_id: str) -> None: ...

    @abstractmethod
    async def list_watchers(self, task_id: str) -> list[str]: ...

    @abstractmethod
    async def mark_mentions_read(self, user_id: str, scope: Record, now: str, task_ids: Optional[list[str]] = None) -> int:
        """Marks the user's unread mentions read and answers how many mention rows changed.  With ``task_ids``: on those tasks; without: on
        every task ``scope`` sees (a deleted task is never counted).  Only the user's own rows are touched."""

    # ---- the daily reminders
    @abstractmethod
    async def claim_reminder_run(self, day: str, now: str) -> bool:
        """Records that the reminders of a day (``YYYY-MM-DD``) started; False when another run (another copy of the server) already did."""

    @abstractmethod
    async def prune_reminder_runs(self, before: str) -> int:
        """Removes the runs that started before this time; answers how many."""

    # ---- my work
    @abstractmethod
    async def my_work(self, kind: str, query: Record) -> list[Record]: ...

    @abstractmethod
    async def my_work_counts(self, query: Record) -> Record: ...


def compare_task_rows(a: Record, b: Record, sort: Record, key: Callable[[Record], str], weight: Callable[[str], int]) -> int:
    """The order of the tasks list: the field, then the id.  ``key`` is the project key of a row, ``weight`` the weight of a priority."""
    direction = -1 if sort["desc"] else 1

    def cmp(x: Any, y: Any) -> int:
        return -1 if x < y else (1 if x > y else 0)

    field = sort["field"]
    r = 0
    if field == "created":
        r = cmp(a["createdAt"], b["createdAt"])
    elif field == "updated":
        r = cmp(a["updatedAt"], b["updatedAt"])
    elif field == "due":
        # No due time sorts last in both directions
        if a["dueAt"] is None or b["dueAt"] is None:
            if a["dueAt"] == b["dueAt"]:
                return cmp(a["id"], b["id"])
            return 1 if a["dueAt"] is None else -1
        r = cmp(a["dueAt"], b["dueAt"])
    elif field == "priority":
        r = cmp(weight(a["priority"]), weight(b["priority"]))
    elif field == "title":
        r = cmp(a["title"].lower(), b["title"].lower())
    elif field == "number":
        r = cmp(key(a), key(b)) or cmp(a["number"], b["number"])
    return r * direction or cmp(a["id"], b["id"])
