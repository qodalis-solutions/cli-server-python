"""Fluent builder for configuring and creating the jobs plugin."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from typing import Any, Callable, Awaitable

from fastapi import APIRouter

from qodalis_cli_server_abstractions.console_modules import CONSOLE_MODULES_PREFIX, module_page_of
from qodalis_cli_server_abstractions.events import ICliEventBus
from qodalis_cli_server_abstractions.jobs import (
    CliJobOptions,
    ICliJob,
    ICliJobStorageProvider,
    JobHistoryRetention,
)

from .jobs_attention import JobsAttentionProvider
from .cli_job_scheduler import JOB_FILTERS, CliJobScheduler, BroadcastFn
from .jobs_config_provider import create_jobs_config_provider
from .cli_jobs_controller import create_cli_jobs_router
from .in_memory_job_storage_provider import InMemoryJobStorageProvider
from .events import JOBS_EVENTS


#: The Console's Jobs page (``@qodalis/console-module-jobs``, formerly ``@qodalis/cli-dashboard-module-jobs``): its
#: registration, served at
#: ``/qcli/modules/jobs`` with cards on the Overview, entries in the command palette (jump to a job) and a search.
JOBS_CONSOLE_PAGE = {
    "id": "jobs",
    "title": "Jobs",
    "titles": {
        "es": "Tareas", "fr": "Tâches", "de": "Jobs", "pt": "Tarefas", "it": "Job",
        "ja": "ジョブ", "ko": "작업", "zh": "任务", "ru": "Задания", "ro": "Joburi",
    },
    "icon": "⏱",
    "group": "operations",
    "order": 10,
    "permission": "jobs:read",
    "widgets": ["overview", "palette"],
    "search": "/?q=",
}


@dataclass
class CliJobsPlugin:
    """Result of building the jobs plugin — contains the router and scheduler."""

    #: The event types the plugin publishes, added to the event catalog when mounted.
    events = JOBS_EVENTS

    prefix: str
    router: APIRouter
    scheduler: CliJobScheduler
    #: The Console's Jobs page, when the package carries its build (mounted with the plugin).
    console_pages: list[Any] = field(default_factory=list)
    #: The ``jobs`` config provider (history retention defaults), registered by ``mount_plugin``.
    config_providers: list[Any] = field(default_factory=list)
    #: The filters of ``/stats`` and ``/executions``, announced in ``/capabilities`` as ``jobs.filters`` when mounted.
    job_filters: list[str] = field(default_factory=lambda: list(JOB_FILTERS))

    @property
    def dashboard_pages(self) -> list[Any]:
        """Deprecated: use ``console_pages`` (the same list; servers built before the rename read this name)."""
        return self.console_pages

    @dashboard_pages.setter
    def dashboard_pages(self, value: list[Any]) -> None:
        self.console_pages = value

    def on_mount(self, server: object) -> None:
        """Hook called by ``CliServerResult.mount_plugin``: publishes the
        ``job:*`` events on the server's event bus (unless built with one) and
        registers the ``jobs_*`` MCP tools on the server's MCP tool registry."""
        bus = getattr(server, "event_bus", None)
        if self.scheduler.event_bus is None and bus is not None:
            self.scheduler.event_bus = bus
        attention = getattr(getattr(server, "builder", None), "attention", None)
        if attention is not None and not any(isinstance(p, JobsAttentionProvider) for p in attention.providers):
            attention.register(JobsAttentionProvider(self.scheduler))
        mcp = getattr(server, "mcp", None)
        if mcp is not None and hasattr(mcp, "add_provider"):
            from .mcp_tools import JobsMcpToolProvider

            mcp.add_provider(JobsMcpToolProvider(self.scheduler), builtin=True)


class CliJobsBuilder:
    """Fluent builder for configuring and creating the jobs plugin."""

    def __init__(self) -> None:
        self._registrations: list[tuple[ICliJob, CliJobOptions]] = []
        self._storage_provider: ICliJobStorageProvider | None = None
        self._history_retention: JobHistoryRetention | None = None
        self._console_dir: str | bool | None = None
        self._config_store: Any = None

    def set_config_store(self, store: Any) -> CliJobsBuilder:
        """Keeps the ``jobs`` config provider's changes in ``store`` (its own
        store) instead of the server's default one; the host's store for the
        provider's id (``config stores={...}``,
        ``builder.set_config_store(store, id)``) still wins."""
        self._config_store = store
        return self

    def set_console_dir(self, directory: str | bool) -> CliJobsBuilder:
        """Where the Console's Jobs page is (``@qodalis/console-module-jobs``'s build); by default the copy in this
        package (``console/``, ``scripts/copy_console.py``). ``False`` leaves the page out."""
        self._console_dir = directory
        return self

    def set_dashboard_dir(self, directory: str | bool) -> CliJobsBuilder:
        """Deprecated: use :meth:`set_console_dir`."""
        return self.set_console_dir(directory)

    def add_job(self, job: ICliJob, options: CliJobOptions) -> CliJobsBuilder:
        """Register a background job with the given options."""
        self._registrations.append((job, options))
        return self

    def set_storage_provider(self, provider: ICliJobStorageProvider) -> CliJobsBuilder:
        """Set a custom storage provider for job execution history."""
        self._storage_provider = provider
        return self

    def set_history_retention(self, retention: JobHistoryRetention) -> CliJobsBuilder:
        """Keep the job history bounded (off by default): runs older than
        ``max_age`` or beyond the newest ``max_runs_per_job`` of their job are
        deleted every ``prune_interval`` by the system job
        ``jobs:prune-history`` (also registered when only a job's
        ``CliJobOptions.history`` sets limits).  A job's ``history`` overrides
        these limits for that job; runs of jobs no longer registered follow
        them."""
        retention.validate()
        self._history_retention = retention
        return self

    def build(
        self,
        broadcast_fn: BroadcastFn | None = None,
        event_bus: ICliEventBus | None = None,
    ) -> CliJobsPlugin:
        """Build the plugin, returning the router and scheduler.

        ``job:*`` events go to ``event_bus`` (default: the server's, set when
        mounted); ``broadcast_fn`` (JSON strings to every socket) is only used
        without a bus."""
        storage = self._storage_provider or InMemoryJobStorageProvider()
        scheduler = CliJobScheduler(
            storage,
            broadcast_fn=broadcast_fn,
            event_bus=event_bus,
            history_retention=self._history_retention,
        )

        for job, opts in self._registrations:
            scheduler.register(job, opts)
        scheduler.ensure_prune_history_job()

        router = create_cli_jobs_router(scheduler, storage)

        page = module_page_of(
            os.path.dirname(os.path.abspath(__file__)), self._console_dir,
            f"{CONSOLE_MODULES_PREFIX}/jobs", JOBS_CONSOLE_PAGE,
        )
        return CliJobsPlugin(
            prefix="/api/v1/qcli/jobs", router=router, scheduler=scheduler,
            console_pages=[page] if page else [],
            config_providers=[create_jobs_config_provider(scheduler).set_store(self._config_store)],
        )


#: Deprecated: use :data:`JOBS_CONSOLE_PAGE`.
JOBS_DASHBOARD_PAGE = JOBS_CONSOLE_PAGE
