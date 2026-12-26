"""The events the admin plugin publishes (its event catalog entries)."""

from __future__ import annotations

from qodalis_cli_server_abstractions import CliEventDeclaration, event_fields

ADMIN_EVENTS: list[CliEventDeclaration] = [
    CliEventDeclaration(
        'log:entry', 'A server log line was captured', 'Admin',
        audience={'permission': 'logs:read'},
        schema=event_fields({'level': 'string', 'message': 'string', 'source': 'string', 'copy': 'string', 'instanceId': 'string'}),
        sample={'level': 'information', 'message': 'started'},
        local=True,
        triggers=False,
    ),
    CliEventDeclaration(
        'log:remote', "A warning or error line of another copy of the server, forwarded so the logs page shows it with the copy's name (at most 20 per second per copy)", 'Admin',
        audience='internal',
        triggers=False,
        history=False,
    ),
    CliEventDeclaration(
        'console:extensions-changed', 'A Console plugin was installed, updated or removed', 'Admin',
        audience={'permission': 'admin:access'},
        schema=event_fields({'action': 'string', 'name': 'string', 'version': 'string', 'id': 'string', 'previousVersion': 'string'}),
    ),
    CliEventDeclaration(
        'dashboard:extensions-changed', 'Legacy name of console:extensions-changed, still published for old Console builds', 'Admin',
        audience={'permission': 'admin:access'},
        schema=event_fields({'action': 'string', 'name': 'string', 'version': 'string', 'id': 'string', 'previousVersion': 'string'}),
    ),
    CliEventDeclaration(
        'server:plugins-changed', 'A server plugin was installed, updated or removed', 'Admin',
        audience={'permission': 'admin:access'},
        schema=event_fields({'action': 'string', 'name': 'string', 'version': 'string', 'id': 'string', 'previousVersion': 'string'}),
        local=True,
    ),
]
