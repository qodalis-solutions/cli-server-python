"""MCP tools of the messaging plugin: ``messaging_send`` (changes data, left out in read-only mode) and the read-only
``messaging_log``, ``messaging_message`` and ``messaging_providers`` (port of the Node reference ``mcp.ts``).  Imported lazily
(needs ``qodalis_server``).  The service checks the permissions against the caller built from the MCP context."""

from __future__ import annotations

import json
from dataclasses import replace
from typing import Any, Awaitable, Callable

from qodalis_server.mcp import McpCallContext, McpTool, McpToolResult, object_schema
from qodalis_server.security import auth_can

from .model import MESSAGE_STATUSES, MESSAGING_ADMIN, MESSAGING_READ, MESSAGING_SEND, MessagingError
from .service import SYSTEM_CALLER, MessagingCaller, MessagingService

READ_ONLY = {"readOnlyHint": True}
DESTRUCTIVE = {"destructiveHint": True}

Handler = Callable[[dict[str, Any], MessagingCaller], Awaitable[McpToolResult]]


def caller_of(context: McpCallContext) -> MessagingCaller:
    """The signed-in caller of an MCP request, or the system on a server without sign-in."""
    auth = context.auth
    if auth is None:
        return SYSTEM_CALLER
    user = getattr(auth, "user", None)
    name = getattr(user, "name", None) if user is not None else getattr(auth, "user_name", None)
    user_id = getattr(user, "id", None) if user is not None else getattr(auth, "user_id", None)
    return MessagingCaller(name=name or None, user_id=str(user_id) if user_id else None, signed_in=True,
                           can_fn=lambda permission: auth_can(auth, permission))


def _guarded(fn: Handler) -> Callable[[dict[str, Any], McpCallContext], Awaitable[McpToolResult]]:
    async def call(args: dict[str, Any], context: McpCallContext) -> McpToolResult:
        try:
            return await fn(args, caller_of(context))
        except MessagingError as exc:
            return McpToolResult.error(exc.message)
        except Exception as exc:  # noqa: BLE001 - the tool's error
            return McpToolResult.error(str(exc))

    return call


def _json(value: Any, text: str | None = None) -> McpToolResult:
    return McpToolResult(text=text if text is not None else json.dumps(value, indent=2, ensure_ascii=False), structured=value)


class MessagingMcpToolProvider:
    """``messaging_send`` (``messaging:send``) and the read-only ``messaging_log``, ``messaging_message`` (``messaging:read``)
    and ``messaging_providers`` (``messaging:admin``)."""

    name = "messaging"

    def __init__(self, service: MessagingService) -> None:
        self.service = service

    def get_tools(self, context: McpCallContext | None = None) -> list[McpTool]:
        s = self.service

        async def send(args: dict[str, Any], caller: MessagingCaller) -> McpToolResult:
            result = await s.send(dict(args), caller)
            return _json(result, f"Message {result['id']}: {result['status']}")

        async def log(args: dict[str, Any], caller: MessagingCaller) -> McpToolResult:
            query = s.parse_query({k: (args or {}).get(k) for k in ("status", "channel", "to", "template", "page", "size")})
            result = await s.list_messages(caller, query)
            text = "\n".join(f"{m['id']} {m['status']:<10} {m['channel']} {','.join(m['to'])}" for m in result["items"])
            return _json(result, text or "No messages")

        async def message(args: dict[str, Any], caller: MessagingCaller) -> McpToolResult:
            return _json(await s.get_message(caller, str(args.get("id") or "")))

        async def providers(args: dict[str, Any], caller: MessagingCaller) -> McpToolResult:
            return _json(await s.list_providers(caller, {k: (args or {}).get(k) for k in ("page", "size")}))

        return [
            McpTool(
                "messaging_send",
                "Sends a message (queued): channel email, sms, push or chat; recipients in to; either subject, text and html, or a template key with data. Returns the id and the status",
                object_schema({
                    "channel": {"type": "string", "description": "email, sms, push or chat"},
                    "to": {"type": "array", "items": {"type": "string"}, "description": "Addresses, device tokens or chat ids"},
                    "subject": {"type": "string"}, "text": {"type": "string"}, "html": {"type": "string"},
                    "template": {"type": "string", "description": "A template key (with data)"},
                    "data": {"type": "object", "description": "Template data"},
                    "language": {"type": "string", "description": "Template language (default en)"},
                    "priority": {"type": "string", "description": "normal or high"},
                    "idempotencyKey": {"type": "string", "description": "The same key within 24 hours returns the first message"},
                }, ["channel", "to"]),
                _guarded(send), [MESSAGING_SEND], dict(DESTRUCTIVE),
            ),
            McpTool(
                "messaging_log",
                "The delivery log, newest first (addresses masked without messaging:manage): filter by status, channel, recipient, template",
                object_schema({
                    "status": {"type": "string", "description": f"One of: {', '.join(MESSAGE_STATUSES)}"},
                    "channel": {"type": "string"}, "to": {"type": "string"}, "template": {"type": "string"},
                    "page": {"type": "integer", "description": "Page, from 1", "default": 1},
                    "size": {"type": "integer", "description": "Messages per page (1-100)", "default": 20},
                }),
                _guarded(log), [MESSAGING_READ], dict(READ_ONLY),
            ),
            McpTool(
                "messaging_message",
                "One message with its timeline of statuses and the error",
                object_schema({"id": {"type": "string", "description": "The message id"}}, ["id"]),
                _guarded(message), [MESSAGING_READ], dict(READ_ONLY),
            ),
            McpTool(
                "messaging_providers",
                "The providers: type, channels, failover order, state (secrets masked)",
                object_schema({"page": {"type": "integer", "default": 1}, "size": {"type": "integer", "description": "1-100", "default": 20}}),
                _guarded(providers), [MESSAGING_ADMIN], dict(READ_ONLY),
            ),
        ]
