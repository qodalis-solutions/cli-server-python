"""The origin (``https://host``) of the request being handled, for absolute download links (contract decision 16): set by the
reports routes, the terminal (``command_origin`` of the server) and the MCP tools; empty outside a request."""

from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any, Iterator, Optional

_origin: ContextVar[Optional[str]] = ContextVar("qd_reports_origin", default=None)


def origin_of(request: Any) -> Optional[str]:
    """The origin of an HTTP request (``X-Forwarded-*`` first, the default port dropped), ``None`` when it cannot be told."""
    try:
        from qodalis_server.services.cli_command_executor_service import request_origin

        return request_origin(request)
    except ImportError:  # pragma: no cover - without the server package
        return None


@contextmanager
def using_origin(origin: Optional[str]) -> Iterator[None]:
    token = _origin.set(origin)
    try:
        yield
    finally:
        _origin.reset(token)


def set_origin(origin: Optional[str]) -> None:
    _origin.set(origin)


def current_origin() -> Optional[str]:
    """The origin set by the reports routes or MCP tools, else the terminal's."""
    value = _origin.get()
    if value:
        return value
    try:
        from qodalis_server.services.cli_command_executor_service import command_origin

        return command_origin.get()
    except ImportError:  # pragma: no cover
        return None
