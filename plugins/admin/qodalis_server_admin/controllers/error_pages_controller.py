"""``GET /console/error-pages/defaults`` (behind the admin sign-in): the built-in pages of the server for the editor of the settings
(``console`` / ``errorPages``) to start from and to preview "Reset to default"; ``?language=`` (else ``Accept-Language``) picks the language."""

from __future__ import annotations

from typing import Any, Callable

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse

_KINDS = ((404, "notFound"), (403, "noAccess"), (500, "serverError"), (503, "maintenancePage"))


def create_error_pages_router(pages: Callable[[], Any], auth_dependency: Any) -> APIRouter:
    router = APIRouter()

    @router.get("/console/error-pages/defaults")
    async def defaults(request: Request, user: Any = Depends(auth_dependency)) -> JSONResponse:
        service = pages()
        language = request.query_params.get("language") or request.headers.get("accept-language", "")
        items = [{"status": status, "setting": setting, "html": service.default_page(status, language) if service is not None else ""} for status, setting in _KINDS]
        return JSONResponse({"items": items, "total": len(items)}, headers={"Cache-Control": "no-cache"})

    return router
