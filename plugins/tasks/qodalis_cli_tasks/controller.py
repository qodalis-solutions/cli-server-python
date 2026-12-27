"""The tasks API (``/api/v1/qcli/tasks``, spec section 6) over the service: thin, every decision (permissions, limits, errors) is the service's."""

from __future__ import annotations

import functools
import json
from typing import Any, Awaitable, Callable, Optional

from fastapi import APIRouter, Request, Response
from fastapi.responses import JSONResponse

from qodalis_cli_server_abstractions import has_cli_permission, is_flow_caller
from qodalis_cli_server_abstractions.expressions import whole_numbers
from qodalis_cli_server_abstractions.paging import PagingError

from .errors import TasksError
from .model import TASKS_PERMISSIONS, TASKS_PREFIX
from .service import SYSTEM_CALLER, TasksCaller, TasksService

__all__ = ["AUTH_STATE_KEY", "TASKS_PERMISSION_ENTRIES", "TASKS_PREFIX", "caller_from_auth", "caller_of", "create_tasks_router", "tasks_error_response"]

#: Key under ``scope["state"]`` where an auth plugin stores the caller (shared with ``qodalis_cli.security``).
AUTH_STATE_KEY = "qcli_auth"

MAX_BODY_BYTES = 2 * 1024 * 1024

#: The permissions of the plugin (catalog group "Tasks").
TASKS_PERMISSION_ENTRIES = [
    {"name": TASKS_PERMISSIONS["use"], "description": "See and work in the task projects the account is a member of (and the public ones), create projects", "group": "Tasks"},
    {"name": TASKS_PERMISSIONS["admin"], "description": "Every task project, including private ones, delete projects, and the plugin settings", "group": "Tasks"},
]


def auth_context(request: Request) -> Any:
    state = request.scope.get("state")
    if isinstance(state, dict):
        return state.get(AUTH_STATE_KEY)
    return getattr(state, AUTH_STATE_KEY, None) if state is not None else None


def caller_from_auth(ctx: Any) -> TasksCaller:
    """The caller of an auth context (a request's, a terminal command's, an MCP call's): the user, or without one the system, who may do
    everything."""
    if ctx is None:
        return SYSTEM_CALLER
    user = getattr(ctx, "user", None)
    name = getattr(user, "name", None) if user is not None else getattr(ctx, "user_name", None)
    user_id = getattr(user, "id", None) if user is not None else getattr(ctx, "user_id", None)
    permissions = getattr(ctx, "permissions", None)
    can = getattr(ctx, "can", None)
    if callable(can):
        check: Callable[[str], bool] = lambda p: bool(can(p))  # noqa: E731
    else:
        check = lambda p: has_cli_permission(permissions, p)  # noqa: E731
    # A command or a tool that a step of a flow runs: the flow is the caller (its memberships, "Flow: <name>", one level deeper), not an account
    flow = getattr(ctx, "flow", None) if is_flow_caller(ctx) else None
    if flow:
        return TasksCaller(can=check, user_name=f"flow:{flow['name']}", permissions=list(permissions) if permissions is not None else None, flow=dict(flow))
    return TasksCaller(can=check, user_id=str(user_id) if user_id else None, user_name=name or None, permissions=list(permissions) if permissions is not None else None)


def caller_of(request: Request) -> TasksCaller:
    return caller_from_auth(auth_context(request))


def tasks_error_response(err: Exception) -> Optional[JSONResponse]:
    """Answers a :class:`TasksError` as ``{ error, message, field?, ...details }`` and a paging error as 400; None for anything else (the
    server's handler takes it)."""
    if isinstance(err, TasksError):
        return JSONResponse(err.to_body(), status_code=err.status)
    if isinstance(err, PagingError):
        return JSONResponse({"error": "invalid_field", "message": err.message, "field": err.field}, status_code=400)
    return None


def guarded(fn: Callable[..., Awaitable[Any]]) -> Callable[..., Awaitable[Any]]:
    @functools.wraps(fn)
    async def wrapper(*args: Any, **kwargs: Any) -> Any:
        try:
            return await fn(*args, **kwargs)
        except (TasksError, PagingError) as err:
            return tasks_error_response(err)

    return wrapper


def query_of(request: Request) -> dict[str, Any]:
    """The query of a request the way Express reads it: a repeated name or ``name[]`` is a list and ``name[key]`` an object, so a filter that
    must be text is refused (400 ``invalid_field``) when it is not."""
    out: dict[str, Any] = {}
    for raw, value in request.query_params.multi_items():
        if raw.endswith("[]") and "[" not in raw[:-2]:
            name = raw[:-2]
            existing = out.get(name)
            out[name] = [*existing, value] if isinstance(existing, list) else ([existing, value] if existing is not None else [value])
        elif "[" in raw and raw.endswith("]") and raw.index("[") > 0:
            name, _, rest = raw[:-1].partition("[")
            holder = out.get(name)
            if not isinstance(holder, dict):
                holder = out[name] = {}
            holder[rest] = value
        elif raw in out:
            existing = out[raw]
            out[raw] = [*existing, value] if isinstance(existing, list) else [existing, value]
        else:
            out[raw] = value
    return out


