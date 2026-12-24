"""The events the admin plugin publishes (its event catalog entries)."""

from __future__ import annotations

from qodalis_cli_server_abstractions import CliEventDeclaration

ADMIN_EVENTS: list[CliEventDeclaration] = [
    CliEventDeclaration(
        'log:entry', 'A server log line was captured', 'Admin', 'logs:read',
        sample={'level': 'information', 'message': 'started'},
    ),
    CliEventDeclaration('console:extensions-changed', 'A Console plugin was installed, updated or removed', 'Admin', 'admin:access'),
    CliEventDeclaration('dashboard:extensions-changed', 'Deprecated alias of console:extensions-changed (same data), published for Consoles before the rename', 'Admin', 'admin:access'),
    CliEventDeclaration('server:plugins-changed', 'A server plugin was installed, updated or removed', 'Admin', 'admin:access'),
]
