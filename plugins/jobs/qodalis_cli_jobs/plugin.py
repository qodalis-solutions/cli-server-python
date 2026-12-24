"""The jobs plugin's entry point (``qodalis_cli.plugins``): the job scheduler (started here), its API
(``/api/v1/qcli/jobs``), the ``jobs_*`` MCP tools and the Console's Jobs page.  Its settings are its own ``jobs``
config provider (run history retention).  Jobs come from other plugins and the host's code; runs are kept in memory
(a storage provider needs the host's code: ``CliJobsBuilder().set_storage_provider(...)``)."""

from __future__ import annotations

from typing import Any

from qodalis_cli_server_abstractions import CliPluginEntryInfo

from .cli_jobs_builder import CliJobsBuilder

#: The plugin, for ``builder.add_plugin`` (the marketplace's record says it for an installed copy).
plugin = CliPluginEntryInfo(id="jobs", package="qodalis-cli-server-plugin-jobs", title="Jobs", icon="⏱️")


def settings() -> list[Any]:
    """No settings of its own here: the ``jobs`` config provider (run history retention) is the scheduler's."""
    return []


async def create_plugin(context: Any) -> Any:
    jobs = CliJobsBuilder().build(event_bus=context.event_bus)
    # Mounting registers its stop with the restart's graceful shutdown
    await jobs.scheduler.start()
    context.services.set("jobs", jobs)
    # The flow step jobs.trigger, for the flows plugin (read when it mounts and on server:plugins-changed)
    from .flow_steps import create_jobs_flow_steps

    context.services.set("flows.steps:jobs", create_jobs_flow_steps(jobs.scheduler))

    # Reports for the reports plugin: it calls this once it loads (it loads after this plugin); when it is already there, add them now
    def register(reports: Any) -> None:
        from .reports_definitions import register_jobs_reports

        register_jobs_reports(reports, lambda: jobs.scheduler)

    context.services.set("reports.definitions:jobs", register)
    if context.services.has("reports"):
        register(context.services.get("reports"))
    return jobs
