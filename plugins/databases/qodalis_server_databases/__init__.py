"""Qodalis CLI databases plugin: the server's PostgreSQL, MySQL/MariaDB, SQL Server and SQLite databases, their
stats (size, connections, load, largest tables) and their migrations (versioned schema changes applied under a
lock, recorded, and shown, run and rolled back from the Console, the terminal, MCP and the API)."""

from __future__ import annotations

#: The package's icon on the Qodalis Console's plugins page (``QdInstalledPlugin.icon``).
__plugin_icon__ = "🗄️"

from .builder import (
    DATABASES_PERMISSION_ENTRIES,
    DATABASES_PREFIX,
    QdDatabasesBuilder,
    QdDatabasesPlugin,
)
from .connection import (
    SQL_DIALECTS,
    QdSqlConnection,
    QdSqlDialect,
    QdSqlSession,
    qd_database_name,
    mssql_connection,
    mysql_connection,
    postgres_connection,
    sqlite_connection,
)
from .config_store import (
    CONFIG_STORE_MIGRATION_SOURCE,
    SQL_DIALECT_TITLES,
    QdDatabaseConfigStore,
    config_store_migrations,
)
from .controller import create_databases_router
from .commands import CliDatabasesCommandProcessor
from .table_renames import (
    QdTableRenameConflict, rename_old_prefix_tables, rewrite_column, rewrite_config_provider_ids, rewrite_event_types, rewrite_history_sources,
    rewrite_origin_sources, rewrite_outbox_options, rewrite_stored_documents, rewrite_stored_sources,
)
from .dialects import (
    adopt_legacy_table,
    column_exists,
    quote_ident,
    quote_table,
    rename_column,
    rename_table,
    table_exists,
)
from .databases import MIGRATION_RUN_EVENT, DATABASES_READ, DATABASES_MIGRATE, DATABASES_QUERY, QdDatabases, QdSqlConnectionListing
from .outbox import OUTBOX_MIGRATION_SOURCE, QdEventOutbox, outbox_migrations
from .scheduled_events import (
    SCHEDULED_MIGRATION_SOURCE,
    DatabaseScheduledEventStore,
    create_scheduled_events_table,
    is_unique_violation,
    scheduled_events_migrations,
)
from .stats import collect_size, collect_stats
from .runner import (
    QdMigrationDatabaseOptions,
    QdMigrationError,
    QdMigrationRun,
    QdMigrationRunner,
    QdMigrationRunOptions,
    QdMigrationState,
    QdMigrationStatus,
    QdMigrationTrigger,
)
from .sources import QdMigration, QdMigrationSource, QdMigrationStep, CodeSource, SqlFolderSource, code_source, sql_folder_source

__all__ = [
    "SCHEDULED_MIGRATION_SOURCE",
    "DatabaseScheduledEventStore",
    "create_scheduled_events_table",
    "is_unique_violation",
    "scheduled_events_migrations",
    "CONFIG_STORE_MIGRATION_SOURCE",
    "QdDatabaseConfigStore",
    "config_store_migrations",
    "SQL_DIALECT_TITLES",
    "qd_database_name",
    "DATABASES_PERMISSION_ENTRIES",
    "DATABASES_PREFIX",
    "QdDatabasesBuilder",
    "QdDatabasesPlugin",
    "SQL_DIALECTS",
    "QdSqlConnection",
    "QdSqlDialect",
    "QdSqlSession",
    "mssql_connection",
    "mysql_connection",
    "postgres_connection",
    "sqlite_connection",
    "create_databases_router",
    "CliDatabasesCommandProcessor",
    "adopt_legacy_table",
    "QdTableRenameConflict",
    "rename_old_prefix_tables",
    "rewrite_config_provider_ids",
    "rewrite_history_sources",
    "rewrite_origin_sources",
    "rewrite_outbox_options",
    "rewrite_stored_documents",
    "rewrite_event_types",
    "rewrite_column",
    "rewrite_stored_sources",
    "column_exists",
    "quote_ident",
    "quote_table",
    "rename_column",
    "rename_table",
    "table_exists",
    "MIGRATION_RUN_EVENT",
    "DATABASES_READ",
    "DATABASES_MIGRATE",
    "DATABASES_QUERY",
    "QdDatabases", "QdSqlConnectionListing", "QdEventOutbox", "OUTBOX_MIGRATION_SOURCE", "outbox_migrations",
    "collect_size",
    "collect_stats",
    "QdMigrationDatabaseOptions",
    "QdMigrationError",
    "QdMigrationRun",
    "QdMigrationRunner",
    "QdMigrationRunOptions",
    "QdMigrationState",
    "QdMigrationStatus",
    "QdMigrationTrigger",
    "QdMigration",
    "QdMigrationSource",
    "QdMigrationStep",
    "CodeSource",
    "SqlFolderSource",
    "code_source",
    "sql_folder_source",
]
