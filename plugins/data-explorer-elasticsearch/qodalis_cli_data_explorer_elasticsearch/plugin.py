"""The Elasticsearch data explorer source's entry point (``qodalis_cli.plugins``): one source of the data explorer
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
    id="data-explorer-elasticsearch", package="qodalis-cli-server-plugin-data-explorer-elasticsearch", title="Data explorer: Elasticsearch", icon="🔎",
    optional={"data-explorer": "*"},
)

#: Loads after the data explorer's own entry.
order = CLI_PLUGIN_LOAD_ORDER.SOURCE


def _create(v: dict[str, Any], context: Any) -> Any:
    from .elasticsearch_provider import ElasticsearchDataExplorerProvider

    return ElasticsearchDataExplorerProvider(str(v["node"]))


ENTRY = DataExplorerSourceEntry(
    title="Data explorer: Elasticsearch",
    name="elasticsearch",
    description="Elasticsearch database",
    language=DataExplorerLanguage.ELASTICSEARCH,
    output=DataExplorerOutputFormat.JSON,
    connection=[
        connection_setting("e.g. https://user:password@host:9200", key="node", label="Node URL"),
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
    from .elasticsearch_provider import ElasticsearchDataExplorerProvider

    def optional(key: str) -> str | None:
        value = connection.settings.get(key)
        return value if isinstance(value, str) and value else None

    return ElasticsearchDataExplorerProvider(
        str(connection.settings.get("node") or connection.connection_string or ""),
        username=optional("username"), password=optional("password"), api_key=optional("apiKey"),
    )


async def _check(provider: Any) -> None:
    await probe_data_explorer_objects(provider, SOURCE_TYPE)


#: What opens a source on a Elasticsearch connection.
SOURCE_TYPE = DataExplorerSourceType(
    type="elasticsearch",
    title="Elasticsearch",
    connection_types=['elasticsearch'],
    language=DataExplorerLanguage.ELASTICSEARCH,
    kind="search",
    default_output_format=DataExplorerOutputFormat.JSON,
    create=_create_source,
    check=_check,
)


async def create_plugin(context: Any) -> Any:
    return await create_source_type_plugin(
        context, SOURCE_TYPE, title="Data explorer: Elasticsearch", legacy_entry=ENTRY, default_name="elasticsearch", default_description="Elasticsearch database",
        legacy_source={
            "nameFrom": "name", "nameDefault": "elasticsearch", "descriptionFrom": "description",
            "options": {"readOnly": "readOnly", "timeoutMs": "timeoutMs", "maxRows": "maxRows"},
            "connection": {"from": "node", "type": "elasticsearch", "nameFrom": "name"},
        },
    )
