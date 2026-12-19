"""The PostgreSQL data explorer source's entry point (``qodalis_cli.plugins``): one source of the data explorer
(``/api/qcli/data-explorer``, the Console's Data explorer page, the ``data_*`` MCP tools), its connection as settings
(a ``secret``: kept server-side, never returned).  Read-only by default.  Nothing is added until it is configured
(then a restart): until then the plugin needs configuration."""

from __future__ import annotations

from typing import Any

from qodalis_cli_server_abstractions import CLI_PLUGIN_LOAD_ORDER, CliPluginEntryInfo
from qodalis_cli_server_abstractions.config import CliConfigSettingDefinition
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


def settings() -> list[CliConfigSettingDefinition]:
    """Its settings (code options of the same keys are their defaults)."""
    return data_explorer_source_settings(ENTRY)


async def create_plugin(context: Any) -> Any:
    return await create_data_explorer_source(context, ENTRY)
