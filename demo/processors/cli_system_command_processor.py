from __future__ import annotations

import os
import platform
import time

from qodalis_server import CliCommandProcessor, CliProcessCommand
from qodalis_server import CliCommandExample
from qodalis_server_abstractions import CliOutput

_start_time = time.time()


def _sysconf(name: str) -> int | None:
    try:
        value = os.sysconf(name)
    except (AttributeError, ValueError, OSError):
        return None
    return value if isinstance(value, int) and value >= 0 else None


def _memory() -> tuple[int | None, int | None]:
    """(free, total) bytes of the machine; ``None`` where the platform does not tell."""
    page = _sysconf("SC_PAGE_SIZE")
    if page is None:
        return None, None
    total, free = _sysconf("SC_PHYS_PAGES"), _sysconf("SC_AVPHYS_PAGES")
    return (free * page if free is not None else None), (total * page if total is not None else None)


class CliSystemCommandProcessor(CliCommandProcessor):
    """Command processor that reports server system information."""

    @property
    def command(self) -> str:
        return "system"

    @property
    def description(self) -> str:
        return "Shows server system information"

    @property
    def examples(self) -> list[CliCommandExample]:
        return [
            CliCommandExample("system", "Operating system, CPU and memory of the server"),
        ]

    @property
    def documentation(self) -> str:
        return (
            "Shows the operating system, CPU, memory and runtime of the machine the server runs on."
        )

    async def handle_output(self, command: CliProcessCommand, out: CliOutput) -> int:
        """A key-value Hostname, OS, Architecture, CPU cores (number), Memory free and Memory total (bytes),
        Python, Server uptime (duration)."""
        free, total = _memory()
        out.key_value([
            {"key": "Hostname", "value": platform.node()},
            {"key": "OS", "value": f"{platform.system()} {platform.release()}"},
            {"key": "Architecture", "value": platform.machine()},
            {"key": "CPU cores", "value": os.cpu_count(), "type": "number"},
            {"key": "Memory free", "value": free, "type": "bytes"},
            {"key": "Memory total", "value": total, "type": "bytes"},
            {"key": "Python", "value": platform.python_version()},
            {"key": "Server uptime", "value": int((time.time() - _start_time) * 1000), "type": "duration"},
        ])
        return 0
