"""The reports plugin's entry point (``qodalis_cli.plugins``, ``builder.add_plugin``): reports defined once (data from the data
explorer, code or any data provider; parameters, stats, tables and charts), viewed in the Console's Reports page, exported (CSV,
JSON, HTML, SVG; XLSX and PDF with their plugins) and sent on a schedule. With a ``database`` setting it keeps definitions, runs,
schedules and favorites in that database of the databases plugin; without one, in memory. The jobs plugin runs the schedules,
the messaging plugin delivers them, the data explorer service reads the data. Other plugins add reports through the shared
``reports`` service (``context.provide("reports", service)``)."""

from __future__ import annotations

import os
import secrets
from typing import Any

from qodalis_cli_server_abstractions import CliPluginEntryInfo
from qodalis_cli_server_abstractions.config import CliConfigConnectionDeclaration, CliConfigSettingDefinition, CliConfigValidation, add_config_hints
from qodalis_cli_server_abstractions.connections import chosen_sql_name

from .builder import REPORTS_DEFINITIONS_PREFIX, REPORTS_PROVIDERS_PREFIX, REPORTS_SOURCES_PREFIX, CliReportsBuilder
from .providers import Services
from .service import DEFAULT_SETTINGS, ReportsSettings

#: The plugin, for ``builder.add_plugin`` (the marketplace's record says it for an installed copy).
plugin = CliPluginEntryInfo(
    id="reports", package="qodalis-cli-server-plugin-reports", title="Reports", icon="📊",
    optional={"jobs": "*", "messaging": "*", "data-explorer": "*"}, provides=["reports"],
)

#: After the databases, jobs, audit and users plugins whose database, scheduler and reports it uses (the Console modules are 70+).
order = 70


def _settings() -> list[CliConfigSettingDefinition]:
    """Its settings (code options of the same keys are their defaults)."""
    return [
        CliConfigSettingDefinition(key="database", label="Database", type="connection", requires_restart=True,
                                   description="The database that keeps definitions, runs, schedules and favorites; empty: the default SQL connection; None: in memory (lost on a restart)",
                                   connection=CliConfigConnectionDeclaration(kind="sql", optional=True, none_label="None (in memory)", legacy={"emptyMeans": "none"})),
        CliConfigSettingDefinition(key="maxRows", label="Max rows", description="Rows per dataset; more and the dataset is marked truncated",
                                   type="number", default=50000, validation=CliConfigValidation(min=1, max=1000000)),
        CliConfigSettingDefinition(key="timeoutSeconds", label="Timeout seconds", description="Time limit of one run (every dataset shares it)",
                                   type="number", default=60, validation=CliConfigValidation(min=1, max=3600)),
        CliConfigSettingDefinition(key="runRetentionDays", label="Run retention days", description="Stored runs and their files are deleted after this many days",
                                   type="number", default=30, validation=CliConfigValidation(min=1, max=3650)),
        CliConfigSettingDefinition(key="filesDir", label="Files directory", description="Where export files are kept; empty: <dataDir>/reports/files",
                                   type="string", default="", requires_restart=True, validation=CliConfigValidation(max=500)),
        CliConfigSettingDefinition(key="definitionFiles", label="Definition files", description="Files or globs (*, **) of report definitions (JSON), watched; relative to the server's data directory",
                                   type="string[]", default=[]),
        CliConfigSettingDefinition(key="definitionDirectory", label="Definition directory", description="A directory whose *.json files are report definitions, watched; relative to the server's data directory",
                                   type="string", default="", validation=CliConfigValidation(max=500)),
        CliConfigSettingDefinition(key="definitionUrls", label="Definition URLs", description="https addresses of a report definition or a list of them, refreshed every 15 minutes",
                                   type="string[]", default=[]),
        CliConfigSettingDefinition(key="definitionUrlToken", label="Definition URL token", description="Sent as Authorization: Bearer to the definition URLs",
                                   type="secret", default=""),
        CliConfigSettingDefinition(key="definitionMode", label="Definition mode", description="code: the reports of these sources are read-only code reports; seed: each is imported once as an editable report",
                                   type="enum", default="code", validation=CliConfigValidation(options=["code", "seed"])),
        CliConfigSettingDefinition(key="linkSecret", label="Link secret", description="HMAC key of download links; empty: generated once and kept in the reports database (shared by an API and its workers), or in the plugin state with the in-memory store",
                                   type="string", default="", sensitive=True, validation=CliConfigValidation(max=200)),
    ]


def settings() -> list[CliConfigSettingDefinition]:
    """The settings with the hints of the form: groups, units, placeholders, visibility and choices (keys, defaults and stored values unchanged)."""
    return add_config_hints(_settings(), {
        "database": {"group": "Storage"},
        "maxRows": {"group": "Storage", "unit": "rows"},
        "timeoutSeconds": {"group": "Storage", "unit": "seconds"},
        "runRetentionDays": {"group": "Storage", "unit": "days"},
        "filesDir": {"group": "Storage", "placeholder": "/var/data/reports"},
        "definitionFiles": {"group": "Definitions", "placeholder": "reports/*.json"},
        "definitionDirectory": {"group": "Definitions", "placeholder": "reports"},
        "definitionUrls": {"group": "Definitions", "placeholder": "https://example.com/reports/sales.json"},
        "definitionUrlToken": {"group": "Definitions", "visible_when": {"key": "definitionUrls", "notEmpty": True}},
        "definitionMode": {
            "group": "Definitions",
            "visible_when": {"key": "definitionFiles", "anyOf": [{"key": "definitionFiles", "notEmpty": True}, {"key": "definitionDirectory", "notEmpty": True}, {"key": "definitionUrls", "notEmpty": True}]},
        },
        "linkSecret": {"group": "Links"},
    })


