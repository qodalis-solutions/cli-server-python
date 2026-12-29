"""The events the docker plugin publishes (its event catalog entries)."""

from __future__ import annotations

from qodalis_server_abstractions import QdEventDeclaration, event_fields

DOCKER_EVENTS: list[QdEventDeclaration] = [
    QdEventDeclaration(
        'docker:operation', 'A long-running Docker operation (compose up, pull, ...) changed state', 'Docker',
        audience={'permission': 'docker:read'},
        schema=event_fields({'id': 'string',
         'kind': 'string',
         'title': 'string',
         'state': 'string',
         'startedAt': 'string',
         'finishedAt': 'string',
         'progress': 'object',
         'message': 'string',
         'error': 'string',
         'log': 'string',
         'user': 'string',
         'host': 'string',
         'result': 'object'}),
    ),
]
