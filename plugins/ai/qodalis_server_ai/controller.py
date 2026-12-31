"""The HTTP API of the assistant (spec 4.6, 6.3, 6.4): thin over the store, the turn runner and the completion service.  Every route passes the full auth
context of the request as the caller (a server without an auth provider: the anonymous administrator); a conversation is its owner's, and ``ai:audit``
reads another person's without writing to it.  What is stored as the identity of a conversation is never sent back."""

from __future__ import annotations

import base64
import binascii
import json
import re
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Awaitable, Callable, Optional

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, Response

from qodalis_server.utils.body_limit import RequestBodyTooLarge, declares_json, read_capped
from qodalis_server_abstractions import has_qd_permission
from qodalis_server_abstractions.paging import PagingError, parse_page_required, slice_page

from .approvals import approval_view, can_grant_approval
from .budget import iso, utc_day_range
from .completion import UNKNOWN_CAPABILITIES, AiCompletion
from .errors import AiError
from .events import AiStreams
from .identity import AiIdentity
from .model import AI_PREFIX, AiCapabilityError
from .providers import AiProviders
from .sentences import SENTENCES
from .store import AiStore, PageRequest
from .turn import AiTurnRunner

__all__ = ["AUTH_STATE_KEY", "MAX_ATTACHMENTS", "MAX_ATTACHMENT_BYTES", "MAX_CONTEXT_BYTES", "AiApiDeps", "create_ai_router", "view_of"]

#: Key under ``scope["state"]`` where the auth plugin stores the caller (shared with ``qodalis_server.security``).
AUTH_STATE_KEY = "qd_auth"
MAX_ATTACHMENTS = 4
MAX_ATTACHMENT_BYTES = 5 * 1024 * 1024
MAX_CONTEXT_BYTES = 2048
MAX_TEXT = 100_000
MAX_TITLE = 200
#: The body of a message holds up to four attachments of 5 MiB as base64; every other route keeps a small body.
BIG_BODY = 30 * 1024 * 1024
SMALL_BODY = 100 * 1024
IMAGE_TYPES = {"image/png", "image/jpeg", "image/webp", "image/gif"}
_BASE64 = re.compile(r"^[A-Za-z0-9+/]*={0,2}$")
_LANGUAGE = re.compile(r"^[A-Za-z]{2,3}(-[A-Za-z0-9]{1,8})*$")
_INSTANT = re.compile(r"^\d{4}-\d{2}-\d{2}(T[\d:.]+Z?)?$")
_SUMS = ("input", "output", "cacheRead", "cacheWrite", "billable")


class AiApiDeps:
    """What the routes need: ``store``, ``runner`` (``None`` when the server has no tool service: nothing can run), ``completion``, ``providers``, ``settings()``,
    ``connection()``, ``identity``, ``streams``, ``anonymous()`` (the context of the anonymous administrator), ``audit(entry)``, ``announce(user_id,
    conversation_id)``, ``now()`` and ``logger``."""

    def __init__(self, *, store: AiStore, runner: Optional[AiTurnRunner], completion: AiCompletion, providers: AiProviders, settings: Callable[[], dict[str, Any]],
                 connection: Callable[[], Any], identity: AiIdentity, streams: AiStreams, anonymous: Callable[[], dict[str, Any]], audit: Callable[[dict[str, Any]], None],
                 announce: Callable[[str, str], None], now: Callable[[], datetime], logger: Any = None) -> None:
        self.store, self.runner, self.completion, self.providers, self.settings, self.connection = store, runner, completion, providers, settings, connection
        self.identity, self.streams, self.anonymous, self.audit, self.announce, self.now, self.logger = identity, streams, anonymous, audit, announce, now, logger


def _bad(message: str, field: Optional[str] = None) -> AiError:
    return AiError("bad_request", message, 400, {"field": field} if field else None)


def _not_found() -> AiError:
    return AiError("not_found", "Conversation not found.", 404)


