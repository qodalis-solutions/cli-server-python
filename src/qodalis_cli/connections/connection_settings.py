"""The ``connection`` setting type with the service: which settings use a connection, and the config service's hook (existence and kind, ``resolved``)."""

from __future__ import annotations

from typing import Any, Optional

from qodalis_cli_server_abstractions.config import CliConfigConnectionDeclaration
from qodalis_cli_server_abstractions.connections import CliConnectionUse

from .cli_connections import CliConnections


def _has_connection_settings(provider: Any) -> bool:
    return callable(getattr(provider, "connection_settings", None))


def settings_using_connection(registry: Any, connections: CliConnections, name: str) -> list[CliConnectionUse]:
    """The settings that name the connection, or leave their value empty while it is the default of their kind."""
    uses: list[CliConnectionUse] = []
    for provider in registry.providers:
        if not _has_connection_settings(provider):
            continue
        for s in provider.connection_settings():
            explicit = s["value"] == name
            # an empty value that only falls back to this connection as the default does not name it
            resolved = connections.resolve_declared(s["connection"], "") if not explicit and s["value"] == "" else None
            implicit = resolved is not None and resolved.name == name
            if explicit or implicit:
                uses.append(CliConnectionUse(kind="setting", provider=provider.id, section=s["section"], key=s["key"], requires_restart=bool(s["requiresRestart"]), implicit=implicit))
    return uses


class ConnectionHook:
    """The connections service's part of the ``connection`` setting type: existence and kind on API writes, ``resolved`` in the entry."""

    def __init__(self, connections: CliConnections) -> None:
        self._connections = connections

    def check(self, declaration: CliConfigConnectionDeclaration, value: str) -> Optional[str]:
        if value in ("", "none"):
            return None
        record = self._connections.get(value)
        if record is None:
            return f"there is no connection {value}"
        if declaration.kind and record.kind != declaration.kind:
            return f"{value} is a {record.kind} connection, this setting needs a {declaration.kind} one"
        if declaration.types and record.type not in declaration.types:
            return f"{value} is a {record.type} connection, this setting needs {' or '.join(declaration.types)}"
        return None

    def resolve(self, declaration: CliConfigConnectionDeclaration, value: str) -> Optional[dict[str, Any]]:
        resolved = self._connections.resolve_declared(declaration, value)
        if resolved is None:
            return None
        record = self._connections.get(resolved.name)
        return {"name": resolved.name, "type": resolved.type, "isDefault": record is not None and record.is_default is True}


def create_connection_hook(connections: CliConnections) -> ConnectionHook:
    return ConnectionHook(connections)
