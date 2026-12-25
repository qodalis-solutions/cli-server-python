"""Qodalis CLI events-database plugin: the server's events over a database of the databases plugin."""

#: The package's icon on the Qodalis Console's plugins page.
__plugin_icon__ = "🗃️"

from .transport import EVENTS_MIGRATION_SOURCE, EVENTS_TABLES, DatabaseEventTransport, events_migrations, table_names

__all__ = ["DatabaseEventTransport", "EVENTS_MIGRATION_SOURCE", "EVENTS_TABLES", "events_migrations", "table_names"]
