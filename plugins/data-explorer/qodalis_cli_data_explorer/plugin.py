"""The data explorer's entry point (``qodalis_cli.plugins``, ``builder.add_plugin``).  The data explorer itself is part
of the server (its API, the Console's page and the ``data_*`` MCP tools are served once a source is added); this
entry sets the rules every source added after it follows (``CLI_PLUGIN_LOAD_ORDER.CORE``, before the sources at
``SOURCE``): read-only for all, a row cap, a rate limit for sources without their own.  Shared as the
``data-explorer.policy`` service, which the server's ``add_data_explorer_provider`` applies.  It also keeps the saved
queries (a JSON file in its data directory, a table of a database of the databases plugin, or memory) and shares the
store as the ``data-explorer.saved-queries`` service, which the server's routes read.

The package comes with the server when the data explorer is used; from the marketplace it is enabled without being
downloaded when the server's environment has it."""

from __future__ import annotations

import asyncio
import os
from typing import Any, Optional

from qodalis_cli_server_abstractions import CLI_PLUGIN_LOAD_ORDER, CliPluginEntryInfo
from qodalis_cli_server_abstractions.config import CliConfigConnectionDeclaration, CliConfigSettingDefinition, CliConfigValidation, add_config_hints
from qodalis_cli_server_abstractions.connections import chosen_sql_name
from qodalis_cli_server_abstractions.data_explorer_types import DataExplorerRateLimit

from .saved_queries.json_store import JsonSavedQueryStore
from .saved_queries.memory_store import MemorySavedQueryStore
from .saved_queries.store import (
    DataExplorerSavedQueryStore,
    SavedQuery,
    SavedQueryFilter,
    SavedQueryInput,
    SavedQueryOwner,
    SavedQueryUpdate,
)

#: The plugin, for ``builder.add_plugin`` (the marketplace's record says it for an installed copy).
plugin = CliPluginEntryInfo(id="data-explorer", package="qodalis-cli-server-plugin-data-explorer", title="Data explorer", icon="🔍")

#: Before its sources.
order = CLI_PLUGIN_LOAD_ORDER.CORE

#: The service the rules are shared as (read by the server when a source is added).
DATA_EXPLORER_POLICY_SERVICE = "data-explorer.policy"

#: The service the saved query store is shared as (read by the server, which mounts the routes); absent when saved
#: queries are off.
DATA_EXPLORER_SAVED_QUERIES_SERVICE = "data-explorer.saved-queries"


def _settings() -> list[CliConfigSettingDefinition]:
    """Its settings (code options of the same keys are their defaults)."""
    restart = {"requires_restart": True}
    return [
        CliConfigSettingDefinition(key="forceReadOnly", label="Read-only for all", description="Every source may only read, whatever its own setting",
                                   type="boolean", default=False, **restart),
        CliConfigSettingDefinition(key="maxRows", label="Rows at most", description="The most rows any source returns; 0: each source its own",
                                   type="number", default=0, validation=CliConfigValidation(min=0, max=1_000_000), **restart),
        CliConfigSettingDefinition(key="rateLimitQueries", label="Queries per window",
                                   description="Per caller and source, for sources without their own limit; 0: none",
                                   type="number", default=0, validation=CliConfigValidation(min=0), **restart),
        CliConfigSettingDefinition(key="rateLimitWindowSeconds", label="Window (seconds)", type="number", default=60,
                                   validation=CliConfigValidation(min=1, max=86400), **restart),
        CliConfigSettingDefinition(key="confirmationSecret", label="Confirmation secret",
                                   description="Signs the tokens that confirm a write. Several server instances behind a load balancer must all have the "
                                               "same value; empty: a key made when the process starts (a restart means confirming again)",
                                   type="secret", default="", **restart),
        CliConfigSettingDefinition(key="savedQueries", label="Saved queries",
                                   description="Where saved queries are kept: auto (the database when one is named, else a file in the plugin data directory), "
                                               "memory, json, database, or off (no saved queries)",
                                   type="enum", default="auto", validation=CliConfigValidation(options=["auto", "memory", "json", "database", "off"]), **restart),
        CliConfigSettingDefinition(key="database", label="Database", type="connection", requires_restart=True,
                                   description="The database that keeps the saved queries (savedQueries: auto or database); empty: the default SQL connection; None: a file in the plugin data directory",
                                   connection=CliConfigConnectionDeclaration(kind="sql", optional=True, none_label="None (saved queries in a file)", legacy={"emptyMeans": "none"})),
    ]


def settings() -> list[CliConfigSettingDefinition]:
    """The settings with the hints of the form: groups, units, placeholders, visibility and choices (keys, defaults and stored values unchanged)."""
    return add_config_hints(_settings(), {
        "maxRows": {"unit": "rows"},
        "rateLimitQueries": {"unit": "queries"},
        "rateLimitWindowSeconds": {"unit": "seconds"},
        "database": {"visible_when": {"key": "savedQueries", "in": ["auto", "database"]}},
    })


