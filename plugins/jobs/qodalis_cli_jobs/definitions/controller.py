"""The API of section 17 (``/api/v1/qcli/jobs/definitions``) over the service: thin, every decision (permissions, limits, errors) is the service's."""

from __future__ import annotations

import functools
import hashlib
import json
from typing import Any, Awaitable, Callable, Optional

from fastapi import APIRouter, Request, Response
from fastapi.responses import JSONResponse

from qodalis_cli_server_abstractions import has_cli_permission

from .errors import JobDefinitionError
from .service import SYSTEM_JOBS_CALLER, JobDefinitionsService, JobsCaller

__all__ = ["DEFINITIONS_PREFIX", "caller_from_auth", "create_job_definitions_router", "terminal_caller"]

DEFINITIONS_PREFIX = "/api/v1/qcli/jobs/definitions"
MAX_YAML_BODY_BYTES = 256 * 1024
#: Key under ``scope["state"]`` where an auth plugin stores the caller (shared with ``qodalis_cli.security``).
AUTH_STATE_KEY = "qcli_auth"


def caller_from_auth(ctx: Any) -> JobsCaller:
    """The caller of an auth context (a request's, a terminal command's, an MCP call's): the user, or without one the system."""
    if ctx is None:
        return SYSTEM_JOBS_CALLER
    user = getattr(ctx, "user", None)
    name = getattr(user, "name", None) if user is not None else getattr(ctx, "user_name", None)
    user_id = getattr(user, "id", None) if user is not None else getattr(ctx, "user_id", None)
    permissions = getattr(ctx, "permissions", None)
    can = getattr(ctx, "can", None)
    if callable(can):
        check: Callable[[str], bool] = lambda p: bool(can(p))  # noqa: E731
    else:
        check = lambda p: has_cli_permission(permissions, p)  # noqa: E731
    groups = getattr(ctx, "groups", None)
    token_id = getattr(ctx, "token_id", None)
    return JobsCaller(
        can=check, user_id=str(user_id) if user_id else None, user_name=name or None, permissions=list(permissions) if permissions is not None else None,
        groups=list(groups) if groups else None, token_id=str(token_id) if token_id else None,
    )


def _caller_of(request: Request) -> JobsCaller:
    state = request.scope.get("state")
    ctx = state.get(AUTH_STATE_KEY) if isinstance(state, dict) else (getattr(state, AUTH_STATE_KEY, None) if state is not None else None)
    return caller_from_auth(ctx)


def terminal_caller() -> JobsCaller:
    """The signed-in user running the command, or (a server without sign-in) the system."""
    try:
        from qodalis_cli.services.cli_command_executor_service import command_auth

        ctx = command_auth.get()
    except ImportError:  # pragma: no cover - without the server package
        ctx = None
    return caller_from_auth(ctx)


def _guarded(fn: Callable[..., Awaitable[Any]]) -> Callable[..., Awaitable[Any]]:
    @functools.wraps(fn)
    async def wrapper(*args: Any, **kwargs: Any) -> Any:
        try:
            return await fn(*args, **kwargs)
        except JobDefinitionError as err:
            return JSONResponse(err.to_body(), status_code=err.status)

    return wrapper


async def _body(request: Request, limit: int = 2 * 1024 * 1024) -> dict[str, Any]:
    raw = await request.body()
    if len(raw) > limit:
        raise JobDefinitionError(413, "too_large", "the body is too large" if limit > MAX_YAML_BODY_BYTES else f"the body is at most {MAX_YAML_BODY_BYTES // 1024} KB")
    if not raw.strip():
        return {}
    try:
        value = json.loads(raw)
    except ValueError:
        raise JobDefinitionError(400, "invalid_json", "the body is not valid JSON") from None
    return value if isinstance(value, dict) else {}


def _version_of(value: str) -> Any:
    return int(value) if value.isdigit() else float("nan")


def create_job_definitions_router(service: JobDefinitionsService, ready: Optional[Callable[[], Awaitable[None]]] = None) -> APIRouter:
    router = APIRouter()

    def ok(value: Any, status: int = 200) -> JSONResponse:
        return JSONResponse(value, status_code=status)

    async def started() -> None:
        if ready is not None:
            await ready()

    # The schema depends on the server (flows installed, their steps): the ETag follows its content
    @router.get("/schema")
    @_guarded
    async def schema(request: Request) -> Any:
        await started()
        text = json.dumps(service.schema(_caller_of(request)), ensure_ascii=False, separators=(",", ":"))
        etag = '"' + hashlib.sha1(text.encode()).hexdigest()[:20] + '"'
        headers = {"ETag": etag, "Cache-Control": "private, max-age=0, must-revalidate"}
        if request.headers.get("if-none-match") == etag:
            return Response(status_code=304, headers=headers)
        return Response(content=text, media_type="application/json", headers=headers)

    @router.post("/yaml/check")
    @_guarded
    async def yaml_check(request: Request) -> Any:
        await started()
        return ok(await service.yaml_check(_caller_of(request), await _body(request, MAX_YAML_BODY_BYTES)))

    @router.post("/yaml")
    @_guarded
    async def to_yaml(request: Request) -> Any:
        await started()
        return ok(await service.to_yaml(_caller_of(request), await _body(request, MAX_YAML_BODY_BYTES)))

    @router.post("/import")
    @_guarded
    async def import_yaml(request: Request) -> Any:
        await started()
        return ok(await service.import_yaml(_caller_of(request), await _body(request, MAX_YAML_BODY_BYTES)), 201)

    @router.get("")
    @_guarded
    async def list_(request: Request) -> Any:
        await started()
        return ok(await service.list(_caller_of(request), dict(request.query_params)))

    @router.post("")
    @_guarded
    async def create(request: Request) -> Any:
        await started()
        return ok(await service.create(_caller_of(request), await _body(request)), 201)

    @router.get("/{job_id}")
    @_guarded
    async def get(job_id: str, request: Request) -> Any:
        await started()
        return ok(await service.get(_caller_of(request), job_id))

    @router.put("/{job_id}")
    @_guarded
    async def update(job_id: str, request: Request) -> Any:
        await started()
        return ok(await service.update(_caller_of(request), job_id, await _body(request)))

    @router.delete("/{job_id}")
    @_guarded
    async def delete(job_id: str, request: Request) -> Any:
        await started()
        await service.remove(_caller_of(request), job_id)
        return Response(status_code=204)

    @router.post("/{job_id}/test")
    @_guarded
    async def test(job_id: str, request: Request) -> Any:
        await started()
        body = await _body(request)
        return ok(await service.test(_caller_of(request), job_id, {"params": body.get("params")}))

    @router.get("/{job_id}/versions")
    @_guarded
    async def versions(job_id: str, request: Request) -> Any:
        await started()
        return ok(await service.versions(_caller_of(request), job_id, dict(request.query_params)))

    @router.get("/{job_id}/versions/{n}")
    @_guarded
    async def version(job_id: str, n: str, request: Request) -> Any:
        await started()
        number = _version_of(n)
        if number != number:
            raise JobDefinitionError.not_found("version")
        return ok(await service.version(_caller_of(request), job_id, number))

    @router.post("/{job_id}/versions/{n}/restore")
    @_guarded
    async def restore(job_id: str, n: str, request: Request) -> Any:
        await started()
        number = _version_of(n)
        if number != number:
            raise JobDefinitionError.not_found("version")
        return ok(await service.restore(_caller_of(request), job_id, number))

    return router
