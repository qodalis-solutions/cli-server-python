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
    CliEventDeclaration(
        'messaging:providers-changed',
        'A stored provider was created, changed or deleted: every copy reads the providers again (the one-minute reload stays as the safety net)', 'Messaging',
        audience='internal', triggers=False, history=False,
        schema=event_fields({'id': 'string'}),
        sample={'id': 'smtp'},
    ),
]
