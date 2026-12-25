"""The events the messaging plugin publishes (its event catalog entries)."""

from __future__ import annotations

from qodalis_cli_server_abstractions import CliEventDeclaration, event_fields

MESSAGING_EVENTS: list[CliEventDeclaration] = [
    CliEventDeclaration(
        'messaging:status', 'A message changed status (queued, sent, delivered, bounced, ...)', 'Messaging',
        audience={'permission': 'messaging:read'},
        schema=event_fields({'id': 'string', 'channel': 'string', 'status': 'string'}),
        sample={'id': 'm1', 'channel': 'email', 'status': 'sent'},
    ),
]
