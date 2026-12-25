"""The Docker API, mounted at ``/api/v1/qcli/docker`` (the permission of each route is in the contract): reads
(``docker:read``), container, image and stack actions (``docker:manage``), ``POST /exec/{id}`` (``docker:exec``) and
removals, pruning, volumes and networks under ``/admin`` (``docker:admin``).  Errors answer ``{"error": "..."}``."""

from __future__ import annotations

import json
import re
from typing import Any, Awaitable, Callable, Optional

from fastapi import APIRouter, Request, Response
from fastapi.responses import JSONResponse
from fastapi.routing import APIRoute

from ._paging import PagingError, matches, parse_page, slice_page

from .engine import DockerError
from .service import CONTAINER_ACTIONS, DockerCaller, DockerService

DOCKER_PREFIX = "/api/v1/qcli/docker"

#: Permissions of the Docker plugin.
DOCKER_READ = "docker:read"
DOCKER_MANAGE = "docker:manage"
DOCKER_EXEC = "docker:exec"
DOCKER_ADMIN = "docker:admin"

#: Key under ``scope["state"]`` where an auth plugin stores the caller (shared with ``qodalis_cli.security``).
AUTH_STATE_KEY = "qcli_auth"

BODY_LIMIT = 512 * 1024


def caller_name(ctx: Any) -> Optional[str]:
    """The signed-in user's name from an auth context, if any."""
    if ctx is None:
        return None
    user = getattr(ctx, "user", None)
    name = getattr(user, "name", None) if user is not None else getattr(ctx, "user_name", None)
    return name if isinstance(name, str) and name else None


def scope_auth(scope: Any) -> Any:
    """The auth context a protecting plugin stored on a request or WebSocket scope."""
    scope = getattr(scope, "scope", scope)
    state = scope.get("state") if isinstance(scope, dict) else None
    if isinstance(state, dict):
        return state.get(AUTH_STATE_KEY)
    return getattr(state, AUTH_STATE_KEY, None) if state is not None else None


def caller_from_auth(auth: Any) -> DockerCaller:
    """The caller of an auth context: ``signed_in`` says whether a protecting plugin signed the caller in."""
    admin = False  # no principal: the service decides (allowUnprotected)
    if auth is not None:
        can = getattr(auth, "can", None)
        admin = bool(can(DOCKER_ADMIN)) if callable(can) else False
    return DockerCaller(name=caller_name(auth), signed_in=auth is not None, admin=admin)


def caller_of(request: Request) -> DockerCaller:
    """The caller of a request (protected servers), for the sign-in rule, the audit log and the operations."""
    return caller_from_auth(scope_auth(request))


def _str(value: Any) -> Optional[str]:
    return value if isinstance(value, str) and value != "" else None


def _flag(value: Any, name: str) -> Optional[bool]:
    """``true``/``1`` and ``false``/``0``; ``None`` when absent; 400 for anything else."""
    if value is None or value == "":
        return None
    if value in ("true", "1"):
        return True
    if value in ("false", "0"):
        return False
    raise DockerError(400, f"{name} must be true or false")


def _whole(value: Any, name: str) -> Optional[int]:
    if value is None or value == "":
        return None
    if not isinstance(value, str) or not re.match(r"^-?\d+$", value):
        raise DockerError(400, f"{name} must be a whole number")
    return int(value)


