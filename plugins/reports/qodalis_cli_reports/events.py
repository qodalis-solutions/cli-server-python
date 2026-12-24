"""The events the reports plugin publishes (its event catalog entries)."""

from __future__ import annotations

from qodalis_cli_server_abstractions import CliEventDeclaration

REPORTS_EVENTS: list[CliEventDeclaration] = [
    CliEventDeclaration(
        'reports:export-ready', 'A handed-off export is ready (sent to the user who asked)', 'Reports', None,
        sample={'runId': 'r1', 'reportId': 'sales', 'format': 'pdf', 'name': 'sales.pdf'},
    ),
    CliEventDeclaration(
        'reports:export-failed', 'A handed-off export failed (sent to the user who asked)', 'Reports', None,
        sample={'runId': 'r1', 'reportId': 'sales', 'format': 'pdf', 'error': 'boom'},
    ),
    CliEventDeclaration(
        'reports:source-error', 'A report definition source failed to load', 'Reports', None,
        sample={'source': 'files', 'message': 'bad yaml'},
    ),
]
