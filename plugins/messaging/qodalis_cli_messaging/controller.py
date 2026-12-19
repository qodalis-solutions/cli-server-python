"""The admin API — ``/api/v1/qcli/messaging`` (CLI authentication): send, the delivery log, templates, providers, suppressions,
the capture inbox and stats.  ``messaging:send`` sends, ``messaging:read`` reads the log, stats and capture, ``messaging:manage``
edits templates, retries and cancels (and sees addresses and bodies), ``messaging:admin`` runs providers and suppressions."""

from __future__ import annotations

from typing import Any
from urllib.parse import quote

from fastapi import APIRouter, Depends, Request, Response
from fastapi.responses import JSONResponse

from .http import SEND_BODY_LIMIT, caller_of, guarded, json_body
from .service import MessagingService


def _http_params(request: Request) -> dict[str, str]:
    """The query of a list request without ``skip`` / ``take``: over HTTP a list pages with ``page`` and ``size`` only (the terminal
    commands pass ``skip`` / ``take`` themselves)."""
    return {k: v for k, v in request.query_params.items() if k not in ("skip", "take")}


def create_messaging_router(service: MessagingService, ready: Any) -> APIRouter:
    router = APIRouter(dependencies=[Depends(ready)])

    def ok(value: Any, status: int = 200) -> JSONResponse:
        return JSONResponse(value, status_code=status)

    # Takes ``attachments`` (base64 ``content``, up to the ``maxAttachmentBytes`` setting): the body is read here, up to 16 MB
    @router.post("/send")
    @guarded
    async def send(request: Request) -> Any:
        return ok(await service.send(await json_body(request, SEND_BODY_LIMIT), caller_of(request)), 202)

    @router.get("/messages")
    @guarded
    async def list_messages(request: Request) -> Any:
        return ok(await service.list_messages(caller_of(request), service.parse_query(_http_params(request))))

    @router.get("/messages/{message_id}")
    @guarded
    async def get_message(message_id: str, request: Request) -> Any:
        return ok(await service.get_message(caller_of(request), message_id))

    @router.post("/messages/{message_id}/retry")
    @guarded
    async def retry(message_id: str, request: Request) -> Any:
        return ok(await service.retry(caller_of(request), message_id))

    @router.post("/messages/{message_id}/cancel")
    @guarded
    async def cancel(message_id: str, request: Request) -> Any:
        return ok(await service.cancel(caller_of(request), message_id))

    @router.get("/stats")
    @guarded
    async def stats(request: Request) -> Any:
        return ok(await service.stats(caller_of(request), request.query_params.get("since")))

    @router.get("/templates")
    @guarded
    async def list_templates(request: Request) -> Any:
        return ok(await service.list_templates(caller_of(request), _http_params(request)))

    # Declared before the three-segment template routes
    @router.post("/templates/preview")
    @guarded
    async def preview(request: Request) -> Any:
        return ok(await service.preview(caller_of(request), await json_body(request)))

    @router.post("/templates/test")
    @guarded
    async def test_send(request: Request) -> Any:
        return ok(await service.test_send(caller_of(request), await json_body(request)), 202)

    @router.get("/templates/{key}/{channel}/{language}")
    @guarded
    async def get_template(key: str, channel: str, language: str, request: Request) -> Any:
        return ok(await service.get_template(caller_of(request), key, channel, language))

    @router.put("/templates/{key}/{channel}/{language}")
    @guarded
    async def save_template(key: str, channel: str, language: str, request: Request) -> Any:
        return ok(await service.save_template(caller_of(request), key, channel, language, await json_body(request)))

    @router.delete("/templates/{key}/{channel}/{language}")
    @guarded
    async def reset_template(key: str, channel: str, language: str, request: Request) -> Any:
        await service.reset_template(caller_of(request), key, channel, language)
        return Response(status_code=204)

    @router.get("/providers")
    @guarded
    async def list_providers(request: Request) -> Any:
        return ok(await service.list_providers(caller_of(request), _http_params(request)))

    @router.post("/providers")
    @guarded
    async def create_provider(request: Request) -> Any:
        return ok(await service.create_provider(caller_of(request), await json_body(request)), 201)

    @router.put("/providers/{provider_id}")
    @guarded
    async def update_provider(provider_id: str, request: Request) -> Any:
        return ok(await service.update_provider(caller_of(request), provider_id, await json_body(request)))

    @router.delete("/providers/{provider_id}")
    @guarded
    async def delete_provider(provider_id: str, request: Request) -> Any:
        await service.delete_provider(caller_of(request), provider_id)
        return Response(status_code=204)

    @router.post("/providers/{provider_id}/test")
    @guarded
    async def test_provider(provider_id: str, request: Request) -> Any:
        return ok(await service.test_provider(caller_of(request), provider_id))

    @router.get("/suppressions")
    @guarded
    async def list_suppressions(request: Request) -> Any:
        return ok(await service.list_suppressions(caller_of(request), _http_params(request)))

    @router.post("/suppressions")
    @guarded
    async def add_suppression(request: Request) -> Any:
        return ok(await service.add_suppression(caller_of(request), await json_body(request)), 201)

    @router.delete("/suppressions/{channel}/{address:path}")
    @guarded
    async def remove_suppression(channel: str, address: str, request: Request) -> Any:
        await service.remove_suppression(caller_of(request), channel, address)
        return Response(status_code=204)

    @router.get("/capture")
    @guarded
    async def list_capture(request: Request) -> Any:
        return ok(await service.list_capture(caller_of(request), _http_params(request)))

    @router.get("/capture/{capture_id}/attachments/{index}")
    @guarded
    async def capture_attachment(capture_id: str, index: str, request: Request) -> Any:
        a = await service.get_capture_attachment(caller_of(request), capture_id, int(index) if index.isdigit() else -1)
        return Response(a["content"], media_type=a["contentType"], headers={
            "Content-Disposition": f"attachment; filename*=UTF-8''{quote(a['name'], safe='')}",
            "X-Content-Type-Options": "nosniff",
            "Cache-Control": "no-store",
        })

    @router.delete("/capture")
    @guarded
    async def clear_capture(request: Request) -> Any:
        await service.clear_capture(caller_of(request))
        return Response(status_code=204)

    return router
