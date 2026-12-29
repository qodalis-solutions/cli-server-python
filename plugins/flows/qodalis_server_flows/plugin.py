"""The flows plugin's entry point (``qodalis_server.plugins``, ``builder.add_plugin``): automations drawn as a graph of triggers,
conditions and actions, run by the server.  With a ``database`` setting it keeps flows, versions and runs in that database of the
databases plugin; without one, in memory.  The jobs plugin runs the schedule triggers and the daily prune, the messaging and jobs
plugins share steps, the commands executor runs command steps.  Other plugins use the shared ``flows`` service."""

from __future__ import annotations

import dataclasses
import json
import os
from typing import Any

from qodalis_server_abstractions import COMMANDS_EXECUTOR_SERVICE, QdPluginEntryInfo
from qodalis_server_abstractions.config import QdConfigConnectionDeclaration, QdConfigSettingDefinition, QdConfigValidation, add_config_hints
from qodalis_server_abstractions.connections import chosen_sql_name

from .clock import spawn
from .builder import DEFAULT_FLOWS_SETTINGS, QdFlowsBuilder
from .plugin_steps import plugin_steps_from_services
from .sources import flow_directory, flow_files, plugin_sources_from_services

#: The plugin, for ``builder.add_plugin`` (the marketplace's record says it for an installed copy).
plugin = QdPluginEntryInfo(
    id="flows", package="qodalis-server-plugin-flows", title="Flows", icon="🔀",
    optional={"jobs": "*", "databases": "*", "messaging": "*"}, provides=["flows"],
)

#: After the databases, jobs, messaging and audit plugins whose database, scheduler and steps it uses (the Console modules are 70+).
order = 60


def _settings() -> list[QdConfigSettingDefinition]:
    """Its settings (code options of the same keys are their defaults)."""
    return [
        QdConfigSettingDefinition(key="database", label="Database", type="connection", requires_restart=True,
                                   description="The database that keeps flows and runs; empty: the default SQL connection; None: in memory (lost on a restart)",
                                   connection=QdConfigConnectionDeclaration(kind="sql", optional=True, none_label="None (in memory)", legacy={"emptyMeans": "none"})),
        QdConfigSettingDefinition(key="definitionFiles", label="Definition files", description="Paths or globs (*, **) of *.flow.yaml files, relative to the server data directory; flows are reloaded when the files change",
                                   type="string[]", default=[]),
        QdConfigSettingDefinition(key="definitionDirectory", label="Definition directory", description="A directory whose *.flow.yaml files are flows (relative to the server data directory); empty: none",
                                   type="string", default="", validation=QdConfigValidation(max=500)),
        QdConfigSettingDefinition(key="definitionMode", label="Definition mode", description="code: the flows of these files are read-only and follow the file; seed: new flows are imported once as editable flows",
                                   type="enum", default="code", validation=QdConfigValidation(options=["code", "seed"])),
        QdConfigSettingDefinition(key="httpAllowedHosts", label="HTTP allowed hosts", description="Host names the HTTP step may call (entries may start with *.); empty: any public host",
                                   type="string[]", default=[]),
        QdConfigSettingDefinition(key="cacheNamespaces", label="Cache namespaces flows may clear", description="Cache namespaces besides flows.steps that the cache.invalidate step may name; empty: only flows.steps",
                                   type="string[]", default=[]),
        QdConfigSettingDefinition(key="maxRunSeconds", label="Max run seconds", description="A run that was active (since it started or was last resumed after a wait or a task) for longer than this ends timed_out",
                                   type="number", default=DEFAULT_FLOWS_SETTINGS["maxRunSeconds"], validation=QdConfigValidation(min=1, max=31_536_000)),
        QdConfigSettingDefinition(key="maxRunDays", label="Max run days", description="A run older than this, waits included, ends timed_out; a task due time or wait longer than this is an issue when a flow is published",
                                   type="number", default=DEFAULT_FLOWS_SETTINGS["maxRunDays"], validation=QdConfigValidation(min=1, max=365)),
        QdConfigSettingDefinition(key="maxRunSteps", label="Max run steps", description="The steps one run may enter (each pass of a loop counts); a run over it fails with step_limit",
                                   type="number", default=DEFAULT_FLOWS_SETTINGS["maxRunSteps"], validation=QdConfigValidation(min=10, max=100_000)),
        QdConfigSettingDefinition(key="runRetentionDays", label="Run retention days", description="Finished runs are deleted after this many days (a daily job)",
                                   type="number", default=DEFAULT_FLOWS_SETTINGS["runRetentionDays"], validation=QdConfigValidation(min=1, max=3650)),
        QdConfigSettingDefinition(key="workerIntervalMs", label="Worker interval ms", description="How often the worker looks for runs that are due",
                                   type="number", default=DEFAULT_FLOWS_SETTINGS["workerIntervalMs"], validation=QdConfigValidation(min=200, max=60_000)),
        QdConfigSettingDefinition(key="maxParallelRuns", label="Max parallel runs", description="Runs this server advances at the same time",
                                   type="number", default=DEFAULT_FLOWS_SETTINGS["maxParallelRuns"], validation=QdConfigValidation(min=1, max=100)),
    ]


