"""The entry point of the events-database plugin (``qodalis_cli.plugins``, ``builder.add_plugin``): the server's events travel over a database of the
databases plugin, so every copy of the server sees the others' events (broadcast) and a group of copies acts once on each event, with retries and dead
letters that survive a restart.  Without the databases plugin (or without the named database) it needs configuration and the server stays on the memory transport."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter

from qodalis_cli_server_abstractions import CliPluginEntryInfo
from qodalis_cli_server_abstractions.config import CliConfigConnectionDeclaration, CliConfigSettingDefinition, CliConfigValidation, add_config_hints
from qodalis_cli_server_abstractions.connections import chosen_sql_name

from .transport import DatabaseEventTransport

#: The plugin, for ``builder.add_plugin(entry, options)``.
plugin = CliPluginEntryInfo(id="events-database", package="qodalis-cli-server-plugin-events-database", title="Events on a database", icon="🗃️", optional={"databases": "*"})

#: After the databases plugin whose database it uses (``CLI_PLUGIN_LOAD_ORDER.CORE`` is 30 there).
order = 40


def _settings() -> list[CliConfigSettingDefinition]:
    restart = {"requires_restart": True}
    return [
        CliConfigSettingDefinition(key="database", label="Database", type="connection", required=True, requires_restart=True,
                                   description="The database that keeps the events, groups and deliveries; empty: the default SQL connection",
                                   connection=CliConfigConnectionDeclaration(kind="sql", optional=True, none_label="None (needs a database)", legacy={"emptyMeans": "main"})),
        CliConfigSettingDefinition(key="pollMs", label="Poll interval (ms)", description="How often a copy looks for events to deliver (a publish in the same process is delivered at once)",
                                   type="number", default=1000, validation=CliConfigValidation(min=50, max=60000), **restart),
        CliConfigSettingDefinition(key="retentionHours", label="Retention (hours)", description="Events older than this that no group still has to deliver are deleted hourly",
                                   type="number", default=72, validation=CliConfigValidation(min=1, max=8760), **restart),
    ]


def settings() -> list[CliConfigSettingDefinition]:
    """The settings with the hints of the form: groups, units, placeholders, visibility and choices (keys, defaults and stored values unchanged)."""
    return add_config_hints(_settings(), {
        "pollMs": {"unit": "ms"},
        "retentionHours": {"unit": "hours"},
    })


def legacy_settings() -> list[CliConfigSettingDefinition]:
    """The settings of a server without connections (a host that loads the plugin before the connections service exists): the database is a name."""
    return [CliConfigSettingDefinition(key="database", label="Database", description="The name of a database of the databases plugin that keeps the events, groups and deliveries",
                                   type="string", default="main", required=True, validation=CliConfigValidation(required=True, max=64), requires_restart=True) if s.key == "database" else s for s in settings()]


class _TransportPlugin:
    """A plugin result without routes: the server takes the transport from it (``event_transport``)."""

    prefix = "/events-database"
    cli_routes = False

    def __init__(self, transport: DatabaseEventTransport) -> None:
        self.router = APIRouter()
        self.event_transport = transport

    def set_cache(self, cache: Any) -> None:
        """The cache the server gives the plugin: the transport's group rows are shown on the Cache tab, stats only (contract 35.4).  The transport never calls the
        cache itself: the plugin passes the function that reads its numbers."""
        from qodalis_cli_server_abstractions.cache import CliLocalCacheRegistration

        cache.register_local(CliLocalCacheRegistration("events-database.groups", "Event group rows", self.event_transport.group_row_stats))


async def create_plugin(context: Any) -> Any:
    provider = await context.settings(title="Events on a database", description="The database the server's events travel over", settings=settings() if getattr(context, "connections", None) is not None else legacy_settings())
    # The connection the setting names (empty: the default SQL one, else the old default name main); a server without connections reads the old name
    named = str(provider.value("settings", "database") or "").strip()
    connections = getattr(context, "connections", None)
    # ``none`` is no database at all: the events stay in memory (needs configuration); empty with no default connection is the old default name main
    if connections is None:
        database = named
    elif named == "none":
        database = ""
    else:
        database = chosen_sql_name(connections, named) or "main"
    databases = context.services.get("databases")
    runner = databases.database(database) if databases is not None and database else None
    if runner is None:
        context.logger.warning("events-database: %s: the events stay in memory",
                               f"the databases plugin has no database named {database or '(none)'}" if databases is not None else "the databases plugin is not loaded")
        return context.needs_configuration(["settings.database: no connection chosen"] if named == "none" else provider.missing_required())

    def number(key: str, fallback: float) -> float:
        value = provider.value("settings", key)
        return float(value) if isinstance(value, (int, float)) and value > 0 else fallback

    history = {"table_prefix": runner.options.table_prefix, "schema": runner.options.schema, "tables": runner.options.tables}
    transport = DatabaseEventTransport(
        runner.options.connection, table_prefix=context.options.get("table_prefix") or runner.options.table_prefix, schema=runner.options.schema, tables=runner.options.tables,
        history=history, poll_ms=number("pollMs", 1000), retention_hours=number("retentionHours", 72),
    )
    try:
        runner.add_source(transport.migration_source)
    except ValueError:
        pass  # already added
    await transport.ready()
    return _TransportPlugin(transport)