def context_of(request: Request, deps: AiApiDeps) -> dict[str, Any]:
    """The caller of a request as the plain context the conversation stores (``userId``, ``userName``, ``permissions``, ``groups?``, ``sessionId?``, ``tokenId?``):
    the one the auth plugin attached to the request, or the anonymous administrator's on a server that identifies nobody."""
    state = request.scope.get("state")
    ctx = state.get(AUTH_STATE_KEY) if isinstance(state, dict) else (getattr(state, AUTH_STATE_KEY, None) if state is not None else None)
    if ctx is None:
        return deps.anonymous()
    if isinstance(ctx, dict):
        return ctx
    user = getattr(ctx, "user", None)
    out: dict[str, Any] = {"userId": getattr(user, "id", None) or getattr(ctx, "user_id", ""), "permissions": list(getattr(ctx, "permissions", None) or [])}
    out["userName"] = getattr(user, "username", None) or getattr(user, "name", None) or out["userId"]
    if getattr(ctx, "groups", None) is not None:
        out["groups"] = list(ctx.groups)
    session = getattr(ctx, "session", None)
    if session is not None:
        out["sessionId"] = session.id
    token_id = getattr(ctx, "api_token_id", None)
    if token_id:
        out["tokenId"] = token_id
    return out


def _can(context: dict[str, Any], permission: str) -> bool:
    return has_qd_permission(context.get("permissions"), permission)


def view_of(conversation: dict[str, Any], admin: bool) -> dict[str, Any]:
    """The conversation as a client sees it: never the stored identity, nor which copy of the server owns it; the provider type and model id only with ``ai:admin``."""
    hidden = {"auth", "ownerId", "leaseUntil"} | (set() if admin else {"providerType", "model"})
    return {k: v for k, v in conversation.items() if k not in hidden}


def _message_view(message: dict[str, Any]) -> dict[str, Any]:
    """A stored message as a client sees it (the provider's own data stays on the server)."""
    return {k: v for k, v in message.items() if k != "providerData"}


def _text(value: Any, name: str, max_: int, required: bool = False) -> Optional[str]:
    if value is None:
        if required:
            raise _bad(f"{name} is required", name)
        return None
    if not isinstance(value, str):
        raise _bad(f"{name} must be text", name)
    if len(value) > max_:
        raise _bad(f"{name} is longer than {max_} characters", name)
    return value


def _language_of(request: Request) -> Optional[str]:
    """The language the person reads the Console in: the header the Console sends, else the browser's first language."""
    raw = request.headers.get("x-qd-language") or request.headers.get("accept-language") or ""
    first = raw.split(",")[0].split(";")[0].strip()
    return first if first and _LANGUAGE.match(first) else None


def _page_context_of(raw: Any) -> Optional[dict[str, Any]]:
    """The page context of a message: at most 2 KiB as sent, with only the keys of the spec kept."""
    if raw is None:
        return None
    if not isinstance(raw, dict):
        raise _bad("context must be an object", "context")
    if len(json.dumps(raw, separators=(",", ":"), ensure_ascii=False).encode("utf-8")) > MAX_CONTEXT_BYTES:
        raise _bad("The page context is over 2 KiB.", "context")
    context: dict[str, Any] = {}
    if raw.get("route") is not None:
        context["route"] = _text(raw["route"], "context.route", 512)
    if raw.get("page") is not None:
        page = raw["page"]
        if not isinstance(page, dict):
            raise _bad("context.page must be an object", "context")
        out: dict[str, Any] = {"plugin": _text(page.get("plugin"), "context.page.plugin", 100, True)}
        for key, limit in (("kind", 100), ("id", 200), ("title", 300)):
            if page.get(key) is not None:
                out[key] = _text(page[key], f"context.page.{key}", limit)
        context["page"] = out
    return context


