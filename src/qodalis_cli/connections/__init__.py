"""The connections service: named, typed ways to reach a database, Redis or a broker; one default per kind; secret fields in the vault."""

from .cli_connections import CliConnections, connection_name_problem
from .connections_command import CliConnectionsCommandProcessor
from .connections_controller import (
    CONNECTION_CHOICE_PERMISSIONS, CONNECTIONS_READ, CONNECTIONS_WRITE, CliConnectionsApiOptions, connection_audit_entry, create_connections_router,
)
from .connection_probe import check_reachable, scrub_message
from .connection_settings import ConnectionHook, create_connection_hook, settings_using_connection
from .connection_stores import ConfigStoreConnectionStore, JsonFileConnectionStore
from .connection_upgrade import CliLegacySources, legacy_connection_settings, upgrade_plugin_settings
from .connection_types import builtin_connection_types, compose_connection_string, with_field_defaults

__all__ = [
    "CliConnectionsCommandProcessor",
    "CONNECTION_CHOICE_PERMISSIONS",
    "CONNECTIONS_READ",
    "CONNECTIONS_WRITE",
    "CliConnectionsApiOptions",
    "connection_audit_entry",
    "create_connections_router",
    "CliConnections",
    "connection_name_problem",
    "check_reachable",
    "scrub_message",
    "ConnectionHook",
    "create_connection_hook",
    "settings_using_connection",
    "ConfigStoreConnectionStore",
    "JsonFileConnectionStore",
    "CliLegacySources",
    "legacy_connection_settings",
    "upgrade_plugin_settings",
    "builtin_connection_types",
    "compose_connection_string",
    "with_field_defaults",
]
