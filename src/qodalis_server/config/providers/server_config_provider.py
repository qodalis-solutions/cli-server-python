"""``server``: the server process (read-only)."""

from __future__ import annotations

import os
import platform
import socket
import sys
import time
from datetime import datetime, timezone

from qodalis_server_abstractions.config import (
    QdConfigEntry,
    QdConfigProviderStorage,
    QdConfigSection,
    IQdConfigProvider,
    format_qd_config_duration,
)


class QdServerConfigProvider(IQdConfigProvider):
    """``server`` (read-only): the server process: platform, Python version,
    server version, environment, process id, host name, OS, start time and
    uptime."""

    id = "server"
    title = "Server"
    description = "The server process (read-only)"
    order = 0
    storage = QdConfigProviderStorage(kind="runtime", description="Read from the running server process", sources=[])

    def __init__(self, version: str) -> None:
        self.version = version
        self._started = time.time()

    def get_sections(self, context: object = None) -> list[QdConfigSection]:
        uptime_seconds = int(time.time() - self._started)
        env = os.environ.get("QD_ENV") or os.environ.get("PYTHON_ENV") or os.environ.get("ENVIRONMENT")
        started_at = datetime.fromtimestamp(self._started, tz=timezone.utc).isoformat(timespec="milliseconds")
        return [QdConfigSection(id="runtime", title="Runtime", entries=[
            QdConfigEntry(key="platform", label="Platform", description="Server platform", type="string", value="python"),
            QdConfigEntry(
                key="platformVersion", label="Platform version", description="Python version",
                type="string", value=sys.version.split()[0],
            ),
            QdConfigEntry(
                key="version", label="Server version", description="Version of qodalis-server",
                type="string", value=self.version,
            ),
            QdConfigEntry(
                key="environment", label="Environment", description="QD_ENV, PYTHON_ENV or ENVIRONMENT",
                type="string", value=env or "development", source="environment" if env else "default",
            ),
            QdConfigEntry(key="pid", label="Process id", description="Process ID", type="number", value=os.getpid()),
            QdConfigEntry(
                key="hostname", label="Host name", description="Name of the machine",
                type="string", value=socket.gethostname(),
            ),
            QdConfigEntry(
                key="os", label="Operating system", description="OS platform and architecture",
                type="string", value=f"{platform.system().lower()} {platform.machine()}",
            ),
            QdConfigEntry(
                key="startedAt", label="Started at", description="When the server started (UTC)",
                type="string", value=started_at.replace("+00:00", "Z"),
            ),
            QdConfigEntry(
                key="uptime", label="Uptime", description="Time since the server started",
                type="duration", value=format_qd_config_duration(uptime_seconds * 1000),
            ),
        ])]
