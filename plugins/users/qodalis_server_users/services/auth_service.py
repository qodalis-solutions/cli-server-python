"""Authentication service — credentials, login/logout, lockout, rate limits,
sessions, WebSocket tickets, effective permissions, revocation and audit."""

from __future__ import annotations

import hashlib
import inspect
import json
import logging
import secrets
import string

import uuid
from collections import OrderedDict, deque
from dataclasses import asdict, dataclass, replace
from datetime import datetime, timezone
from typing import Any, Awaitable, Callable, Optional, Union

from qodalis_server_abstractions.events import QdEventAudience, IQdEventBus

from .._http import bearer_token, forwarded_client_ip
from ..external_request import ExternalRequestSnapshot
from ..errors import UsersApiError, forbidden, unauthorized
from ..models import (
    ApiToken,
    AuditEntry,
    ExternalAuthResult,
    QdCaller,
    Session,
    SessionMetadata,
    TokenUsageProvider,
    User,
    now_ms,
)
from ..server_access import ServerAccess
from ..permissions import (
    ADMIN_GROUP,
    SESSIONS_READ,
    USERS_GROUP,
    PermissionCatalog,
    has_permission,
    merge_permissions,
    permission_matches,
    users_permission_catalog,
)
from ..stores.interfaces import (
    IApiTokenStore,
    IAuditStore,
    ICredentialStore,
    IGroupStore,
    ISessionStore,
    IUserStore,
)
from ..validation import PASSWORD_MAX, has_lone_surrogates, sanitize
from . import password_hasher

logger = logging.getLogger(__name__)

DEFAULT_SESSION_TIMEOUT_MS = 30 * 60 * 1000
DEFAULT_MAX_SESSION_LIFETIME_MS = 12 * 60 * 60 * 1000
DEFAULT_MIN_PASSWORD_LENGTH = 8
DEFAULT_MAX_LOGIN_ATTEMPTS = 5
DEFAULT_LOCKOUT_MS = 5 * 60 * 1000
DEFAULT_RATE_LIMIT_ATTEMPTS = 20
DEFAULT_RATE_LIMIT_WINDOW_MS = 60 * 1000
TICKET_TTL_MS = 30 * 1000
DEFAULT_USERS_GROUP_PERMISSIONS = ["commands:execute"]
WEAK_ADMIN_PASSWORDS = {"root", "admin", "password"}

ACCOUNT_LOCKED = "account locked, try again later"
ACCOUNT_DISABLED = "account disabled"
INVALID_CREDENTIALS = "invalid credentials"
PASSWORD_CHANGE_REQUIRED = "password change required"
TOO_MANY_REQUESTS = "too many requests, try again later"
INSUFFICIENT_PRIVILEGES = "insufficient privileges for this user"
#: A ``host`` API token used on a CLI route (users plugin, server routes).
HOST_TOKENS_CANNOT_USE_QD_ROUTES = "forbidden: host tokens cannot use CLI routes"
#: A session, an adapter identity or a ``cli`` token on a host-token-only
#: route (``require_host_token``, the public-api guard).
HOST_TOKEN_REQUIRED = "forbidden: a host token is required"

_MAX_TRACKED_KEYS = 10_000

#: Prefix of API tokens (``qd_pat_`` + 32 random bytes, base64url, no
#: padding): bearer tokens with it are looked up in the API token store.
API_TOKEN_PREFIX = "qd_pat_"
#: ``last_used_at`` is written at most once per this interval.
API_TOKEN_LAST_USED_INTERVAL_MS = 60 * 1000
#: A session's last activity is written at most this often (a quarter of a short idle timeout at most).
SESSION_ACTIVITY_INTERVAL_MS = 60 * 1000
#: Seconds a resolved principal is kept (setting ``principalCacheSeconds``), and the most it may be: with the memory event transport another copy honours
#: a kicked session this long.
DEFAULT_PRINCIPAL_CACHE_SECONDS = 10
MAX_PRINCIPAL_CACHE_SECONDS = 60

#: Receives the JSON-encoded event; may be sync or async.
BroadcastFn = Callable[[str], Union[Awaitable[None], None]]
#: ``(user_id, json_message)`` — delivers to sockets of that user only.
UserEventSender = Callable[[str, str], Awaitable[None]]

#: Audit events that never change who may do what (no listener notification).
_NON_CHANGING_EVENTS = frozenset({"login", "login_failed", "shell_opened", "shell_closed"})


def _utc_now() -> str:
    """ISO 8601 UTC with milliseconds (events sent without a bus)."""
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def hash_token(token: str) -> str:
    """SHA-256 (hex) of a bearer token or ticket."""
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def covers(granted: list[str], required: list[str]) -> bool:
    """True when every permission in ``required`` is matched by ``granted``."""
    return all(has_permission(granted, p) for p in required)


def uncovered(granted: list[str], required: list[str]) -> list[str]:
    return [p for p in required if not has_permission(granted, p)]


@dataclass
class AuthContext:
    """The authenticated caller of a request."""

    user: User
    groups: list[str]
    permissions: list[str]
    session: Session | None = None
    #: The raw session bearer token (``None`` for API tokens and adapters).
    token: str | None = None
    external: bool = False
    #: Set when authenticated by an API token (then ``session`` is ``None``).
    api_token: ApiToken | None = None
    #: External adapter identities: the request the adapter accepted (the
    #: ``ws-ticket`` request for sockets), re-run to re-check open sockets.
    external_request: ExternalRequestSnapshot | None = None
    #: A host token the protection middleware let through to a host route:
    #: its ``last_used_at`` is recorded by the route's guard, if it has one.
    last_used_pending: bool = False

    @property
    def api_token_id(self) -> str | None:
        return self.api_token.id if self.api_token is not None else None

    #: Server auth-context name of :attr:`api_token_id`.
    token_id = api_token_id

    @property
    def is_host_token(self) -> bool:
        """Authenticated by a ``host`` API token: accepted only by the host
        application's guarded routes (``require_auth`` /
        ``require_permission``), refused on every CLI route."""
        return self.api_token is not None and self.api_token.is_host

    def can(self, permission: str) -> bool:
        return has_permission(self.permissions, permission)

    @property
    def caller(self) -> QdCaller:
        """The caller as host routes see it (``request.state.qd_caller``)."""
        token = self.api_token
        return QdCaller(
            user_id=self.user.id,
            user_name=self.user.name,
            token_id=token.id if token is not None else None,
            audience=("host" if token.is_host else "cli") if token is not None else None,
            permissions=tuple(self.permissions),
        )

    def is_self(self, user: User | None) -> bool:
        return user is not None and user.id == self.user.id

    @property
    def must_change_password(self) -> bool:
        return bool(self.user.must_change_password)


#: ``policy(user, "password")``: ``None`` allows, ``{"code", "message", "status"?}`` refuses (may be async).
SignInPolicy = Callable[[User, str], Any]


@dataclass
class LoginResult:
    token: str
    session: Session
    user: User
    permissions: list[str]


@dataclass
class _LockoutState:
    failures: int = 0
    locked_until: int = 0


@dataclass
class _Ticket:
    session_id: str | None
    user_id: str
    expires_at: int
    external_ctx: AuthContext | None = None
    api_token_id: str | None = None


