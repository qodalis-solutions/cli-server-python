import platform
import sys
import time

from qodalis_cli import CliCommandExample, CliCommandProcessor, CliProcessCommand
from qodalis_cli_server_abstractions import CliOutput

#: When the processor module loaded: the uptime counts from here.
_START = time.monotonic()


class CliStatusCommandProcessor(CliCommandProcessor):
    @property
    def command(self) -> str:
        return "status"

    @property
    def description(self) -> str:
        return "Shows server status information"

    @property
    def examples(self) -> list[CliCommandExample]:
        return [
            CliCommandExample("status", "Uptime, version and state of the server"),
        ]

    @property
    def documentation(self) -> str:
        return "Shows how long the server has been running, its version and its current state."

    async def handle_output(self, command: CliProcessCommand, out: CliOutput) -> int:
        """A key-value Server (status Running), Uptime (duration), OS, Python."""
        out.key_value([
            {"key": "Server", "value": "Running", "type": "status", "tones": {"Running": "success"}},
            {"key": "Uptime", "value": int((time.monotonic() - _START) * 1000), "type": "duration"},
            {"key": "OS", "value": f"{platform.system()} {platform.release()}"},
            {"key": "Python", "value": sys.version.split()[0]},
        ])
        return 0
