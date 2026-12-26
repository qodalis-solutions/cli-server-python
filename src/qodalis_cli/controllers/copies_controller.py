"""``/api/v1/qcli/status/live``, ``/ready`` (no sign-in, nothing revealed) and ``/copies`` (``admin:access``): the copies and their heartbeats (contract 29.1).
Mounted ahead of the admin plugin's own ``/status`` routes, so they answer on every server."""

from __future__ import annotations

from typing import Any, Callable

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, Response

from ..events.copies import COPY_TTL_SECONDS, HEARTBEAT_SECONDS, iso_ms
from ..security import auth_can, get_auth_context

NO_STORE = {"Cache-Control": "no-store"}


def create_copies_router(copies: Any, ready: Callable[[], bool], transport: Callable[[], str]) -> APIRouter:
    """``copies`` is the :class:`CopiesService`, ``ready()`` says whether the stores, the transport and the plugins are started."""
    router = APIRouter()

    @router.api_route("/live", methods=["GET", "HEAD"])
    async def live() -> Any:
        return JSONResponse({"status": "ok"}, headers=NO_STORE)

    @router.api_route("/ready", methods=["GET", "HEAD"])
    async def ready_route() -> Any:
        if ready():
            return JSONResponse({"status": "ok"}, headers=NO_STORE)
        return Response(status_code=503, headers=NO_STORE)

    @router.get("/copies")
    async def list_copies(request: Request) -> Any:
        if not auth_can(get_auth_context(request), "admin:access"):
            return JSONResponse({"error": "forbidden: missing permission admin:access"}, status_code=403)
        return {
            "instanceId": copies.build()["instanceId"],
            "transport": transport(),
            "heartbeatSeconds": HEARTBEAT_SECONDS,
            "keptSeconds": COPY_TTL_SECONDS,
            "droppedHeartbeats": copies.dropped_heartbeats,
            "items": copies.copies(),
            "problems": [{"kind": p["kind"], "key": p["key"], "title": p["title"], "detail": p["detail"], "since": iso_ms(p["since"])} for p in copies.problems()],
        }

    return router
