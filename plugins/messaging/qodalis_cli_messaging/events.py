"""The events the messaging plugin publishes (its event catalog entries)."""

from __future__ import annotations

from qodalis_cli_server_abstractions import CliEventDeclaration

MESSAGING_EVENTS: list[CliEventDeclaration] = [
    CliEventDeclaration(
        'messaging:status', 'A message changed status (queued, sent, delivered, bounced, ...)', 'Messaging', 'messaging:read',
        sample={'id': 'm1', 'channel': 'email', 'status': 'sent'},
    ),
]
