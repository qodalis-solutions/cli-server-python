"""Trying a connection: the message scrubber and what the core does for a type no installed plugin can test (a TCP connection to the host)."""

from __future__ import annotations

import asyncio
from typing import Any, Optional
from urllib.parse import urlsplit

from qodalis_cli_server_abstractions import redact_secret_values, scrub_secrets
from qodalis_cli_server_abstractions.connection_errors import ConnectionTarget, describe_connection_error
from qodalis_cli_server_abstractions.connections import CliConnectionTesterResult, CliConnectionTypeDescriptor, CliResolvedConnection

from .connection_types import _text, enc


def scrub_message(message: Any, secret_values: list[str]) -> str:
    """The message with every credential gone: the connection's own secret values (as typed and percent-encoded), then what ``scrub_secrets`` finds."""
    text = "" if message is None else str(message)
    for value in sorted((v for v in secret_values if v), key=len, reverse=True):
        for form in dict.fromkeys((value, enc(value))):
            text = text.replace(form, "***")
    return redact_secret_values(scrub_secrets(text))


def _strip_brackets(host: str) -> str:
    return host[1:-1] if host.startswith("[") and host.endswith("]") else host


def _address(connection: CliResolvedConnection, descriptor: Optional[CliConnectionTypeDescriptor]) -> Optional[tuple[str, int]]:
    """The host and port a connection points at: its ``host`` and ``port``, else the URL in its connection string or ``node``."""
    s = connection.settings
    default_port = (descriptor.default_port if descriptor is not None else None) or 0
    host = _text(s.get("host"))
    if host:
        try:
            port = int(float(s.get("port"))) if s.get("port") not in (None, "") else 0
        except (TypeError, ValueError):
            port = 0
        return _strip_brackets(host), port or default_port
    for candidate in (connection.connection_string, _text(s.get("node")), _text(s.get("connectionString"))):
        if not candidate:
            continue
        try:
            url = urlsplit(candidate)
            if not url.hostname or not url.scheme:
                continue
            scheme_port = 443 if url.scheme == "https" else 80 if url.scheme == "http" else 0
            return url.hostname, (url.port or 0) or default_port or scheme_port
        except ValueError:
            continue
    return None


async def check_reachable(connection: CliResolvedConnection, descriptor: Optional[CliConnectionTypeDescriptor], timeout_ms: float) -> CliConnectionTesterResult:
    """What the core does for a type no installed plugin can test: opens a TCP connection to the host and port and closes it.  Sign-in is not
    checked, which the result says (``level="reachable"``).  A ``sqlite`` file is not opened either."""
    note = "The host answers; sign-in was not checked: no installed plugin can test this type"
    if connection.type == "sqlite":
        return CliConnectionTesterResult(ok=True, level="reachable", message="The file path is set; the file was not opened: no installed plugin can test this type")
    target = _address(connection, descriptor)
    if target is None or not target[1]:
        return CliConnectionTesterResult(ok=False, message="No host and port to try, and no installed plugin can test this type")
    host, port = target
    try:
        _, writer = await asyncio.wait_for(asyncio.open_connection(host, port), timeout_ms / 1000)
    except asyncio.TimeoutError:
        return CliConnectionTesterResult(ok=False, message=f"timed out after {max(1, round(timeout_ms / 1000))} s ({host}:{port})")
    except OSError as err:
        return CliConnectionTesterResult(ok=False, message=describe_connection_error(err, ConnectionTarget(host, port), max(1, round(timeout_ms / 1000))))
    writer.close()
    try:
        await writer.wait_closed()
    except OSError:
        pass
    return CliConnectionTesterResult(ok=True, level="reachable", message=note)
