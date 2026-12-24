"""The routes of section 4 under ``/api/v1/qcli/identity``: ``GET /providers``, ``GET /{provider}/start``, ``GET /{provider}/callback``
(public), and for signed-in callers ``GET /links``, ``POST /link-intents``, ``POST /links/confirm``, ``DELETE /links/{provider}`` (the last
three: a session only), and for administrators ``GET /users/{id}/links`` and ``DELETE /users/{id}/links/{provider}``.  Errors answer
``{"error", "code"}`` (the users plugin's shape)."""

from __future__ import annotations

import json
import logging
from typing import Any, Callable, Coroutine
from urllib.parse import quote

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.routing import APIRoute
from qodalis_cli_users import AuthContext, UsersApiError

from .model import PROVIDER_ID_PATTERN
from .service import IDENTITY_PREFIX, IdentityService

logger = logging.getLogger("qcli.plugin.identity")

USERS_READ = "users:read"
USERS_UPDATE = "users:update"
#: ``POST /link-intents``: the body limit (bytes).
BODY_LIMIT = 4096
#: ``POST /links/confirm``: the body limit (bytes).
CONFIRM_BODY_LIMIT = 8192


def _code_for(status: int) -> str:
    return "unauthorized" if status == 401 else "forbidden" if status == 403 else "internal_error" if status >= 500 else "bad_request"


def _json_error(status: int, message: str, code: str) -> JSONResponse:
    return JSONResponse(status_code=status, content={"error": message, "code": code})


class IdentityRoute(APIRoute):
    """Answers every error as ``{"error", "code"}``."""

    def get_route_handler(self) -> Callable[[Request], Coroutine[Any, Any, Response]]:
        original = super().get_route_handler()

        async def handler(request: Request) -> Response:
            try:
                return await original(request)
            except UsersApiError as exc:
                return _json_error(exc.status_code, exc.message, exc.code or _code_for(exc.status_code))
            except RequestValidationError:
                return _json_error(400, "bad request", "bad_request")
            except HTTPException as exc:
                detail = exc.detail if isinstance(exc.detail, str) else "bad request"
                status = exc.status_code
                return _json_error(status, detail if status < 500 else "internal server error", _code_for(status))
            except Exception:  # noqa: BLE001
                logger.exception("[identity] unhandled error")
                return _json_error(500, "internal server error", "internal_error")

        return handler


class _TooLarge(Exception):
    pass


async def _read_limited(request: Request, limit: int) -> bytes:
    """The body, read in chunks and refused past ``limit`` bytes (the Content-Length is checked first, the real size always)."""
    declared = request.headers.get("content-length")
    if declared and declared.isdigit() and int(declared) > limit:
        raise _TooLarge()
    chunks: list[bytes] = []
    size = 0
    async for chunk in request.stream():
        size += len(chunk)
        if size > limit:
            raise _TooLarge()
        chunks.append(chunk)
    return b"".join(chunks)


def _too_large() -> JSONResponse:
    return _json_error(413, "request body too large", "payload_too_large")


def _redirect(location: str, headers: dict[str, str]) -> Response:
    # The address as a header: non-ASCII characters percent-encoded, everything already encoded left alone
    safe = location if location.isascii() else quote(location, safe="!#$&'()*+,/:;=?@[]~%-._")
    return Response(status_code=302, headers={"Location": safe, **headers})


