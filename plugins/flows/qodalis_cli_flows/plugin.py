"""The flows plugin's entry point (``qodalis_cli.plugins``, ``builder.add_plugin``): automations drawn as a graph of triggers,
conditions and actions, run by the server.  With a ``database`` setting it keeps flows, versions and runs in that database of the
databases plugin; without one, in memory.  The jobs plugin runs the schedule triggers and the daily prune, the messaging and jobs
plugins share steps, the commands executor runs command steps.  Other plugins use the shared ``flows`` service."""

from __future__ import annotations

from typing import Any

from qodalis_cli_server_abstractions import COMMANDS_EXECUTOR_SERVICE, CliPluginEntryInfo
from qodalis_cli_server_abstractions.config import CliConfigSettingDefinition, CliConfigValidation

from .builder import DEFAULT_FLOWS_SETTINGS, CliFlowsBuilder
from .plugin_steps import plugin_steps_from_services

#: The plugin, for ``builder.add_plugin`` (the marketplace's record says it for an installed copy).
plugin = CliPluginEntryInfo(
    id="flows", package="qodalis-cli-server-plugin-flows", title="Flows", icon="🔀",
    optional={"jobs": "*", "databases": "*", "messaging": "*"}, provides=["flows"],
)

#: After the databases, jobs, messaging and audit plugins whose database, scheduler and steps it uses (the Console modules are 70+).
order = 60


def settings() -> list[CliConfigSettingDefinition]:
    """Its settings (code options of the same keys are their defaults)."""
    return [
        CliConfigSettingDefinition(key="database", label="Database", description="The name of a database of the databases plugin that keeps flows, versions and runs; empty: in memory (lost on a restart)",
                                   type="string", default="", requires_restart=True, validation=CliConfigValidation(max=64)),
        CliConfigSettingDefinition(key="httpAllowedHosts", label="HTTP allowed hosts", description="Hosts the action.http step may call besides public addresses (private networks are blocked unless listed)",
                                   type="string[]", default=[]),
        CliConfigSettingDefinition(key="maxRunSeconds", label="Max run seconds", description="A run older than this fails with run_timeout",
                                   type="number", default=DEFAULT_FLOWS_SETTINGS["maxRunSeconds"], validation=CliConfigValidation(min=1, max=31_536_000)),
        CliConfigSettingDefinition(key="runRetentionDays", label="Run retention days", description="Finished runs are deleted after this many days (a daily job)",
                                   type="number", default=DEFAULT_FLOWS_SETTINGS["runRetentionDays"], validation=CliConfigValidation(min=1, max=3650)),
        CliConfigSettingDefinition(key="workerIntervalMs", label="Worker interval ms", description="How often the worker looks for runs that are due",
                                   type="number", default=DEFAULT_FLOWS_SETTINGS["workerIntervalMs"], validation=CliConfigValidation(min=200, max=60_000)),
        CliConfigSettingDefinition(key="maxParallelRuns", label="Max parallel runs", description="Runs this server advances at the same time",
                                   type="number", default=DEFAULT_FLOWS_SETTINGS["maxParallelRuns"], validation=CliConfigValidation(min=1, max=100)),
    ]


async def create_plugin(context: Any) -> Any:
    provider = await context.settings(title="Flows", description="Flows: automations of triggers, commands, HTTP calls, events and notifications", settings=settings())

    def text(key: str) -> str:
        return str(provider.value("settings", key) or "").strip()

    def number(key: str) -> int:
        v = provider.value("settings", key)
        return int(v) if isinstance(v, (int, float)) and not isinstance(v, bool) and v > 0 else DEFAULT_FLOWS_SETTINGS[key]

    services = context.services
    builder = CliFlowsBuilder()
    store = context.options.get("store")
    database = text("database")
    if store is not None:
        builder.use_store(store)
    elif database:
        databases = context.options.get("databases") or (services.get("databases") if services.has("databases") else None)
        if databases is None:
            return context.needs_configuration("the databases plugin (install databases, or add it before flows)")
        builder.use_database(databases, database, **({"table_prefix": str(context.options["table_prefix"])} if context.options.get("table_prefix") else {}))

    def service(name: str) -> Any:
        return services.get(name) if services.has(name) else None

    def hosts() -> list[str]:
        value = provider.value("settings", "httpAllowedHosts")
        return [str(h) for h in value if isinstance(h, str)] if isinstance(value, list) else []

    builder.set_settings(lambda: {"maxRunSeconds": number("maxRunSeconds"), "runRetentionDays": number("runRetentionDays"),
                                  "workerIntervalMs": number("workerIntervalMs"), "maxParallelRuns": number("maxParallelRuns"), "httpAllowedHosts": hosts()})
    builder.set_executor(lambda: service(COMMANDS_EXECUTOR_SERVICE))
    builder.set_event_catalog(lambda: service("events.catalog"))
    builder.set_notifications(lambda: context.notifications)
    builder.set_secret_service(lambda: service("flows.secrets"))
    builder.set_scheduler(service("jobs.scheduler"))
    builder.set_plugin_steps(plugin_steps_from_services(services))
    builder.set_audit(context.audit).set_logger(context.logger)
    if context.event_bus is not None:
        builder.set_event_bus(context.event_bus)
    if context.options.get("secrets") is not None:
        builder.set_secrets(context.options["secrets"])
    if context.options.get("background") is False:
        builder.background(False)
    for step in context.options.get("steps") or []:
        builder.add_step(step)
    configure = context.options.get("configure")
    if callable(configure):
        configure(builder)
    result = builder.build()
    await result.start()
    if callable(context.provide):
        context.provide("flows", result.service)
    else:
        services.set("flows", result.service)
    return result
