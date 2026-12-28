"""The connections service: named, typed ways to reach a database, Redis or a broker; one default per kind; secret fields in the vault."""

from .cli_connections import CliConnections, connection_name_problem
from .connection_probe import check_reachable, scrub_message
from .connection_settings import ConnectionHook, create_connection_hook, settings_using_connection
from .connection_stores import ConfigStoreConnectionStore, JsonFileConnectionStore
from .connection_types import builtin_connection_types, compose_connection_string, with_field_defaults

__all__ = [
    "CliConnections",
    "connection_name_problem",
    "check_reachable",
    "scrub_message",
    "ConnectionHook",
    "create_connection_hook",
    "settings_using_connection",
    "ConfigStoreConnectionStore",
    "JsonFileConnectionStore",
    "builtin_connection_types",
    "compose_connection_string",
    "with_field_defaults",
]
