"""A permission to use the server at all (``server_access_permission``).

When the option is set, a signed-in caller without that permission is refused on every route and socket the
users plugin's gate protects (403 ``{"error": "forbidden: this account cannot use this server", "code":
"server_access"}``), except the self-service routes: the caller's own account (``GET auth/me``, sign-out, own
password, own API tokens), the identity plugin's signed-in link routes, and routes a host or plugin registers
through :meth:`ServerAccess.add_self_service_route`.
"""

from __future__ import annotations

import re
from typing import Any, Callable

from .errors import UsersApiError
from .permissions import has_permission

SERVER_ACCESS_MESSAGE = "forbidden: this account cannot use this server"
SERVER_ACCESS_CODE = "server_access"

#: Self-service routes of the users plugin: ``(methods or None, path pattern)``.
_BUILT_IN: list[tuple[frozenset[str] | None, re.Pattern[str]]] = [
    (frozenset({"GET", "HEAD"}), re.compile(r"^/api/(v1/)?qd/auth/me/?$", re.I)),
    (frozenset({"DELETE"}), re.compile(r"^/api/(v1/)?qd/sessions/current/?$", re.I)),
]
#: The caller's own API tokens: ``GET /tokens`` (never ``all=true``), ``POST /tokens``, ``DELETE /tokens/{id}`` of their own token.
_TOKENS = re.compile(r"^/api/(v1/)?qd/tokens(/([^/]+))?/?$", re.I)
_OWN_PASSWORD = re.compile(r"^/api/(v1/)?qd/users/([^/]+)/password/?$", re.I)

_METHODS = frozenset({"GET", "HEAD", "POST", "PUT", "PATCH", "DELETE"})


def _normalized(path: str) -> str:
    """Lower-case, single slashes, no trailing slash."""
    return "/" + "/".join(part for part in path.lower().split("/") if part)


def checked_self_service_route(method: object, path: object) -> str:
    """Validates a registration; returns the entry ``"METHOD /path"`` (a path ending in ``/*`` is a prefix);
    ``ValueError`` otherwise."""
    if not isinstance(method, str) or method.upper() not in _METHODS:
        raise ValueError(f"invalid self-service route: {method} {path}")
    if not isinstance(path, str) or not path.startswith("/") or ".." in path:
        raise ValueError(f"invalid self-service route: {method} {path}")
    base = path[:-2] if path.endswith("/*") else path
    if "*" in base:
        raise ValueError(f"invalid self-service route: {method} {path}")
    return f"{method.upper()} {path}"


def parse_self_service_entry(entry: Any) -> tuple[str, str, bool] | None:
    """``(METHOD, normalized path, prefix)`` of an entry (``"METHOD /path"`` or a ``(method, path)`` pair)."""
    if isinstance(entry, (tuple, list)) and len(entry) == 2:
        entry = f"{entry[0]} {entry[1]}"
    if not isinstance(entry, str) or " " not in entry.strip():
        return None
    method, _, path = entry.strip().partition(" ")
    path = path.strip()
    prefix = path.endswith("/*")
    return method.upper(), _normalized(path[:-2] if prefix else path), prefix


class ServerAccess:
    """The rule, shared by the middleware and the users plugin's own route guards."""

    def __init__(self, options: Any, auth_service: Any = None) -> None:
        self.options = options
        #: Resolves the targets of the owner-checked routes (the user and API token stores).
        self.auth_service = auth_service
        #: ``"METHOD /path"`` entries registered on the plugin; the server's live list is read too (``sources``).
        self.routes: list[str] = []
        #: ``False`` without server protection (``set_protect_server(False)``): the rule is off.
        self.enforced = True
        self.sources: list[Callable[[], Any]] = []

    @property
    def permission(self) -> str | None:
        if not self.enforced:
            return None
        value = getattr(self.options, "server_access_permission", None)
        return value.strip() if isinstance(value, str) and value.strip() else None

    def has_user_access(self, user: Any, permissions: list[str]) -> bool:
        """:meth:`has_access` for a stored user and their resolved permissions (socket re-checks)."""
        permission = self.permission
        if permission is None or any(str(g).lower() == "admin" for g in getattr(user, "groups", None) or []):
            return True
        return has_permission(permissions, permission)

    def caller_has_access(self, permissions: list[str]) -> bool:
        """:meth:`has_access` for a caller known by its effective permissions only (a tool caller): the permission is held, or the rule is off."""
        permission = self.permission
        return permission is None or has_permission(permissions, permission)

    def add_self_service_route(self, method: str, path: str) -> None:
        entry = checked_self_service_route(method, path)
        if entry not in self.routes:
            self.routes.append(entry)

    def has_access(self, ctx: Any) -> bool:
        """The server access permission is held (through ``*``, groups, aliases), or the caller is a member of the group
        ``admin`` (always, whatever that group's permissions), or a ``host`` token (never subject to the rule)."""
        permission = self.permission
        if permission is None or getattr(ctx, "is_host_token", False):
            return True
        if any(str(group).lower() == "admin" for group in getattr(ctx, "groups", None) or []):
            return True
        return bool(ctx.can(permission))

    def _registered(self, method: str, path: str) -> bool:
        entries = list(self.routes)
        for source in self.sources:
            entries += list(source() or [])
        target = _normalized(path)
        for entry in entries:
            parsed = parse_self_service_entry(entry)
            if parsed is None or parsed[0] != method:
                continue
            _, route, prefix = parsed
            if target == route or (prefix and target.startswith(route + "/")):
                return True
        return False

    def is_self_service(self, ctx: Any, method: str, path: str) -> bool:
        """Synchronous self-service routes: ``auth/me``, sign-out and the registered ones (the gate's).  The caller's own
        password and tokens need a look-up: :meth:`check`."""
        method = method.upper()
        for methods, pattern in _BUILT_IN:
            if (methods is None or method in methods) and pattern.match(path):
                return True
        return self._registered(method, path)

    def refused(self, ctx: Any, method: str, path: str) -> bool:
        """Whether the caller is refused ``method path`` for lack of the server access permission (the gate's check)."""
        return not self.has_access(ctx) and not self.is_self_service(ctx, method, path)

    async def _owns(self, ctx: Any, method: str, path: str, query: Any) -> bool:
        """The caller's own password (the target resolves to their account) and their own API tokens."""
        auth = self.auth_service
        own = _OWN_PASSWORD.match(path)
        if own is not None:
            if method != "PUT":
                return False
            target = await auth.user_store.get_user(own.group(2))
            return target is not None and target.id == ctx.user.id
        tokens = _TOKENS.match(path)
        if tokens is None:
            return False
        token_id = tokens.group(3)
        if token_id is None:
            if method == "POST":
                return True
            everyones = str(query.get("all", "") if query is not None else "").lower() not in ("", "0", "false", "no", "off")
            return method in ("GET", "HEAD") and not everyones
        if method != "DELETE":
            return False
        record = await auth.api_token_store.get_token(token_id)
        return record is None or record.user_id == ctx.user.id

    async def check(self, ctx: Any, method: str, path: str, query: Any = None) -> None:
        """403 ``server_access`` when the caller lacks the permission and the route is not theirs to use."""
        if self.has_access(ctx) or self.is_self_service(ctx, method, path):
            return
        if await self._owns(ctx, method.upper(), path, query):
            return
        raise UsersApiError(403, SERVER_ACCESS_MESSAGE, SERVER_ACCESS_CODE)


__all__ = [
    "SERVER_ACCESS_CODE", "SERVER_ACCESS_MESSAGE", "ServerAccess", "checked_self_service_route",
    "parse_self_service_entry",
]
