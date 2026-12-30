"""Server-wide protection (security contract B1/B2/B4/B9).

An ASGI middleware installed by the users plugin that requires an
authenticated users session for every CLI server HTTP route and WebSocket,
except login, version discovery and health endpoints.  The authenticated
caller is stored in ``scope["state"]["qd_auth"]`` so the core server can
enforce processor ``required_permissions`` and scope events to users.

WebSockets authenticate with a single-use ticket (``?ticket=``) obtained from
``POST /api/v1/qd/sessions/ws-ticket``; bearer tokens in query strings are
not accepted.  Failures close the socket with 4401 (unauthenticated) or 4403
(forbidden).
"""

from __future__ import annotations

import json
import logging
import re
from typing import Any, Awaitable, Callable

from starlette.datastructures import Headers
from starlette.exceptions import HTTPException
from starlette.requests import Request

from ._http import SAFE_METHODS, bearer_token, set_scope_auth
from .errors import UsersApiError
from .server_access import SERVER_ACCESS_CODE, SERVER_ACCESS_MESSAGE
from .middleware.auth_middleware import authenticate_request
from .services.auth_service import (
    API_TOKEN_PREFIX,
    HOST_TOKENS_CANNOT_USE_QD_ROUTES,
    hash_token,
    PASSWORD_CHANGE_REQUIRED,
    AuthContext,
    AuthService,
)

logger = logging.getLogger(__name__)

Rule = tuple[re.Pattern[str], frozenset[str] | None, str | None]

#: Always public (method set ``None`` = any method).
PUBLIC_PATHS: list[tuple[re.Pattern[str], frozenset[str] | None]] = [
    (re.compile(r"^/api/v1/qd/sessions/?$"), frozenset({"POST"})),
    # Terminal links: a terminal asks for a link and polls it (``server add``).
    (re.compile(r"^/api/v1/qd/link/?$"), frozenset({"POST"})),
    (re.compile(r"^/api/v1/qd/link/(?!code(/|$))[^/]+/?$"), frozenset({"GET", "HEAD"})),
    (re.compile(r"^/api/(qd|cli|v1/qd|v1/cli)/versions?/?$"), frozenset({"GET", "HEAD"})),
    (re.compile(r"^/api/(qd|cli|v1/qd|v1/cli)/capabilities/?$"), frozenset({"GET", "HEAD"})),
    (re.compile(r"^/(api/)?(qd/)?health(z|/.*)?$"), None),
    # The probes of a deployment (contract 29.1): nothing is revealed
    (re.compile(r"^/api/v1/qd/status/(live|ready)/?$"), frozenset({"GET", "HEAD"})),
    # Admin Console: which sign-in to show (password form or the host's).
    (re.compile(r"^/api/v1/qd/auth/mode/?$"), frozenset({"GET", "HEAD"})),
]

#: Routes of the users plugin itself — they authenticate in their own
#: dependencies (with CSRF and password-change gating).
SELF_PROTECTED = re.compile(r"^/api/v1/qd/(sessions|users|groups|tokens|link|permissions)(/.*)?$")