def legacy_settings() -> list[CliConfigSettingDefinition]:
    """The settings of a server without connections (a host that loads the plugin before the connections service exists): the database is a name."""
    return [CliConfigSettingDefinition(key="database", label="Database", description="The name of a database of the databases plugin that keeps definitions, runs, schedules and favorites; empty: in memory (lost on a restart)",
                                   type="string", default="", requires_restart=True, validation=CliConfigValidation(max=64)) if s.key == "database" else s for s in settings()]


async def create_plugin(context: Any) -> Any:
    provider = await context.settings(title="Reports", description="Reports: data, parameters, charts, exports and schedules", settings=settings() if getattr(context, "connections", None) is not None else legacy_settings())

    def text(key: str) -> str:
        return str(provider.value("settings", key) or "").strip()

    def number(key: str, fallback: int) -> int:
        v = provider.value("settings", key)
        return int(v) if isinstance(v, (int, float)) and not isinstance(v, bool) and v > 0 else fallback

    services = context.services
    builder = CliReportsBuilder()
    store = context.options.get("store")
    # The connection the setting names (empty: the default SQL one; none: no database); a server without connections reads the old name
    named = text("database")
    database = chosen_sql_name(getattr(context, "connections", None), named)
    if database and not named and not (context.options.get("databases") or context.services.has("databases")):
        context.logger.warning("reports: the databases plugin is not loaded: reports stay in memory")
        database = ""
    if store is not None:
        builder.use_store(store)
    elif database:
        databases = context.options.get("databases") or (services.get("databases") if services.has("databases") else None)
        if databases is None:
            return context.needs_configuration("the databases plugin (install databases, or add it before reports)")
        builder.use_database(databases, database, **({"table_prefix": str(context.options["table_prefix"])} if context.options.get("table_prefix") else {}))

    def service(name: str) -> Any:
        return services.get(name) if services.has(name) else None

    builder.use_settings(lambda: ReportsSettings(max_rows=number("maxRows", DEFAULT_SETTINGS.max_rows),
                                                 timeout_seconds=number("timeoutSeconds", DEFAULT_SETTINGS.timeout_seconds),
                                                 run_retention_days=number("runRetentionDays", DEFAULT_SETTINGS.run_retention_days)))
    builder.files_dir(text("filesDir") or os.path.join(context.server_data_dir, "reports", "files"))
    if text("linkSecret"):
        builder.link_secret(text("linkSecret"))
    else:
        builder.link_secret_state_dir(context.data_dir)
    builder.use_data_explorer(lambda: service("data-explorer"))
    builder.use_messaging(lambda: service("messaging"))
    builder.use_services(lambda: Services(service, services.has))
    builder.use_jobs(lambda: service("jobs.scheduler"))
    builder.set_audit(context.audit).set_logger(context.logger)
    if context.event_bus is not None:
        builder.set_event_bus(context.event_bus)
    if isinstance(context.options.get("public_base_url", context.options.get("publicBaseUrl")), str):
        builder.public_base_url(context.options.get("public_base_url") or context.options["publicBaseUrl"])
    if context.options.get("background") is False:
        builder.background(False)
    if context.options.get("delivery") is not None:
        builder.use_delivery(context.options["delivery"])
    for id_, handler in (context.options.get("data_sources") or {}).items():
        builder.add_data_source(id_, handler)
    for p in context.options.get("data_providers") or []:
        builder.add_data_provider(p)
    for e in context.options.get("exporters") or []:
        builder.add_exporter(e)
    for r in context.options.get("reports") or []:
        builder.add_report(r)
    builder.state_dir(context.data_dir)
    builder.use_definition_settings(lambda: {
        "files": [str(p) for p in (provider.value("settings", "definitionFiles") or []) if isinstance(p, str)],
        "directory": text("definitionDirectory"),
        "urls": [str(u) for u in (provider.value("settings", "definitionUrls") or []) if isinstance(u, str)],
        "token": text("definitionUrlToken"), "mode": text("definitionMode") or "code", "base_dir": context.server_data_dir,
        "cache_dir": os.path.join(context.data_dir, "definition-sources"),
    })
    for src in context.options.get("definition_sources", context.options.get("definitionSources")) or []:
        builder.add_definition_source(src)
    # Plugins that loaded before reports share their providers and a registration function; the ones after it use the shared service
    for pid in ("jobs", "audit", "users"):
        shared = service(f"{REPORTS_PROVIDERS_PREFIX}{pid}")
        for p in (shared if isinstance(shared, (list, tuple)) else [shared] if shared is not None else []):
            builder.add_data_provider(p)
        shared_sources = service(f"{REPORTS_SOURCES_PREFIX}{pid}")
        for src in (shared_sources if isinstance(shared_sources, (list, tuple)) else [shared_sources] if shared_sources is not None else []):
            builder.add_definition_source(src)
        register = service(f"{REPORTS_DEFINITIONS_PREFIX}{pid}")
        if callable(register):
            builder.on_start(register)
    configure = context.options.get("configure")
    if callable(configure):
        configure(builder)
    result = builder.build()
    await result.start()
    # The flow step reports.generate, for the flows plugin (read when it mounts and on server:plugins-changed)
    from .flow_steps import create_reports_flow_steps

    services.set("flows.steps:reports", create_reports_flow_steps(lambda: result.service))
    if callable(context.provide):
        context.provide("reports", result.service)
    else:
        services.set("reports", result.service)
    return result
