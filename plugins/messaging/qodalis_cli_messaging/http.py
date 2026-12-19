"""HTTP helpers of the messaging routes."""

from __future__ import annotations

import functools
import json
from typing import Any, Awaitable, Callable, Optional

from fastapi import Request
from fastapi.responses import JSONResponse

from .model import MessagingError
from .service import SYSTEM_CALLER, MessagingCaller

AUTH_STATE_KEY = "qcli_auth"


def auth_context(request: Request) -> Any:
    state = request.scope.get("state")
    if isinstance(state, dict):
        return state.get(AUTH_STATE_KEY)
    return getattr(state, AUTH_STATE_KEY, None) if state is not None else None


def caller_of(request: Request) -> MessagingCaller:
    """The signed-in user with their permissions, or (a server without sign-in) the system, which may do everything."""
    ctx = auth_context(request)
    if ctx is None:
        return SYSTEM_CALLER
    user = getattr(ctx, "user", None)
    name = getattr(user, "name", None) if user is not None else getattr(ctx, "user_name", None)
    user_id = getattr(user, "id", None) if user is not None else getattr(ctx, "user_id", None)
    can = getattr(ctx, "can", None)
    return MessagingCaller(name=name or None, user_id=str(user_id) if user_id else None, signed_in=True,
                           can_fn=can if callable(can) else (lambda _p: False))


#: The largest JSON body of an ordinary route; sending a message (attachments in base64) takes more.
BODY_LIMIT = 1_048_576
SEND_BODY_LIMIT = 16 * 1_048_576


async def json_body(request: Request, limit: int = BODY_LIMIT) -> Any:
    """The JSON body, read only here (the routes run after the server's sign-in check, so an unauthenticated request is refused
    before anything is buffered); more than ``limit`` bytes: 413."""
    too_large = MessagingError("the body is too large", 413)
    declared = request.headers.get("content-length")
    if declared and declared.isdigit() and int(declared) > limit:
        raise too_large
    chunks: list[bytes] = []
    size = 0
    async for chunk in request.stream():
        size += len(chunk)
        if size > limit:
            raise too_large
        chunks.append(chunk)
    try:
        return json.loads(b"".join(chunks))
    except ValueError:
        raise MessagingError("the body is not valid JSON", 400) from None


def guarded(fn: Callable[..., Awaitable[Any]]) -> Callable[..., Awaitable[Any]]:
    """Answers a refused request (:class:`MessagingError`) with its status and ``{error, field?, position?, line?, column?}``."""

    @functools.wraps(fn)
    async def wrapper(*args: Any, **kwargs: Any) -> Any:
        try:
            return await fn(*args, **kwargs)
        except MessagingError as exc:
            return JSONResponse(exc.body(), status_code=exc.status, headers={"Cache-Control": "no-store"})

    return wrapper