#: HTTP permission rules, first match wins: (path, methods or None, permission).
HTTP_RULES: list[Rule] = [
    # Reading: these GET operations, and the POSTs that only read (``zip`` downloads, ``usage`` asks where files are used, ``ticket`` for a download)
    (re.compile(r"^/api/(v1/)?qd/fs/(roots|ls|cat|stat|download|search)/?$"), frozenset({"GET", "HEAD"}), "files:read"),
    (re.compile(r"^/api/(v1/)?qd/fs/(zip|usage|ticket)/?$"), frozenset({"POST"}), "files:read"),
    (re.compile(r"^/api/(v1/)?qd/fs(/.*)?$"), None, "files:write"),
    (re.compile(r"^/api/(v1/)?qd/data-explorer(/.*)?$"), None, "data:query"),
    # Checking a job's YAML and writing a definition as YAML change nothing: reading is enough
    (re.compile(r"^/api/(v1/)?qd/jobs/definitions/yaml(/check)?/?$"), frozenset({"POST"}), "jobs:read"),
    # Writing a definition (create, update, delete, restore, import) is jobs:edit; testing one is a run, so jobs:manage
    # Only POST .../definitions/<name>/test is a test run (a job named test is written with jobs:edit like any other)
    (re.compile(r"^/api/(v1/)?qd/jobs/definitions/[^/]+/test/?$"), frozenset({"POST"}), "jobs:manage"),
    (re.compile(r"^/api/(v1/)?qd/jobs/definitions(?:/(?!yaml(?:/check)?/?$).*)?$"), frozenset({"POST", "PUT", "PATCH", "DELETE"}), "jobs:edit"),
    (re.compile(r"^/api/(v1/)?qd/jobs(/.*)?$"), frozenset({"GET", "HEAD"}), "jobs:read"),
    (re.compile(r"^/api/(v1/)?qd/jobs(/.*)?$"), None, "jobs:manage"),
    # Audit plugin (the users plugin mounts it).
    (re.compile(r"^/api/v1/qd/audit/?$"), frozenset({"GET", "HEAD"}), "audit:read"),
    (re.compile(r"^/api/v1/qd/audit/?$"), None, "audit:clear"),
    (re.compile(r"^/api/(v1/)?qd/execute(/stream(/answer)?)?/?$"), None, "commands:execute"),
    # MCP endpoint (tools run commands; each tool also needs the processor's
    # required permissions).
    (re.compile(r"^/api/qd/mcp/?$"), None, "commands:execute"),
]

WS_RULES: list[tuple[re.Pattern[str], str | None]] = [
    (re.compile(r"^/ws/(v1/)?qd/events/?$"), None),
    (re.compile(r"^/ws/(v1/)?qd/logs/?$"), "logs:read"),
    (re.compile(r"^/ws/(v1/)?qd/shell/?$"), "shell:execute"),
]


FS_DOWNLOAD = re.compile(r"^/api/(v1/)?qd/fs/download/?$")

EVENTS_OR_LOGS = re.compile(r"^/ws/(v1/)?qd/(events|logs)/?$")

#: The CLI's own HTTP and WebSocket paths (``host`` API tokens are refused
#: there).  The middleware protects every ``/api/`` and ``/ws/`` path, the
#: host application's routes included, which accept host tokens.
QD_PATH = re.compile(r"^/(api|ws)/(v\d+/)?(qd|cli)(/|$)")


def is_qd_path(path: str, base_paths: list[str] | None = None) -> bool:
    """A CLI route: ``/api|ws/[vN/]qd|cli/...`` or under a custom CLI base
    path."""
    if QD_PATH.match(path):
        return True
    return any(path == base or path.startswith(base + "/") for base in base_paths or [])


#: The longest WebSocket close reason (bytes of UTF-8) a close frame carries.
MAX_CLOSE_REASON_BYTES = 123


def close_reason(text: str) -> str:
    """``text`` as a WebSocket close reason, ``forbidden`` when too long."""
    return text if len(text.encode("utf-8")) <= MAX_CLOSE_REASON_BYTES else "forbidden"


def http_permission(path: str, method: str, base_paths: list[str] | None = None) -> str | None:
    for pattern, methods, permission in HTTP_RULES:
        if pattern.match(path) and (methods is None or method in methods):
            return permission
    for base in base_paths or []:
        if re.match(rf"^{re.escape(base)}/execute(/stream(/answer)?)?/?$", path):
            return "commands:execute"
    return None


