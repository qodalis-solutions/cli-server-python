"""The events the audit plugin publishes (its event catalog entries)."""

from __future__ import annotations

from qodalis_cli_server_abstractions import CliEventDeclaration

AUDIT_EVENTS: list[CliEventDeclaration] = [
    CliEventDeclaration('audit:recorded', 'An entry was written to the audit log', 'Audit', 'audit:read'),
]
