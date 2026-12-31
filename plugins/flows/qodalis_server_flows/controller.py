"""The flows API (``/api/v1/qd/flows``, contract section 11) over the service: thin, every decision (permissions, limits, errors) is
the service's.  The sources routes are added by their own slice."""

from __future__ import annotations

import functools
import hashlib
import json
from typing import Any, Awaitable, Callable, Optional

from qodalis_server_abstractions.expressions import whole_numbers
from fastapi import APIRouter, Request, Response
from fastapi.responses import JSONResponse

from qodalis_server_abstractions import has_qd_permission

from .bodies import parse_json, read_limited
from .errors import FlowsError
from .webhooks import HOOKS_PREFIX
from .service import SYSTEM_CALLER, FlowsCaller, FlowsPermissions, FlowsService

__all__ = ["AUTH_STATE_KEY", "FLOWS_PERMISSION_ENTRIES", "FLOWS_PREFIX", "caller_from_auth", "caller_of", "create_flows_router"]

FLOWS_PREFIX = "/api/v1/qd/flows"

#: Key under ``scope["state"]`` where an auth plugin stores the caller (shared with ``qodalis_server.security``).
AUTH_STATE_KEY = "qd_auth"

#: The permissions of the plugin (catalog group "Flows").
FLOWS_PERMISSION_ENTRIES = [
    {"name": FlowsPermissions.read, "description": "See flows, their versions, runs and the step catalog", "group": "Flows"},
    {"name": FlowsPermissions.edit, "description": "Create, edit, duplicate, restore and delete flows", "group": "Flows"},
    {"name": FlowsPermissions.publish, "description": "Publish flows and enable or disable them", "group": "Flows"},
    {"name": FlowsPermissions.run, "description": "Run flows by hand, cancel and retry runs", "group": "Flows"},
    {"name": FlowsPermissions.tasks, "description": "Work on the tasks of flows", "group": "Flows"},
    {"name": FlowsPermissions.cache, "description": "Let flows delete cache entries (the cache.invalidate step): a flow that deletes entries must grant it, and whoever publishes the flow must hold it", "group": "Flows"},
    {"name": FlowsPermissions.admin, "description": "Definition sources, pruning, and every task of every flow (reassign, cancel)", "group": "Flows"},
]


def auth_context(request: Request) -> Any:
    state = request.scope.get("state")
    if isinstance(state, dict):
        return state.get(AUTH_STATE_KEY)
    return getattr(state, AUTH_STATE_KEY, None) if state is not None else None


def caller_from_auth(ctx: Any) -> FlowsCaller:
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
        check = lambda p: has_qd_permission(permissions, p)  # noqa: E731
    groups = getattr(ctx, "groups", None)
    token_id = getattr(ctx, "token_id", None)
    return FlowsCaller(
        can=check, user_id=str(user_id) if user_id else None, user_name=name or None, permissions=list(permissions) if permissions is not None else None,
        groups=list(groups) if groups else None, token_id=str(token_id) if token_id else None,
    )


def caller_of(request: Request) -> FlowsCaller:
    return caller_from_auth(auth_context(request))


def guarded(fn: Callable[..., Awaitable[Any]]) -> Callable[..., Awaitable[Any]]:
    """Answers a :class:`FlowsError` with its status and ``{ error, message, field?, ...details }``."""

    @functools.wraps(fn)
    async def wrapper(*args: Any, **kwargs: Any) -> Any:
        try:
            return await fn(*args, **kwargs)
        except FlowsError as err:
            return JSONResponse(err.to_body(), status_code=err.status)

    return wrapper


MAX_YAML_BODY_BYTES = 256 * 1024


def _without_recipe(body: dict[str, Any]) -> dict[str, Any]:
    """The recipe marker is set by the plugin that made the flow, in this process, never by a request: whatever a body says about it is dropped."""
    return {k: v for k, v in body.items() if k != "recipe"}


async def _body(request: Request, limit: int = 2 * 1024 * 1024) -> dict[str, Any]:
    """The body of a request: ``{}`` when empty, the JSON object, 400 for invalid JSON, 413 over ``limit`` (2 MB; 256 KB on the YAML
    routes); anything else than an object is ``{}``."""
    raw = await read_limited(request, limit, "the body is too large" if limit > MAX_YAML_BODY_BYTES else f"the body is at most {MAX_YAML_BODY_BYTES // 1024} KB")
    if not raw.strip():
        return {}
    try:
        value = whole_numbers(parse_json(raw))
    except (ValueError, RecursionError):
        raise FlowsError(400, "invalid_json", "the body is not valid JSON") from None
    return value if isinstance(value, dict) else {}