#: Routes a signed-in caller passes the gate for: the route checks which permission it wants (``connections:read``, ``config:read`` or ``data:admin``
#: read the names of the connections for a picker).
OPEN_TO_SIGNED_IN: list[tuple[re.Pattern[str], frozenset[str]]] = [
    (re.compile(r"^/api/v1/qd/connections/choices/?$"), frozenset({"GET", "HEAD"})),
    (re.compile(r"^/api/v1/qd/choices/[^/]+/?$"), frozenset({"GET", "HEAD"})),
]


def is_open_to_signed_in(path: str, method: str) -> bool:
    return any(p.match(path) and method in methods for p, methods in OPEN_TO_SIGNED_IN)


def declared_permission(path: str, method: str, rules: list[Any] | None) -> str | None:
    """The permission plugins declared for ``path`` (``route_permissions``):
    the longest matching path wins; ``read`` for GET and HEAD, ``write``
    (else ``read``) otherwise."""
    best = None
    for rule in rules or []:
        base = "/" + str(getattr(rule, "path", "")).strip("/")
        if (path.rstrip("/") == base or path.startswith(base + "/")) and (
            best is None or len(base) > len("/" + str(best.path).strip("/"))
        ):
            best = rule
    if best is None:
        return None
    if method in ("GET", "HEAD"):
        return best.read
    return getattr(best, "write", None) or best.read


def _normalize_base(path: str) -> str:
    return "/" + path.strip().strip("/")


def ws_permission(path: str) -> str | None:
    for pattern, permission in WS_RULES:
        if pattern.match(path):
            return permission
    return None