@dataclass
class AuthServiceOptions:
    session_timeout_ms: int = DEFAULT_SESSION_TIMEOUT_MS
    max_session_lifetime_ms: int = DEFAULT_MAX_SESSION_LIFETIME_MS
    min_password_length: int = DEFAULT_MIN_PASSWORD_LENGTH
    max_login_attempts: int = DEFAULT_MAX_LOGIN_ATTEMPTS
    lockout_ms: int = DEFAULT_LOCKOUT_MS
    rate_limit_attempts: int = DEFAULT_RATE_LIMIT_ATTEMPTS
    rate_limit_window_ms: int = DEFAULT_RATE_LIMIT_WINDOW_MS
    #: Trusted reverse-proxy hops for the client IP: ``False``/``0`` uses the
    #: socket peer, ``True`` = 1 hop, an int ``n`` = ``n`` hops (the client is
    #: the ``X-Forwarded-For`` entry at ``len - n``).
    trust_proxy: bool | int = False
    #: Origins accepted for state-changing requests without a bearer token
    #: (CSRF protection in adapter/cookie mode).  Same-origin requests are
    #: always accepted.
    allowed_origins: list[str] | None = None
    ticket_ttl_ms: int = TICKET_TTL_MS
    #: Allow API tokens that never expire (``expiresInDays: null``).
    allow_non_expiring_tokens: bool = False
    #: The host owns the users: user writes (create, update, delete, password,
    #: group membership) answer 501 and no ``root`` user is seeded.
    read_only_users: bool = False
    #: The host owns the groups: group writes answer 501 and the built-in
    #: groups are not seeded.
    read_only_groups: bool = False
    #: With an external auth adapter, also accept the plugin's API tokens
    #: (``qd_pat_…`` bearer tokens, checked before the adapter), so users
    #: signed in by the host create tokens (``POST /tokens``) and approve
    #: terminal links (``server add``).  Off by default: the host owns
    #: sign-in.  The token's user is read from the user store by id on every
    #: request and socket re-check, so the store must find the adapter's
    #: users and report ``disabled``; keep the tokens in a persistent
    #: ``IApiTokenStore`` (the default store forgets them on restart).
    #: Ignored without an adapter (tokens are always on).
    api_tokens_with_external_auth: bool = False
    #: A permission to use the server at all (``None`` = none, today's behaviour): a signed-in caller without it is
    #: refused on every route and socket the gate protects except the self-service ones (see ``server_access``).  Read
    #: on every request, so the ``users`` config setting changes it at run time.
    server_access_permission: str | None = None


