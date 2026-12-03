from __future__ import annotations

from datetime import datetime, timezone

from qodalis_cli import (
    CliCommandParameterDescriptor,
    CliCommandProcessor,
    CliProcessCommand,
    ICliCommandParameterDescriptor,
)
from qodalis_cli_server_abstractions import CliOutput


class CliTimeCommandProcessor(CliCommandProcessor):
    @property
    def command(self) -> str:
        return "time"

    @property
    def description(self) -> str:
        return "Shows the current server date and time"

    @property
    def parameters(self) -> list[ICliCommandParameterDescriptor]:
        return [
            CliCommandParameterDescriptor(
                name="utc",
                description="Show time in UTC",
                required=False,
                type="boolean",
            ),
            CliCommandParameterDescriptor(
                name="format",
                description="Date/time format string",
                required=False,
                type="string",
                aliases=["-f"],
                default_value="%Y-%m-%d %H:%M:%S",
            ),
        ]

    async def handle_output(self, command: CliProcessCommand, out: CliOutput) -> int:
        """``UTC: <ISO 8601 with milliseconds>`` with ``--utc``, else ``Local: <the local time>`` (``--format``)."""
        if "utc" in command.args:
            now = datetime.now(timezone.utc)
            out.text(f"UTC: {now.strftime('%Y-%m-%dT%H:%M:%S.')}{now.microsecond // 1000:03d}Z")
            return 0
        fmt = command.args.get("format", "%Y-%m-%d %H:%M:%S")
        out.text(f"Local: {datetime.now().strftime(str(fmt))}")
        return 0
