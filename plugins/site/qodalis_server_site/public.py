"""The public routes (``/api/qd/site/public``, anonymous): the uploads of a site and the form posts of its pages."""

from __future__ import annotations

import re
from typing import Any

from fastapi import APIRouter, Request, Response
from fastapi.responses import JSONResponse, RedirectResponse

from .http import client_ip, form_body, guarded
from .model import LIMITS, SiteError
from .service import SiteService

_BLOCK = re.compile(r"[A-Za-z0-9_-]{1,32}", re.ASCII)


def _accepts_json(request: Request) -> bool:
    return "application/json" in request.headers.get("accept", "").lower()


def create_public_router(service: SiteService) -> APIRouter:
    router = APIRouter()

    @router.api_route("/media/{media_id}/{file_name}", methods=["GET", "HEAD"])
    @guarded
    async def media(media_id: str, file_name: str, request: Request) -> Any:  # noqa: ARG001
        found = await service.media_file(media_id)
        if not found:
            return JSONResponse({"error": "not found", "code": "not_found"}, status_code=404)
        record, data = found["media"], found["bytes"]
        etag = f'"{record["id"]}"'
        headers = {
            "Cache-Control": "public, max-age=31536000, immutable", "X-Content-Type-Options": "nosniff",
            "Content-Security-Policy": "default-src 'none'; sandbox", "ETag": etag,
        }
        if request.headers.get("if-none-match") == etag:
            return Response(status_code=304, headers=headers)
        headers["Content-Type"] = record["contentType"]
        headers["Content-Length"] = str(len(data))
        return Response(content=b"" if request.method == "HEAD" else data, status_code=200, headers=headers)

    @router.post("/forms/{form_id}")
    @guarded
    async def post_form(form_id: str, request: Request) -> Any:
        no_store = {"Cache-Control": "no-store"}
        wants_json = _accepts_json(request)
        body = await form_body(request, LIMITS.MAX_FORM_BODY_BYTES)
        try:
            outcome = await service.submit_form(form_id, body, client_ip(request))
        except SiteError as err:
            if err.status == 404 or wants_json:
                raise
            # A browser form goes back to the page with the error message shown
            form = await service.store.get_form(form_id)
            site = await service.store.get_site(form["siteId"]) if form else None
            if not site:
                raise
            block = body.get("_block") if isinstance(body.get("_block"), str) else ""
            page = body.get("_page") if isinstance(body.get("_page"), str) else ""
            target = await service.redirect_after_form(site, page, block if _BLOCK.fullmatch(block) else None, False)
            return RedirectResponse(target, status_code=303, headers=no_store)
        if wants_json:
            return JSONResponse({"ok": True}, status_code=201, headers=no_store)
        target = await service.redirect_after_form(outcome["site"], outcome["pagePath"], outcome["blockId"], True)
        return RedirectResponse(target, status_code=303, headers=no_store)

    @router.api_route("/{rest:path}", methods=["GET", "POST", "PUT", "PATCH", "DELETE", "HEAD"], include_in_schema=False)
    async def unknown(rest: str) -> Any:  # noqa: ARG001
        return JSONResponse({"error": "not found", "code": "not_found"}, status_code=404)

    return router
