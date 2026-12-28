"""The PostgreSQL data explorer source's entry point (``qodalis_cli.plugins``): one source of the data explorer
(``/api/qcli/data-explorer``, the Console's Data explorer page, the ``data_*`` MCP tools), its connection as settings
(a ``secret``: kept server-side, never returned).  Read-only by default.  Nothing is added until it is configured
(then a restart): until then the plugin needs configuration.

It registers a source type (``SOURCE_TYPE``) and a connection tester.  The sources themselves are made in the Console or with ``data sources add``,
each on a connection by name; the settings it had (one source) are converted once into a connection and a stored source of the same name.  A server
without connections still reads the old settings (``legacy_settings()``)."""

from __future__ import annotations

from typing import Any

from qodalis_cli_server_abstractions import CLI_PLUGIN_LOAD_ORDER, CliPluginEntryInfo
from qodalis_cli_server_abstractions.config import CliConfigSettingDefinition
from qodalis_cli_server_abstractions.data_explorer_sources import (
    DataExplorerSourceType,
    connection_string_of,
    create_source_type_plugin,
    probe_data_explorer_objects,
    probe_data_explorer_provider,
)
from qodalis_cli_server_abstractions.data_explorer_source_entry import (
    DataExplorerSourceEntry,
    connection_setting,
    create_data_explorer_source,
    data_explorer_source_settings,
)
from qodalis_cli_server_abstractions.data_explorer_types import DataExplorerLanguage, DataExplorerOutputFormat

#: The plugin, for ``builder.add_plugin`` (the marketplace's record says it for an installed copy).  The data explorer's
#: own plugin is optional (a source works without it; with it, its rules apply): loaded first when present.
plugin = CliPluginEntryInfo(
    id="data-explorer-postgres", package="qodalis-cli-server-plugin-data-explorer-postgres", title="Data explorer: PostgreSQL", icon="🐘",
    optional={"data-explorer": "*"},
)

#: Loads after the data explorer's own entry.
order = CLI_PLUGIN_LOAD_ORDER.SOURCE


def _create(v: dict[str, Any], context: Any) -> Any:
    from .postgres_provider import PostgresDataExplorerProvider

    return PostgresDataExplorerProvider(str(v["connectionString"]))


ENTRY = DataExplorerSourceEntry(
    title="Data explorer: PostgreSQL",
    name="postgres",
    description="PostgreSQL database",
    language=DataExplorerLanguage.SQL,
    dialect="postgres",
    output=DataExplorerOutputFormat.TABLE,
    connection=[
        connection_setting("e.g. postgresql://user:password@host:5432/database"),
    ],
    create=_create,
)


def legacy_settings() -> list[CliConfigSettingDefinition]:
    """The settings it had (one source; code options of the same keys are their defaults): what a server without connections still reads."""
    return data_explorer_source_settings(ENTRY)


def settings() -> list[CliConfigSettingDefinition]:
    """Its settings: none.  A source is made in the Console or with ``data sources add`` and names a connection."""
    return []


def _create_source(connection: Any, source: Any) -> Any:
    from .postgres_provider import PostgresDataExplorerProvider

    return PostgresDataExplorerProvider(connection_string_of(connection))


async def _check(provider: Any) -> dict[str, Any]:
    return {"serverVersion": await probe_data_explorer_provider(provider, SOURCE_TYPE, "SELECT version()")}


#: What opens a source on a PostgreSQL connection.
SOURCE_TYPE = DataExplorerSourceType(
    type="postgres",
    title="PostgreSQL",
    connection_types=['postgres'],
    language=DataExplorerLanguage.SQL,
    dialect="postgres",
    kind="relational",
    default_output_format=DataExplorerOutputFormat.TABLE,
    create=_create_source,
    check=_check,
)


async def create_plugin(context: Any) -> Any:
    return await create_source_type_plugin(
        context, SOURCE_TYPE, title="Data explorer: PostgreSQL", legacy_entry=ENTRY, default_name="postgres", default_description="PostgreSQL database",
        legacy_source={
            "nameFrom": "name", "nameDefault": "postgres", "descriptionFrom": "description",
            "options": {"readOnly": "readOnly", "timeoutMs": "timeoutMs", "maxRows": "maxRows"},
            "connection": {"from": "connectionString", "type": "postgres", "nameFrom": "name"},
        },
    )