class AuthService:
    """Handles authentication, sessions and the security bookkeeping shared by
    the controllers and the server-protection middleware."""

    def __init__(
        self,
        user_store: IUserStore,
        session_store: ISessionStore,
        credential_store: ICredentialStore,
        audit_store: IAuditStore,
        group_store: IGroupStore | None = None,
        *,
        options: AuthServiceOptions | None = None,
        broadcast_fn: BroadcastFn | None = None,
        auth_adapter: Optional[Callable[[Any], Any]] = None,
        api_token_store: IApiTokenStore | None = None,
    ) -> None:
        if group_store is None:
            from ..stores.in_memory_group_store import InMemoryGroupStore
            group_store = InMemoryGroupStore()
        self.user_store = user_store
        self.session_store = session_store
        self.credential_store = credential_store
        self.audit_store = audit_store
        self.group_store = group_store
        if api_token_store is None:
            from ..stores.in_memory_api_token_store import InMemoryApiTokenStore
            api_token_store = InMemoryApiTokenStore()
        self.api_token_store = api_token_store
        self.options = options or AuthServiceOptions()
        self.server_access = ServerAccess(self.options, self)
        self.broadcast_fn = broadcast_fn
        #: The server's event bus (set when mounted): ``user:*``, ``group:*``,
        #: ``token:*`` and ``session:*`` events.  Without one they go to
        #: ``broadcast_fn``.
        self.event_bus: IQdEventBus | None = None
        #: Called with each audit entry once stored (the audit plugin's
        #: ``publish_recorded``: ``audit:recorded``).
        self.audit_recorded: Callable[[AuditEntry], Awaitable[None]] | None = None
        #: Set when mounted on a CLI server: user-scoped event delivery.
        self.user_event_sender: UserEventSender | None = None
        self.auth_adapter = auth_adapter
        #: The permission catalog (``GET /permissions``, host tokens): the
        #: plugin's own entries until mounted on a server with a catalog,
        #: then the server's (``server.builder.permissions``).
        self.permission_catalog: PermissionCatalog = users_permission_catalog()
        #: Adds ``usage`` to the token views (``GET /tokens``,
        #: ``api_tokens.list``); set by the public-api plugin.
        self.token_usage_provider: TokenUsageProvider | None = None
        #: Consulted after a password was verified (:meth:`set_sign_in_policy`).
        self.sign_in_policy: SignInPolicy | None = None
        self._lockouts: OrderedDict[str, _LockoutState] = OrderedDict()
        self._rate: OrderedDict[str, deque[int]] = OrderedDict()
        self._tickets: dict[str, _Ticket] = {}
        self._change_listeners: list[Callable[[], Any]] = []
        #: The cache of resolved principals (:meth:`set_cache`): the process-memory view ``local``; ``principal_cache_seconds`` 0 turns it off.
        self._principal_cache: Any = None
        self._principal_offs: list[Callable[[], None]] = []
        self._principal_cache_seconds = DEFAULT_PRINCIPAL_CACHE_SECONDS
        #: When a session's activity / a token's use was last written by this copy, so a cache hit writes at most once per interval.
        self._last_touch: dict[str, int] = {}

    # ------------------------------------------------------------------
    # The principal cache (contract 13 and 20.1)
    # ------------------------------------------------------------------

    @property
    def principal_cache_seconds(self) -> int:
        """Seconds a resolved principal is kept, 0 to 60 (0: off)."""
        return self._principal_cache_seconds

    @principal_cache_seconds.setter
    def principal_cache_seconds(self, seconds: Any) -> None:
        try:
            value = int(seconds)
        except (TypeError, ValueError):
            value = DEFAULT_PRINCIPAL_CACHE_SECONDS
        self._principal_cache_seconds = min(MAX_PRINCIPAL_CACHE_SECONDS, max(0, value))

    def set_cache(self, cache: Any) -> None:
        """Hands the plugin the server's cache (the namespace ``users``).  Who a caller is is kept on ``cache.local``, the process memory, whatever store is
        mounted: a shared Redis must never decide a sign-in or a permission.  An entry is ``principal:<token hash>``, holds only what a request needs for
        ``principal_cache_seconds``, is tagged ``user:<id>`` and ``session:<id>`` or ``token:<id>``, and is dropped (a) on this copy at once by the changes made
        through the plugin's stores and (b) on every copy by the plugin's own ``user:*``, ``group:*``, ``session:*`` and ``token:*`` events.  A group change
        drops every principal.  A value read before an invalidation is not stored after it."""
        for off in self._principal_offs:
            off()
        self._principal_offs = []
        local = getattr(cache, "local", None) if cache is not None else None
        self._principal_cache = local
        if local is None:
            return

        def one(prefix: str, value: Any) -> list:
            return [f"{prefix}:{value}"] if isinstance(value, str) and value else []

        self._principal_offs += [
            local.invalidate_on("user:*", lambda e: one("user", e.data.get("userId")), title="Forgets cached sign-ins"),
            local.invalidate_on("session:*", lambda e: [*one("session", e.data.get("sessionId")), *one("user", e.data.get("userId"))], title="Forgets cached sign-ins"),
            local.invalidate_on("token:*", lambda e: [*one("token", e.data.get("tokenId")), *one("user", e.data.get("userId"))], title="Forgets cached sign-ins"),
            # An event naming no user, and a group's permissions or members changing, may touch everyone
            local.invalidate_prefix_on("group:*", lambda e: ["principal:"], title="Forgets cached sign-ins"),
            local.invalidate_prefix_on("user:*", lambda e: [] if isinstance(e.data.get("userId"), str) and e.data.get("userId") else ["principal:"], title="Forgets cached sign-ins"),
        ]

    @staticmethod
    def _principal_key(token_hash: str) -> str:
        return f"principal:{token_hash}"

    @staticmethod
    def _principal_dict(ctx: "AuthContext") -> dict:
        """What the cache keeps: what request handlers have always received (the user with its public fields, groups, effective permissions, the session or
        token row without its hash; the hash is the cache key and goes back from the request's bearer token)."""
        out: dict = {"user": asdict(ctx.user), "groups": list(ctx.groups), "permissions": list(ctx.permissions)}
        if ctx.session is not None:
            out["session"] = {k: v for k, v in asdict(ctx.session).items() if k != "token_hash"}
        if ctx.api_token is not None:
            out["apiToken"] = {k: v for k, v in asdict(ctx.api_token).items() if k != "token_hash"}
        return out

    @staticmethod
    def _context_of(d: dict, bearer_hash: str, token: str | None) -> "AuthContext":
        session = None
        if d.get("session") is not None:
            sd = dict(d["session"])
            sd["metadata"] = SessionMetadata(**(sd.get("metadata") or {}))
            session = Session(**sd, token_hash=bearer_hash)
        api_token = ApiToken(**d["apiToken"], token_hash=bearer_hash) if d.get("apiToken") is not None else None
        return AuthContext(user=User(**d["user"]), groups=list(d["groups"]), permissions=list(d["permissions"]), session=session, token=token, api_token=api_token)

    async def _principal_of(self, token_hash: str, token: str | None, resolve: Callable[[], Awaitable["AuthContext"]]) -> tuple["AuthContext", bool]:
        """A context from the cache (or made by ``resolve`` and kept): the cache is off for 0 seconds or without one."""
        cache = self._principal_cache
        if cache is None or not self._principal_cache_seconds > 0:
            return await resolve(), False
        made: list = []

        async def make() -> dict:
            ctx = await resolve()
            made.append(ctx)
            return self._principal_dict(ctx)

        from qodalis_server_abstractions.cache import QdCacheOptions

        def tags(d: dict) -> list:
            return [f"user:{d['user']['id']}", *([f"session:{d['session']['id']}"] if d.get("session") else []), *([f"token:{d['apiToken']['id']}"] if d.get("apiToken") else [])]

        try:
            data = await cache.get_or_create(self._principal_key(token_hash), make, QdCacheOptions(ttl=self._principal_cache_seconds, tags_from=tags))
        except (TypeError, ValueError):
            # What was resolved cannot be written as JSON: the caller is answered from the stores, uncached
            if made:
                return made[0], False
            raise
        if made:
            return made[0], False
        return self._context_of(data, token_hash, token), True

    async def invalidate_principals(self, *, token_hash: str | None = None, session_id: str | None = None, user_id: str | None = None, token_id: str | None = None,
                                    all: bool = False) -> None:  # noqa: A002
        """Drops cached principals for a change made straight on a store: by token hash, session, user, token, or all."""
        cache = self._principal_cache
        if cache is None:
            return
        try:
            if all:
                await cache.delete_by_prefix("principal:")
            if token_hash:
                await cache.delete(self._principal_key(token_hash))
            if session_id:
                await cache.delete_by_tag(f"session:{session_id}")
            if user_id:
                await cache.delete_by_tag(f"user:{user_id}")
            if token_id:
                await cache.delete_by_tag(f"token:{token_id}")
        except Exception:  # noqa: BLE001
            logger.exception("dropping cached principals failed")

    def _remember_touch(self, key: str, at: int) -> None:
        if len(self._last_touch) > 10_000:
            self._last_touch.clear()
        self._last_touch[key] = at

    def _activity_interval_ms(self) -> int:
        return min(SESSION_ACTIVITY_INTERVAL_MS, self.session_timeout_ms // 4)

    async def _slide_activity(self, session: "Session", token_hash: str) -> None:
        """Slides a session's ``last_activity``, writing it at most once per interval (a quarter of a short idle timeout)."""
        now = now_ms()
        if now - session.last_activity < self._activity_interval_ms():
            return
        await self.session_store.update_last_activity(token_hash)
        session.last_activity = now
        self._remember_touch(f"s:{session.id}", now)

    async def _touch_session_on_hit(self, session: "Session", token_hash: str) -> None:
        """A cache hit slides the session's activity at most once per interval."""
        now = now_ms()
        if now - self._last_touch.get(f"s:{session.id}", session.last_activity) < self._activity_interval_ms():
            return
        self._remember_touch(f"s:{session.id}", now)
        await self.session_store.update_last_activity(token_hash)

    # ------------------------------------------------------------------
    # Options
    # ------------------------------------------------------------------

    @property
    def session_timeout_ms(self) -> int:
        return self.options.session_timeout_ms

    @property
    def max_session_lifetime_ms(self) -> int:
        return self.options.max_session_lifetime_ms

    @property
    def external_auth(self) -> bool:
        return self.auth_adapter is not None

    @property
    def api_tokens_enabled(self) -> bool:
        """Whether API tokens are accepted: always without an adapter, with
        one only with ``api_tokens_with_external_auth``."""
        return not self.external_auth or self.options.api_tokens_with_external_auth

    # ------------------------------------------------------------------
    # Passwords
    # ------------------------------------------------------------------

    @staticmethod
    def generate_token() -> str:
        return secrets.token_hex(32)

    @staticmethod
    def generate_password(length: int = 16) -> str:
        alphabet = string.ascii_letters + string.digits
        return "".join(secrets.choice(alphabet) for _ in range(length))

    def validate_password_policy(self, password: str | None) -> str | None:
        """Return an error message when ``password`` violates the policy."""
        if password is None or password == "":
            return "password is required"
        if len(password) < self.options.min_password_length:
            return f"password must be at least {self.options.min_password_length} characters"
        if len(password) > PASSWORD_MAX:
            return f"password must be at most {PASSWORD_MAX} characters"
        if has_lone_surrogates(password):
            return "invalid password"
        return None

    async def set_password(self, user_id: str, password: str) -> None:
        encoded, salt = await password_hasher.hash_password_async(password)
        await self.credential_store.set_password(user_id, encoded, salt)

    async def verify_password(self, user_id: str, password: str) -> bool:
        creds = await self.credential_store.get_credentials(user_id)
        if not creds:
            await password_hasher.dummy_verify_async(password)
            return False
        if len(password) > PASSWORD_MAX:
            return False
        valid = await password_hasher.verify_password_async(password, creds.password_hash, creds.salt)
        if valid and password_hasher.needs_rehash(creds.password_hash):
            await self.set_password(user_id, password)
        return valid

    # ------------------------------------------------------------------
    # Lockout (atomic: the attempt is reserved before PBKDF2 runs)
    # ------------------------------------------------------------------

    @staticmethod
    def lockout_key(user: User | None, attempted: str) -> str:
        if user is not None:
            return user.id
        return "unknown:" + attempted.strip().lower()[:256]

    def _state(self, key: str, create: bool) -> _LockoutState | None:
        state = self._lockouts.get(key)
        if state is None and create:
            state = _LockoutState()
            self._lockouts[key] = state
            while len(self._lockouts) > _MAX_TRACKED_KEYS:
                self._lockouts.popitem(last=False)
        return state

    def is_locked(self, key: str) -> bool:
        state = self._lockouts.get(key)
        if not state or not state.locked_until:
            return False
        if state.locked_until > now_ms():
            return True
        self._lockouts.pop(key, None)  # lock expired
        return False

    def reserve_attempt(self, key: str) -> bool:
        """Count an attempt *before* verifying it.  Returns ``False`` when the
        key is locked.  Synchronous, so concurrent requests cannot interleave
        between the check and the increment."""
        if self.is_locked(key):
            return False
        state = self._state(key, True)
        assert state is not None
        state.failures += 1
        if state.failures >= self.options.max_login_attempts:
            state.failures = 0
            state.locked_until = now_ms() + self.options.lockout_ms
        return True

    def reset_failures(self, key: str) -> None:
        self._lockouts.pop(key, None)

    # Backwards-compatible alias
    def register_failure(self, key: str) -> None:
        self.reserve_attempt(key)

    # ------------------------------------------------------------------
    # Per-IP rate limit
    # ------------------------------------------------------------------

    def client_ip(self, request: Any) -> str:
        forwarded = forwarded_client_ip(request.headers, self.options.trust_proxy)
        if forwarded:
            return forwarded
        client = getattr(request, "client", None)
        return (client.host if client else None) or "unknown"

    def check_rate_limit(self, request: Any) -> None:
        """Count one attempt for the caller's IP; 429 above the limit."""
        ip = self.client_ip(request)
        now = now_ms()
        window = self._rate.get(ip)
        if window is None:
            window = deque()
            self._rate[ip] = window
            while len(self._rate) > _MAX_TRACKED_KEYS:
                self._rate.popitem(last=False)
        cutoff = now - self.options.rate_limit_window_ms
        while window and window[0] <= cutoff:
            window.popleft()
        if len(window) >= self.options.rate_limit_attempts:
            raise UsersApiError(429, TOO_MANY_REQUESTS)
        window.append(now)

    # ------------------------------------------------------------------
    # Users / groups / permissions
    # ------------------------------------------------------------------

    async def find_user(self, id_name_or_email: str) -> User | None:
        """Resolve a user by id, name or email."""
        user = await self.user_store.get_user(id_name_or_email)
        if user is None and "@" in id_name_or_email:
            user = await self.user_store.get_user_by_email(id_name_or_email)
        return user

    async def effective_permissions(self, groups: list[str]) -> list[str]:
        lists: list[list[str]] = []
        for name in groups:
            group = await self.group_store.get_group(name)
            if group:
                lists.append(group.permissions)
        return merge_permissions(*lists)

    async def user_permissions(self, user: User) -> list[str]:
        return await self.effective_permissions(list(user.groups or []))

    async def ensure_covers_user(self, ctx: AuthContext, target: User) -> None:
        """B3: a caller may only act on users whose permissions it holds."""
        if ctx.is_self(target):
            return
        if not covers(ctx.permissions, await self.user_permissions(target)):
            raise forbidden(INSUFFICIENT_PRIVILEGES)

    async def ensure_can_grant_groups(self, ctx: AuthContext, groups: list[str]) -> None:
        """B3: adding a user to ``groups`` requires holding their permissions."""
        missing = uncovered(ctx.permissions, await self.effective_permissions(groups))
        if missing:
            raise forbidden(f"cannot grant permissions you do not hold: {', '.join(missing)}")

    @staticmethod
    def ensure_can_grant_permissions(ctx: AuthContext, permissions: list[str]) -> None:
        missing = uncovered(ctx.permissions, permissions)
        if missing:
            raise forbidden(f"cannot grant permissions you do not hold: {', '.join(missing)}")

    @staticmethod
    def in_group(user: User, group: str) -> bool:
        g = group.lower()
        return any(x.lower() == g for x in user.groups or [])

    async def is_last_enabled_admin(self, user: User) -> bool:
        if user.disabled or not self.in_group(user, ADMIN_GROUP):
            return False
        admins = [
            u for u in await self.user_store.get_users()
            if not u.disabled and self.in_group(u, ADMIN_GROUP)
        ]
        return len(admins) <= 1

    # ------------------------------------------------------------------
    # Auditing / events
    # ------------------------------------------------------------------

    async def audit(
        self,
        event: str,
        username: str,
        *,
        details: str | None = None,
        actor: str | None = None,
        metadata: dict[str, Any] | None = None,
        user_id: str | None = None,
        actor_id: str | None = None,
        target: str | None = None,
        properties: dict[str, Any] | None = None,
    ) -> None:
        entry = AuditEntry(
            event=event,
            username=sanitize(username, 256) or "",
            details=sanitize(details, 1024),
            actor=sanitize(actor, 256),
            metadata=metadata,
            user_id=user_id,
            actor_id=actor_id,
            target=sanitize(target, 256),
            properties=properties,
        )
        try:
            await self.audit_store.log(entry)
        except Exception:
            logger.exception("Failed to write audit entry %s", event)
        else:
            if self.audit_recorded is not None:
                try:
                    await self.audit_recorded(entry)
                except Exception:
                    logger.exception("Failed to publish audit entry %s", event)

        if event not in _NON_CHANGING_EVENTS:
            self.notify_change()

    # ------------------------------------------------------------------
    # Change listeners (e.g. open shells re-check their session)
    # ------------------------------------------------------------------

    def add_change_listener(self, listener: Callable[[], Any]) -> None:
        """Call ``listener()`` after sessions, users, groups or permissions
        change (logout, revoke, disable, delete, group/permission edits,
        expiry sweep).  Listeners must not block."""
        if listener not in self._change_listeners:
            self._change_listeners.append(listener)

    def remove_change_listener(self, listener: Callable[[], Any]) -> None:
        if listener in self._change_listeners:
            self._change_listeners.remove(listener)

    def notify_change(self) -> None:
        for listener in list(self._change_listeners):
            try:
                listener()
            except Exception:
                logger.exception("Change listener failed")

    async def broadcast(self, message: dict[str, Any]) -> None:
        if not self.broadcast_fn:
            return
        try:
            result = self.broadcast_fn(json.dumps(message))
            if inspect.isawaitable(result):
                await result
        except Exception:
            logger.exception("Failed to broadcast %s", message.get("type"))

    async def publish(
        self,
        event_type: str,
        data: dict[str, Any],
        *,
        permission: str | None = None,
        user_id: str | None = None,
    ) -> None:
        """Publish a server event on the event bus (audience: ``permission``
        and/or ``user_id``); without a bus, as flat JSON to ``broadcast_fn``.
        Never raises."""
        fields = {k: v for k, v in data.items() if v is not None}
        if self.event_bus is None:
            await self.broadcast({"type": event_type, "timestamp": _utc_now(), **fields})
            return
        try:
            await self.event_bus.publish(
                event_type, fields, QdEventAudience(permission=permission, user_id=user_id),
            )
        except Exception:
            logger.exception("Failed to publish %s", event_type)

    async def publish_session_closed(self, session: Session, *, actor: str | None = None) -> None:
        """``session:closed`` (sign-out, revoke, kick or expiry)."""
        await self.publish("session:closed", {
            "userId": session.user_id,
            "username": session.user_name or None,
            "sessionId": session.id,
            "actor": actor,
        }, permission=SESSIONS_READ)

    async def notify_user(self, user_id: str, message: dict[str, Any]) -> None:
        """Deliver a user-scoped event only to that user's event sockets
        (falls back to ``broadcast_fn`` when not mounted on a CLI server)."""
        if self.user_event_sender is not None:
            try:
                await self.user_event_sender(user_id, json.dumps(message))
            except Exception:
                logger.exception("Failed to send %s", message.get("type"))
            return
        await self.broadcast(message)

    # ------------------------------------------------------------------
    # Sessions
    # ------------------------------------------------------------------

    def is_expired(self, session: Session) -> bool:
        return now_ms() > session.expires_at(self.session_timeout_ms, self.max_session_lifetime_ms)

    def expires_at(self, session: Session) -> int:
        return session.expires_at(self.session_timeout_ms, self.max_session_lifetime_ms)

    async def revoke_session(
        self,
        session: Session,
        reason: str,
        *,
        actor: str | None = None,
        actor_id: str | None = None,
        username: str | None = None,
    ) -> None:
        """Delete a session, notify the user's sockets and audit it."""
        await self.session_store.delete_session_by_id(session.id)
        self._drop_tickets(session.id)
        # The user's sockets learn of it first: the closed-session event makes the sockets of the session close at once
        await self.notify_user(session.user_id, {
            "type": "session-kicked",
            "data": {"sessionId": session.id, "userId": session.user_id, "reason": reason},
        })
        await self.publish_session_closed(session, actor=actor)
        await self.audit(
            "session_revoked",
            username or session.user_name,
            details=reason,
            actor=actor,
            actor_id=actor_id,
            user_id=session.user_id,
            metadata={"sessionId": session.id},
        )

    async def revoke_user_sessions(
        self,
        user_id: str,
        reason: str,
        *,
        actor: str | None = None,
        actor_id: str | None = None,
        except_session_id: str | None = None,
    ) -> int:
        count = 0
        for session in await self.session_store.get_active_sessions():
            if session.user_id == user_id and session.id != except_session_id:
                await self.revoke_session(session, reason, actor=actor, actor_id=actor_id)
                count += 1
        return count

    async def cleanup_sessions(self) -> None:
        before = await self.session_store.get_active_sessions()
        await self.session_store.cleanup(self.session_timeout_ms)
        for session in await self.session_store.get_active_sessions():
            if self.is_expired(session):
                await self.session_store.delete_session_by_id(session.id)
        remaining = {s.id for s in await self.session_store.get_active_sessions()}
        for session in before:
            if session.id not in remaining:
                await self.publish_session_closed(session)
        self.notify_change()
        now = now_ms()
        for key, ticket in list(self._tickets.items()):
            if ticket.expires_at <= now:
                self._tickets.pop(key, None)

    async def is_context_active(self, ctx: Any) -> bool | str:
        """Whether the session behind an authenticated WebSocket is still
        alive (not logged out, revoked, expired; user neither disabled nor
        deleted).  Never extends the session.  Adapter identities have no
        stored session and stay valid here: they are re-checked through the
        adapter (:meth:`is_external_socket_active`)."""
        if not isinstance(ctx, AuthContext):
            return True
        if ctx.external:
            return True
        if ctx.is_host_token:
            return False
        if ctx.api_token is not None:
            if not await self.is_api_token_active(ctx.api_token.id, ctx.user.id):
                return False
            if self.server_access.permission is None:
                return True
            record = await self.api_token_store.get_token(ctx.api_token.id)
            fresh = await self.context_for_api_token(record) if record is not None else None
            return True if fresh is not None and self.server_access.has_access(fresh) else "permission removed"
        if ctx.session is None:
            return False
        session = await self.session_store.get_session_by_id(ctx.session.id)
        if session is None or session.user_id != ctx.user.id or self.is_expired(session):
            return False
        user = await self.user_store.get_user(ctx.user.id)
        if user is None or user.id != ctx.user.id or user.disabled:
            return False
        access = self.server_access.permission
        if access is not None and not self.server_access.has_user_access(user, await self.user_permissions(user)):
            return "permission removed"
        return True

    async def revalidate_context(self, ctx: Any) -> Any:
        """The socket's principal as it is now (its groups and permissions read again), or ``None`` when it cannot be resolved any more (session
        ended or expired, user disabled or deleted, API token revoked or expired).  Never extends the session.  Adapter identities have no
        stored session and are kept: the adapter re-checks them (:meth:`is_external_socket_active`)."""
        if not isinstance(ctx, AuthContext) or ctx.external:
            return ctx
        if ctx.is_host_token:
            return None
        if ctx.api_token is not None:
            record = await self.api_token_store.get_token(ctx.api_token.id)
            if record is None:
                return None
            try:
                return await self.context_for_api_token(record)
            except Exception:  # noqa: BLE001 - expired, or its user is gone
                return None
        if ctx.session is None:
            return None
        session = await self.session_store.get_session_by_id(ctx.session.id)
        if session is None or session.user_id != ctx.user.id or self.is_expired(session):
            return None
        user = await self.user_store.get_user(ctx.user.id)
        if user is None or user.id != ctx.user.id or user.disabled:
            return None
        groups = list(user.groups or [])
        return AuthContext(user=user, groups=groups, permissions=await self.effective_permissions(groups), session=session, token=ctx.token)

    def ticket_identity(self, ctx: Any) -> dict[str, Any] | None:
        """Who a filesystem download ticket is issued to, as a JSON value (``None``: the caller cannot be re-validated later, so the
        ticket never opens: adapter identities have no stored session)."""
        if not isinstance(ctx, AuthContext) or ctx.external or ctx.is_host_token:
            return None
        if ctx.api_token is not None:
            return {"userId": ctx.user.id, "apiTokenId": ctx.api_token.id}
        if ctx.session is None:
            return None
        return {"userId": ctx.user.id, "sessionId": ctx.session.id}

    async def resolve_ticket_identity(self, identity: dict[str, Any]) -> AuthContext | None:
        """The live caller behind :meth:`ticket_identity` (its groups and permissions read again), or ``None`` when the session
        ended or expired, the user is disabled or deleted, or the API token is revoked or expired.  Never extends the session."""
        user_id = identity.get("userId")
        token_id = identity.get("apiTokenId")
        if isinstance(token_id, str):
            record = await self.api_token_store.get_token(token_id)
            if record is None or record.user_id != user_id:
                return None
            try:
                return await self.context_for_api_token(record)
            except Exception:  # noqa: BLE001 - expired, or its user is gone
                return None
        session_id = identity.get("sessionId")
        if not isinstance(session_id, str):
            return None
        session = await self.session_store.get_session_by_id(session_id)
        if session is None or session.user_id != user_id or self.is_expired(session):
            return None
        user = await self.user_store.get_user(session.user_id)
        if user is None or user.id != user_id or user.disabled:
            return None
        groups = list(user.groups or [])
        return AuthContext(user=user, groups=groups, permissions=await self.effective_permissions(groups), session=session)

    def session_payload(
        self, session: Session, user: User, permissions: list[str],
    ) -> dict[str, Any]:
        """The ``session`` object of the login / current-session responses."""
        return {
            "id": session.id,
            "user": user.to_dict(),
            "permissions": list(permissions),
            "loginTime": session.created_at,
            "lastActivity": session.last_activity,
            "expiresAt": self.expires_at(session),
            "usersReadOnly": bool(self.options.read_only_users),
            "groupsReadOnly": bool(self.options.read_only_groups),
        }

    # ------------------------------------------------------------------
    # Request authentication
    # ------------------------------------------------------------------

    async def _context_for_session(self, session: Session) -> AuthContext:
        if self.is_expired(session):
            await self.session_store.delete_session_by_id(session.id)
            await self.publish_session_closed(session)
            raise unauthorized("session expired")
        user = await self.user_store.get_user(session.user_id)
        if not user or user.id != session.user_id or user.disabled:
            raise unauthorized("invalid or expired token")
        groups = list(user.groups or [])
        return AuthContext(
            user=user,
            groups=groups,
            permissions=await self.effective_permissions(groups),
            session=session,
        )

    async def authenticate_token(self, token: str, *, touch_api_token: bool = True) -> AuthContext:
        """Resolve a bearer token (session or API token) to the live user;
        raises 401 otherwise."""
        if token.startswith(API_TOKEN_PREFIX):
            return await self.authenticate_api_token(token, touch=touch_api_token)
        token_hash = hash_token(token)

        async def resolve() -> AuthContext:
            session = await self.session_store.get_session(token_hash)
            if not session:
                raise unauthorized("invalid or expired token")
            ctx = await self._context_for_session(session)
            await self._slide_activity(session, token_hash)
            ctx.token = token
            return ctx

        ctx, from_cache = await self._principal_of(token_hash, token, resolve)
        if from_cache and ctx.session is not None:
            # The idle and absolute limits are checked on every request with the live settings
            if self.is_expired(ctx.session):
                if self._principal_cache is not None:
                    await self._principal_cache.delete(self._principal_key(token_hash))
                return await resolve()
            await self._touch_session_on_hit(ctx.session, token_hash)
        ctx.token = token
        return ctx

    # ------------------------------------------------------------------
    # API tokens
    # ------------------------------------------------------------------

    @staticmethod
    def generate_api_token() -> str:
        """``qd_pat_`` + 32 random bytes, base64url without padding."""
        return API_TOKEN_PREFIX + secrets.token_urlsafe(32)

    async def context_for_api_token(self, record: ApiToken) -> AuthContext:
        if record.is_expired():
            raise unauthorized("invalid or expired token")
        user = await self.user_store.get_user(record.user_id)
        if not user or user.id != record.user_id or user.disabled:
            raise unauthorized("invalid or expired token")
        groups = list(user.groups or [])
        permissions = await self.effective_permissions(groups)
        if record.permissions is not None:
            # Scoped: keep only scope entries the user still holds.
            permissions = [p for p in record.permissions if has_permission(permissions, p)]
        return AuthContext(user=user, groups=groups, permissions=permissions, api_token=record)

    async def authenticate_api_token(self, token: str, *, touch: bool = True) -> AuthContext:
        """Resolve an API token to its live user and (scoped) permissions;
        records its use unless ``touch`` is false."""
        token_hash = hash_token(token)

        async def resolve() -> AuthContext:
            record = await self.api_token_store.get_token_by_hash(token_hash)
            if record is None:
                raise unauthorized("invalid or expired token")
            ctx = await self.context_for_api_token(record)
            if touch:
                await self.touch_api_token(record)
                self._remember_touch(f"t:{record.id}", now_ms())
            return ctx

        ctx, from_cache = await self._principal_of(token_hash, None, resolve)
        if from_cache and ctx.api_token is not None:
            record = ctx.api_token
            if record.is_expired():
                if self._principal_cache is not None:
                    await self._principal_cache.delete(self._principal_key(token_hash))
                return await resolve()
            if touch:
                now = now_ms()
                if now - self._last_touch.get(f"t:{record.id}", 0) >= API_TOKEN_LAST_USED_INTERVAL_MS:
                    self._remember_touch(f"t:{record.id}", now)
                    await self.api_token_store.update_last_used(record.id, now)
        return ctx

    async def touch_api_token(self, record: ApiToken) -> None:
        """Record an API token's use (``last_used_at``, at most once a minute)."""
        now = now_ms()
        if record.last_used_at is None or now - record.last_used_at >= API_TOKEN_LAST_USED_INTERVAL_MS:
            await self.api_token_store.update_last_used(record.id, now)
            record.last_used_at = now

    async def is_api_token_active(self, token_id: str, user_id: str) -> bool:
        """Token not revoked/expired and its user neither disabled nor deleted."""
        record = await self.api_token_store.get_token(token_id)
        if record is None or record.user_id != user_id:
            return False
        try:
            await self.context_for_api_token(record)
        except UsersApiError:
            return False
        return True

    async def api_token_view(self, record: ApiToken, usage: dict[str, Any] | None = None) -> dict[str, Any]:
        user = await self.user_store.get_user(record.user_id)
        return record.to_view(user.name if user else "", usage)

    async def api_token_views(self, records: list[ApiToken]) -> list[dict[str, Any]]:
        """Views of ``records`` with their ``usage`` when a usage provider is
        set (one call for every id); a failing provider is logged and the
        views are returned without it."""
        usage: dict[str, Any] = {}
        provider = self.token_usage_provider
        if provider is not None and records:
            try:
                usage = dict(await provider([r.id for r in records]) or {})
            except Exception:
                logger.exception("Token usage provider failed; token views returned without usage")
                usage = {}
        return [await self.api_token_view(r, usage.get(r.id)) for r in records]

    async def run_auth_adapter(self, request: Any) -> ExternalAuthResult | None:
        """Call the external auth adapter on ``request``, awaiting its result
        when the adapter is async (or returns an awaitable)."""
        assert self.auth_adapter is not None
        result = self.auth_adapter(request)
        if inspect.isawaitable(result):
            result = await result
        return result

    async def authenticate_external(self, request: Any, *, touch_api_token: bool = True) -> AuthContext:
        """Authenticate ``request`` through the external auth adapter.

        401 when the adapter returns no user, 401 ``account disabled`` for a
        disabled user.  The context keeps a snapshot of ``request`` so open
        sockets can be re-checked against it (:meth:`revalidate_external`).

        With ``api_tokens_with_external_auth`` a ``qd_pat_`` bearer token is
        the plugin's own: it is checked against the token store and the
        adapter never sees it."""
        if self.options.api_tokens_with_external_auth:
            token = bearer_token(request.headers)
            if token is not None and token.startswith(API_TOKEN_PREFIX):
                return await self.authenticate_api_token(token, touch=touch_api_token)
        result = await self.run_auth_adapter(request)
        if not isinstance(result, ExternalAuthResult) or result.user is None:
            raise unauthorized()
        return await self._external_context(result, ExternalRequestSnapshot.capture(request))

    async def _external_context(
        self, result: ExternalAuthResult, request: ExternalRequestSnapshot | None,
    ) -> AuthContext:
        if result.user.disabled:
            raise unauthorized(ACCOUNT_DISABLED)
        groups = list(result.user.groups or [])
        if result.is_admin and not any(g.lower() == ADMIN_GROUP for g in groups):
            groups.append(ADMIN_GROUP)
        # Copy — never mutate the adapter's user object.
        user = replace(result.user, groups=groups)
        now = now_ms()
        session = Session(
            id=f"external-{uuid.uuid4()}",
            user_id=user.id,
            user_name=user.name,
            created_at=now,
            last_activity=now,
        )
        permissions = await self.effective_permissions(groups)
        if result.permissions:
            permissions = merge_permissions(permissions, result.permissions)
        return AuthContext(
            user=user,
            groups=groups,
            permissions=permissions,
            session=session,
            external=True,
            external_request=request,
        )

    async def revalidate_external(self, ctx: AuthContext, connection: Any = None) -> AuthContext | None:
        """Re-run the external auth adapter for an adapter identity on a request
        rebuilt from the snapshot of the request it was authenticated with
        (``connection`` when there is no snapshot).

        ``None`` when there is nothing to re-run it on, or the adapter returns
        no user, another user or a disabled user, or raises."""
        if not ctx.external or self.auth_adapter is None:
            return None
        if ctx.external_request is not None:
            request = ctx.external_request.to_request()
            snapshot = ctx.external_request
        elif connection is not None:
            request = connection
            snapshot = ExternalRequestSnapshot.capture(connection)
        else:
            return None
        try:
            result = await self.run_auth_adapter(request)
        except Exception:
            logger.warning("External auth adapter failed while re-validating user %s",
                           ctx.user.id, exc_info=True)
            return None
        if (
            not isinstance(result, ExternalAuthResult)
            or result.user is None
            or result.user.id != ctx.user.id
            or result.user.disabled
        ):
            return None
        return await self._external_context(result, snapshot)

    async def is_external_socket_active(self, ctx: Any, permission: str | None = None) -> bool:
        """Whether an adapter identity behind an events/logs socket is still
        authenticated by the adapter (same user, enabled) and holds
        ``permission``.  ``True`` for every other identity: those are checked
        against their stored session or token (:meth:`is_context_active`)."""
        if not isinstance(ctx, AuthContext) or not ctx.external:
            return True
        current = await self.revalidate_external(ctx)
        return current is not None and (permission is None or current.can(permission))

    async def socket_access_state(self, ctx: Any, permission: str) -> Union[bool, str]:
        """For a plugin's long-lived socket (the Docker exec socket): ``True`` while the session behind ``ctx`` is alive
        and the user's permissions, resolved again now, still include ``permission``; ``False`` once the session ended
        (logout, revoke, expiry, user disabled or deleted); ``"permission removed"`` when only the permission is gone.
        Never extends the session."""
        if not isinstance(ctx, AuthContext):
            return True
        if ctx.is_host_token:
            return False
        if ctx.external:
            fresh = await self.revalidate_external(ctx)
            if fresh is None or fresh.must_change_password:
                return False
            return True if fresh.can(permission) and self.server_access.has_access(fresh) else "permission removed"
        if ctx.api_token is not None:
            record = await self.api_token_store.get_token(ctx.api_token.id)
            if record is None or record.user_id != ctx.user.id:
                return False
            try:
                fresh = await self.context_for_api_token(record)
            except Exception:
                return False
            if fresh.must_change_password:
                return False
            return True if fresh.can(permission) and self.server_access.has_access(fresh) else "permission removed"
        if ctx.session is None:
            return False
        session = await self.session_store.get_session_by_id(ctx.session.id)
        if session is None or session.user_id != ctx.user.id or self.is_expired(session):
            return False
        user = await self.user_store.get_user(ctx.user.id)
        if user is None or user.id != ctx.user.id or user.disabled or user.must_change_password:
            return False
        permissions = await self.user_permissions(user)
        if not self.server_access.has_user_access(user, permissions):
            return "permission removed"
        return True if has_permission(permissions, permission) else "permission removed"

    @staticmethod
    def ensure_password_changed(ctx: AuthContext) -> None:
        if ctx.must_change_password:
            raise forbidden(PASSWORD_CHANGE_REQUIRED)

    # ------------------------------------------------------------------
    # WebSocket tickets
    # ------------------------------------------------------------------

    def issue_ticket(self, ctx: AuthContext) -> tuple[str, int]:
        """Single-use ticket bound to the caller's session; returns
        ``(ticket, expires_in_seconds)``."""
        now = now_ms()
        for key, t in list(self._tickets.items()):
            if t.expires_at <= now:
                self._tickets.pop(key, None)
        ticket = secrets.token_hex(32)
        self._tickets[hash_token(ticket)] = _Ticket(
            session_id=None if ctx.external else (ctx.session.id if ctx.session else None),
            user_id=ctx.user.id,
            expires_at=now + self.options.ticket_ttl_ms,
            external_ctx=ctx if ctx.external else None,
            api_token_id=ctx.api_token_id,
        )
        return ticket, self.options.ticket_ttl_ms // 1000

    def _drop_tickets(self, session_id: str) -> None:
        for key, t in list(self._tickets.items()):
            if t.session_id == session_id:
                self._tickets.pop(key, None)

    async def consume_ticket(self, ticket: str | None) -> AuthContext | None:
        """Validate and consume a ticket; ``None`` when invalid/expired/used."""
        if not ticket:
            return None
        entry = self._tickets.pop(hash_token(ticket), None)
        if entry is None or entry.expires_at <= now_ms():
            return None
        if entry.external_ctx is not None:
            return entry.external_ctx
        if entry.api_token_id is not None:
            record = await self.api_token_store.get_token(entry.api_token_id)
            # Host tokens never open the CLI's sockets.
            if record is None or record.user_id != entry.user_id or record.is_host:
                return None
            try:
                return await self.context_for_api_token(record)
            except UsersApiError:
                return None
        if entry.session_id is None:
            return None
        session = await self.session_store.get_session_by_id(entry.session_id)
        if session is None or session.user_id != entry.user_id:
            return None
        try:
            return await self._context_for_session(session)
        except UsersApiError:
            return None

    # ------------------------------------------------------------------
    # Login / logout
    # ------------------------------------------------------------------

    async def login(
        self,
        username: str,
        password: str,
        metadata: SessionMetadata | None = None,
    ) -> LoginResult:
        """Authenticate by name or email and create a session.

        Raises :class:`UsersApiError` (401 invalid credentials, 403 disabled,
        429 locked).  Unknown names are locked out like real ones and take the
        same time (dummy PBKDF2).
        """
        metadata = metadata or SessionMetadata()
        audit_meta = {"remoteAddress": metadata.remote_address}

        user = await self.find_user(username)
        key = self.lockout_key(user, username)
        shown = user.name if user else (sanitize(username, 64) or "")
        user_id = user.id if user else None

        if not self.reserve_attempt(key):
            await self.audit("login_failed", shown, details="account locked",
                             metadata=audit_meta, user_id=user_id)
            raise UsersApiError(429, ACCOUNT_LOCKED)

        if user is None:
            await password_hasher.dummy_verify_async(password)
            await self.audit("login_failed", shown, details="unknown user", metadata=audit_meta)
            raise UsersApiError(401, INVALID_CREDENTIALS)

        if not await self.verify_password(user.id, password):
            await self.audit("login_failed", shown, details="wrong password",
                             metadata=audit_meta, user_id=user_id)
            raise UsersApiError(401, INVALID_CREDENTIALS)

        self.reset_failures(key)

        # After the password is verified, so a refusal never tells a stranger who exists
        if self.sign_in_policy is not None:
            refusal = self.sign_in_policy(user, "password")
            if inspect.isawaitable(refusal):
                refusal = await refusal
            if refusal:
                message = str(refusal.get("message") or "sign-in refused")
                await self.audit("login_failed", shown, details=message, metadata=audit_meta, user_id=user_id)
                raise UsersApiError(int(refusal.get("status") or 403), message, refusal.get("code"))

        return await self._open_session(user, metadata, "Login successful")

    async def create_session_for(
        self,
        user_id: str,
        metadata: SessionMetadata | None = None,
        details: str = "Login successful",
    ) -> LoginResult:
        """The session a password login creates, for a sign-in that proved the identity another way (the identity
        plugin's providers): same lifetime, metadata, events and ``last_login_at``.  Raises 404 for an unknown user
        and 403 ``account disabled``; audits ``login`` with ``details``."""
        user = await self.user_store.get_user(user_id)
        if user is None or user.id != user_id:
            raise UsersApiError(404, "user not found")
        return await self._open_session(user, metadata or SessionMetadata(), details)

    async def has_password(self, user_id: str) -> bool:
        """Whether the user has a password (a user created by an external sign-in has none)."""
        return await self.credential_store.get_credentials(user_id) is not None

    def set_sign_in_policy(self, policy: SignInPolicy | None) -> None:
        """Sets (or, with ``None``, removes) the policy applied to password sign-ins: ``policy(user, "password")`` returns
        ``None`` to allow, or ``{"code", "message", "status"?}`` to refuse (answered with the status, default 403, and
        ``{"error": message, "code": code}``).  May be async."""
        self.sign_in_policy = policy

    async def _open_session(self, user: User, metadata: SessionMetadata, details: str) -> LoginResult:
        audit_meta = {"remoteAddress": metadata.remote_address}
        if user.disabled:
            await self.audit("login_failed", user.name, details="account disabled",
                             metadata=audit_meta, user_id=user.id)
            raise UsersApiError(403, ACCOUNT_DISABLED)

        user = await self.user_store.update_user(user.id, last_login_at=now_ms())
        token = self.generate_token()
        session = await self.session_store.create_session(
            user.id, hash_token(token), metadata, user_name=user.name,
        )
        await self.audit(
            "login", user.name, user_id=user.id, actor=user.name, actor_id=user.id, details=details,
            metadata={**audit_meta, "sessionId": session.id},
        )
        await self.publish("session:opened", {
            "userId": user.id, "username": user.name, "sessionId": session.id, "actor": user.name,
        }, permission=SESSIONS_READ)
        return LoginResult(
            token=token,
            session=session,
            user=user,
            permissions=await self.user_permissions(user),
        )

    async def check_password_attempt(self, ctx: AuthContext, target: User, password: str) -> bool:
        """Verify a password as a lockout-tracked attempt (verify-password,
        self password change).  Raises 429 when locked; audits failures."""
        key = target.id
        if not self.reserve_attempt(key):
            raise UsersApiError(429, ACCOUNT_LOCKED)
        valid = await self.verify_password(target.id, password)
        if valid:
            self.reset_failures(key)
        else:
            await self.audit(
                "login_failed", target.name,
                details="password verification failed",
                actor=ctx.user.name, actor_id=ctx.user.id, user_id=target.id,
            )
        return valid

    async def logout(self, token: str) -> None:
        session = await self.session_store.get_session(hash_token(token))
        await self.session_store.delete_session(hash_token(token))
        if session:
            self._drop_tickets(session.id)
            user = await self.user_store.get_user(session.user_id)
            name = user.name if user else session.user_name
            await self.audit("logout", name, user_id=session.user_id, actor=name,
                             actor_id=session.user_id, metadata={"sessionId": session.id})
            await self.publish_session_closed(session, actor=name)

    # ------------------------------------------------------------------
    # Seeding
    # ------------------------------------------------------------------

    async def seed(self, default_admin_password: str | None) -> None:
        """Seed the built-in groups and (unless external auth) the root user.

        Without a configured password a random one is generated, logged once
        and the root account must change it at first login.  Read-only stores
        belong to the host application: nothing is seeded into them."""
        if not self.options.read_only_groups:
            if not await self.group_store.get_group(ADMIN_GROUP):
                await self.group_store.create_group(
                    ADMIN_GROUP, "Administrators", ["*"], built_in=True,
                )
            if not await self.group_store.get_group(USERS_GROUP):
                await self.group_store.create_group(
                    USERS_GROUP, "Default group for new accounts",
                    list(DEFAULT_USERS_GROUP_PERMISSIONS), built_in=True,
                )
        if self.external_auth or self.options.read_only_users:
            return
        if len(await self.user_store.get_users()) != 0:
            return
        generated = default_admin_password is None
        password = self.generate_password() if generated else default_admin_password
        root = await self.user_store.create_user(
            name="root", email="root@localhost", groups=[ADMIN_GROUP],
            must_change_password=generated,
        )
        await self.set_password(root.id, password)
        if generated:
            logger.warning(
                "Users plugin: no default admin password configured. Generated a one-time "
                "password for 'root': %s  (it must be changed at first login)",
                password,
                extra={"qd_sensitive": True},
            )
        elif password.lower() in WEAK_ADMIN_PASSWORDS:
            logger.warning(
                "Users plugin: the 'root' account uses a well-known default password. "
                "Change it before exposing this server."
            )


__all__ = [
    "API_TOKEN_PREFIX",
    "AuthContext",
    "AuthService",
    "AuthServiceOptions",
    "LoginResult",
    "covers",
    "hash_token",
    "permission_matches",
]
