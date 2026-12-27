"""Tasks for Qodalis CLI servers: projects with a board and a list, tasks with people, comments and a history, and My work."""

from __future__ import annotations

from .builder import CLEANUP_JOB_ID, REMINDERS_JOB_ID, REMINDERS_SCHEDULE, CliTasksBuilder, CliTasksPlugin
from .controller import TASKS_PERMISSION_ENTRIES, TASKS_PREFIX, caller_from_auth, caller_of
from .directory import StoreDirectory, user_holds, users_directory
from .errors import TasksError
from .events import TASKS_EVENTS
from .memory_store import MemoryTasksStore
from .my_work import MyWorkRegistry
from .service import DEFAULT_TASKS_SETTINGS, SYSTEM_CALLER, TasksCaller, TasksService, compare_items
from .store import TasksStore

__all__ = [
    "CLEANUP_JOB_ID", "CliTasksBuilder", "CliTasksPlugin", "DEFAULT_TASKS_SETTINGS", "MemoryTasksStore", "MyWorkRegistry", "REMINDERS_JOB_ID",
    "REMINDERS_SCHEDULE", "SYSTEM_CALLER", "StoreDirectory", "TASKS_EVENTS", "TASKS_PERMISSION_ENTRIES", "TASKS_PREFIX", "TasksCaller", "TasksError",
    "TasksService", "TasksStore", "caller_from_auth", "caller_of", "compare_items", "user_holds", "users_directory",
]

#: The package's icon on the Qodalis Console's plugins page.
__plugin_icon__ = "✅"