def create_identity_router(service: IdentityService, users: Any) -> APIRouter:
    router = APIRouter(route_class=IdentityRoute)
    guard = users.require_cli_auth

    async def session_guard(ctx: AuthContext = Depends(guard)) -> AuthContext:
        """A session only: an API token (any kind, any scope) never changes the sign-in methods of an account."""
        if ctx.api_token is not None:
            raise UsersApiError(403, "API tokens cannot change sign-in methods", "forbidden")
        return ctx

    def no_store(payload: Any, status: int = 200) -> JSONResponse:
        return JSONResponse(status_code=status, content=payload, headers={"Cache-Control": "no-store"})

    @router.get("/providers")
    async def providers() -> Response:
        return no_store(service.public_info())

    @router.get("/links")
    async def links(ctx: AuthContext = Depends(guard)) -> Response:
        return no_store(await service.links_view(ctx.user.id))

    @router.post("/link-intents")
    async def link_intents(request: Request, ctx: AuthContext = Depends(session_guard)) -> Response:
        try:
            raw = await _read_limited(request, BODY_LIMIT)
        except _TooLarge:
            return _too_large()
        body: Any = {}
        if raw.strip():
            try:
                body = json.loads(raw)
            except ValueError:
                return _json_error(400, "invalid JSON body", "bad_request")
            if not isinstance(body, (dict, list)):
                return _json_error(400, "invalid JSON body", "bad_request")
        provider = body.get("provider") if isinstance(body, dict) else None
        if not isinstance(provider, str) or not PROVIDER_ID_PATTERN.match(provider):
            raise UsersApiError(400, "provider is required", "invalid_provider")
        if service.usable(provider) is None:
            raise UsersApiError(404, "unknown provider", "unknown_provider")
        return no_store(service.create_intent(ctx.user.id, provider))

    @router.post("/links/confirm")
    async def confirm(request: Request, ctx: AuthContext = Depends(session_guard)) -> Response:
        try:
            raw = await _read_limited(request, CONFIRM_BODY_LIMIT)
        except _TooLarge:
            return _too_large()
        body: Any = {}
        if raw.strip():
            try:
                body = json.loads(raw)
            except ValueError:
                return _json_error(400, "invalid JSON body", "bad_request")
            if not isinstance(body, (dict, list)):
                return _json_error(400, "invalid JSON body", "bad_request")
        link = await service.confirm_link(ctx.user.id, ctx.user.name, body.get("code") if isinstance(body, dict) else None, service.client_address(request))
        return no_store({"link": link})

    @router.delete("/links/{provider}")
    async def unlink(provider: str, request: Request, ctx: AuthContext = Depends(session_guard)) -> Response:
        await service.unlink(ctx.user.id, provider, ctx.user.name, ctx.user.id, True, service.client_address(request))
        return Response(status_code=204)

    async def target(user_id: str, ctx: AuthContext, permission: str):
        if not ctx.can(permission):
            raise UsersApiError(403, f"forbidden: missing permission {permission}", "forbidden")
        user = await users.user_store.get_user(user_id)
        if user is None:
            raise UsersApiError(404, "user not found", "user_not_found")
        return user

    @router.get("/users/{user_id}/links")
    async def user_links(user_id: str, ctx: AuthContext = Depends(guard)) -> Response:
        user = await target(user_id, ctx, USERS_READ)
        return no_store(await service.links_view(user.id))

    @router.delete("/users/{user_id}/links/{provider}")
    async def user_unlink(user_id: str, provider: str, request: Request, ctx: AuthContext = Depends(guard)) -> Response:
        user = await target(user_id, ctx, USERS_UPDATE)
        own = user.id == ctx.user.id
        if own and ctx.api_token is not None:
            # The caller's own account: the own unlink's rules (a session only, never the last way to sign in)
            raise UsersApiError(403, "API tokens cannot change sign-in methods", "forbidden")
        if own:
            await service.unlink(user.id, provider, ctx.user.name, ctx.user.id, True, service.client_address(request))
            return Response(status_code=204)
        await service.unlink(user.id, provider, ctx.user.name, ctx.user.id, False, service.client_address(request), ctx)
        return Response(status_code=204)

    @router.get("/{provider}/start")
    async def start(provider: str, request: Request) -> Response:
        result = await service.start(request, provider)
        return _redirect(result.location, {"Cache-Control": "no-store", "Set-Cookie": result.set_cookie})

    @router.get("/{provider}/callback")
    async def callback(provider: str, request: Request) -> Response:
        result = await service.callback(request, provider)
        return _redirect(result.location, {"Cache-Control": "no-store", "Referrer-Policy": "no-referrer", "Set-Cookie": result.clear_cookie})

    return router


__all__ = ["IDENTITY_PREFIX", "create_identity_router"]
