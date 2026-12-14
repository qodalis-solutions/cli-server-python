"""WebSocket clients controller — list connected WS clients."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, Request

from qodalis_cli_server_abstractions.paging import matches, parse_page, slice_page


def create_ws_clients_router(
    event_socket_manager: Any,
    auth_dependency: Any,
) -> APIRouter:
    """Create a router with ``GET /ws/clients``."""
    router = APIRouter()

    @router.get("/ws/clients")
    async def get_ws_clients(
        request: Request,
        _user: dict[str, Any] = Depends(auth_dependency),
    ) -> Any:
        clients = event_socket_manager.get_clients()
        paging = parse_page(request.query_params)
        if paging is None:
            return clients
        q = request.query_params.get("q")
        rows = [
            c for c in clients
            if matches(q, *(str(c.get(k) or "") for k in ("id", "userName", "userId", "remoteAddress", "type", "sessionId")))
        ]
        rows.sort(key=lambda c: str(c.get("connectedAt") or ""), reverse=True)
        return slice_page(rows, *paging)

    return router
