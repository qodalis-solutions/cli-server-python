"""The events the audit plugin publishes (its event catalog entries)."""

from __future__ import annotations

from qodalis_server_abstractions import QdEventDeclaration, event_fields

AUDIT_EVENTS: list[QdEventDeclaration] = [
    QdEventDeclaration(
        'audit:recorded', 'An entry was written to the audit log', 'Audit',
        audience={'permission': 'audit:read'},
        schema=event_fields({'id': 'string',
         'event': 'string',
         'username': 'string',
         'details': 'string',
         'userId': 'string',
         'actor': 'string',
         'actorId': 'string',
         'target': 'string',
         'properties': 'object',
         'metadata': 'object'}),
        triggers=False,
    ),
]
