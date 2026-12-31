"""The public routes (``/api/qd/site/public``, anonymous): the uploads of a site and the form posts of its pages."""

from __future__ import annotations

import functools
import re
from urllib.parse import quote
from typing import Any, Awaitable, Callable

from fastapi import APIRouter, Request, Response
from fastapi.responses import JSONResponse, RedirectResponse, StreamingResponse

from qodalis_server.filesystem.http_helpers import etag_matches, parse_range

from .media_files import etag_prefix

from .http import client_ip, error_response, form_body, guarded
from .model import LIMITS, SiteError
from .service import SiteService

#: What ``encodeURIComponent`` leaves as it is.
_URI_SAFE = "-_.!~*'()"
_BLOCK = re.compile(r"[A-Za-z0-9_-]{1,32}", re.ASCII)


#: What every file of a theme or a block pack, and an SVG of the media, is sent with: sandboxed, nothing loadable but inline styles.
SANDBOX_FILE_CSP = "sandbox; default-src 'none'; style-src 'unsafe-inline'"


def anonymous(fn: Callable[..., Awaitable[Any]]) -> Callable[..., Awaitable[Any]]:
    """Anonymous routes carry no credentials: a sandboxed page of a site (no origin of its own) may read them (``Access-Control-Allow-Origin: *``).  Put it
    outside ``guarded`` so the error answers carry the header too."""

    @functools.wraps(fn)
    async def wrapper(*args: Any, **kwargs: Any) -> Any:
        result = await fn(*args, **kwargs)
        if isinstance(result, Response):
            result.headers["Access-Control-Allow-Origin"] = "*"
        return result

    return wrapper


def _trusts_proxy(request: Request) -> bool:
    return bool(getattr(getattr(request.app, "state", None), "qd_trust_proxy_hops", False))


def _is_secure(request: Request) -> bool:
    """Whether the visitor came over https (``X-Forwarded-Proto`` counts only behind a trusted proxy)."""
    if request.url.scheme == "https":
        return True
    return _trusts_proxy(request) and request.headers.get("x-forwarded-proto", "").split(",")[0].strip().lower() == "https"


def _accepts_json(request: Request) -> bool:
    return "application/json" in request.headers.get("accept", "").lower()


