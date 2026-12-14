"""Sessions controller — ``/sessions``.

- ``POST   /sessions``          login (public)
- ``GET    /sessions/current``  current session (authenticated)
- ``DELETE /sessions/current``  logout (authenticated)
- ``GET    /sessions``          list sessions (``sessions:read``)
- ``DELETE /sessions/{id}``     revoke (``sessions:revoke`` or own session)
- ``POST   /sessions/ws-ticket``  single-use WebSocket ticket (authenticated)
"""

from __future__ import annotations

from typing import Callable

from fastapi import APIRouter, Depends, Request, Response

from qodalis_cli_server_abstractions.paging import matches, parse_page, slice_page

from ..errors import error_response, forbidden, not_found
from ..models import LoginRequest, SessionMetadata
from ..permissions import SESSIONS_READ, SESSIONS_REVOKE
from ..services.auth_service import AuthContext, AuthService
from ._routing import collection, new_router

MANAGED_BY_HOST = "Authentication is managed by the host application"
NOT_A_SESSION = "not a session"


def create_sessions_router(
    auth_service: AuthService,
    get_auth: Callable,
    require_permission: Callable[[str], Callable],
    ensure_ready: Callable | None = None,
    get_auth_pending: Callable | None = None,
) -> APIRouter:
    get_auth_pending = get_auth_pending or get_auth
    router = new_router("/sessions", "sessions")
    external = auth_service.external_auth

    if external:
        @collection(router, "POST")
        async def login_external():
            return error_response(501, MANAGED_BY_HOST)

        # Declared before DELETE /{session_id} so "current" is not taken as an id.
        @router.delete("/current")
        async def logout_external():
            return error_response(501, MANAGED_BY_HOST)
    else:
        @collection(router, "POST", status_code=201)
        async def login(body: LoginRequest, request: Request):
            if ensure_ready is not None:
                await ensure_ready()
            auth_service.check_rate_limit(request)
            metadata = SessionMetadata(
                remote_address=auth_service.client_ip(request),
                user_agent=request.headers.get("user-agent"),
            )
            result = await auth_service.login(body.username, body.password, metadata)
            return {
                "token": result.token,
                "session": auth_service.session_payload(
                    result.session, result.user, result.permissions,
                ),
            }

        @router.delete("/current", status_code=204)
        async def logout(ctx: AuthContext = Depends(get_auth_pending)):
            if ctx.api_token is not None:
                raise not_found(NOT_A_SESSION)
            if ctx.token:
                await auth_service.logout(ctx.token)
            return Response(status_code=204)

    @router.post("/ws-ticket", status_code=201)
    async def ws_ticket(ctx: AuthContext = Depends(get_auth)):
        ticket, expires_in = auth_service.issue_ticket(ctx)
        return {"ticket": ticket, "expiresIn": expires_in}

    @router.get("/current")
    async def current_session(ctx: AuthContext = Depends(get_auth_pending)):
        if ctx.session is None:
            raise not_found(NOT_A_SESSION)
        return auth_service.session_payload(ctx.session, ctx.user, ctx.permissions)

    @collection(router, "GET")
    async def list_sessions(request: Request, ctx: AuthContext = Depends(require_permission(SESSIONS_READ))):
        paging = parse_page(request.query_params)
        user_filter = (request.query_params.get("user") or "").strip().lower()
        q = request.query_params.get("q")
        result = []
        for session in await auth_service.session_store.get_active_sessions():
            if auth_service.is_expired(session):
                await auth_service.session_store.delete_session_by_id(session.id)
                await auth_service.publish_session_closed(session)
                continue
            user = await auth_service.user_store.get_user(session.user_id)
            listing = session.to_listing_dict(
                auth_service.session_timeout_ms,
                auth_service.max_session_lifetime_ms,
                user_name=user.name if user else None,
                current=ctx.session is not None and session.id == ctx.session.id,
            )
            if paging is not None:
                name = listing.get("userName") or ""
                meta = listing.get("metadata") or {}
                if user_filter and user_filter not in (name.lower(), str(listing.get("userId") or "").lower()):
                    continue
                if not matches(q, name, *[str(v) for v in meta.values() if isinstance(v, (str, int))]):
                    continue
            result.append(listing)
        if paging is None:
            return result
        result.sort(key=lambda s: s["createdAt"], reverse=True)
        return slice_page(result, *paging)

    @router.delete("/{session_id}", status_code=204)
    async def revoke_session(session_id: str, ctx: AuthContext = Depends(get_auth)):
        target = await auth_service.session_store.get_session_by_id(session_id)
        if not target:
            raise not_found(f"session not found: {session_id}")
        if target.user_id != ctx.user.id and not ctx.can(SESSIONS_REVOKE):
            raise forbidden(f"missing permission: {SESSIONS_REVOKE}")
        user = await auth_service.user_store.get_user(target.user_id)
        if user is not None:
            await auth_service.ensure_covers_user(ctx, user)
        await auth_service.revoke_session(
            target, "revoked",
            actor=ctx.user.name,
            actor_id=ctx.user.id,
            username=user.name if user else None,
        )
        return Response(status_code=204)

    return router
