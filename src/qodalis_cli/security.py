"""Security helpers shared by the core server and auth plugins.

The core server has no notion of users.  An auth plugin (e.g. the users
plugin) authenticates requests in an ASGI middleware and stores the caller in
``scope["state"]["qcli_auth"]``; the object only needs a ``can(permission)``
method.  When no auth context is present (no auth plugin), everything behaves
as before.
"""

from __future__ import annotations

import fnmatch
import logging
import re
from typing import Any, Callable, Iterable, Protocol
from urllib.parse import urlsplit

from qodalis_cli_server_abstractions.permission_aliases import equivalent_cli_permissions

AUTH_STATE_KEY = "qcli_auth"

#: ``LogRecord`` attribute marking records that must never be streamed to
#: log sockets or buffers (e.g. a generated initial password).
SENSITIVE_LOG_ATTR = "qcli_sensitive"


class AuthContextLike(Protocol):
    def can(self, permission: str) -> bool: ...


def get_auth_context(scope_or_conn: Any) -> AuthContextLike | None:
    """Return the auth context attached to a request/websocket scope."""
    scope = getattr(scope_or_conn, "scope", scope_or_conn)
    state = scope.get("state") if isinstance(scope, dict) else None
    if isinstance(state, dict):
        return state.get(AUTH_STATE_KEY)
    return getattr(state, AUTH_STATE_KEY, None) if state is not None else None


def set_auth_context(scope: dict, ctx: Any) -> None:
    state = scope.get("state")
    if state is None:
        state = {}
        scope["state"] = state
    if isinstance(state, dict):
        state[AUTH_STATE_KEY] = ctx
    else:  # pragma: no cover - defensive
        setattr(state, AUTH_STATE_KEY, ctx)


def auth_can(ctx: AuthContextLike | None, permission: str) -> bool:
    """True when ``ctx`` holds ``permission`` under any of its names (``console:install`` = ``dashboard:install``,
    :func:`equivalent_cli_permissions`), so an auth context matching names exactly (a host's own) still passes for
    a permission granted under its old name.  ``True`` without an auth context (unprotected server)."""
    if ctx is None:
        return True
    return any(ctx.can(name) for name in equivalent_cli_permissions(permission))


def missing_processor_permissions(ctx: AuthContextLike | None, *processors: Any) -> list[str]:
    """Permissions declared by ``processors`` that ``ctx`` does not hold.

    Returns ``[]`` when there is no auth context (unprotected server)."""
    if ctx is None:
        return []
    missing: list[str] = []
    for proc in processors:
        if proc is None:
            continue
        for perm in getattr(proc, "required_permissions", None) or []:
            if not auth_can(ctx, perm) and perm not in missing:
                missing.append(perm)
    return missing


#: The ``CliServerOptions`` field letting callers who are not signed in install, update and remove plugins, change
#: settings and restart a server without sign-in (``plugins:install``, ``console:install``, ``config:write``,
#: ``server:restart``).
ANONYMOUS_ADMIN_OPTION = "allow_anonymous_admin"

#: Permissions that install code or change the server's configuration (as on Node): a caller who is not signed in is refused them on a server no auth
#: provider protects, unless the host sets ``allow_anonymous_admin``.
ANONYMOUS_ADMIN_PERMISSIONS: tuple[str, ...] = (
    "plugins:install", "console:install", "dashboard:install", "config:write", "server:restart", "cache:manage", "events:operate", "secrets:write",
    "secrets:reveal", "secrets:admin", "connections:write", "data:admin",
)

#: The refusal of those changes to a caller who is not signed in (as on Node).
ANONYMOUS_ADMIN_REFUSAL = f"sign-in required: protect the server (users plugin) or set {ANONYMOUS_ADMIN_OPTION}=True"


def anonymous_may(permission: str, admin_allowed: bool) -> bool:
    """Whether a caller who is not signed in holds ``permission`` on a server no auth provider protects: every one except
    :data:`ANONYMOUS_ADMIN_PERMISSIONS`, which the host allows with ``allow_anonymous_admin`` (``admin_allowed``)."""
    return admin_allowed or permission not in ANONYMOUS_ADMIN_PERMISSIONS


def anonymous_admin_refused(permission: str) -> str:
    """The 403 text of a change needing ``permission`` refused to a caller who is not signed in."""
    return f"{ANONYMOUS_ADMIN_REFUSAL} ({permission})"


# ---------------------------------------------------------------------------
# Origins
# ---------------------------------------------------------------------------

_DEFAULT_PORTS = {"http": 80, "https": 443}
_WS_SCHEMES = {"ws": "http", "wss": "https"}


def _scope_header(scope: Any, name: str) -> str | None:
    raw = name.encode("latin-1")
    for key, value in (scope.get("headers") if isinstance(scope, dict) else None) or []:
        if key.lower() == raw:
            return value.decode("latin-1")
    return None


