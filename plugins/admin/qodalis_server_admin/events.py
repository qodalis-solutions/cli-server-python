"""The events the admin plugin publishes (its event catalog entries)."""

from __future__ import annotations

from qodalis_server_abstractions import QdEventDeclaration, event_fields

ADMIN_EVENTS: list[QdEventDeclaration] = [
    QdEventDeclaration(
        'log:entry', 'A server log line was captured', 'Admin',
        audience={'permission': 'logs:read'},
        schema=event_fields({'level': 'string', 'message': 'string', 'source': 'string', 'copy': 'string', 'instanceId': 'string'}),
        sample={'level': 'information', 'message': 'started'},
        local=True,
        triggers=False,
    ),
    QdEventDeclaration(
        'console:extensions-changed', 'A Console plugin was installed, updated or removed', 'Admin',
        audience={'permission': 'admin:access'},
        schema=event_fields({'action': 'string', 'name': 'string', 'version': 'string', 'id': 'string', 'previousVersion': 'string'}),
    ),
    QdEventDeclaration(
        'server:plugins-changed', 'A server plugin was installed, updated or removed', 'Admin',
        audience={'permission': 'admin:access'},
        schema=event_fields({'action': 'string', 'name': 'string', 'version': 'string', 'id': 'string', 'previousVersion': 'string'}),
        local=True,
    ),
]