def _by_name(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return sorted(rows, key=lambda r: (str(r.get("name") or "").lower(), str(r.get("name") or "")))


def _paged(request: Request, answer: dict[str, Any], key: str, keep: Callable[[dict[str, Any]], bool], order: Optional[Callable[[list[dict[str, Any]]], list[dict[str, Any]]]] = None) -> Any:
    """With ``page``: ``{items, total}`` of ``answer[key]`` filtered by ``keep`` and ordered; without it the answer as it is."""
    paging = parse_page(request.query_params)
    if paging is None:
        return answer
    rows = [r for r in answer[key] if keep(r)]
    return {"host": answer.get("host"), **slice_page(order(rows) if order else rows, *paging)}


def _route_class(service: DockerService) -> type[APIRoute]:
    class _DockerRoute(APIRoute):
        """Applies the sign-in rule to every route, answers a refused request (:class:`DockerError`) with its status and
        ``{"error"}``, and reads JSON bodies the way the other servers do (400 for invalid JSON, 413 for a body over
        512 KB)."""

        def get_route_handler(self) -> Callable[[Request], Awaitable[Response]]:
            original = super().get_route_handler()

            async def handler(request: Request) -> Response:
                try:
                    caller = caller_of(request)
                    service.assert_caller(caller)
                    service.ensure_sampler()
                    if request.method not in ("GET", "HEAD", "OPTIONS"):
                        service.assert_same_site(caller, request.headers.get("origin"), request.headers.get("host"))
                    await _read_body(request)
                    return await original(request)
                except DockerError as err:
                    return JSONResponse({"error": err.message}, status_code=err.status)
                except PagingError as err:
                    return JSONResponse(err.body(), status_code=400)
                except Exception as err:  # noqa: BLE001 - an unexpected failure answers like the other errors
                    return JSONResponse({"error": str(err) or type(err).__name__}, status_code=500)

            return handler

    return _DockerRoute


async def _read_body(request: Request) -> None:
    """Parses the JSON body once (``request.state.docker_body`` is an object, ``{}`` when there is none)."""
    request.state.docker_body = {}
    raw = await request.body()
    if len(raw) > BODY_LIMIT:
        raise DockerError(413, "the request body is too large")
    if not raw or "application/json" not in request.headers.get("content-type", "").lower():
        return
    try:
        parsed = json.loads(raw)
    except ValueError as err:
        raise DockerError(400, "invalid request body") from err
    if not isinstance(parsed, (dict, list)):
        raise DockerError(400, "invalid request body")
    request.state.docker_body = parsed if isinstance(parsed, dict) else {}


def _body(request: Request) -> dict[str, Any]:
    return request.state.docker_body


def create_docker_router(service: DockerService) -> APIRouter:
    router = APIRouter(route_class=_route_class(service))

    def host(request: Request) -> Optional[str]:
        return _str(request.query_params.get("host"))

    def query(request: Request, name: str) -> Optional[str]:
        return request.query_params.get(name)

    # ---- read ----
    @router.get("/hosts")
    async def hosts() -> Any:
        return await service.hosts()

    @router.get("/info")
    async def info(request: Request) -> Any:
        return await service.info(host(request))

    @router.get("/df")
    async def df(request: Request) -> Any:
        return await service.df(host(request))

    @router.get("/events")
    async def events(request: Request) -> Any:
        paging = parse_page(request.query_params)
        limit = _whole(query(request, "limit"), "limit")
        # a page ignores ``limit`` and reads the whole window (the engine's most), so the total is not cut by it
        answer = await service.events(host(request), since=_whole(query(request, "since"), "since"), limit=limit if paging is None else 1000)
        if paging is None:
            return answer
        kind = _str(query(request, "type"))
        return {"host": answer.get("host"), **slice_page([e for e in answer["events"] if not kind or e["type"] == kind], *paging)}

    @router.get("/containers")
    async def containers(request: Request) -> Any:
        answer = await service.list_containers(host(request), all=_flag(query(request, "all"), "all"), stack=_str(query(request, "stack")))
        q, state = query(request, "q"), _str(query(request, "state"))
        return _paged(request, answer, "containers", lambda c: (not state or c["state"] == state) and matches(q, c["name"], c["image"], c["id"], c["stack"]), _by_name)

    @router.get("/containers/{ref}")
    async def container(request: Request, ref: str) -> Any:
        return await service.get_container(host(request), ref)

    @router.get("/containers/{ref}/logs")
    async def logs(request: Request, ref: str) -> Any:
        return await service.logs(
            host(request), ref, tail=_whole(query(request, "tail"), "tail"), since=_str(query(request, "since")),
            timestamps=_flag(query(request, "timestamps"), "timestamps"),
        )

    @router.get("/stats")
    async def stats(request: Request) -> Any:
        raw = _str(query(request, "ids"))
        ids = [s for s in (p.strip() for p in raw.split(",")) if s] if raw else None
        return await service.stats(host(request), ids)

    @router.get("/stats/history")
    async def stats_history(request: Request) -> Any:
        raw = _str(query(request, "ids"))
        ids = [s for s in (p.strip() for p in raw.split(",")) if s] if raw else None
        return await service.stats_history(
            host(request), ids=ids, from_=_str(query(request, "from")), to=_str(query(request, "to")), step=_str(query(request, "step")),
        )

    @router.get("/events/summary")
    async def events_summary(request: Request) -> Any:
        return await service.events_summary(host(request), _str(query(request, "hours")))

    @router.get("/images")
    async def images(request: Request) -> Any:
        answer = await service.images(host(request))
        q = query(request, "q")
        return _paged(
            request, answer, "images", lambda i: matches(q, i["id"], i["shortId"], *i["tags"]),
            lambda rows: sorted(rows, key=lambda i: (not i["tags"], (i["tags"][0] if i["tags"] else "").lower(), i["id"])),
        )

    @router.get("/compose")
    async def compose(request: Request) -> Any:
        return await service.compose(host(request))

    @router.get("/stacks")
    async def stacks(request: Request) -> Any:
        q = query(request, "q")
        return _paged(request, await service.stacks(host(request)), "stacks", lambda s: matches(q, s["name"], *s["services"]), _by_name)

    @router.get("/stacks/{name}")
    async def stack(request: Request, name: str) -> Any:
        return await service.stack(host(request), name)

    @router.get("/stacks/{name}/logs")
    async def stack_logs(request: Request, name: str) -> Any:
        return await service.stack_logs(host(request), name, tail=_whole(query(request, "tail"), "tail"), since=_str(query(request, "since")))

    @router.get("/volumes")
    async def volumes(request: Request) -> Any:
        q = query(request, "q")
        return _paged(request, await service.volumes(host(request)), "volumes", lambda v: matches(q, v["name"], v["driver"], v["stack"]), _by_name)

    @router.get("/volumes/{name}")
    async def volume(request: Request, name: str) -> Any:
        return await service.volume(host(request), name)

    @router.get("/networks")
    async def networks(request: Request) -> Any:
        q = query(request, "q")
        return _paged(request, await service.networks(host(request)), "networks", lambda n: matches(q, n["name"], n["id"], n["driver"], n["stack"], *n["subnets"]), _by_name)

    @router.get("/networks/{network_id}")
    async def network(request: Request, network_id: str) -> Any:
        return await service.network(host(request), network_id)

    @router.get("/operations")
    async def operations(request: Request) -> Any:
        return service.operations(caller_of(request))

    @router.get("/operations/{op_id}")
    async def operation(request: Request, op_id: str) -> Any:
        return service.operation(op_id, caller_of(request))

    # ---- manage ----
    @router.post("/containers/{ref}/{action}")
    async def container_action(request: Request, ref: str, action: str) -> Any:
        if action not in CONTAINER_ACTIONS:
            raise DockerError(404, f"unknown action: {action}")
        return await service.container_action(host(request), ref, action, caller_of(request))

    @router.post("/images/pull")
    async def pull(request: Request) -> Any:
        return JSONResponse({"operation": await service.pull(host(request), _body(request).get("image"), caller_of(request))}, status_code=202)

    @router.post("/stacks/{name}/{action}")
    async def stack_action(request: Request, name: str, action: str) -> Any:
        if action == "pull":
            return JSONResponse({"operation": await service.stack_pull(host(request), name, caller_of(request))}, status_code=202)
        if action not in ("start", "stop", "restart"):
            raise DockerError(404, f"unknown action: {action}")
        return await service.stack_action(host(request), name, action, caller_of(request))

    # ---- exec ----
    @router.post("/exec/{ref}")
    async def exec_(request: Request, ref: str) -> Any:
        return await service.exec(host(request), ref, _body(request), caller_of(request))

    # ---- admin ----
    @router.post("/admin/containers")
    async def create_container(request: Request) -> Any:
        return JSONResponse({"operation": await service.create_container(host(request), _body(request), caller_of(request))}, status_code=202)

    @router.get("/admin/containers/{ref}/spec")
    async def container_spec(request: Request, ref: str) -> Any:
        return await service.container_spec(host(request), ref)

    @router.put("/admin/containers/{ref}")
    async def update_container(request: Request, ref: str) -> Any:
        return JSONResponse({"operation": await service.update_container(host(request), ref, _body(request), caller_of(request))}, status_code=202)

    @router.post("/admin/containers/prune")
    async def prune_containers(request: Request) -> Any:
        return await service.prune_containers(host(request), caller_of(request))

    @router.delete("/admin/containers/{ref}")
    async def remove_container(request: Request, ref: str) -> Any:
        return await service.remove_container(
            host(request), ref, force=_flag(query(request, "force"), "force"), volumes=_flag(query(request, "volumes"), "volumes"),
            caller=caller_of(request),
        )

    @router.post("/admin/images/prune")
    async def prune_images(request: Request) -> Any:
        everything = _body(request).get("all")
        if everything is not None and not isinstance(everything, bool):
            raise DockerError(400, "all must be true or false")
        return await service.prune_images(host(request), all=everything, caller=caller_of(request))

    @router.delete("/admin/images/{image_id:path}")
    async def remove_image(request: Request, image_id: str) -> Any:
        return await service.remove_image(host(request), image_id, force=_flag(query(request, "force"), "force"), caller=caller_of(request))

    @router.post("/admin/volumes/prune")
    async def prune_volumes(request: Request) -> Any:
        return await service.prune_volumes(host(request), caller_of(request))

    @router.post("/admin/volumes")
    async def create_volume(request: Request) -> Any:
        return JSONResponse(await service.create_volume(host(request), _body(request), caller_of(request)), status_code=201)

    @router.delete("/admin/volumes/{name}")
    async def remove_volume(request: Request, name: str) -> Any:
        return await service.remove_volume(host(request), name, force=_flag(query(request, "force"), "force"), caller=caller_of(request))

    @router.get("/admin/registries")
    async def registries(request: Request) -> Any:
        return service.registries()

    @router.post("/admin/registries")
    async def add_registry(request: Request) -> Any:
        return JSONResponse(await service.add_registry(host(request), _body(request), caller_of(request)), status_code=201)

    def one_segment(request: Request, suffix: str = "") -> None:
        """The server of a registry is one path segment (an encoded ``%2F`` stays inside it): a literal ``/`` in the raw path is a route
        that does not exist, as on the Node server."""
        raw = request.scope.get("raw_path")
        text = raw.decode("latin-1") if isinstance(raw, (bytes, bytearray)) else request.url.path
        tail = text.split("/admin/registries/", 1)[-1]
        if suffix:
            if not tail.endswith(suffix):
                raise DockerError(404, "Not Found")
            tail = tail[: -len(suffix)]
        if "/" in tail or tail == "":
            raise DockerError(404, "Not Found")

    # the path converter keeps what the client encoded (Starlette decodes ``%2F`` before routing); ``one_segment`` refuses a literal slash
    @router.post("/admin/registries/{server:path}/test")
    async def test_registry(request: Request, server: str) -> Any:
        one_segment(request, "/test")
        return await service.test_registry(host(request), server, caller_of(request))

    @router.put("/admin/registries/{server:path}")
    async def update_registry(request: Request, server: str) -> Any:
        one_segment(request)
        return await service.update_registry(host(request), server, _body(request), caller_of(request))

    @router.delete("/admin/registries/{server:path}")
    async def remove_registry(request: Request, server: str) -> Any:
        one_segment(request)
        return await service.remove_registry(server, caller_of(request))

    @router.post("/admin/networks/{network_id}/connect")
    async def connect_network(request: Request, network_id: str) -> Any:
        return await service.change_network(host(request), network_id, "connect", _body(request), caller_of(request))

    @router.post("/admin/networks/{network_id}/disconnect")
    async def disconnect_network(request: Request, network_id: str) -> Any:
        return await service.change_network(host(request), network_id, "disconnect", _body(request), caller_of(request))

    @router.post("/admin/networks/prune")
    async def prune_networks(request: Request) -> Any:
        return await service.prune_networks(host(request), caller_of(request))

    @router.post("/admin/networks")
    async def create_network(request: Request) -> Any:
        return JSONResponse(await service.create_network(host(request), _body(request), caller_of(request)), status_code=201)

    @router.delete("/admin/networks/{network_id}")
    async def remove_network(request: Request, network_id: str) -> Any:
        return await service.remove_network(host(request), network_id, caller_of(request))

    @router.post("/admin/stacks/{name}/down")
    async def stack_down(request: Request, name: str) -> Any:
        return await service.stack_down(host(request), name, caller_of(request), _body(request).get("volumes"))

    @router.post("/admin/stacks/{name}/up")
    async def stack_up(request: Request, name: str) -> Any:
        return JSONResponse({"operation": await service.up_stack(host(request), name, _body(request), caller_of(request))}, status_code=202)

    @router.put("/admin/stacks/{name}/compose")
    async def write_compose(request: Request, name: str) -> Any:
        return await service.write_stack_compose(host(request), name, _body(request), caller_of(request))

    @router.delete("/admin/stacks/{name}/compose")
    async def delete_compose(request: Request, name: str) -> Any:
        return await service.delete_stack_compose(host(request), name, caller_of(request))

    return router