def _normalize_origin(scheme: str, netloc: str) -> tuple[str, str, int] | None:
    scheme = _WS_SCHEMES.get(scheme.strip().lower(), scheme.strip().lower())
    if scheme not in _DEFAULT_PORTS or not netloc:
        return None
    try:
        parts = urlsplit(f"//{netloc.strip()}")
        host = (parts.hostname or "").lower()
        port = parts.port
    except ValueError:
        return None
    if not host:
        return None
    return scheme, host, port if port is not None else _DEFAULT_PORTS[scheme]


def is_same_origin(origin: str | None, scope: Any, trust_proxy: bool | int = False) -> bool:
    """True when ``origin`` equals the request's own origin (scheme + Host).

    ``ws``/``wss`` map to ``http``/``https``; default ports are normalized and
    the comparison is case-insensitive.  ``X-Forwarded-Proto`` /
    ``X-Forwarded-Host`` are honoured only when ``trust_proxy`` is on.  A
    same-origin request is never cross-site, so it always passes Origin checks.
    """
    if not origin or not isinstance(scope, dict):
        return False
    try:
        o = urlsplit(origin.strip().rstrip("/"))
    except ValueError:
        return False
    if o.path or o.query or o.fragment:
        return False
    actual = _normalize_origin(o.scheme, o.netloc)
    if actual is None:
        return False
    scheme = scope.get("scheme") or "http"
    host = _scope_header(scope, "host")
    if trust_proxy:
        fwd_proto = _scope_header(scope, "x-forwarded-proto")
        fwd_host = _scope_header(scope, "x-forwarded-host")
        if fwd_proto and fwd_proto.split(",")[0].strip():
            scheme = fwd_proto.split(",")[0].strip()
        if fwd_host and fwd_host.split(",")[0].strip():
            host = fwd_host.split(",")[0].strip()
    if not host:
        return False
    # Whatever the Host header says is not proof of the server's own origin: on a server without sign-in the name must be a known one (contract 21.2)
    policy = getattr(getattr(scope.get("app"), "state", None), "qcli_host_policy", None)
    if policy is not None and not policy.knows(o.hostname or ""):
        return False
    return actual == _normalize_origin(scheme, host)


def origin_allowed(
    origin: str | None,
    allowed: Iterable[str] | None,
    scope: Any = None,
    trust_proxy: bool | int = False,
) -> bool:
    """True when ``origin`` matches one of ``allowed`` (``*`` globs allowed,
    e.g. ``http://127.0.0.1:*``), or — when the request ``scope`` is given —
    equals the request's own origin (see :func:`is_same_origin`)."""
    if not origin:
        return False
    if scope is not None and is_same_origin(origin, scope, trust_proxy):
        return True
    origin = origin.rstrip("/").lower()
    for pattern in allowed or []:
        pattern = pattern.rstrip("/").lower()
        if pattern == "*" or pattern == origin or fnmatch.fnmatchcase(origin, pattern):
            return True
    return False


def origins_regex(allowed: Iterable[str]) -> str | None:
    """Regex for CORSMiddleware ``allow_origin_regex`` from glob patterns."""
    globs = [o for o in allowed if "*" in o and o != "*"]
    if not globs:
        return None
    return "|".join(fnmatch.translate(g.rstrip("/")) for g in globs)


class WebSocketOriginMiddleware:
    """Rejects WebSocket upgrades whose ``Origin`` is not allowed (close 4403).

    Same-origin upgrades (``Origin`` equal to the server's own origin, e.g. the
    bundled Qodalis Console) are always accepted.

    A missing ``Origin`` is accepted: browsers always send one, so its absence
    means a non-browser client (which still needs a ticket on a protected
    server). Matches the node and .NET servers.
    """

    def __init__(
        self,
        app: Any,
        allowed_origins: list[str],
        trust_proxy: bool | int = False,
        enabled: Callable[[], bool] | None = None,
    ) -> None:
        self.app = app
        #: Read on every upgrade: the ``cors`` config provider changes the list in place.
        self.allowed_origins = allowed_origins
        self.trust_proxy = trust_proxy
        #: When given, the check runs only while it returns true.
        self.enabled = enabled

    async def __call__(self, scope: dict, receive: Any, send: Any) -> None:
        # The events sockets check the origin themselves, always and before the handshake (HTTP 403, contract 3A.4)
        if scope["type"] == "websocket" and not str(scope.get("path", "")).endswith("/qcli/events") and (self.enabled is None or self.enabled()):
            origin = _header(scope, b"origin")
            if origin is not None and not origin_allowed(
                origin, self.allowed_origins, scope, self.trust_proxy
            ):
                await close_websocket(receive, send, 4403, "origin not allowed")
                return
        await self.app(scope, receive, send)


