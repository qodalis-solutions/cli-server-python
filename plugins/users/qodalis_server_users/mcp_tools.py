"""The ``users_*`` MCP tools: the accounts of the server as three read-only tools (``users_list``, ``users_get``, ``users_groups``).

They read the same stores as the routes ``GET /users``, ``GET /users/{id}`` (+ ``/permissions``) and ``GET /groups``, with the permission those routes need
for reading (``users:read``; the member counts of the groups need it too).  An account is shown by an explicit list of fields: never the credentials, the
sessions, the tokens or the free ``data`` of the account.  Imported lazily (requires ``qodalis_server``).  Ported from the Node ``mcp.ts``."""

from __future__ import annotations

import json
from datetime import datetime, timezone
from typing import Any, Optional

from qodalis_server.mcp import McpCallContext, McpTool, McpToolResult, object_schema

from ._paging import matches
from .permissions import USERS_READ

READ_ONLY = {"readOnlyHint": True}


def _by_name(item: Any) -> tuple[str, str]:
    return (item.name.lower(), item.name)


def _ok(value: dict[str, Any]) -> McpToolResult:
    return McpToolResult(text=json.dumps(value, indent=2, ensure_ascii=False), structured=value)


def _iso(ms: Optional[int]) -> Optional[str]:
    if not isinstance(ms, (int, float)) or isinstance(ms, bool):
        return None
    return datetime.fromtimestamp(ms / 1000, tz=timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def account_of(user: Any) -> dict[str, Any]:
    """An account as the tools show it: an explicit list of fields."""
    last = _iso(user.last_login_at)
    return {"id": user.id, "name": user.name, "email": user.email, "groups": list(user.groups or []), "disabled": bool(user.disabled), **({"lastSignIn": last} if last else {})}


class UsersMcpToolProvider:
    """``users_list``, ``users_get`` and ``users_groups`` (``users:read``, read-only)."""

    name = "users"

    def __init__(self, auth_service: Any) -> None:
        self.auth = auth_service

    def get_tools(self, context: Optional[McpCallContext] = None) -> list[McpTool]:
        auth = self.auth

        async def users_list(args: dict[str, Any], _: McpCallContext) -> McpToolResult:
            page = args["page"] if isinstance(args.get("page"), int) and not isinstance(args.get("page"), bool) and args["page"] >= 1 else 1
            size = min(100, args["size"]) if isinstance(args.get("size"), int) and not isinstance(args.get("size"), bool) and args["size"] >= 1 else 20
            q = args.get("q")
            rows = sorted((u for u in await auth.user_store.get_users() if matches(q if isinstance(q, str) else None, u.name, u.email, *(u.groups or []))), key=_by_name)
            start = (page - 1) * size
            return _ok({"items": [account_of(u) for u in rows[start:start + size]], "total": len(rows)})

        async def users_get(args: dict[str, Any], _: McpCallContext) -> McpToolResult:
            key = args["user"].strip() if isinstance(args.get("user"), str) else ""
            if not key:
                return McpToolResult.error("Invalid arguments for tool users_get: argument 'user' must be a non-empty string")
            user = await auth.user_store.get_user(key)
            if user is None:
                return McpToolResult.error("user not found")
            return _ok({**account_of(user), "permissions": await auth.effective_permissions(list(user.groups or []))})

        async def users_groups(args: dict[str, Any], _: McpCallContext) -> McpToolResult:
            users = await auth.user_store.get_users()
            groups = sorted(await auth.group_store.get_groups(), key=_by_name)
            items = [{"name": g.name, **({"description": g.description} if g.description else {}), "permissions": list(g.permissions or []),
                      "memberCount": sum(1 for u in users if auth.in_group(u, g.name))} for g in groups]
            return _ok({"items": items, "total": len(items)})

        return [
            McpTool("users_list", "Lists the accounts of this server (name, email, groups, disabled, last sign-in), filtered by text",
                    object_schema({"q": {"type": "string", "description": "Text to look for in the name, email and groups", "maxLength": 200},
                                   "page": {"type": "integer", "description": "Page, from 1", "default": 1, "minimum": 1},
                                   "size": {"type": "integer", "description": "Rows per page (1-100)", "default": 20, "minimum": 1, "maximum": 100}}),
                    users_list, [USERS_READ], dict(READ_ONLY)),
            McpTool("users_get", "One account by its name or id: groups and the permissions they give",
                    object_schema({"user": {"type": "string", "description": "The name or the id of the account", "maxLength": 200}}, ["user"]),
                    users_get, [USERS_READ], dict(READ_ONLY)),
            McpTool("users_groups", "Lists the groups with their description, permissions and number of members", object_schema({}), users_groups, [USERS_READ], dict(READ_ONLY)),
        ]