async def _attachments_of(raw: Any, deps: AiApiDeps) -> list[dict[str, Any]]:
    """The attachments of a message as parts: checked for number, kind, type and size, and against what the model takes."""
    if raw is None:
        return []
    if not isinstance(raw, list):
        raise _bad("attachments must be a list", "attachments")
    if len(raw) > MAX_ATTACHMENTS:
        raise _bad(f"At most {MAX_ATTACHMENTS} attachments.", "attachments")
    if not raw:
        return []
    parsed = []
    for i, item in enumerate(raw):
        if not isinstance(item, dict):
            raise _bad(f"attachments[{i}] must be an object", "attachments")
        kind = item.get("kind")
        media = item["mediaType"].lower().split(";")[0].strip() if isinstance(item.get("mediaType"), str) else ""
        name = item["name"].strip()[:200] if isinstance(item.get("name"), str) and item["name"].strip() else f"attachment-{i + 1}"
        if kind not in ("image", "file"):
            raise AiError("attachment_refused", f"attachments[{i}]: kind must be image or file", 400)
        data = item.get("data")
        if not isinstance(data, str) or not _BASE64.match(data):
            raise AiError("attachment_refused", f"{name}: the data must be base64", 400)
        size = (len(data) * 3) // 4 - (2 if data.endswith("==") else 1 if data.endswith("=") else 0)
        if size > MAX_ATTACHMENT_BYTES:
            raise AiError("attachment_refused", f"{name} is over 5 MiB.", 400)
        accepted = media in IMAGE_TYPES if kind == "image" else (media == "application/pdf" or media.startswith("text/"))
        if not accepted:
            raise AiError("attachment_refused", f"{name}: {media or 'this type'} is not accepted (images: PNG, JPEG, WebP, GIF; files: PDF and text).", 400)
        parsed.append({"kind": kind, "name": name, "mediaType": media, "data": data})
    capabilities = (await deps.completion.target("assistant"))["capabilities"] or UNKNOWN_CAPABILITIES
    parts: list[dict[str, Any]] = []
    for a in parsed:
        if a["kind"] == "image":
            if not capabilities.get("images"):
                raise AiError("capability_missing", "The model of the assistant cannot read images.", 400, {"capability": "images"})
            parts.append({"kind": "image", "mediaType": a["mediaType"], "data": a["data"]})
        elif capabilities.get("files"):
            parts.append({"kind": "file", "name": a["name"], "mediaType": a["mediaType"], "data": a["data"]})
        # A text file goes as text for a model that takes no files; a PDF cannot
        elif a["mediaType"].startswith("text/"):
            parts.append({"kind": "text", "text": f"Attachment {a['name']}:\n{_decode(a['data'])}"})
        else:
            raise AiError("capability_missing", "The model of the assistant cannot read files.", 400, {"capability": "files"})
    return parts


def _decode(data: str) -> str:
    try:
        return base64.b64decode(data, validate=False).decode("utf-8", errors="replace")
    except (binascii.Error, ValueError):
        return ""


def _instant_of(raw: Any, name: str, fallback: datetime) -> datetime:
    """The date of a ``from`` or ``to`` query value (a day or a time), or the default."""
    if raw is None or raw == "":
        return fallback
    if not isinstance(raw, str) or not _INSTANT.match(raw):
        raise PagingError(f"{name} must be a date (2026-12-30)", name)
    try:
        at = datetime.fromisoformat(f"{raw}T00:00:00+00:00" if len(raw) == 10 else raw.replace("Z", "+00:00"))
    except ValueError:
        raise PagingError(f"{name} must be a date (2026-12-30)", name) from None
    return at if at.tzinfo else at.replace(tzinfo=timezone.utc)


def _sum_into(table: dict[str, dict[str, Any]], key: str, label: dict[str, Any], row: dict[str, Any]) -> None:
    total = table.setdefault(key, {**label, **{k: 0 for k in _SUMS}, "cost": None})
    for k in _SUMS:
        total[k] += row[k]
    if row.get("cost") is not None:
        total["cost"] = (total["cost"] or 0) + row["cost"]


def _query(request: Request) -> dict[str, Any]:
    return dict(request.query_params)


async def _body(request: Request, limit: int) -> dict[str, Any]:
    """The JSON body of a request (an object); a body of another type, or none, is an empty one, as with Node's ``express.json``."""
    raw = await read_capped(request, limit)
    if not declares_json(request) or not raw.strip():
        return {}
    try:
        value = json.loads(raw)
    except ValueError:
        raise AiError("invalid_json", "the body is not valid JSON", 400) from None
    return value if isinstance(value, dict) else {}


