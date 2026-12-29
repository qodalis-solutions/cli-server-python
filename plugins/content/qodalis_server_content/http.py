"""HTTP helpers shared by the admin and the public routes."""

from __future__ import annotations

import functools
import hashlib
import json
from typing import Any, Awaitable, Callable, Optional

from fastapi import Request, Response
from fastapi.responses import JSONResponse

from .common import ContentError, bad
from .service import Actor

#: Key under ``scope["state"]`` where an auth plugin stores the caller (shared with ``qodalis_server.security``).
AUTH_STATE_KEY = "qd_auth"


def auth_context(request: Request) -> Any:
    state = request.scope.get("state")
    if isinstance(state, dict):
        return state.get(AUTH_STATE_KEY)
    return getattr(state, AUTH_STATE_KEY, None) if state is not None else None


def actor_from_auth(ctx: Any, ip: Optional[str] = None) -> Actor:
    """The :class:`Actor` of an auth context (the users plugin's, or a host's); everything is allowed without one."""
    if ctx is None:
        return Actor(ip=ip)
    user = getattr(ctx, "user", None)
    name = getattr(user, "name", None) if user is not None else getattr(ctx, "user_name", None)
    user_id = getattr(user, "id", None) if user is not None else getattr(ctx, "user_id", None)
    can = getattr(ctx, "can", None)
    return Actor(name=name or None, user_id=str(user_id) if user_id else None, can_fn=can if callable(can) else None, ip=ip)


def actor_of(request: Request) -> Actor:
    return actor_from_auth(auth_context(request), request.client.host if request.client else None)


async def json_body(request: Request) -> Any:
    try:
        return await request.json()
    except ValueError:
        raise bad("the body must be JSON") from None


def guarded(fn: Callable[..., Awaitable[Any]]) -> Callable[..., Awaitable[Any]]:
    """Answers a refused request (:class:`ContentError`) with its status and ``{"error", "field"}``."""

    @functools.wraps(fn)
    async def wrapper(*args: Any, **kwargs: Any) -> Any:
        try:
            return await fn(*args, **kwargs)
        except ContentError as exc:
            return JSONResponse(exc.body(), status_code=exc.status, headers={"Cache-Control": "no-store"})

    return wrapper


def etag_of(body: bytes) -> str:
    return '"' + hashlib.sha256(body).hexdigest()[:32] + '"'


def cached(request: Request, body: bytes, content_type: str, max_age: int, status_code: int = 200, shared: bool = True) -> Response:
    """The response with ``ETag`` and ``Cache-Control: public, max-age``; ``304`` when ``If-None-Match`` has the tag.  ``shared`` false: the answer holds the
    request's own scheme and host (no public URL to build it from), so it is sent ``no-store`` and never kept (contract 22)."""
    etag = etag_of(body)
    headers = {"ETag": etag, "Cache-Control": f"public, max-age={max_age}" if shared else "no-store"}
    match = request.headers.get("if-none-match")
    if match:
        wanted = {t.strip().removeprefix("W/") for t in match.split(",")}
        if "*" in wanted or etag in wanted:
            return Response(status_code=304, headers=headers)
    return Response(content=body, status_code=status_code, media_type=content_type, headers=headers)


def json_bytes(value: Any) -> bytes:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
