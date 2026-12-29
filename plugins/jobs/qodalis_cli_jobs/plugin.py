"""The jobs plugin's entry point (``qodalis_cli.plugins``): the job scheduler (started here), its API
(``/api/v1/qcli/jobs``), the ``jobs_*`` MCP tools and the Console's Jobs page.  Its settings are its own ``jobs``
config provider (run history retention).  Jobs come from other plugins and the host's code; runs are kept in memory
(a storage provider needs the host's code: ``CliJobsBuilder().set_storage_provider(...)``)."""

from __future__ import annotations

import asyncio
import dataclasses
import json
import os
from typing import Any

from qodalis_cli_server_abstractions import CliPluginEntryInfo
from qodalis_cli_server_abstractions.config import CliConfigConnectionDeclaration, CliConfigSettingDefinition, CliConfigValidation, add_config_hints
from qodalis_cli_server_abstractions.connections import chosen_sql_name

from .cli_jobs_builder import CliJobsBuilder
from .definitions.files import job_directory, job_files

#: The plugin, for ``builder.add_plugin`` (the marketplace's record says it for an installed copy).
plugin = CliPluginEntryInfo(id="jobs", package="qodalis-cli-server-plugin-jobs", title="Jobs", icon="⏱️", optional={"databases": "*"})


_TASKS: set[Any] = set()


def _settings() -> list[Any]:
    """Its settings: where runtime jobs are kept, job files and the hosts an HTTP job may call (the ``jobs`` config provider, run history retention, is the scheduler's)."""
    return [
        CliConfigSettingDefinition(key="database", label="Database", type="connection", requires_restart=True,
                                   description="The database that keeps the definitions of jobs defined at runtime; empty: the default SQL connection; None: a JSON file in the server data directory",
                                   connection=CliConfigConnectionDeclaration(kind="sql", optional=True, none_label="None (in memory)", legacy={"emptyMeans": "none"})),
        CliConfigSettingDefinition(key="definitionFiles", label="Definition files", description="Paths or globs (*, **) of *.job.yaml files, relative to the server data directory; jobs are reloaded when the files change",
                                   type="string[]", default=[], validation=CliConfigValidation(max=100)),
        CliConfigSettingDefinition(key="definitionDirectory", label="Definition directory", description="A directory whose *.job.yaml files are jobs (relative to the server data directory); empty: none",
                                   type="string", default="", validation=CliConfigValidation(max=500)),
        CliConfigSettingDefinition(key="httpAllowedHosts", label="HTTP allowed hosts", description="Host names an HTTP job may call (entries may start with *.); empty: any public host",
                                   type="string[]", default=[], validation=CliConfigValidation(max=100)),
    ]


def settings() -> list[CliConfigSettingDefinition]:
    """The settings with the hints of the form: groups, units, placeholders, visibility and choices (keys, defaults and stored values unchanged)."""
    return add_config_hints(_settings(), {
        "database": {"group": "Storage"},
        "definitionFiles": {"group": "Definitions", "placeholder": "jobs/*.job.yaml"},
        "definitionDirectory": {"group": "Definitions", "placeholder": "jobs"},
        "httpAllowedHosts": {"group": "Limits", "placeholder": "*.example.com"},
    })


def legacy_settings() -> list[CliConfigSettingDefinition]:
    """The settings of a server without connections (a host that loads the plugin before the connections service exists): the database is a name."""
    return [CliConfigSettingDefinition(key="database", label="Database", description="The name of a database of the databases plugin that keeps the definitions of jobs defined at runtime; empty: a JSON file in the server data directory",
                                   type="string", default="", requires_restart=True, validation=CliConfigValidation(max=64)) if s.key == "database" else s for s in settings()]


async def create_plugin(context: Any) -> Any:
    # A change of a definition setting rebuilds the sources made from the settings (hooked up once the plugin is built)
    rebuild: dict[str, Any] = {}

    def apply(_value: Any) -> None:
        fn = rebuild.get("fn")
        if fn is not None:
            fn()

    definitions = [dataclasses.replace(d, apply=apply) if d.key.startswith("definition") else d for d in (settings() if getattr(context, "connections", None) is not None else legacy_settings())]
    provider = await context.settings(id="jobs-definitions", title="Job definitions", description="Jobs defined at runtime: where they are kept, job files and HTTP hosts", settings=definitions)

    def text(key: str) -> str:
        return str(provider.value("settings", key) or "").strip()

    def items(key: str) -> list[str]:
        value = provider.value("settings", key)
        return [str(x).strip() for x in (value if isinstance(value, list) else [value] if isinstance(value, str) and value else []) if str(x).strip()]

    builder = CliJobsBuilder().set_logger(context.logger).set_http_allowed_hosts(lambda: items("httpAllowedHosts")).set_audit(context.audit)
    # The connection the setting names (empty: the default SQL one; none: no database); a server without connections reads the old name
    named = text("database")
    database = chosen_sql_name(getattr(context, "connections", None), named)
    if database and not named and not (context.options.get("databases") or context.services.has("databases")):
        context.logger.warning("jobs: the databases plugin is not loaded: job definitions stay in a file")
        database = ""
    if database:
        services = context.services
        databases = context.options.get("databases") or (services.get("databases") if services.has("databases") else None)
        if databases is None:
            return context.needs_configuration("the databases plugin (install databases, or add it before jobs, or empty the database setting)")
        builder.use_database(databases, database, **({"table_prefix": str(context.options["table_prefix"])} if context.options.get("table_prefix") else {}))
    else:
        builder.set_data_dir(context.server_data_dir)

    # The sources the settings describe: paths are relative to the server's data directory, and a bad file never stops the server
    def settings_sources() -> dict[str, Any]:
        files = items("definitionFiles")
        directory = text("definitionDirectory")
        found: list[Any] = []
        if files:
            found.append(job_files(files, id="settings.files", title="definition files", fail_on_error=False, base_dir=context.server_data_dir))
        if directory:
            found.append(job_directory(directory if os.path.isabs(directory) else os.path.join(context.server_data_dir, directory), id="settings.directory",
                                       title="definition directory", fail_on_error=False, base_dir=context.server_data_dir))
        return {"signature": json.dumps([files, directory]), "sources": found}

    builder.set_settings_sources(settings_sources)
    option_files = context.options.get("job_files", context.options.get("jobFiles"))
    if isinstance(option_files, list) and option_files:
        builder.add_job_files([str(f) for f in option_files])
    configure = context.options.get("configure")
    if callable(configure):
        configure(builder)
    jobs = builder.build(event_bus=context.event_bus)
    jobs.use_services(context.services)
    jobs.set_notifications(context.notifications)

    def refresh() -> None:
        task = asyncio.ensure_future(jobs.sources.refresh_settings_sources())
        _TASKS.add(task)

        def done(t: "asyncio.Task[Any]") -> None:
            _TASKS.discard(t)
            if not t.cancelled() and t.exception() is not None:
                context.logger.warning("jobs: definition settings: %s", t.exception())

        task.add_done_callback(done)

    rebuild["fn"] = refresh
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
    await jobs.start()
    return jobs