def _flag(value: Optional[str]) -> bool:
    return value in ("true", "1")


def _version_of(value: str) -> Any:
    """A version number of a path: a whole number, else ``nan`` (there is no such version)."""
    return int(value) if value.isdigit() else float("nan")


def create_flows_router(service: FlowsService, registry: Any, ready: Optional[Callable[[], Awaitable[None]]] = None, actions: Any = None, tasks: Any = None, webhooks: Any = None) -> APIRouter:
    router = APIRouter()
    cache: dict[str, Any] = {}
    schema_cache: dict[str, Any] = {}

    def ok(value: Any, status: int = 200) -> JSONResponse:
        return JSONResponse(value, status_code=status)

    def query(request: Request) -> dict[str, Any]:
        return dict(request.query_params)

    async def started() -> None:
        if ready is not None:
            await ready()

    # The step catalog is built once per registry change; the ETag lets the Console keep it for the session
    @router.get("/steps")
    @guarded
    async def steps(request: Request) -> Any:
        await started()
        entries = service.step_catalog(caller_of(request))
        signature = registry.signature()
        if cache.get("signature") != signature:
            text = json.dumps(entries, ensure_ascii=False, separators=(",", ":"))
            cache.update(signature=signature, text=text, etag='"' + hashlib.sha1(text.encode()).hexdigest()[:20] + '"')
        headers = {"ETag": cache["etag"], "Cache-Control": "private, max-age=0, must-revalidate"}
        if request.headers.get("if-none-match") == cache["etag"]:
            return Response(status_code=304, headers=headers)
        return Response(content=cache["text"], media_type="application/json", headers=headers)

    @router.get("/schema")
    @guarded
    async def schema(request: Request) -> Any:
        from .flow_yaml import flow_yaml_schema

        await started()
        if not caller_of(request).can(FlowsPermissions.read):
            raise FlowsError.forbidden(FlowsPermissions.read)
        signature = registry.signature()
        if schema_cache.get("signature") != signature:
            text = json.dumps(flow_yaml_schema(registry), ensure_ascii=False, separators=(",", ":"))
            schema_cache.update(signature=signature, text=text, etag='"' + hashlib.sha1(text.encode()).hexdigest()[:20] + '"')
        headers = {"ETag": schema_cache["etag"], "Cache-Control": "private, max-age=0, must-revalidate"}
        if request.headers.get("if-none-match") == schema_cache["etag"]:
            return Response(status_code=304, headers=headers)
        return Response(content=schema_cache["text"], media_type="application/json", headers=headers)

    if tasks is not None:
        # Tasks for people (section 7c), before the flows' ``/{id}`` routes (``tasks`` is a reserved flow name)
        @router.get("/tasks")
        @guarded
        async def tasks_list(request: Request) -> Any:
            await started()
            return ok(await tasks.list(caller_of(request), query(request)))

        @router.get("/tasks/count")
        @guarded
        async def tasks_count(request: Request) -> Any:
            await started()
            return ok(await tasks.count(caller_of(request)))

        @router.get("/tasks/{task_id}")
        @guarded
        async def tasks_get(task_id: str, request: Request) -> Any:
            await started()
            return ok(await tasks.get(caller_of(request), task_id))

        @router.post("/tasks/{task_id}/claim")
        @guarded
        async def tasks_claim(task_id: str, request: Request) -> Any:
            await started()
            return ok(await tasks.claim(caller_of(request), task_id))

        @router.post("/tasks/{task_id}/release")
        @guarded
        async def tasks_release(task_id: str, request: Request) -> Any:
            await started()
            return ok(await tasks.release(caller_of(request), task_id))

        @router.post("/tasks/{task_id}/complete")
        @guarded
        async def tasks_complete(task_id: str, request: Request) -> Any:
            await started()
            return ok(await tasks.complete(caller_of(request), task_id, await _body(request)))

        @router.post("/tasks/{task_id}/reassign")
        @guarded
        async def tasks_reassign(task_id: str, request: Request) -> Any:
            await started()
            return ok(await tasks.reassign(caller_of(request), task_id, await _body(request)))

        @router.post("/tasks/{task_id}/cancel")
        @guarded
        async def tasks_cancel(task_id: str, request: Request) -> Any:
            await started()
            return ok(await tasks.cancel(caller_of(request), task_id))

    if actions is not None:
        # Custom actions (section 7a), before the flows' ``/{id}`` routes (``actions`` is a reserved flow name)
        @router.get("/actions")
        @guarded
        async def actions_list(request: Request) -> Any:
            await started()
            return ok(await actions.list(caller_of(request), query(request)))

        @router.post("/actions/validate")
        @guarded
        async def actions_validate(request: Request) -> Any:
            await started()
            return ok(await actions.validate(caller_of(request), await _body(request)))

        @router.post("/actions")
        @guarded
        async def actions_create(request: Request) -> Any:
            await started()
            return ok(await actions.create(caller_of(request), await _body(request)), 201)

        @router.get("/actions/{action_id}")
        @guarded
        async def actions_get(action_id: str, request: Request) -> Any:
            await started()
            return ok(await actions.get(caller_of(request), action_id))

        @router.put("/actions/{action_id}")
        @guarded
        async def actions_update(action_id: str, request: Request) -> Any:
            await started()
            return ok(await actions.update(caller_of(request), action_id, await _body(request)))

        @router.delete("/actions/{action_id}")
        @guarded
        async def actions_delete(action_id: str, request: Request) -> Any:
            await started()
            await actions.remove(caller_of(request), action_id, _flag(request.query_params.get("force")))
            return Response(status_code=204)

        @router.post("/actions/{action_id}/test")
        @guarded
        async def actions_test(action_id: str, request: Request) -> Any:
            await started()
            return ok(await actions.test(caller_of(request), action_id, await _body(request)))

    @router.get("/sources")
    @guarded
    async def sources(request: Request) -> Any:
        await started()
        return ok(service.list_sources(caller_of(request)))

    @router.post("/sources/{source_id}/reload")
    @guarded
    async def reload_source(source_id: str, request: Request) -> Any:
        await started()
        return ok(await service.reload_source(caller_of(request), source_id))

    @router.post("/yaml/check")
    @guarded
    async def yaml_check(request: Request) -> Any:
        await started()
        return ok(await service.yaml_check(caller_of(request), await _body(request, MAX_YAML_BODY_BYTES)))

    @router.post("/yaml")
    @guarded
    async def to_yaml(request: Request) -> Any:
        await started()
        return ok(await service.to_yaml(caller_of(request), await _body(request, MAX_YAML_BODY_BYTES)))

    @router.post("/import")
    @guarded
    async def import_yaml(request: Request) -> Any:
        await started()
        return ok(await service.import_yaml(caller_of(request), await _body(request, MAX_YAML_BODY_BYTES)))

    # Before ``/{flow_id}``, which would take ``stats`` for a flow id
    @router.get("/stats")
    @guarded
    async def stats(request: Request) -> Any:
        await started()
        asked = query(request)
        repeated = request.query_params.getlist("range")
        if len(repeated) > 1:
            asked["range"] = repeated  # a repeated parameter is not one of the ranges
        return ok(await service.stats(caller_of(request), asked))

    @router.get("/runs")
    @guarded
    async def runs(request: Request) -> Any:
        await started()
        return ok(await service.runs(caller_of(request), query(request)))

    @router.get("/runs/{run_id}")
    @guarded
    async def run(run_id: str, request: Request) -> Any:
        await started()
        return ok(await service.run(caller_of(request), run_id))

    @router.get("/runs/{run_id}/steps")
    @guarded
    async def run_steps(run_id: str, request: Request) -> Any:
        await started()
        return ok(await service.steps(caller_of(request), run_id, query(request)))

    @router.post("/runs/{run_id}/cancel")
    @guarded
    async def cancel(run_id: str, request: Request) -> Any:
        await started()
        return ok(await service.cancel(caller_of(request), run_id))

    @router.post("/runs/{run_id}/debug")
    @guarded
    async def debug_run(run_id: str, request: Request) -> Any:
        await started()
        return ok(await service.debug_action(caller_of(request), run_id, await _body(request)))

    @router.post("/runs/{run_id}/retry")
    @guarded
    async def retry(run_id: str, request: Request) -> Any:
        await started()
        return ok(await service.retry(caller_of(request), run_id))

    @router.get("")
    @router.get("/")
    @guarded
    async def list_flows(request: Request) -> Any:
        await started()
        return ok(await service.list(caller_of(request), query(request)))

    @router.post("")
    @router.post("/")
    @guarded
    async def create(request: Request) -> Any:
        await started()
        return ok(await service.create(caller_of(request), _without_recipe(await _body(request))), 201)

    if webhooks is not None:
        # The token of the flow's webhook trigger: only for who may edit the flow (it is the credential)
        async def hook(flow_id: str, request: Request, rotate: bool) -> Any:
            caller = caller_of(request)
            if not caller.can(FlowsPermissions.edit):
                raise FlowsError.forbidden(FlowsPermissions.edit)
            flow = await service.get(caller, flow_id)
            trigger = next((n for n in flow["definition"]["nodes"] if n["id"] == "trigger"), None)
            if (trigger or {}).get("type") != "trigger.webhook":
                raise FlowsError.invalid_field("trigger", "the flow has no webhook trigger")
            token = await webhooks.rotate(flow["id"]) if rotate else await webhooks.token_of(flow["id"])
            path = f"{HOOKS_PREFIX}/{token}"
            # ``url`` is what a caller posts to: the address this request came in on
            base = str(request.base_url).rstrip("/")
            return ok({"token": token, "path": path, "url": f"{base}{path}", "signed": bool((trigger or {}).get("config", {}).get("secret"))})

        @router.get("/{flow_id}/webhook")
        @guarded
        async def webhook(flow_id: str, request: Request) -> Any:
            await started()
            return await hook(flow_id, request, False)

        @router.post("/{flow_id}/webhook/rotate")
        @guarded
        async def webhook_rotate(flow_id: str, request: Request) -> Any:
            await started()
            return await hook(flow_id, request, True)

    @router.get("/{flow_id}")
    @guarded
    async def get(flow_id: str, request: Request) -> Any:
        await started()
        return ok(await service.get(caller_of(request), flow_id))

    @router.put("/{flow_id}")
    @guarded
    async def save(flow_id: str, request: Request) -> Any:
        await started()
        return ok(await service.save_draft(caller_of(request), flow_id, _without_recipe(await _body(request))))

    @router.delete("/{flow_id}")
    @guarded
    async def delete(flow_id: str, request: Request) -> Any:
        await started()
        await service.remove(caller_of(request), flow_id, force=_flag(request.query_params.get("force")))
        return Response(status_code=204)

    @router.post("/{flow_id}/duplicate")
    @guarded
    async def duplicate(flow_id: str, request: Request) -> Any:
        await started()
        return ok(await service.duplicate(caller_of(request), flow_id, await _body(request)), 201)

    @router.post("/{flow_id}/validate")
    @guarded
    async def validate(flow_id: str, request: Request) -> Any:
        await started()
        return ok(await service.validate(caller_of(request), flow_id, await _body(request)))

    @router.post("/{flow_id}/publish")
    @guarded
    async def publish(flow_id: str, request: Request) -> Any:
        await started()
        return ok(await service.publish(caller_of(request), flow_id, await _body(request)))

    @router.post("/{flow_id}/enable")
    @guarded
    async def enable(flow_id: str, request: Request) -> Any:
        await started()
        return ok(await service.set_enabled(caller_of(request), flow_id, True))

    @router.post("/{flow_id}/disable")
    @guarded
    async def disable(flow_id: str, request: Request) -> Any:
        await started()
        return ok(await service.set_enabled(caller_of(request), flow_id, False))

    @router.get("/{flow_id}/versions")
    @guarded
    async def versions(flow_id: str, request: Request) -> Any:
        await started()
        return ok(await service.versions(caller_of(request), flow_id, query(request)))

    @router.get("/{flow_id}/versions/{n}")
    @guarded
    async def version(flow_id: str, n: str, request: Request) -> Any:
        await started()
        number = _version_of(n)
        return ok(await service.version(caller_of(request), flow_id, None if number != number else number))

    @router.post("/{flow_id}/versions/{n}/restore")
    @guarded
    async def restore(flow_id: str, n: str, request: Request) -> Any:
        await started()
        number = _version_of(n)
        return ok(await service.restore(caller_of(request), flow_id, None if number != number else number))

    @router.post("/{flow_id}/run")
    @guarded
    async def start_run(flow_id: str, request: Request) -> Any:
        await started()
        body = await _body(request)
        requested = body.get("version")
        if requested is None:
            version: Any = None
        elif requested == "draft":
            version = "draft"
        elif isinstance(requested, int) and not isinstance(requested, bool):
            version = requested
        else:
            raise FlowsError.invalid_field("version", "version must be a version number or 'draft'")
        payload: dict[str, Any] = {"input": body.get("input")}
        if version is not None:
            payload["version"] = version
        if body.get("fromRun") is not None:
            if not isinstance(body["fromRun"], str):
                raise FlowsError.invalid_field("fromRun", "fromRun must be text")
            payload["fromRun"] = body["fromRun"]
        if body.get("debug") is True:
            payload["debug"] = True
        if body.get("pause") is not None:
            if not isinstance(body["pause"], str):
                raise FlowsError.invalid_field("pause", "pause must be text")
            payload["pause"] = body["pause"]
        for key in ("breakpoints", "mocks"):
            if body.get(key) is not None:
                payload[key] = body[key]
        return ok(await service.start_run(flow_id, payload, caller_of(request)), 202)

    return router
