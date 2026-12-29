"""Finds a key given twice in a JSON text.

``json.loads`` keeps the last one silently; the write routes of the vault, the connections and the data explorer sources refuse the body instead, so the
same body means the same on every server.  Looks at the top level of the object and one level down in the values of ``settings`` and ``fields`` (reported as
``settings.host``).  A text that is not JSON answers ``None`` (the route reports that itself).
"""

from __future__ import annotations

import asyncio
import json
import re
from typing import Any, Optional

from .body_limit import body_limit_for

DUPLICATE_KEY_NESTED = ("settings", "fields")
#: The routes whose write bodies may not give a key twice: the vault (with its mounts), the connections and the data explorer sources.
REFUSES_DUPLICATE_KEYS = re.compile(r"^/api/(?:v\d+/)?qcli/(?:secrets|connections|data-explorer/admin/sources)(?:/|$)", re.IGNORECASE)


def find_duplicate_key(text: "str | bytes") -> Optional[str]:
    """The first key given twice (``settings.host`` one level down), or ``None``."""
    # json calls the hook innermost first, so the level of an object is only known afterwards: collect each object's duplicates with its keys' values, then
    # walk the finished tree (the top object is the last hook call)
    def hook(pairs: list) -> Any:
        seen: set = set()
        dup: Optional[str] = None
        out: dict = {}
        for key, value in pairs:
            if key in seen and dup is None:
                dup = key
            seen.add(key)
            out[key] = value
        return _Obj(out, dup, [k for k, _ in pairs])

    try:
        tree = json.loads(text, object_pairs_hook=hook)
    except (ValueError, RecursionError):
        return None
    if not isinstance(tree, _Obj):
        return None
    if tree.dup is not None:
        return tree.dup
    for key in tree.keys:
        value = tree.data[key]
        if key in DUPLICATE_KEY_NESTED and isinstance(value, _Obj) and value.dup is not None:
            return f"{key}.{value.dup}"
    return None


class _Obj:
    __slots__ = ("data", "dup", "keys")

    def __init__(self, data: dict, dup: Optional[str], keys: list) -> None:
        self.data, self.dup, self.keys = data, dup, keys


#: Above this size the parse runs in a thread, so a body near the limit does not hold the event loop.
PARSE_IN_THREAD_BYTES = 64 * 1024


def is_json_content_type(headers: Any) -> bool:
    """``application/json`` or ``application/<x>+json`` (parameters such as ``charset`` ignored), like what ``express.json`` reads."""
    for name, value in headers:
        if name.lower() == b"content-type":
            kind = value.split(b";", 1)[0].strip().lower()
            return kind == b"application/json" or (kind.startswith(b"application/") and kind.endswith(b"+json"))
    return False


class DuplicateKeyMiddleware:
    """Answers 400 ``invalid`` to a write body that gives a key twice, before authentication; every other request passes with its body unchanged.

    Only a JSON body is looked at, and at most :func:`body_limit_for` of it (1 MB; a little more on the vault's import and restore routes) is held: a larger one (declared, or counted while it arrives) is answered 413 without reading the rest.
    A body of another content type passes through untouched and unbuffered."""

    def __init__(self, app: Any) -> None:
        self.app = app

    async def __call__(self, scope: dict, receive: Any, send: Any) -> None:
        if (
            scope["type"] != "http"
            or scope["method"] in ("GET", "DELETE", "HEAD", "OPTIONS")
            or not REFUSES_DUPLICATE_KEYS.match(scope["path"])
            or not is_json_content_type(scope.get("headers", []))
        ):
            await self.app(scope, receive, send)
            return
        limit = body_limit_for(scope["path"])
        for name, value in scope.get("headers", []):
            if name.lower() == b"content-length" and value.isdigit() and int(value) > limit:
                await _answer(send, 413, {"error": "request body too large"})
                return
        messages: list[dict] = []
        chunks: list[bytes] = []
        size = 0
        while True:
            message = await receive()
            messages.append(message)
            if message["type"] != "http.request":
                break
            piece = message.get("body", b"")
            size += len(piece)
            if size > limit:
                await _answer(send, 413, {"error": "request body too large"})
                return
            chunks.append(piece)
            if not message.get("more_body", False):
                break
        body = b"".join(chunks)
        key: Optional[str] = None
        if body:
            key = await asyncio.to_thread(find_duplicate_key, body) if len(body) > PARSE_IN_THREAD_BYTES else find_duplicate_key(body)
        if key is not None:
            await _answer(send, 400, {"error": f"the key {key} is given twice", "code": "invalid", "fields": {key: "given twice"}})
            return
        replay = iter(messages)

        async def replayed() -> dict:
            try:
                return next(replay)
            except StopIteration:
                return await receive()

        await self.app(scope, replayed, send)


async def _answer(send: Any, status: int, content: dict) -> None:
    payload = json.dumps(content).encode()
    await send({"type": "http.response.start", "status": status, "headers": [(b"content-type", b"application/json"), (b"content-length", str(len(payload)).encode())]})
    await send({"type": "http.response.body", "body": payload})
