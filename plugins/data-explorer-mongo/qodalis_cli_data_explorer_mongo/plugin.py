"""The MongoDB data explorer source's entry point (``qodalis_cli.plugins``): one source of the data explorer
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
    id="data-explorer-mongo", package="qodalis-cli-server-plugin-data-explorer-mongo", title="Data explorer: MongoDB", icon="🍃",
    optional={"data-explorer": "*"},
)

#: Loads after the data explorer's own entry.
order = CLI_PLUGIN_LOAD_ORDER.SOURCE


def _create(v: dict[str, Any], context: Any) -> Any:
    from .mongo_provider import MongoDataExplorerProvider

    return MongoDataExplorerProvider(str(v["connectionString"]), str(v["database"]))


ENTRY = DataExplorerSourceEntry(
    title="Data explorer: MongoDB",
    name="mongo",
    description="MongoDB database",
    language=DataExplorerLanguage.JSON,
    output=DataExplorerOutputFormat.JSON,
    connection=[
        connection_setting("e.g. mongodb://user:password@host:27017"),
        CliConfigSettingDefinition(key="database", label="Database", description="The database queried", type="string",
                                   required=True, default="", requires_restart=True),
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
    from .mongo_provider import MongoDataExplorerProvider

    return MongoDataExplorerProvider(connection_string_of(connection, "connectionString"), str(connection.settings.get("database") or ""))


async def _check(provider: Any) -> None:
    await probe_data_explorer_objects(provider, SOURCE_TYPE)


#: What opens a source on a MongoDB connection.
SOURCE_TYPE = DataExplorerSourceType(
    type="mongodb",
    title="MongoDB",
    connection_types=['mongodb'],
    language=DataExplorerLanguage.JSON,
    kind="document",
    default_output_format=DataExplorerOutputFormat.JSON,
    create=_create_source,
    check=_check,
)


async def create_plugin(context: Any) -> Any:
    return await create_source_type_plugin(
        context, SOURCE_TYPE, title="Data explorer: MongoDB", legacy_entry=ENTRY, default_name="mongo", default_description="MongoDB database",
        legacy_source={
            "nameFrom": "name", "nameDefault": "mongo", "descriptionFrom": "description",
            "options": {"readOnly": "readOnly", "timeoutMs": "timeoutMs", "maxRows": "maxRows"},
            "connection": {"from": "connectionString", "type": "mongodb", "nameFrom": "name", "extra": {"database": "database"}},
        },
    )
