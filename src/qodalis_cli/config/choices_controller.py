"""``GET /api/v1/qcli/choices/{provider}?q=&<params>`` → ``{items, total}`` (at most 50 items): the options of a choice provider for the caller.  Any signed-in
caller (and an unprotected server) may ask; a provider that needs a permission answers an empty list without it.  404 ``unknown_choice_provider``.
``/api/v1/qcli/config/choices/{provider}`` (the admin plugin, ``config:read``) answers through the same registry."""

from __future__ import annotations

import logging
from typing import Any, Callable

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from qodalis_cli_server_abstractions.config import CliConfigChoiceRequest, CliConfigContext

_logger = logging.getLogger("qcli.choices")
_NO_STORE = {"Cache-Control": "no-store"}


def create_choices_router(get_choices: Callable[[], Any], caller_of: Callable[[Request], CliConfigContext]) -> APIRouter:
    """``get_choices``: the server's :class:`CliConfigChoices`; ``caller_of``: who asks (``has_permission`` answers for the caller)."""
    router = APIRouter()

    @router.get("/{provider}")
    async def choices(provider: str, request: Request) -> Any:
        registry = get_choices()
        if not registry.has(provider):
            return JSONResponse({"error": f"unknown choice provider: {provider}", "code": "unknown_choice_provider"}, status_code=404, headers=_NO_STORE)
        params: dict[str, str] = {}
        q = None
        for key in request.query_params:
            value = request.query_params.get(key) or ""
            if key == "q":
                q = value
            else:
                params[key] = value
        try:
            items, total = await registry.list(provider, CliConfigChoiceRequest(q=q or None, params=params, caller=caller_of(request)))
        except Exception as err:  # noqa: BLE001
            _logger.error("choices request failed: %s", err)
            return JSONResponse({"error": "internal server error"}, status_code=500, headers=_NO_STORE)
        return JSONResponse({"items": [i.to_dict() for i in items], "total": total}, headers=_NO_STORE)

    return router