def settings() -> list[QdConfigSettingDefinition]:
    """The settings with the hints of the form: groups, units, placeholders, visibility and choices (keys, defaults and stored values unchanged)."""
    return add_config_hints(_settings(), {
        "database": {"group": "Storage"},
        "definitionFiles": {"group": "Definitions", "placeholder": "flows/*.flow.yaml"},
        "definitionDirectory": {"group": "Definitions", "placeholder": "flows"},
        "definitionMode": {
            "group": "Definitions",
            "visible_when": {"key": "definitionFiles", "anyOf": [{"key": "definitionFiles", "notEmpty": True}, {"key": "definitionDirectory", "notEmpty": True}]},
        },
        "httpAllowedHosts": {"group": "Limits", "placeholder": "*.example.com"},
        "cacheNamespaces": {"group": "Limits", "choices": {"provider": "cache-namespaces", "allowCustom": True}, "placeholder": "billing.rates"},
        "maxRunSeconds": {"group": "Limits", "unit": "seconds"},
        "maxRunDays": {"group": "Limits", "unit": "days"},
        "maxRunSteps": {"group": "Limits", "unit": "steps"},
        "runRetentionDays": {"group": "Limits", "unit": "days"},
        "workerIntervalMs": {"group": "Limits", "unit": "ms"},
        "maxParallelRuns": {"group": "Limits", "unit": "runs"},
    })


def legacy_settings() -> list[QdConfigSettingDefinition]:
    """The settings of a server without connections (a host that loads the plugin before the connections service exists): the database is a name."""
    return [QdConfigSettingDefinition(key="database", label="Database", description="The name of a database of the databases plugin that keeps flows, versions and runs; empty: in memory (lost on a restart)",
                                   type="string", default="", requires_restart=True, validation=QdConfigValidation(max=64)) if s.key == "database" else s for s in settings()]


async def create_plugin(context: Any) -> Any:
    # A change of a definition setting rebuilds the sources made from the settings (hooked up once the plugin is built)
    rebuild: dict[str, Any] = {}

    def apply(_value: Any) -> None:
        fn = rebuild.get("fn")
        if fn is not None:
            fn()

    definitions = [d if not d.key.startswith("definition") else _with_apply(d, apply) for d in (settings() if getattr(context, "connections", None) is not None else legacy_settings())]
    provider = await context.settings(title="Flows", description="Flows: automations of triggers, commands, HTTP calls, events and notifications", settings=definitions)

    def text(key: str) -> str:
        return str(provider.value("settings", key) or "").strip()

    def number(key: str) -> int:
        v = provider.value("settings", key)
        return int(v) if isinstance(v, (int, float)) and not isinstance(v, bool) and v > 0 else DEFAULT_FLOWS_SETTINGS[key]

    services = context.services
    builder = QdFlowsBuilder()
    store = context.options.get("store")
    # The connection the setting names (empty: the default SQL one; none: no database); a server without connections reads the old name
    named = text("database")
    database = chosen_sql_name(getattr(context, "connections", None), named)
    if database and not named and not (context.options.get("databases") or context.services.has("databases")):
        context.logger.warning("flows: the databases plugin is not loaded: flows stay in memory")
        database = ""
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

    def names(key: str) -> list[str]:
        value = provider.value("settings", key)
        return [str(h) for h in value if isinstance(h, str)] if isinstance(value, list) else []

    builder.set_settings(lambda: {"maxRunSeconds": number("maxRunSeconds"), "maxRunDays": number("maxRunDays"), "maxRunSteps": number("maxRunSteps"), "runRetentionDays": number("runRetentionDays"),
                                  "workerIntervalMs": number("workerIntervalMs"), "maxParallelRuns": number("maxParallelRuns"), "httpAllowedHosts": hosts(), "cacheNamespaces": names("cacheNamespaces")})
    builder.set_executor(lambda: service(COMMANDS_EXECUTOR_SERVICE))
    builder.set_event_catalog(lambda: service("events.catalog"))
    builder.set_notifications(lambda: context.notifications)
    builder.set_secret_use(lambda: service("flows.secretUse"))
    builder.set_secret_service(lambda: service("flows.secrets"))
    builder.set_scheduler(service("jobs.scheduler"))
    builder.set_plugin_steps(plugin_steps_from_services(services))
    builder.set_audit(context.audit).set_logger(context.logger)

    # The sources the settings describe: paths are relative to the server's data directory, and a bad file never stops the server (fail_on_error False)
    def settings_sources() -> dict[str, Any]:
        raw = provider.value("settings", "definitionFiles")
        files = [str(p).strip() for p in raw if isinstance(p, str) and p.strip()] if isinstance(raw, list) else []
        directory = text("definitionDirectory")
        mode = "seed" if text("definitionMode") == "seed" else "code"
        found: list[Any] = []
        if files:
            found.append(flow_files(files, id="settings.files", title="definition files", mode=mode, fail_on_error=False, base_dir=context.server_data_dir))
        if directory:
            found.append(flow_directory(directory if os.path.isabs(directory) else os.path.join(context.server_data_dir, directory), id="settings.directory",
                                        title="definition directory", mode=mode, fail_on_error=False, base_dir=context.server_data_dir))
        return {"signature": json.dumps([files, directory, mode]), "sources": found}

    builder.state_dir(context.data_dir).set_settings_sources(settings_sources)
    builder.set_plugin_definition_sources(plugin_sources_from_services(services))
    for source in context.options.get("definition_sources", context.options.get("definitionSources")) or []:
        builder.add_definition_source(source)
    for flow in context.options.get("flows") or []:
        builder.add_flow(flow)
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
    rebuild["fn"] = lambda: spawn(result.sources.refresh_settings_sources(), lambda err: context.logger.warning("flows: definition settings: %s", err))
    await result.start()
    if callable(context.provide):
        context.provide("flows", result.service)
    else:
        services.set("flows", result.service)
    return result


def _with_apply(definition: QdConfigSettingDefinition, apply: Any) -> QdConfigSettingDefinition:
    return dataclasses.replace(definition, apply=apply)
