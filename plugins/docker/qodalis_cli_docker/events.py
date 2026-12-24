"""The events the docker plugin publishes (its event catalog entries)."""

from __future__ import annotations

from qodalis_cli_server_abstractions import CliEventDeclaration

DOCKER_EVENTS: list[CliEventDeclaration] = [
    CliEventDeclaration('docker:operation', 'A long-running Docker operation (compose up, pull, ...) changed state', 'Docker', 'docker:read'),
]