class ServerProtectionMiddleware:
    """Pure ASGI middleware enforcing B1 for HTTP and WebSocket scopes."""

    def __init__(
        self,
        app: Any,
        auth_service: AuthService,
        ensure_ready: Callable[[], Awaitable[None]] | None = None,
        extra_public: list[tuple[str, frozenset[str] | None]] | None = None,
        base_paths: list[str] | None = None,
        qd_prefixes: Callable[[], list[str] | None] | None = None,
        enforce: bool = True,
        public_paths: Callable[[], list[str] | None] | None = None,
        public_qd_routes: Callable[[], list[str] | None] | None = None,
        route_permissions: Callable[[], list[Any] | None] | None = None,
        download_tickets: Callable[[], Any] | None = None,
    ) -> None:
        self.app = app
        self.auth = auth_service
        self.ensure_ready = ensure_ready
        self.extra_public = extra_public if extra_public is not None else []
        #: Custom CLI API base paths (``QdServerOptions.base_path``) — also
        #: protected, wherever they are mounted.
        self.base_paths = base_paths if base_paths is not None else []
        #: The CLI's route prefixes as the server knows them
        #: (``QdServerResult.qd_route_prefixes``: the core's, and every
        #: mounted plugin's API and Console prefix), read per request.
        self.qd_prefixes = qd_prefixes
        #: ``False`` without server protection (``set_protect_server(False)``):
        #: nothing is authenticated, only ``host`` API tokens are refused on
        #: the CLI's routes and sockets.
        self.enforce = enforce
        #: Host paths served without sign-in, GET and HEAD (portal, docs,
        #: the public API document): ``QdServerResult.public_paths``, read
        #: per request (``/*`` = everything under it).  Never a CLI path.
        self.public_paths = public_paths
        #: CLI-API paths served without sign-in, any method (``QdServerResult.public_qd_routes``), read per request
        #: (``/*`` = everything under it).  A valid sign-in is still recognized and handed to the route.
        self.public_qd_routes = public_qd_routes
        #: Permissions mounted plugins declared for their routes
        #: (``QdServerResult.route_permissions``), read per request.
        self.route_permissions = route_permissions
        #: The filesystem API's download tickets (``QdServerResult.download_tickets``), read per request: ``GET .../fs/download?ticket=`` is
        #: authenticated by the ticket instead of the usual sign-in.
        self.download_tickets = download_tickets

    # ------------------------------------------------------------------

    def _is_public(self, path: str, method: str) -> bool:
        for pattern, methods in PUBLIC_PATHS:
            if pattern.match(path) and (methods is None or method in methods):
                return True
        for public_path, methods in self.extra_public:
            if path.rstrip("/") == public_path.rstrip("/") and (methods is None or method in methods):
                return True
        if method in ("GET", "HEAD"):
            for base in self.base_paths:
                if path.rstrip("/") in (base + "/version", base + "/capabilities"):
                    return True
        return False

    def _is_public_qd_route(self, path: str) -> bool:
        for entry in list(self.public_qd_routes() or []) if self.public_qd_routes is not None else []:
            if (path.startswith(entry[:-1]) if entry.endswith("/*") else path == entry):
                return True
        return False

    async def _optional_auth(self, scope: dict) -> None:
        """Hands a valid sign-in to a public route; anything else leaves the request anonymous."""
        try:
            if self.ensure_ready is not None:
                await self.ensure_ready()
            ctx = await authenticate_request(self.auth, Request(scope), touch_api_token=False)
        except Exception:  # noqa: BLE001 - no (valid) sign-in: anonymous
            return
        # A caller without server access is anonymous here (no identity reaches the route)
        if not ctx.is_host_token and not ctx.must_change_password and self.auth.server_access.has_access(ctx):
            set_scope_auth(scope, ctx)

    def _is_public_host_route(self, path: str) -> bool:
        entries = list(self.public_paths() or []) if self.public_paths is not None else []
        for entry in entries:
            if entry.endswith("/*"):
                matched = path.startswith(entry[:-1])
            else:
                matched = path == entry
            if matched:
                return not self._is_qd(path)
        return False

    def _is_qd(self, path: str) -> bool:
        prefixes = list(self.base_paths)
        if self.qd_prefixes is not None:
            prefixes += list(self.qd_prefixes() or [])
        return is_qd_path(path, prefixes)

    async def _host_bearer(self, scope: dict) -> bool:
        """Whether the request carries a valid ``host`` API token as its
        bearer (refused on CLI paths the middleware does not authenticate:
        the Qodalis Console's files, sockets without a ticket).  A look-up
        only: nothing is written (``last_used_at`` stays as it is)."""
        token = bearer_token(Headers(scope=scope))
        if not token or not token.startswith(API_TOKEN_PREFIX) or not self.auth.api_tokens_enabled:
            return False
        try:
            record = await self.auth.api_token_store.get_token_by_hash(hash_token(token))
        except Exception:
            # The request proceeds as it would without the check; the route's
            # own authentication (if any) meets the store's failure itself.
            logger.warning("API token store failed during the host-token check", exc_info=True)
            return False
        return record is not None and record.is_host

    def _protected(self, path: str) -> bool:
        if path.startswith("/api/") or path.startswith("/ws/"):
            return True
        return any(path == base or path.startswith(base + "/") for base in self.base_paths)

    async def __call__(self, scope: dict, receive: Any, send: Any) -> None:
        if scope["type"] == "http":
            await self._http(scope, receive, send)
        elif scope["type"] == "websocket":
            await self._websocket(scope, receive, send)
        else:
            await self.app(scope, receive, send)

    # ------------------------------------------------------------------

    async def _http(self, scope: dict, receive: Any, send: Any) -> None:
        path: str = scope["path"]
        method: str = scope["method"].upper()
        if method != "OPTIONS" and self._is_public_qd_route(path):
            await self._optional_auth(scope)
            await self.app(scope, receive, send)
            return
        if not self.enforce:
            if (
                method != "OPTIONS"
                and not self._is_public(path, method)
                and self._is_qd(path)
                and await self._host_bearer(scope)
            ):
                await _send_json(send, 403, {"error": HOST_TOKENS_CANNOT_USE_QD_ROUTES})
                return
            await self.app(scope, receive, send)
            return
        if (
            method == "OPTIONS"
            or self._is_public(path, method)
            or SELF_PROTECTED.match(path)
            or (method in ("GET", "HEAD") and self._is_public_host_route(path))
        ):
            await self.app(scope, receive, send)
            return
        if not self._protected(path):
            # Not authenticated here (e.g. the Qodalis Console's files), but a
            # host token is still refused on the CLI's routes.
            if self._is_qd(path) and await self._host_bearer(scope):
                await _send_json(send, 403, {"error": HOST_TOKENS_CANNOT_USE_QD_ROUTES})
                return
            await self.app(scope, receive, send)
            return
        if self.ensure_ready is not None:
            await self.ensure_ready()
        ticket = self._download_ticket(scope, path, method)
        if ticket is not None:
            await self._ticket_http(scope, receive, send, ticket)
            return
        try:
            ctx = await authenticate_request(self.auth, Request(scope), touch_api_token=False)
            cli = self._is_qd(path)
            if ctx.is_host_token and cli:
                raise UsersApiError(403, HOST_TOKENS_CANNOT_USE_QD_ROUTES)
            if ctx.is_host_token and not cli:
                # A host route: its guard (require_auth / require_permission)
                # records the use; an unguarded route does not.
                ctx.last_used_pending = True
            elif ctx.api_token is not None:
                await self.auth.touch_api_token(ctx.api_token)
            if ctx.must_change_password:
                raise UsersApiError(403, PASSWORD_CHANGE_REQUIRED)
            if self.auth.server_access.refused(ctx, method, path):
                raise UsersApiError(403, SERVER_ACCESS_MESSAGE, SERVER_ACCESS_CODE)
            permission = http_permission(path, method, self.base_paths)
            if permission is None and self.route_permissions is not None and not is_open_to_signed_in(path, method):
                permission = declared_permission(path, method, self.route_permissions())
            if permission and not ctx.can(permission):
                raise UsersApiError(403, f"missing permission: {permission}")
        except UsersApiError as exc:
            await _send_json(send, exc.status_code, {"error": exc.message, **({"code": exc.code} if exc.code else {})})
            return
        except HTTPException as exc:
            # Raised by an external auth adapter: keep its status and detail.
            await _send_json(send, exc.status_code, {"error": exc.detail})
            return
        set_scope_auth(scope, ctx)
        await self.app(scope, receive, send)

    def _download_ticket(self, scope: dict, path: str, method: str) -> str | None:
        """The ticket of a ``GET .../fs/download?...&ticket=`` request, when the server accepts tickets; otherwise ``None``."""
        tickets = self.download_tickets() if self.download_tickets is not None else None
        if tickets is None or not getattr(tickets, "attached", False) or method not in ("GET", "HEAD"):
            return None
        if not FS_DOWNLOAD.match(path):
            return None
        return _query_param(scope, "ticket") or None

    async def _ticket_http(self, scope: dict, receive: Any, send: Any, ticket: str) -> None:
        """A download with a ticket: it says how the file is delivered (exactly one of ``inline=1`` or ``attachment=1``) and replaces the
        sign-in; the access to the server and ``files:read`` are checked afresh on the live identity."""
        tickets = self.download_tickets()  # type: ignore[misc]
        if (_query_param(scope, "inline") == "1") == (_query_param(scope, "attachment") == "1"):
            await _send_json(send, 400, {
                "error": "A download ticket needs exactly one of inline=1 or attachment=1", "code": "invalid_request",
            })
            return
        ctx = await tickets.resolve(ticket)
        if ctx is None:
            await _send_json(send, 401, {"error": "invalid or expired ticket", "code": "invalid_ticket"})
            return
        method: str = scope["method"].upper()
        if self.auth.server_access.refused(ctx, method, scope["path"]):
            await _send_json(send, 403, {"error": SERVER_ACCESS_MESSAGE, "code": SERVER_ACCESS_CODE})
            return
        if not ctx.can("files:read"):
            await _send_json(send, 403, {"error": "missing permission: files:read"})
            return
        set_scope_auth(scope, ctx)
        await self.app(scope, receive, send)

    async def _websocket(self, scope: dict, receive: Any, send: Any) -> None:
        path: str = scope["path"]
        if not self.enforce or not self._protected(path):
            if self._is_qd(path) and await self._host_bearer(scope):
                await _close(receive, send, 4403, close_reason(HOST_TOKENS_CANNOT_USE_QD_ROUTES))
                return
            # Not enforcing: a socket that brings a valid ticket still carries its principal, so a plugin's socket can
            # check the permission of a signed-in caller (the ticket is single-use; a bad one changes nothing)
            ticket = _query_param(scope, "ticket")
            if ticket:
                try:
                    ctx = await self.auth.consume_ticket(ticket)
                except Exception:  # noqa: BLE001 - an unusable ticket leaves the socket without a principal
                    ctx = None
                if ctx is not None and not ctx.is_host_token:
                    set_scope_auth(scope, ctx)
            await self.app(scope, receive, send)
            return
        if self.ensure_ready is not None:
            await self.ensure_ready()
        ticket = _query_param(scope, "ticket")
        ctx = await self.auth.consume_ticket(ticket)
        if ctx is None:
            # Sockets take tickets only; a host token offered as a bearer is
            # told why it is refused.
            if await self._host_bearer(scope):
                await _close(receive, send, 4403, close_reason(HOST_TOKENS_CANNOT_USE_QD_ROUTES))
            else:
                await _close(receive, send, 4401, "unauthorized")
            return
        # The users plugin's own refusals carry their text; a missing
        # permission keeps "forbidden".
        if ctx.is_host_token:
            await _close(receive, send, 4403, close_reason(HOST_TOKENS_CANNOT_USE_QD_ROUTES))
            return
        if ctx.must_change_password:
            await _close(receive, send, 4403, close_reason(PASSWORD_CHANGE_REQUIRED))
            return
        if not self.auth.server_access.has_access(ctx):
            if EVENTS_OR_LOGS.match(path):
                # The upgrade is refused (a bare 403), as a missing permission on these sockets
                await _refuse_upgrade(receive, send)
            else:
                await _close(receive, send, 4403, close_reason(SERVER_ACCESS_MESSAGE))
            return
        permission = ws_permission(path)
        if permission and not ctx.can(permission):
            await _close(receive, send, 4403, "forbidden")
            return
        set_scope_auth(scope, ctx)
        await self.app(scope, receive, send)


