"""Qodalis CLI jobs plugin — background job scheduler."""

#: The package's icon on the Qodalis Console's plugins page (``QdInstalledPlugin.icon``).
__plugin_icon__ = "⏱️"

from .qd_job_execution_context import QdJobExecutionContext
from .qd_job_logger import QdJobLogger
from .qd_job_scheduler import (
    BroadcastFn,
    QdJobScheduler,
    ExecutionNotFoundError,
    IQdJobScheduler,
    InvalidOperationError,
    InvalidTimeZoneError,
    InvalidValueError,
    JOB_FILTERS,
    JOB_STATES,
    JobRegistration,
    MAX_JOB_TAG_LENGTH,
    MAX_JOB_TAGS,
    NotSupportedError,
    PRUNE_HISTORY_JOB_ID,
    job_has_tags,
    job_matches_search,
    job_matches_state,
    normalize_job_tags,
)
from .qd_jobs_builder import QdJobsBuilder, QdJobsPlugin
from .qd_jobs_controller import create_qd_jobs_router
from .in_memory_job_storage_provider import InMemoryJobStorageProvider
from .interval_parser import parse_interval
from .prune_history_job import PruneJobHistoryJob

__all__ = [
    "BroadcastFn",
    "QdJobExecutionContext",
    "QdJobLogger",
    "QdJobScheduler",
    "QdJobsBuilder",
    "QdJobsPlugin",
    "ExecutionNotFoundError",
    "IQdJobScheduler",
    "InMemoryJobStorageProvider",
    "InvalidOperationError",
    "InvalidTimeZoneError",
    "InvalidValueError",
    "JOB_FILTERS",
    "JOB_STATES",
    "JobRegistration",
    "MAX_JOB_TAGS",
    "MAX_JOB_TAG_LENGTH",
    "NotSupportedError",
    "PRUNE_HISTORY_JOB_ID",
    "PruneJobHistoryJob",
    "create_qd_jobs_router",
    "job_has_tags",
    "job_matches_search",
    "job_matches_state",
    "normalize_job_tags",
    "parse_interval",
]
