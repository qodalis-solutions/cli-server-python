"""What a failed connection attempt says, in a sentence: ``connection refused (localhost:5432)``, ``host not found (name)``, ``timed out after N s``,
``authentication failed for user X``.  Never the text of a connection string or a password."""

from __future__ import annotations

import asyncio
import errno
import re
import socket
from dataclasses import dataclass
from typing import Any, Optional

from .connections import CliResolvedConnection

__all__ = ["ConnectionTarget", "connection_target", "describe_connection_error", "preflight_connection"]

#: Where a connection points: what a test message names.


@dataclass(frozen=True)
class ConnectionTarget:
    host: str
    port: int
    user: Optional[str] = None


_DEFAULT_PORTS = {"postgres": 5432, "mysql": 3306, "mssql": 1433, "mongodb": 27017, "redis": 6379, "elasticsearch": 9200, "rabbitmq": 5672}


def _text(value: Any) -> str:
    return value if isinstance(value, str) else "" if value is None else str(value)


def _port(value: Any) -> int:
    try:
        return int(float(value)) if value not in (None, "") else 0
    except (TypeError, ValueError):
        return 0


def connection_target(connection: CliResolvedConnection) -> Optional[ConnectionTarget]:
    """The host, port and user of a resolved connection: its fields, else the URL of its connection string or ``node``.  ``None`` for a file (sqlite)."""
    from urllib.parse import unquote, urlsplit

    s = connection.settings
    user = _text(s.get("username")) or _text(s.get("user")) or None
    host = _text(s.get("host"))
    if host:
        return ConnectionTarget(host=host[1:-1] if host.startswith("[") and host.endswith("]") else host, port=_port(s.get("port")) or _DEFAULT_PORTS.get(connection.type, 0), user=user)
    for candidate in (connection.connection_string, _text(s.get("node")), _text(s.get("connectionString"))):
        if not candidate:
            continue
        try:
            url = urlsplit(candidate)
            if not url.hostname or not url.scheme:
                continue
            scheme_port = 443 if url.scheme == "https" else 80 if url.scheme == "http" else 0
            from_url = unquote(url.username or "")
            return ConnectionTarget(host=url.hostname, port=(url.port or 0) or _DEFAULT_PORTS.get(connection.type, 0) or scheme_port, user=user or from_url or None)
        except ValueError:
            continue
    return None


_AUTH = re.compile(
    r"password authentication failed|access denied|login failed|authentication failed|authentication error|wrongpass|invalid password|invalid username-password|"
    r"access_refused|unauthori[sz]ed|status code 401|\b401\b|auth.*required|noauth|authentication required", re.IGNORECASE)
_TIMEOUT = re.compile(r"timed? ?out|timeout", re.IGNORECASE)
_REFUSED = re.compile(r"connection refused|connect call failed|errno (61|111)\b|\[errno (61|111)\]", re.IGNORECASE)
_NOT_FOUND = re.compile(r"name or service not known|nodename nor servname|getaddrinfo failed|temporary failure in name resolution|no address associated", re.IGNORECASE)
_UNREACHABLE = re.compile(r"no route to host|network is unreachable", re.IGNORECASE)
_RESET = re.compile(r"connection reset|broken pipe|connection closed|server closed the connection", re.IGNORECASE)


def _flatten(err: Any) -> list[Any]:
    """The error and, for an exception group, every error inside (Python's error for a refused connection to ``localhost`` may be a group)."""
    out = [err]
    for inner in getattr(err, "exceptions", None) or []:
        out.extend(_flatten(inner))
    return out


def _kind(err: Any) -> str:
    """What the error is, by its type and errno, then by its message (drivers wrap OS errors in their own text)."""
    for e in _flatten(err):
        number = getattr(e, "errno", None) if isinstance(e, OSError) else None
        if isinstance(e, ConnectionRefusedError) or number == errno.ECONNREFUSED:
            return "refused"
        if isinstance(e, socket.gaierror):
            return "not_found"
        if number in (errno.EHOSTUNREACH, errno.ENETUNREACH):
            return "unreachable"
        if isinstance(e, (ConnectionResetError, BrokenPipeError)) or number in (errno.ECONNRESET, errno.EPIPE):
            return "reset"
        if isinstance(e, (TimeoutError, asyncio.TimeoutError, socket.timeout)) or number == errno.ETIMEDOUT:
            return "timeout"
    message = _message(err)
    for kind, pattern in (("refused", _REFUSED), ("not_found", _NOT_FOUND), ("unreachable", _UNREACHABLE), ("timeout", _TIMEOUT), ("auth", _AUTH), ("reset", _RESET)):
        if pattern.search(message):
            return kind
    return ""


def _message(err: Any) -> str:
    if isinstance(err, str):
        return err
    return str(err) if isinstance(err, BaseException) else ""


def describe_connection_error(err: Any, target: Optional[ConnectionTarget] = None, timeout_seconds: Optional[float] = None) -> str:
    """What a failed connection attempt says, in a sentence.  Any other message is kept (callers scrub it); an empty one says the connection could not be opened."""
    kind = _kind(err)
    where = f"{target.host}{f':{target.port}' if target.port else ''}" if target else ""
    if kind == "refused":
        return f"connection refused ({where})" if where else "connection refused"
    if kind == "not_found":
        return f"host not found ({target.host})" if target else "host not found"
    if kind == "unreachable":
        return f"host unreachable ({where})" if where else "host unreachable"
    if kind == "reset":
        return f"connection closed by the server ({where})" if where else "connection closed by the server"
    if kind == "timeout":
        return f"timed out after {timeout_seconds:g} s" if timeout_seconds else "timed out"
    if kind == "auth":
        return f"authentication failed for user {target.user}" if target is not None and target.user else "authentication failed"
    return _message(err).strip() or "the connection could not be opened"


async def preflight_connection(connection: CliResolvedConnection, timeout_ms: float = 5000) -> Optional[str]:
    """Tries a TCP connection to the connection's host and port and answers the readable reason when it fails (``None``: the host answers, or there is no
    host to try).  A tester calls it before reading the driver's own error, which can be empty."""
    target = connection_target(connection)
    if target is None or not target.port:
        return None
    seconds = max(1, round(timeout_ms / 1000))
    try:
        _, writer = await asyncio.wait_for(asyncio.open_connection(target.host, target.port), timeout_ms / 1000)
    except asyncio.TimeoutError:
        return describe_connection_error(asyncio.TimeoutError(), target, seconds)
    except Exception as err:  # noqa: BLE001
        return describe_connection_error(err, target, seconds)
    writer.close()
    try:
        await writer.wait_closed()
    except Exception:  # noqa: BLE001
        pass
    return None