def create_public_router(service: SiteService) -> APIRouter:
    router = APIRouter()

    @router.api_route("/media/{media_id}/{file_name}", methods=["GET", "HEAD"])
    @anonymous
    @guarded
    async def media(media_id: str, file_name: str, request: Request) -> Any:  # noqa: ARG001
        found = await service.open_media(media_id)
        if not found:
            return JSONResponse({"error": "not found", "code": "not_found"}, status_code=404)
        record = found["media"]
        quoted = f'"{record["etag"]}"'
        # ``?v=`` names the version of the file the address was built for: only then may it be cached for good
        current = request.query_params.get("v") == etag_prefix(record["etag"]) and bool(record["etag"])
        headers = {
            "Content-Type": record["contentType"], "Accept-Ranges": "bytes",
            "Cache-Control": "public, max-age=31536000, immutable" if current else "public, max-age=300",
            "X-Content-Type-Options": "nosniff", "ETag": quoted,
            # An SVG is a document that can hold scripts and styles: it is shown only in an image, and as a page of its own it is sandboxed and empty (what the file
            # holds now may differ from what was checked)
            "Content-Security-Policy": SANDBOX_FILE_CSP if record["contentType"] == "image/svg+xml" else "default-src 'none'; sandbox",
        }
        if etag_matches(request.headers.get("if-none-match"), record["etag"]):
            return Response(status_code=304, headers=headers)
        size = record["size"]
        # If-Range: the range applies only while the file is the one the caller has
        if_range = request.headers.get("if-range")
        range_header = None if if_range is not None and if_range != quoted else request.headers.get("range")
        parsed = parse_range(range_header, size)
        if parsed.kind == "unsatisfiable":
            return Response(status_code=416, headers={**headers, "Content-Range": f"bytes */{size}"})
        start, end = (parsed.start, parsed.end) if parsed.kind == "range" else (0, size - 1)
        if parsed.kind == "range":
            headers["Content-Range"] = f"bytes {start}-{end}/{size}"
        headers["Content-Length"] = str(0 if size == 0 else end - start + 1)
        status = 206 if parsed.kind == "range" else 200
        if request.method == "HEAD" or size == 0:
            return Response(status_code=status, headers=headers)
        return StreamingResponse(found["read"](start, end), status_code=status, headers=headers)

    @router.post("/forms/{form_id}")
    @anonymous
    @guarded
    async def post_form(form_id: str, request: Request) -> Any:
        no_store = {"Cache-Control": "no-store"}
        wants_json = _accepts_json(request)
        # a site in maintenance answers 503 with Retry-After before the body is read, whatever the client accepts (a browser form is not sent back to the page)
        posting = await service.form_in_maintenance(form_id)
        if posting:
            return JSONResponse({"error": "the site is in maintenance; try again later", "code": "maintenance"}, status_code=503,
                                headers={**no_store, "Retry-After": str(posting["retryAfter"])})
        body = await form_body(request, LIMITS.MAX_FORM_BODY_BYTES)
        try:
            outcome = await service.submit_form(form_id, body, client_ip(request))
        except SiteError as err:
            if err.status == 503:
                return JSONResponse({"error": err.message, "code": err.code}, status_code=503, headers={**no_store, "Retry-After": str((err.extra or {}).get("retryAfter") or 300)})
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

    # A press of a button that starts a flow (see "Buttons that start a flow"): a browser form gets 303 back (the message in a short-lived cookie), a script gets JSON
    @router.post("/sites/{site_id}/actions/{action_id}")
    @anonymous
    @guarded
    async def press_action(site_id: str, action_id: str, request: Request) -> Any:
        no_store = {"Cache-Control": "no-store"}
        # a site in maintenance answers 503 with Retry-After whatever the client accepts (a browser form is not sent back to the page): nothing stored, no flow started
        pressing = await service.actions.in_maintenance(site_id)
        if pressing:
            return JSONResponse({"error": "the site is in maintenance; try again later", "code": "maintenance"}, status_code=503, headers={**no_store, "Retry-After": str(pressing["retryAfter"])})
        body = await form_body(request, LIMITS.MAX_FORM_BODY_BYTES)
        try:
            outcome = await service.actions.press(site_id, action_id, body, {
                "ip": client_ip(request), "origin": request.headers.get("origin"), "referer": request.headers.get("referer"), "host": request.headers.get("host"),
                "scheme": "https" if _is_secure(request) else request.url.scheme,
                "userAgent": request.headers.get("user-agent"), "language": request.headers.get("accept-language"),
                "forwardedUntrusted": bool(request.headers.get("x-forwarded-for")) and not _trusts_proxy(request)})
        except SiteError as err:
            response = error_response(err)
            response.headers["Cache-Control"] = "no-store"
            if err.status == 503 and err.code == "maintenance":
                response.headers["Retry-After"] = str((err.extra or {}).get("retryAfter") or 300)
            return response
        if _accepts_json(request):
            content = {"ok": outcome["ok"], "message": outcome["message"], "redirect": outcome["redirect"], **({} if outcome["ok"] else {"code": outcome["code"]})}
            return JSONResponse(content, status_code=outcome["status"], headers=no_store)
        # without a script the message travels in a cookie the page may show (30 seconds, the site's own path)
        cookie = (f"qs_action={'ok' if outcome['ok'] else 'fail'}:{quote(outcome['message'], safe=_URI_SAFE)}; Path={outcome['site'].get('pathPrefix') or '/'}; Max-Age=30; SameSite=Lax"
                  + ("; Secure" if _is_secure(request) else ""))
        target = outcome["redirect"] if outcome["ok"] and outcome["redirect"] else service.actions.back_to(outcome)
        response = RedirectResponse(target, status_code=303, headers=no_store)
        response.headers.append("Set-Cookie", cookie)
        return response

    @router.api_route("/{rest:path}", methods=["GET", "POST", "PUT", "PATCH", "DELETE", "HEAD"], include_in_schema=False)
    @anonymous
    async def unknown(rest: str) -> Any:  # noqa: ARG001
        return JSONResponse({"error": "not found", "code": "not_found"}, status_code=404)

    return router