def _query_param(scope: dict, name: str) -> str | None:
    from urllib.parse import parse_qs

    raw = scope.get("query_string", b"").decode("latin-1")
    values = parse_qs(raw).get(name)
    return values[0] if values else None


async def _send_json(send: Any, status: int, body: dict) -> None:
    payload = json.dumps(body).encode("utf-8")
    await send({
        "type": "http.response.start",
        "status": status,
        "headers": [
            (b"content-type", b"application/json"),
            (b"content-length", str(len(payload)).encode("ascii")),
        ],
    })
    await send({"type": "http.response.body", "body": payload})


async def _refuse_upgrade(receive: Any, send: Any) -> None:
    """Refuses a WebSocket upgrade: closing before accepting answers HTTP 403 without a body."""
    message = await receive()
    if message.get("type") != "websocket.connect":
        return
    await send({"type": "websocket.close", "code": 4403})


async def _close(receive: Any, send: Any, code: int, reason: str) -> None:
    message = await receive()
    if message.get("type") != "websocket.connect":
        return
    await send({"type": "websocket.accept"})
    await send({"type": "websocket.close", "code": code, "reason": reason})


__all__ = [
    "AuthContext", "ServerProtectionMiddleware", "close_reason", "http_permission", "is_qd_path",
    "ws_permission", "SAFE_METHODS",
]
