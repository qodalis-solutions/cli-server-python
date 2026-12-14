"""The anonymous endpoints (``/api/qcli/messaging``): ``POST /webhooks/{providerId}`` (the provider verifies its signature on
the raw body) and ``GET|POST /unsubscribe?t=<token>`` (the signed link of marketing email; GET only asks, POST — the button, or
the one-click POST of mail clients (RFC 8058) — unsubscribes)."""

from __future__ import annotations

import html
import urllib.parse
from typing import Any

from fastapi import APIRouter, Depends, Request
from fastapi.responses import HTMLResponse, JSONResponse

from .http import guarded
from .model import MessagingError, ProviderWebhookRequest
from .service import MessagingService

MAX_WEBHOOK_BYTES = 1024 * 1024


def _page(title: str, message_html: str, status: int = 200) -> HTMLResponse:
    body = (f'<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">'
            f'<title>{title}</title></head><body style="font-family:system-ui,sans-serif;max-width:32rem;margin:4rem auto;padding:0 1rem">'
            f"<h1>{title}</h1>{message_html}</body></html>")
    return HTMLResponse(body, status_code=status, headers={"Cache-Control": "no-store"})


def create_public_messaging_router(service: MessagingService, ready: Any) -> APIRouter:
    router = APIRouter(dependencies=[Depends(ready)])

    @router.post("/webhooks/{provider_id}")
    @guarded
    async def webhook(provider_id: str, request: Request) -> Any:
        too_large = JSONResponse({"error": "the body is too large"}, status_code=413)
        try:
            declared = int(request.headers.get("content-length", "0") or 0)
        except ValueError:
            declared = 0
        if declared > MAX_WEBHOOK_BYTES:  # refused before a byte is read
            return too_large
        chunks: list[bytes] = []
        size = 0
        async for chunk in request.stream():  # streamed with a cap: a body without a Content-Length cannot fill the memory
            size += len(chunk)
            if size > MAX_WEBHOOK_BYTES:
                return too_large
            chunks.append(chunk)
        raw = b"".join(chunks)
        headers = {k.lower(): v for k, v in request.headers.items()}
        await service.handle_webhook(provider_id, ProviderWebhookRequest(headers=headers, body=raw.decode("utf-8", "replace")))
        return JSONResponse({"ok": True})

    @router.get("/unsubscribe")
    async def unsubscribe_page(request: Request) -> Any:
        token = request.query_params.get("t", "")
        try:
            channel, address = service.verify_unsubscribe(token)
        except MessagingError as exc:
            return _page("Not valid", f"<p>{html.escape(exc.message)}</p>", exc.status)
        shown = f"{address[0]}***{address[address.index('@'):]}" if channel == "email" and "@" in address else channel
        return _page("Unsubscribe", f"<p>Stop receiving these messages at {html.escape(shown)}?</p>"
                                    f'<form method="post" action="?t={urllib.parse.quote(token)}">'
                                    '<button type="submit" style="font:inherit;padding:.5rem 1rem">Unsubscribe</button></form>')

    @router.post("/unsubscribe")
    async def unsubscribe(request: Request) -> Any:
        wants_html = "text/html" in request.headers.get("accept", "")
        try:
            await service.unsubscribe(request.query_params.get("t", ""))
        except MessagingError as exc:
            if wants_html:
                return _page("Not valid", f"<p>{html.escape(exc.message)}</p>", exc.status)
            return JSONResponse(exc.body(), status_code=exc.status, headers={"Cache-Control": "no-store"})
        if wants_html:
            return _page("Unsubscribed", "<p>You will not receive these messages any more.</p>")
        return JSONResponse({"ok": True}, headers={"Cache-Control": "no-store"})

    return router
