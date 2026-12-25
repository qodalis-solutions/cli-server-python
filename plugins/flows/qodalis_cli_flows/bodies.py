"""Reading a request body up to a limit: the stream is stopped at the limit (413), never buffered whole."""

from __future__ import annotations

import json
from typing import Any

from .errors import FlowsError

__all__ = ["read_limited", "parse_json"]


async def read_limited(request: Any, limit: int, message: str = "the body is too large") -> bytes:
    declared = request.headers.get("content-length")
    if declared is not None and declared.isdigit() and int(declared) > limit:
        raise FlowsError(413, "too_large", message)
    chunks: list[bytes] = []
    size = 0
    async for chunk in request.stream():
        size += len(chunk)
        if size > limit:
            raise FlowsError(413, "too_large", message)
        chunks.append(chunk)
    return b"".join(chunks)


def parse_json(raw: bytes) -> Any:
    """The JSON of ``raw``; ``ValueError`` for text that is not JSON, including a document nested so deep that the parser gives up."""
    try:
        return json.loads(raw)
    except RecursionError:
        raise ValueError("the JSON is nested too deep") from None