class LiveCorsMiddleware:
    """CORS over a live list of origins (the ``cors`` config provider changes
    it at runtime): a Starlette ``CORSMiddleware`` rebuilt whenever the list
    changes.  ``origins()`` returns the current list, ``None`` while CORS is
    off; ``["*"]`` (or an empty list with ``permissive``) allows any origin
    without credentials."""

    def __init__(self, app: Any, origins: Callable[[], list[str] | None]) -> None:
        self.app = app
        self.origins = origins
        self._key: tuple[str, ...] | None = None
        self._cors: Any = None

    def _middleware(self, origins: list[str]) -> Any:
        key = tuple(origins)
        if self._cors is None or key != self._key:
            from starlette.middleware.cors import CORSMiddleware

            wildcard = not origins or "*" in origins
            self._cors = CORSMiddleware(
                self.app,
                allow_origins=["*"] if wildcard else [o.rstrip("/") for o in origins if "*" not in o],
                allow_origin_regex=None if wildcard else origins_regex(origins),
                allow_credentials=not wildcard,
                allow_methods=["*"],
                allow_headers=["*"],
            )
            self._key = key
        return self._cors

    async def __call__(self, scope: dict, receive: Any, send: Any) -> None:
        origins = self.origins() if scope["type"] == "http" else None
        if origins is None:
            await self.app(scope, receive, send)
            return
        await self._middleware(list(origins))(scope, receive, send)


def _header(scope: dict, name: bytes) -> str | None:
    for key, value in scope.get("headers") or []:
        if key.lower() == name:
            return value.decode("latin-1")
    return None


async def close_websocket(receive: Any, send: Any, code: int, reason: str = "") -> None:
    """Complete the handshake and close with ``code`` so clients see it."""
    message = await receive()
    if message.get("type") != "websocket.connect":
        return
    await send({"type": "websocket.accept"})
    await send({"type": "websocket.close", "code": code, "reason": reason})


# ---------------------------------------------------------------------------
# Log redaction
# ---------------------------------------------------------------------------

_REDACTIONS = [
    # Also the URL-encoded ``Bearer%20<token>`` form (``_header_Authorization`` query).
    (re.compile(r"(?i)(bearer(?:\s+|%20))[A-Za-z0-9._~+/=%-]+"), r"\1[redacted]"),
    # Query values: ``ticket=``, ``token=`` (also ``access_token=`` etc.),
    # ``password=``, ``secret=`` and the shell ``cmd=``.
    (re.compile(r"(?i)\b(\w*(?:token|ticket|password|secret)|cmd)=([^&\s\"']+)"), r"\1=[redacted]"),
    (re.compile(r'(?i)"(token|ticket|password|currentPassword|newPassword)"\s*:\s*"[^"]*"'), r'"\1": "[redacted]"'),
]


def redact(message: str) -> str:
    """Mask bearer tokens, tickets and passwords in a log message."""
    for pattern, repl in _REDACTIONS:
        message = pattern.sub(repl, message)
    return message


class RedactingLogFilter(logging.Filter):
    """Applies :func:`redact` to a record's message and string arguments.

    uvicorn logs request paths *with* their query strings (access log lines
    and ``"WebSocket /ws/...?ticket=..." [accepted]``), which carry tickets,
    tokens, legacy ``_header_Authorization=Bearer%20...`` values and shell
    ``cmd=`` text.  Arguments are redacted one by one (not merged into the
    message), so uvicorn's ``AccessFormatter`` still finds its fields."""

    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(record.msg, str):
            record.msg = redact(record.msg)
        if isinstance(record.args, tuple):
            record.args = tuple(_redact_arg(a) for a in record.args)
        elif isinstance(record.args, dict):
            record.args = {k: _redact_arg(v) for k, v in record.args.items()}
        return True


def _redact_arg(value: Any) -> Any:
    return redact(value) if isinstance(value, str) else value


#: uvicorn's own loggers (filters only apply to records logged on the logger
#: itself, not to records propagated from its children).
UVICORN_LOGGERS = ("uvicorn", "uvicorn.access", "uvicorn.error")


def install_log_redaction(loggers: Iterable[str] = UVICORN_LOGGERS) -> None:
    """Install a :class:`RedactingLogFilter` on ``loggers`` (default:
    uvicorn's access and error loggers).  Idempotent.  Call it before
    ``uvicorn.run`` when hosting the CLI server yourself."""
    for name in loggers:
        target = logging.getLogger(name)
        if not any(isinstance(f, RedactingLogFilter) for f in target.filters):
            target.addFilter(RedactingLogFilter())


def is_sensitive_record(record: logging.LogRecord) -> bool:
    return bool(getattr(record, SENSITIVE_LOG_ATTR, False))