async def _body(request: Request) -> Any:
    """The body of a request: ``{}`` when empty, the JSON object or array, 400 ``invalid_json`` otherwise, 413 over 2 MB."""
    declared = request.headers.get("content-length")
    if declared is not None and declared.isdigit() and int(declared) > MAX_BODY_BYTES:
        raise TasksError(413, "too_large", "the body is too large")
    chunks: list[bytes] = []
    size = 0
    async for chunk in request.stream():
        size += len(chunk)
        if size > MAX_BODY_BYTES:
            raise TasksError(413, "too_large", "the body is too large")
        chunks.append(chunk)
    raw = b"".join(chunks)
    if not raw.strip():
        return {}
    try:
        value = whole_numbers(json.loads(raw))
    except (ValueError, RecursionError):
        raise TasksError(400, "invalid_json", "the body is not valid JSON") from None
    if not isinstance(value, (dict, list)):
        raise TasksError(400, "invalid_json", "the body is not valid JSON")
    return value


def create_tasks_router(service: TasksService, ready: Optional[Callable[[], Awaitable[None]]] = None) -> APIRouter:
    """The API of section 6 over the service."""
    router = APIRouter()

    def ok(value: Any, status: int = 200) -> JSONResponse:
        return JSONResponse(value, status_code=status)

    def query(request: Request) -> dict[str, Any]:
        return query_of(request)

    async def started() -> None:
        if ready is not None:
            await ready()

    # ---- projects
    @router.get("/projects")
    @guarded
    async def list_projects(request: Request) -> Any:
        await started()
        return ok(await service.list_projects(caller_of(request), query(request)))

    @router.post("/projects")
    @guarded
    async def create_project(request: Request) -> Any:
        await started()
        return ok(await service.create_project(caller_of(request), await _body(request)), 201)

    @router.get("/projects/{key}")
    @guarded
    async def get_project(key: str, request: Request) -> Any:
        await started()
        return ok(await service.get_project(caller_of(request), key))

    @router.put("/projects/{key}")
    @guarded
    async def update_project(key: str, request: Request) -> Any:
        await started()
        return ok(await service.update_project(caller_of(request), key, await _body(request)))

    @router.delete("/projects/{key}")
    @guarded
    async def delete_project(key: str, request: Request) -> Any:
        await started()
        await service.delete_project(caller_of(request), key, query_of(request).get("confirm"))
        return Response(status_code=204)

    @router.post("/projects/{key}/archive")
    @guarded
    async def archive(key: str, request: Request) -> Any:
        await started()
        return ok(await service.archive(caller_of(request), key, True))

    @router.post("/projects/{key}/unarchive")
    @guarded
    async def unarchive(key: str, request: Request) -> Any:
        await started()
        return ok(await service.archive(caller_of(request), key, False))

    @router.get("/projects/{key}/members")
    @guarded
    async def get_members(key: str, request: Request) -> Any:
        await started()
        return ok(await service.get_members(caller_of(request), key))

    @router.put("/projects/{key}/members")
    @guarded
    async def set_members(key: str, request: Request) -> Any:
        await started()
        return ok(await service.set_members(caller_of(request), key, await _body(request)))

    # ---- the workflow and the labels
    @router.get("/projects/{key}/statuses")
    @guarded
    async def list_statuses(key: str, request: Request) -> Any:
        await started()
        return ok(await service.list_statuses(caller_of(request), key))

    @router.post("/projects/{key}/statuses")
    @guarded
    async def add_status(key: str, request: Request) -> Any:
        await started()
        return ok(await service.add_status(caller_of(request), key, await _body(request)), 201)

    # Before ``/statuses/{id}``, which would take ``order`` for a status id
    @router.put("/projects/{key}/statuses/order")
    @guarded
    async def order_statuses(key: str, request: Request) -> Any:
        await started()
        return ok(await service.order_statuses(caller_of(request), key, await _body(request)))

    @router.put("/projects/{key}/statuses/{id}")
    @guarded
    async def update_status(key: str, id: str, request: Request) -> Any:  # noqa: A002
        await started()
        return ok(await service.update_status(caller_of(request), key, id, await _body(request)))

    @router.delete("/projects/{key}/statuses/{id}")
    @guarded
    async def delete_status(key: str, id: str, request: Request) -> Any:  # noqa: A002
        await started()
        await service.delete_status(caller_of(request), key, id, query_of(request).get("moveTo"))
        return Response(status_code=204)

    @router.get("/projects/{key}/labels")
    @guarded
    async def list_labels(key: str, request: Request) -> Any:
        await started()
        return ok(await service.list_labels(caller_of(request), key))

    @router.post("/projects/{key}/labels")
    @guarded
    async def add_label(key: str, request: Request) -> Any:
        await started()
        return ok(await service.add_label(caller_of(request), key, await _body(request)), 201)

    @router.put("/projects/{key}/labels/{id}")
    @guarded
    async def update_label(key: str, id: str, request: Request) -> Any:  # noqa: A002
        await started()
        return ok(await service.update_label(caller_of(request), key, id, await _body(request)))

    @router.delete("/projects/{key}/labels/{id}")
    @guarded
    async def delete_label(key: str, id: str, request: Request) -> Any:  # noqa: A002
        await started()
        await service.delete_label(caller_of(request), key, id)
        return Response(status_code=204)

    # ---- the board
    @router.get("/projects/{key}/board")
    @guarded
    async def board(key: str, request: Request) -> Any:
        await started()
        return ok(await service.board(caller_of(request), key))

    @router.get("/projects/{key}/board/{status_id}")
    @guarded
    async def board_page(key: str, status_id: str, request: Request) -> Any:
        await started()
        return ok(await service.board_page(caller_of(request), key, status_id, query(request)))

    # ---- tasks (``bulk`` before ``{ref}``)
    @router.get("/tasks")
    @guarded
    async def list_tasks(request: Request) -> Any:
        await started()
        return ok(await service.list_tasks(caller_of(request), query(request)))

    @router.post("/tasks")
    @guarded
    async def create_task(request: Request) -> Any:
        await started()
        return ok(await service.create_task(caller_of(request), await _body(request)), 201)

    @router.post("/tasks/bulk")
    @guarded
    async def bulk(request: Request) -> Any:
        await started()
        return ok(await service.bulk(caller_of(request), await _body(request)))

    @router.get("/tasks/{ref}")
    @guarded
    async def get_task(ref: str, request: Request) -> Any:
        await started()
        return ok(await service.get_task(caller_of(request), ref))

    @router.put("/tasks/{ref}")
    @guarded
    async def update_task(ref: str, request: Request) -> Any:
        await started()
        return ok(await service.update_task(caller_of(request), ref, await _body(request)))

    @router.delete("/tasks/{ref}")
    @guarded
    async def delete_task(ref: str, request: Request) -> Any:
        await started()
        body = await _body(request)
        from_body = body.get("expectedVersion") if isinstance(body, dict) else None
        asked = query_of(request).get("expectedVersion")
        await service.delete_task(caller_of(request), ref, asked if asked is not None else from_body)
        return Response(status_code=204)

    @router.post("/tasks/{ref}/move")
    @guarded
    async def move_task(ref: str, request: Request) -> Any:
        await started()
        return ok(await service.move_task(caller_of(request), ref, await _body(request)))

    @router.get("/tasks/{ref}/comments")
    @guarded
    async def list_comments(ref: str, request: Request) -> Any:
        await started()
        return ok(await service.list_comments(caller_of(request), ref, query(request)))

    @router.post("/tasks/{ref}/comments")
    @guarded
    async def add_comment(ref: str, request: Request) -> Any:
        await started()
        return ok(await service.add_comment(caller_of(request), ref, await _body(request)), 201)

    @router.put("/tasks/{ref}/comments/{id}")
    @guarded
    async def edit_comment(ref: str, id: str, request: Request) -> Any:  # noqa: A002
        await started()
        return ok(await service.edit_comment(caller_of(request), ref, id, await _body(request)))

    @router.delete("/tasks/{ref}/comments/{id}")
    @guarded
    async def delete_comment(ref: str, id: str, request: Request) -> Any:  # noqa: A002
        await started()
        await service.delete_comment(caller_of(request), ref, id)
        return Response(status_code=204)

    @router.get("/tasks/{ref}/activity")
    @guarded
    async def list_activity(ref: str, request: Request) -> Any:
        await started()
        return ok(await service.list_activity(caller_of(request), ref, query(request)))

    @router.put("/tasks/{ref}/watch")
    @guarded
    async def watch(ref: str, request: Request) -> Any:
        await started()
        return ok(await service.watch(caller_of(request), ref, True))

    @router.delete("/tasks/{ref}/watch")
    @guarded
    async def unwatch(ref: str, request: Request) -> Any:
        await started()
        return ok(await service.watch(caller_of(request), ref, False))

    # ---- one inbox, and who can be named
    @router.get("/my-work")
    @guarded
    async def my_work(request: Request) -> Any:
        await started()
        return ok(await service.my_work_list(caller_of(request), query(request)))

    @router.get("/my-work/count")
    @guarded
    async def my_work_count(request: Request) -> Any:
        await started()
        return ok(await service.my_work_count(caller_of(request)))

    @router.post("/my-work/mentions/read")
    @guarded
    async def mark_mentions_read(request: Request) -> Any:
        await started()
        return ok(await service.mark_mentions_read(caller_of(request), await _body(request)))

    @router.get("/people")
    @guarded
    async def people(request: Request) -> Any:
        await started()
        return ok(await service.people_list(caller_of(request), query(request)))

    return router
