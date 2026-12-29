"""The events the databases plugin publishes (its event catalog entries)."""

from __future__ import annotations

from qodalis_server_abstractions import QdEventDeclaration, event_fields

DATABASES_EVENTS: list[QdEventDeclaration] = [
    QdEventDeclaration(
        'databases:migration-run', 'A migration run (up or down) finished', 'Databases',
        audience={'permission': 'databases:read'},
        schema=event_fields({'database': 'string', 'run': 'string', 'direction': 'string', 'status': 'string', 'count': 'integer', 'error': 'string'}),
        sample={'database': 'main', 'run': 'r1', 'direction': 'up', 'status': 'completed', 'count': 2},
    ),
]
