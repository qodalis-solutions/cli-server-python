"""Terminal commands of the reports plugin (placeholder: replaced by the full ``reports`` command)."""

from __future__ import annotations

from qodalis_cli_server_abstractions import CliCommandProcessor, CliOutput, CliProcessCommand


class CliReportsCommandProcessor(CliCommandProcessor):
    command = "reports"
    description = "Reports"
    value_required = False

    def __init__(self, service) -> None:
        self.service = service

    async def handle_output(self, command: CliProcessCommand, out: CliOutput) -> int:
        out.text("reports")
        return 0
