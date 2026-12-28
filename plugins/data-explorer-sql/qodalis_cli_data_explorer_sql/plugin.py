"""The SQLite data explorer source's entry point (``qodalis_cli.plugins``): one source of the data explorer
(``/api/qcli/data-explorer``, the Console's Data explorer page, the ``data_*`` MCP tools) over a SQLite file (default
``<data dir>/plugin-data/data-explorer-sql/data.db``).  Read-only by default.

It registers a source type (``SOURCE_TYPE``) and a connection tester.  The sources themselves are made in the Console or with ``data sources add``,
each on a connection by name; the settings it had (one source) are converted once into a connection and a stored source of the same name.  A server
without connections still reads the old settings (``legacy_settings()``)."""

from __future__ import annotations

import os
from typing import Any

from qodalis_cli_server_abstractions import CLI_PLUGIN_LOAD_ORDER, CliPluginEntryInfo
from qodalis_cli_server_abstractions.config import CliConfigSettingDefinition, CliConfigValidation
from qodalis_cli_server_abstractions.data_explorer_sources import (
    DataExplorerSourceType,
    connection_string_of,
    create_source_type_plugin,
    probe_data_explorer_objects,
    probe_data_explorer_provider,
)
from qodalis_cli_server_abstractions.data_explorer_source_entry import (
    DataExplorerSourceEntry,
    create_data_explorer_source,
    data_explorer_source_settings,
)
from qodalis_cli_server_abstractions.data_explorer_types import DataExplorerLanguage, DataExplorerOutputFormat

from .sql_provider import SqlDataExplorerProvider

#: The plugin, for ``builder.add_plugin`` (the marketplace's record says it for an installed copy).  The data explorer's
#: own plugin is optional (a source works without it; with it, its rules apply): loaded first when present.
plugin = CliPluginEntryInfo(
    id="data-explorer-sql", package="qodalis-cli-server-plugin-data-explorer-sql", title="Data explorer: SQLite", icon="🧮",
    optional={"data-explorer": "*"},
)

#: Loads after the data explorer's own entry.
order = CLI_PLUGIN_LOAD_ORDER.SOURCE


def _create(v: dict[str, Any], context: Any) -> Any:
    filename = str(v.get("filename") or "data.db").strip() or "data.db"
    if filename != ":memory:" and not os.path.isabs(filename):
        filename = os.path.join(context.data_dir, filename)
    return SqlDataExplorerProvider(filename)


ENTRY = DataExplorerSourceEntry(
    title="Data explorer: SQLite",
    name="sql",
    description="SQLite database",
    language=DataExplorerLanguage.SQL,
    dialect="sqlite",
    output=DataExplorerOutputFormat.TABLE,
    connection=[
        CliConfigSettingDefinition(
            key="filename", label="SQLite file",
            description="The database file (relative paths from the plugin's data directory; :memory: for none)",
            type="string", default="data.db", requires_restart=True, validation=CliConfigValidation(required=True, max=500),
        ),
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
    from .sql_provider import SqlDataExplorerProvider

    return SqlDataExplorerProvider(connection.connection_string or str(connection.settings.get("file") or ""))


async def _check(provider: Any) -> dict[str, Any]:
    return {"serverVersion": await probe_data_explorer_provider(provider, SOURCE_TYPE, "SELECT sqlite_version()")}


#: What opens a source on a SQLite connection.
SOURCE_TYPE = DataExplorerSourceType(
    type="sqlite",
    title="SQLite",
    connection_types=['sqlite'],
    language=DataExplorerLanguage.SQL,
    dialect="sqlite",
    kind="relational",
    default_output_format=DataExplorerOutputFormat.TABLE,
    create=_create_source,
    check=_check,
)


async def create_plugin(context: Any) -> Any:
    return await create_source_type_plugin(
        context, SOURCE_TYPE, title="Data explorer: SQLite", legacy_entry=ENTRY, default_name="sql", default_description="SQLite database",
        legacy_source={
            "nameFrom": "name", "nameDefault": "sql", "descriptionFrom": "description",
            "options": {"readOnly": "readOnly", "timeoutMs": "timeoutMs", "maxRows": "maxRows"},
            "connection": {"type": "sqlite", "nameFrom": "name", "extra": {"filename": "file"}, "fieldDefaults": {"file": "data.db"}},
        },
    )