def error_response(error: BaseException) -> Optional[JSONResponse]:
    """The answer for a failure of the API, or ``None`` for anything else (the server's own handler takes it)."""
    if isinstance(error, AiError):
        return JSONResponse({"error": error.code, "message": error.message, **(error.extra or {})}, status_code=error.status)
    if isinstance(error, AiCapabilityError):
        return JSONResponse({"error": "capability_missing", "capability": error.capability, "message": str(error)}, status_code=400)
    if isinstance(error, PagingError):
        return JSONResponse({"error": "invalid_field", "message": error.message, "field": error.field}, status_code=400)
    if isinstance(error, RequestBodyTooLarge):
        return JSONResponse({"error": "too_large", "message": "the body is too large"}, status_code=413)
    return None


def create_ai_router(deps: AiApiDeps) -> APIRouter:
    router = APIRouter()
    store = deps.store

    def guarded(fn: Callable[..., Awaitable[Any]]) -> Callable[..., Awaitable[Any]]:
        import functools

        @functools.wraps(fn)
        async def wrapper(*args: Any, **kwargs: Any) -> Any:
            try:
                return await fn(*args, **kwargs)
            except Exception as error:  # noqa: BLE001
                answer = error_response(error)
                if answer is None:
                    raise
                return answer

        return wrapper

    async def find(request: Request, conversation_id: str, audit: bool = False) -> tuple[dict[str, Any], dict[str, Any]]:
        """A conversation of the caller's; with ``audit`` an auditor reads others' as well.  Anything else is "not found"."""
        context = context_of(request, deps)
        conversation = await store.conversations.get(conversation_id)
        if not conversation:
            raise _not_found()
        if conversation["userId"] != context["userId"] and not (audit and _can(context, "ai:audit")):
            raise _not_found()
        return conversation, context

    def runner() -> AiTurnRunner:
        if deps.runner is None:
            raise AiError("not_configured", SENTENCES["notConfigured"], 503)
        return deps.runner

    @router.get("/status")
    @guarded
    async def status(request: Request) -> Any:
        context = context_of(request, deps)
        admin = _can(context, "ai:admin")
        try:
            target: Optional[dict[str, Any]] = await deps.completion.target("assistant")
        except Exception:  # noqa: BLE001
            target = None
        settings = deps.settings()
        if target is None:
            return {"configured": False, "canAdmin": admin}
        return {"configured": True, "assistant": {"capabilities": target["capabilities"] or UNKNOWN_CAPABILITIES}, "shell": settings["shell"],
                "budget": {"usedToday": await deps.completion.used_today(context["userId"]), "dailyLimit": settings["dailyTokensPerUser"]}, "canAdmin": admin,
                **({"providerType": target["provider"].type, "model": settings["model"].strip(), "smallModel": (settings.get("smallModel") or "").strip() or settings["model"].strip()} if admin else {})}

    @router.get("/models")
    @guarded
    async def models(request: Request) -> Any:
        if not _can(context_of(request, deps), "ai:admin"):
            raise AiError("forbidden", "This needs the permission ai:admin.", 403)
        page, size = parse_page_required(request.query_params)
        connection = deps.connection()
        manual = deps.settings()["models"]
        try:
            listed = await deps.providers.models(connection, manual) if connection else manual
        except Exception:  # noqa: BLE001
            listed = manual
        return slice_page(listed, page, size)

    @router.get("/conversations")
    @guarded
    async def list_conversations(request: Request) -> Any:
        context = context_of(request, deps)
        query = _query(request)
        page, size = parse_page_required(query)
        user_id = context["userId"]
        if isinstance(query.get("user"), str) and query["user"] and query["user"] != context["userId"]:
            if not _can(context, "ai:audit"):
                raise AiError("forbidden", "This needs the permission ai:audit.", 403)
            user_id = query["user"]
        q = query["q"].strip() if isinstance(query.get("q"), str) and query["q"].strip() else None
        found = await store.conversations.list(user_id, PageRequest.of(page, size), q)
        admin = _can(context, "ai:admin")
        return {"items": [view_of(c, admin) for c in found["items"]], "total": found["total"]}

    @router.post("/conversations", status_code=201)
    @guarded
    async def create(request: Request) -> Any:
        context = context_of(request, deps)
        body = await _body(request, SMALL_BODY)
        title = (_text(body.get("title"), "title", MAX_TITLE) or "").strip()
        target = await deps.completion.target("assistant")
        now = iso(deps.now())
        conversation = {"id": str(uuid.uuid4()), "userId": context["userId"], "userName": context["userName"], "title": title, "status": "idle", "auth": deps.identity.capture(context),
                        "providerType": target["provider"].type, "model": target["id"], "grants": [], "loadedTools": [], "lastSeq": 0,
                        "tokens": {"input": 0, "output": 0, "cacheRead": 0, "cacheWrite": 0}, "createdAt": now, "updatedAt": now}
        await store.conversations.create(conversation)
        deps.announce(context["userId"], conversation["id"])
        return JSONResponse(view_of(conversation, _can(context, "ai:admin")), status_code=201)

    @router.get("/conversations/{conversation_id}")
    @guarded
    async def get_conversation(request: Request, conversation_id: str) -> Any:
        conversation, context = await find(request, conversation_id, audit=True)
        always_ask = deps.settings()["alwaysAsk"]
        pending = await store.approvals.pending(conversation["id"])
        return {**view_of(conversation, _can(context, "ai:admin")), "approvals": [approval_view(a, can_grant_approval(a["tool"], a["class"], always_ask)) for a in pending]}

    @router.get("/conversations/{conversation_id}/messages")
    @guarded
    async def list_messages(request: Request, conversation_id: str) -> Any:
        conversation, _ = await find(request, conversation_id, audit=True)
        page, size = parse_page_required(request.query_params)
        found = await store.messages.list(conversation["id"], PageRequest.of(page, size))
        return {"items": [_message_view(m) for m in found["items"]], "total": found["total"]}

    @router.patch("/conversations/{conversation_id}")
    @guarded
    async def rename(request: Request, conversation_id: str) -> Any:
        conversation, context = await find(request, conversation_id)
        body = await _body(request, SMALL_BODY)
        title = (_text(body.get("title"), "title", MAX_TITLE, True) or "").strip()
        if not title:
            raise _bad("title is required", "title")
        await store.conversations.update(conversation["id"], {"title": title, "updatedAt": iso(deps.now())})
        deps.announce(conversation["userId"], conversation["id"])
        return view_of(await store.conversations.get(conversation["id"]) or {**conversation, "title": title}, _can(context, "ai:admin"))

    @router.delete("/conversations/{conversation_id}")
    @guarded
    async def delete(request: Request, conversation_id: str) -> Any:
        conversation, context = await find(request, conversation_id)
        if conversation["status"] in ("running", "restarting"):
            raise AiError("turn_running", "The conversation is running a turn. Stop it first.", 409)
        await store.conversations.delete(conversation["id"])
        deps.audit({"event": "ai.conversation.deleted", "conversationId": conversation["id"], "userId": context["userId"], "userName": context["userName"]})
        deps.announce(conversation["userId"], conversation["id"])
        return Response(status_code=204)

    @router.post("/conversations/{conversation_id}/messages", status_code=202)
    @guarded
    async def send(request: Request, conversation_id: str) -> Any:
        conversation, context = await find(request, conversation_id)
        body = await _body(request, BIG_BODY)
        message = _text(body.get("text"), "text", MAX_TEXT) or ""
        attachments = await _attachments_of(body.get("attachments"), deps)
        page = _page_context_of(body.get("context"))
        language = _language_of(request)
        started = await runner().send(conversation["id"], context, {"text": message, **({"attachments": attachments} if attachments else {}), **({"context": page} if page else {}),
                                                                   **({"language": language} if language else {})})
        deps.announce(conversation["userId"], conversation["id"])
        return JSONResponse(started, status_code=202)

    @router.get("/conversations/{conversation_id}/events")
    @guarded
    async def events(request: Request, conversation_id: str) -> Any:
        conversation, _ = await find(request, conversation_id, audit=True)
        raw = request.query_params.get("after")
        if raw is None:
            raw = request.headers.get("last-event-id")
        after = 0
        if raw is not None and raw != "":
            if not re.match(r"^\d{1,15}$", raw):
                raise _bad("after must be a sequence number (0 or more)", "after")
            after = int(raw)
        return deps.streams.serve(conversation["id"], after)

    @router.post("/conversations/{conversation_id}/approvals/{approval_id}", status_code=202)
    @guarded
    async def decide(request: Request, conversation_id: str, approval_id: str) -> Any:
        conversation, context = await find(request, conversation_id)
        body = await _body(request, SMALL_BODY)
        if body.get("decision") not in ("approve", "deny"):
            raise _bad("decision must be 'approve' or 'deny'", "decision")
        if "scope" in body and body["scope"] not in ("once", "conversation"):
            raise _bad("scope must be 'once' or 'conversation'", "scope")
        if "args" in body and not isinstance(body["args"], dict):
            raise _bad("args must be an object", "args")
        reason = _text(body.get("reason"), "reason", 1000)
        decision = {"decision": body["decision"], **({"scope": body["scope"]} if body.get("scope") else {}), **({"args": body["args"]} if body.get("args") else {}),
                    **({"reason": reason} if reason else {})}
        await runner().decide(conversation["id"], approval_id, context, decision)
        deps.announce(conversation["userId"], conversation["id"])
        return JSONResponse({}, status_code=202)

    @router.post("/conversations/{conversation_id}/stop", status_code=202)
    @guarded
    async def stop(request: Request, conversation_id: str) -> Any:
        conversation, _ = await find(request, conversation_id)
        # The owner is checked above: the runner's ``stop`` takes no caller.  The turn ends on its own; the stream says when
        runner().track(runner().stop(conversation["id"]), f"stopping conversation {conversation['id']}")
        return JSONResponse({}, status_code=202)

    @router.post("/conversations/{conversation_id}/continue", status_code=202)
    @guarded
    async def continue_(request: Request, conversation_id: str) -> Any:
        conversation, context = await find(request, conversation_id)
        started = await runner().continue_(conversation["id"], context)
        deps.announce(conversation["userId"], conversation["id"])
        return JSONResponse(started, status_code=202)

    def window(query: dict[str, Any]) -> tuple[datetime, datetime]:
        """The window of a usage query: the last 30 days, or what ``from`` and ``to`` name."""
        today = utc_day_range(deps.now())
        to = _instant_of(query.get("to"), "to", today[1])
        from_ = _instant_of(query.get("from"), "from", today[1] - timedelta(days=30))
        if from_ >= to:
            raise PagingError("from must be before to", "from")
        return from_, to

    @router.get("/usage")
    @guarded
    async def usage(request: Request) -> Any:
        context = context_of(request, deps)
        query = _query(request)
        page, size = parse_page_required(query)
        from_, to = window(query)
        rows = await store.usage.by_day_model(context["userId"], iso(from_), iso(to))
        if _can(context, "ai:admin"):
            return slice_page(rows, page, size)
        # A model id is for ai:admin only: the rows of a day are one
        by_day: dict[str, dict[str, Any]] = {}
        for row in rows:
            _sum_into(by_day, row["day"], {"day": row["day"]}, row)
        return slice_page(list(by_day.values()), page, size)

    @router.get("/usage/all")
    @guarded
    async def usage_all(request: Request) -> Any:
        context = context_of(request, deps)
        if not _can(context, "ai:audit"):
            raise AiError("forbidden", "This needs the permission ai:audit.", 403)
        query = _query(request)
        page, size = parse_page_required(query)
        from_, to = window(query)
        people = await store.usage.by_user(iso(from_), iso(to), PageRequest.of(page, size))
        rows = await store.usage.by_day_model(None, iso(from_), iso(to))
        by_model: dict[str, dict[str, Any]] = {}
        by_day: dict[str, dict[str, Any]] = {}
        for row in rows:
            _sum_into(by_model, row["model"], {"model": row["model"]}, row)
            _sum_into(by_day, row["day"], {"day": row["day"]}, row)
        # The totals by model (and so the model ids) only with ai:admin as well
        names = await store.conversations.latest_user_names([p["userId"] for p in people["items"]])
        items = [{"userId": p["userId"], **({"userName": names[p["userId"]]} if p["userId"] in names else {}), **p} for p in people["items"]]
        return {"items": items, "total": people["total"], **({"byModel": list(by_model.values())} if _can(context, "ai:admin") else {}), "byDay": list(by_day.values())}

    return router
