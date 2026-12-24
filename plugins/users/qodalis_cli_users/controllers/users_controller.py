"""Users controller — ``/users`` (CRUD, permissions, password)."""

from __future__ import annotations

from typing import Callable

from fastapi import APIRouter, Depends, Query, Request, Response

from .._paging import PagingError, matches, parse_page, slice_page

from ..errors import bad_request, error_response, forbidden, not_found
from ..models import (
    now_ms,
    CreateUserRequest,
    PasswordChangeRequest,
    UpdateUserRequest,
    User,
    VerifyPasswordRequest,
)
from ..permissions import USERS_CREATE, USERS_DELETE, USERS_READ, USERS_UPDATE
from ..services.auth_service import AuthContext, AuthService
from ..services.users_service import UsersService
from ._routing import collection, new_router, store_write

MANAGED_BY_HOST = "Authentication is managed by the host application"
API_TOKENS_CANNOT_CHANGE_PASSWORDS = "forbidden: API tokens cannot change passwords"


def create_users_router(
    auth_service: AuthService,
    users_service: UsersService,
    get_auth: Callable,
    require_permission: Callable[[str], Callable],
    get_auth_pending: Callable | None = None,
) -> APIRouter:
    get_auth_pending = get_auth_pending or get_auth
    router = new_router("/users", "users")
    user_store = auth_service.user_store
    external = auth_service.external_auth
    user_write = store_write(auth_service, users=True)

    async def load_target(id_or_name: str, ctx: AuthContext, permission: str, *, allow_self: bool) -> User:
        """Resolve the target user, enforcing ``permission`` (or self).

        Callers lacking the permission get 403 rather than 404 so user
        existence is not leaked to them.
        """
        target = await user_store.get_user(id_or_name)
        allowed = ctx.can(permission) or (allow_self and ctx.is_self(target))
        if not allowed:
            raise forbidden(f"missing permission: {permission}")
        if target is None:
            raise not_found(f"user not found: {id_or_name}")
        return target

    @collection(router, "GET")
    async def list_users(
        request: Request,
        query: str | None = None,
        skip: int = Query(default=0, ge=0),
        take: int | None = Query(default=None, ge=0),
        ctx: AuthContext = Depends(require_permission(USERS_READ)),
    ):
        paging = parse_page(request.query_params)
        if paging is None:
            users = await users_service.list_users(query, skip, take)
            return [u.to_dict() for u in users]
        params = request.query_params
        disabled = params.get("disabled")
        if disabled not in (None, "", "true", "false"):
            raise PagingError("disabled must be true or false", "disabled")
        group = (params.get("group") or "").strip().lower()
        q = params.get("q") if params.get("q") is not None else query
        rows = [
            u for u in await users_service.users.get_users()
            if matches(q, u.name, u.email, *(u.groups or []))
            and (not group or group in [g.lower() for g in (u.groups or [])])
            and (not disabled or bool(u.disabled) == (disabled == "true"))
        ]
        rows.sort(key=lambda u: (u.name.lower(), u.name))
        page = slice_page(rows, *paging)
        page["items"] = [u.to_dict() for u in page["items"]]
        return page

    @router.get("/stats")
    async def users_stats(ctx: AuthContext = Depends(require_permission(USERS_READ))):
        now = now_ms()
        day = 24 * 60 * 60 * 1000
        users = await user_store.get_users()
        groups = await auth_service.group_store.get_groups()
        live = []
        for session in await auth_service.session_store.get_active_sessions():
            if not auth_service.is_expired(session):
                live.append(session)
        return {
            "users": len(users),
            "disabled": sum(1 for u in users if u.disabled),
            "activeLast7Days": sum(1 for u in users if u.last_login_at is not None and now - u.last_login_at <= 7 * day),
            "neverSignedIn": sum(1 for u in users if u.last_login_at is None),
            "newLast30Days": sum(1 for u in users if now - u.created_at <= 30 * day),
            "mustChangePassword": sum(1 for u in users if u.must_change_password),
            "groups": len(groups),
            "customGroups": sum(1 for g in groups if not users_service._is_built_in(g)),
            "sessions": len(live),
            "usersWithSessions": len({s.user_id for s in live}),
        }

    @collection(router, "POST", status_code=201, dependencies=user_write)
    async def create_user(
        body: CreateUserRequest,
        ctx: AuthContext = Depends(require_permission(USERS_CREATE)),
    ):
        user = await users_service.create_user(
            ctx,
            name=body.name,
            email=body.email,
            groups=body.groups,
            password=body.password,
            disabled=body.disabled,
            home_dir=body.homeDir,
            data=body.data,
        )
        return user.to_dict()

    @router.get("/{id_or_name}")
    async def get_user(id_or_name: str, ctx: AuthContext = Depends(get_auth)):
        target = await load_target(id_or_name, ctx, USERS_READ, allow_self=True)
        return target.to_dict()

    @router.get("/{id_or_name}/permissions")
    async def get_user_permissions(id_or_name: str, ctx: AuthContext = Depends(get_auth)):
        target = await load_target(id_or_name, ctx, USERS_READ, allow_self=True)
        groups = list(target.groups or [])
        return {
            "userId": target.id,
            "groups": groups,
            "permissions": await auth_service.effective_permissions(groups),
        }

    @router.put("/{id_or_name}", dependencies=user_write)
    async def update_user(
        id_or_name: str,
        body: UpdateUserRequest,
        ctx: AuthContext = Depends(get_auth),
    ):
        target = await load_target(id_or_name, ctx, USERS_UPDATE, allow_self=True)
        if not ctx.can(USERS_UPDATE):
            # Self-service: only email and data may change.
            restricted = [
                f for f, v in (
                    ("name", body.name),
                    ("groups", body.groups),
                    ("disabled", body.disabled),
                    ("homeDir", body.homeDir),
                ) if v is not None
            ]
            if restricted:
                raise forbidden(f"missing permission: {USERS_UPDATE}")
        user = await users_service.update_user(
            ctx,
            target,
            name=body.name,
            email=body.email,
            groups=body.groups,
            disabled=body.disabled,
            home_dir=body.homeDir,
            data=body.data,
        )
        return user.to_dict()

    @router.delete("/{id_or_name}", status_code=204, dependencies=user_write)
    async def delete_user(
        id_or_name: str,
        ctx: AuthContext = Depends(require_permission(USERS_DELETE)),
    ):
        target = await load_target(id_or_name, ctx, USERS_DELETE, allow_self=False)
        await users_service.delete_user(ctx, target)
        return Response(status_code=204)

    if external:
        @router.put("/{id_or_name}/password")
        async def change_password_external(id_or_name: str):
            return error_response(501, MANAGED_BY_HOST)

        @router.post("/{id_or_name}/verify-password")
        async def verify_password_external(id_or_name: str):
            return error_response(501, MANAGED_BY_HOST)

        return router

    @router.put("/{id_or_name}/password", status_code=204, dependencies=user_write)
    async def change_password(
        id_or_name: str,
        body: PasswordChangeRequest,
        request: Request,
        ctx: AuthContext = Depends(get_auth_pending),
    ):
        if ctx.api_token is not None:
            raise forbidden(API_TOKENS_CANNOT_CHANGE_PASSWORDS)
        target = await user_store.get_user(id_or_name)
        is_self = ctx.is_self(target)
        # While a password change is pending only the own password may change.
        if not is_self:
            auth_service.ensure_password_changed(ctx)
        target = await load_target(id_or_name, ctx, USERS_UPDATE, allow_self=True)
        password = body.password if body.password is not None else body.newPassword
        if password is None:
            raise bad_request("password is required")
        if is_self:
            auth_service.check_rate_limit(request)
        # A user created by an external sign-in has no password to prove: they may set one with their session
        if is_self and (not ctx.can(USERS_UPDATE) or ctx.must_change_password) and await auth_service.has_password(target.id):
            if not body.currentPassword:
                raise bad_request("currentPassword is required")
            if not await auth_service.check_password_attempt(ctx, target, body.currentPassword):
                raise forbidden("current password is incorrect")
        await users_service.change_password(ctx, target, password, temporary=body.temporary)
        return Response(status_code=204)

    @router.post("/{id_or_name}/verify-password")
    async def verify_password(
        id_or_name: str,
        body: VerifyPasswordRequest,
        request: Request,
        ctx: AuthContext = Depends(get_auth),
    ):
        target = await load_target(id_or_name, ctx, USERS_UPDATE, allow_self=True)
        await auth_service.ensure_covers_user(ctx, target)
        auth_service.check_rate_limit(request)
        valid = await auth_service.check_password_attempt(ctx, target, body.password)
        return {"valid": valid}

    return router