def legacy_settings() -> list[CliConfigSettingDefinition]:
    """The settings of a server without connections (a host that loads the plugin before the connections service exists): the database is a name."""
    return [CliConfigSettingDefinition(key="database", label="Database",
                                   description="The name of a database of the databases plugin that keeps the saved queries (savedQueries: auto or database)",
                                   type="string", default="", validation=CliConfigValidation(max=64), requires_restart=True) if s.key == "database" else s for s in settings()]


class DeferredDatabaseStore(DataExplorerSavedQueryStore):
    """A database store that opens when first used: the databases plugin may load after this one (both are ``order`` 30),
    so it is looked up then.  It also keeps ``qodalis-cli-server-plugin-databases`` out of servers that never use the
    database store."""

    kind = "database"

    def __init__(self, open_store: Any) -> None:
        self._open = open_store
        self._opened: Any = None

    async def _store(self) -> DataExplorerSavedQueryStore:
        if self._opened is None:
            self._opened = asyncio.ensure_future(self._open())
        return await self._opened  # type: ignore[no-any-return]

    async def ready(self) -> None:
        await (await self._store()).ready()

    async def list(self, filter: SavedQueryFilter) -> tuple[list[SavedQuery], int]:
        return await (await self._store()).list(filter)

    async def get(self, id: str) -> Optional[SavedQuery]:
        return await (await self._store()).get(id)

    async def create(self, input: SavedQueryInput, owner: SavedQueryOwner) -> SavedQuery:
        return await (await self._store()).create(input, owner)

    async def update(self, id: str, input: SavedQueryInput, expected_version: int) -> SavedQueryUpdate:
        return await (await self._store()).update(id, input, expected_version)

    async def delete(self, id: str) -> bool:
        return await (await self._store()).delete(id)

    async def count_by_owner(self, owner_id: str) -> int:
        return await (await self._store()).count_by_owner(owner_id)


def _database_store(context: Any, name: str) -> DataExplorerSavedQueryStore:
    """The database store on the named database of the databases plugin (the table is made by its migrations)."""

    async def open_store() -> DataExplorerSavedQueryStore:
        try:
            databases = context.options.get("databases") or context.services.get("databases")
            if databases is None:
                raise RuntimeError("the databases plugin is not loaded: add it (builder.add_plugin) or empty the database setting")
            registry = databases if hasattr(databases, "require") else databases.databases
            runner = registry.database(name)
            if runner is None:
                raise RuntimeError(f"unknown database: {name}")
            from .saved_queries.sql_store import SqlSavedQueryStore

            override = context.options.get("table_prefix") or context.options.get("tablePrefix")
            options = runner.options
            store = SqlSavedQueryStore(
                options.connection,
                table_prefix=str(override) if override else options.table_prefix,
                schema=options.schema,
                tables=dict(options.tables or {}),
                history=options,
            )
            if store.migration_source.name not in runner.source_names:
                runner.add_source(store.migration_source)
            await store.ready()
            return store
        except Exception as err:  # noqa: BLE001
            context.logger.warning(f"saved queries: the database store is not usable: {err}")
            raise

    return DeferredDatabaseStore(open_store)


def _saved_query_store(context: Any, mode: str, database: str) -> Optional[DataExplorerSavedQueryStore]:
    """The store the settings ask for (``None``: saved queries are off)."""
    if mode == "off":
        return None
    if mode == "database" or (mode == "auto" and database):
        if database:
            return _database_store(context, database)
        if mode == "database":
            context.logger.warning('saved queries: the setting is "database" but no database is named (setting "database"); using a file')
    if mode == "memory":
        return MemorySavedQueryStore()
    data_dir = getattr(context, "data_dir", None)
    if data_dir:
        return JsonSavedQueryStore(os.path.join(data_dir, "saved-queries.json"), warn=lambda message: context.logger.warning(message))
    return MemorySavedQueryStore()


async def create_plugin(context: Any) -> Any:
    connections = getattr(context, "connections", None)
    provider = await context.settings(title="Data explorer", description="Rules every data explorer source follows", settings=settings() if connections is not None else legacy_settings())

    def num(key: str) -> int:
        value = provider.value("settings", key)
        return int(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else 0

    queries = num("rateLimitQueries")
    context.services.set(DATA_EXPLORER_POLICY_SERVICE, {
        "force_read_only": provider.value("settings", "forceReadOnly") is True,
        "max_rows": num("maxRows"),
        "confirmation_secret": str(provider.value("settings", "confirmationSecret") or ""),
        "rate_limit": DataExplorerRateLimit(queries, max(1, num("rateLimitWindowSeconds") or 60)) if queries > 0 else None,
    })
    store = _saved_query_store(
        context, str(provider.value("settings", "savedQueries") or "auto"),
        # The connection the setting names (empty: the default SQL one; none: no database); a server without connections reads the old name
        chosen_sql_name(connections, str(provider.value("settings", "database") or "").strip()),
    )
    if store is not None:
        context.services.set(DATA_EXPLORER_SAVED_QUERIES_SERVICE, store)
    return None
