"""The events the reports plugin publishes (its event catalog entries)."""

from __future__ import annotations

from qodalis_cli_server_abstractions import CliEventDeclaration, event_fields

REPORTS_EVENTS: list[CliEventDeclaration] = [
    CliEventDeclaration(
        'reports:export-ready', 'A handed-off export is ready (sent to the user who asked)', 'Reports',
        audience={'permission': 'reports:admin', 'user': True},
        schema=event_fields({'runId': 'string', 'reportId': 'string', 'format': 'string', 'name': 'string', 'user': 'string'}),
        sample={'runId': 'r1', 'reportId': 'sales', 'format': 'pdf', 'name': 'sales.pdf', 'user': 'ann'},
    ),
    CliEventDeclaration(
        'reports:export-failed', 'A handed-off export failed (sent to the user who asked)', 'Reports',
        audience={'permission': 'reports:admin', 'user': True},
        schema=event_fields({'runId': 'string', 'reportId': 'string', 'format': 'string', 'error': 'string', 'user': 'string'}),
        sample={'runId': 'r1', 'reportId': 'sales', 'format': 'pdf', 'error': 'boom', 'user': 'ann'},
    ),
    CliEventDeclaration(
        'reports:source-error', 'A report definition source failed to load', 'Reports',
        audience={'permission': 'reports:admin'},
        schema=event_fields({'source': 'string', 'message': 'string', 'startup': 'boolean'}),
        sample={'source': 'files', 'message': 'bad yaml', 'startup': False},
    ),
    CliEventDeclaration(
        'reports.schedules.changed', 'The report schedules changed: every copy looks at them again', 'Reports',
        audience='internal',
        local=False,
        triggers=False,
    ),
]
