"""``POST /api/v1/qd/sessions/ws-ticket`` of the core, for a shell in ``token`` mode (web-cli#275)."""

from __future__ import annotations

from typing import Any

from fastapi import Request
from fastapi.responses import JSONResponse
from fastapi.routing import APIRoute
from starlette.routing import Match

from .shell_security import MODE_TOKEN, bearer_token, tokens_equal


def create_shell_ticket_route(shell_session_manager: Any, path: str) -> APIRoute:
    """The route, matching only while the shell is enabled and its resolved mode is ``token`` (decided per request: the
    users plugin switches the shell to ``users`` after the server is created and then answers the same path itself)."""

    async def issue_ticket(request: Request) -> JSONResponse:
        presented = bearer_token(request.headers.get("authorization"))  # the header only: ``_header_Authorization`` is a socket parameter
        if presented is None:
            return JSONResponse({"error": "login required"}, status_code=401)
        expected = shell_session_manager.options.token
        if not expected or not tokens_equal(presented, expected):
            return JSONResponse({"error": "forbidden"}, status_code=403)
        ticket = shell_session_manager.tickets.issue()
        if ticket is None:
            return JSONResponse({"error": "too many outstanding tickets"}, status_code=503, headers={"Cache-Control": "no-store"})
        return JSONResponse({"ticket": ticket, "expiresIn": int(shell_session_manager.tickets.ttl_seconds)}, status_code=201, headers={"Cache-Control": "no-store"})

    class ShellTicketRoute(APIRoute):
        def matches(self, scope: Any) -> tuple[Match, Any]:
            if shell_session_manager.access_mode != MODE_TOKEN:
                return Match.NONE, {}
            return super().matches(scope)

    return ShellTicketRoute(path, issue_ticket, methods=["POST"], include_in_schema=False)
