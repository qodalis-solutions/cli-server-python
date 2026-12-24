"""Console framing: who may put the Console in a frame.

Everything under ``/qcli/admin`` (pages and assets) answers ``Content-Security-Policy: frame-ancestors 'self'`` and
``X-Frame-Options: SAMEORIGIN``.  The ``allow_framing`` origins replace ``'self'`` with ``'self' <origins>`` and drop
``X-Frame-Options`` (it cannot name other origins).
"""

from __future__ import annotations

import re
from typing import Any

_ORIGIN = re.compile(r"^[A-Za-z][A-Za-z0-9+.-]*://[^\s;,'\"]+$")


def checked_framing_origins(origins: Any) -> list[str]:
    """The origins as a clean list (``ValueError`` for anything that is not an origin: no spaces, ``;`` or ``,``)."""
    result: list[str] = []
    for origin in origins or []:
        if not isinstance(origin, str) or not _ORIGIN.match(origin.strip()) or origin.strip().endswith("/"):
            raise ValueError(f"invalid framing origin: {origin}")
        if origin.strip() not in result:
            result.append(origin.strip())
    return result


class FramingHeaders:
    """ASGI middleware adding the framing headers to every HTTP response under ``prefix`` (the Console's pages and
    assets, whichever app serves them)."""

    def __init__(self, app: Any, prefix: str = "/qcli/admin", allow_framing: list[str] | None = None) -> None:
        self.app = app
        self.prefix = "/" + prefix.strip("/")
        origins = list(allow_framing or [])
        self.csp = ("frame-ancestors 'self' " + " ".join(origins)) if origins else "frame-ancestors 'self'"
        self.x_frame_options = None if origins else "SAMEORIGIN"

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        path = scope.get("path", "")
        if scope["type"] != "http" or not (path == self.prefix or path.startswith(self.prefix + "/")):
            await self.app(scope, receive, send)
            return

        async def send_with_headers(message: Any) -> None:
            if message["type"] == "http.response.start":
                headers = [
                    (k, v) for k, v in message.get("headers", [])
                    if k.lower() != b"x-frame-options"
                ]
                headers.append((b"content-security-policy", self.csp.encode("latin-1")))
                if self.x_frame_options is not None:
                    headers.append((b"x-frame-options", self.x_frame_options.encode("latin-1")))
                message = {**message, "headers": headers}
            await send(message)

        await self.app(scope, receive, send_with_headers)
