"""A request body read with a cap (1 MB, the limit of ``express.json`` in the Node server)."""

from __future__ import annotations

from typing import Any, Optional

import re

#: What a JSON body may be: 1 MB, the limit of ``express.json`` in the Node server (which answers 413 ``{ error: "request body too large" }``).
MAX_JSON_BODY_BYTES = 1024 * 1024

#: The two vault routes whose own limit is larger than 1 MB, which Node's parser would refuse first (its checks there never run); here they keep working as before:
#: an import's ``content`` is at most 1,000,000 characters (2 MB leaves room for JSON escapes), a restore's ``file`` at most 2,000,000 (3 MB).
_LARGER = (
    (re.compile(r"^/api/(?:v\d+/)?qcli/secrets/import(?:/preview)?/?$", re.IGNORECASE), 2 * 1024 * 1024),
    (re.compile(r"^/api/(?:v\d+/)?qcli/secrets/restore(?:/preview)?/?$", re.IGNORECASE), 3 * 1024 * 1024),
)


def body_limit_for(path: str) -> int:
    """The most a JSON body may hold on this path."""
    for pattern, limit in _LARGER:
        if pattern.match(path):
            return limit
    return MAX_JSON_BODY_BYTES


class RequestBodyTooLarge(Exception):
    """A request body over the limit: answered 413 ``{ error: "request body too large" }`` by the handler installed in ``create_cli_server``."""


async def read_capped(request: Any, limit: Optional[int] = None) -> bytes:
    """The body, read in pieces and refused as soon as it passes ``limit`` bytes (a declared ``Content-Length`` over it is refused before any read)."""
    if limit is None:
        limit = body_limit_for(request.url.path)
    declared = request.headers.get("content-length")
    if declared is not None and declared.isdigit() and int(declared) > limit:
        raise RequestBodyTooLarge()
    chunks: list[bytes] = []
    size = 0
    async for chunk in request.stream():
        size += len(chunk)
        if size > limit:
            raise RequestBodyTooLarge()
        chunks.append(chunk)
    return b"".join(chunks)


def declares_json(request: Any) -> bool:
    """True when the request declares ``application/json`` (parameters such as ``charset`` ignored, any case): the only type Node's ``express.json`` parses, so
    a body of any other type, or of none, is an empty body to the controllers."""
    return str(request.headers.get("content-type", "")).split(";", 1)[0].strip().lower() == "application/json"
