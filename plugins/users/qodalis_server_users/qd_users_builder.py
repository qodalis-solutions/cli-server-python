"""Fluent builder for configuring and creating the users plugin.

Usage::

    users_plugin = (
        QdUsersBuilder()
        .set_default_admin_password("admin")
        .set_session_timeout(30 * 60 * 1000)
        .build()
    )
    # Protects every server route/socket, scopes user events to the user's
    # own event sockets and mounts the audit plugin (its events' log).
    result.mount_plugin(users_plugin)

    # in the app lifespan / startup hook (running event loop):
    await users_plugin.startup()    # seed + start session cleanup
    ...
    await users_plugin.shutdown()
"""

from __future__ import annotations

import asyncio
import logging
import os
from dataclasses import dataclass, field
from typing import Any, Optional

from fastapi import APIRouter, Request

from qodalis_server_audit import QdAuditBuilder, QdAuditPlugin
from qodalis_server_abstractions.console_modules import (
    CONSOLE_MODULES_PREFIX,
    console_module_page,
    module_page_of,
)
from qodalis_server_abstractions.events import IQdEventBus

from .controllers.groups_controller import create_groups_router
from .controllers.link_controller import create_link_router
from .controllers.permissions_controller import create_permissions_router
from .controllers.sessions_controller import create_sessions_router
from .controllers.tokens_controller import create_tokens_router
from .controllers.users_controller import create_users_router
from .middleware.auth_middleware import (
    qd_only,
    create_auth_dependencies,
    server_access_checked,
    host_token_dependency,
    permission_dependency,
)
from .errors import QdGuardError, UsersApiError, install_guard_error_handler
from .models import ExternalAuthAdapter, TokenUsageProvider, User
from .permissions import USERS_PERMISSION_ENTRIES
from .server_access import checked_self_service_route
from .server_protection import ServerProtectionMiddleware, _normalize_base
from .shell_access import UsersShellAccess
from .users_config_provider import UsersConfigFacts, create_users_config_provider
from .services.auth_service import (
    DEFAULT_LOCKOUT_MS,
    DEFAULT_MAX_LOGIN_ATTEMPTS,
    DEFAULT_MAX_SESSION_LIFETIME_MS,
    DEFAULT_MIN_PASSWORD_LENGTH,
    DEFAULT_RATE_LIMIT_ATTEMPTS,
    DEFAULT_RATE_LIMIT_WINDOW_MS,
    DEFAULT_SESSION_TIMEOUT_MS,
    AuthContext,
    AuthService,
    AuthServiceOptions,
    BroadcastFn,
)
from .services.link_service import (
    DEFAULT_LINK_APPROVAL_URL,
    LinkRateLimiter,
    LinkService,
    validate_link_approval_url,
)
from .services.api_token_manager import ApiTokenManager
from .services.users_service import UsersService
from .choices import create_users_choices
from .stores.invalidating import invalidating_api_token_store, invalidating_group_store, invalidating_session_store, invalidating_user_store
from .stores.in_memory_api_token_store import InMemoryApiTokenStore
from .stores.in_memory_credential_store import InMemoryCredentialStore
from .stores.in_memory_group_store import InMemoryGroupStore
from .stores.in_memory_session_store import InMemorySessionStore
from .stores.in_memory_user_store import InMemoryUserStore
from .stores.interfaces import (
    IApiTokenStore,
    IAuditStore,
    ICredentialStore,
    IGroupStore,
    ISessionStore,
    IUserStore,
)
from .events import USERS_EVENTS

logger = logging.getLogger(__name__)

PREFIX = "/api/v1/qd"

#: The Console's API tokens page (``@qodalis/console-module-tokens``):
#: its registration, served at
#: ``/qd/modules/tokens``. No permission: every user sees their own tokens.
TOKENS_CONSOLE_PAGE = {
    "id": "tokens",
    "title": "API tokens",
    "titles": {
        "es": "Tokens de API", "fr": "Jetons d’API", "de": "API-Tokens", "pt": "Tokens de API", "it": "Token API",
        "ja": "API トークン", "ko": "API 토큰", "zh": "API 令牌", "ru": "API-токены", "ro": "Tokenuri API",
    },
    "icon": "🔑",
    "group": "access",
    "order": 10,
}

#: The Console's Users page (users, groups, sessions; ``@qodalis/console-module-users``), served at
#: ``/qd/modules/users``.
USERS_CONSOLE_PAGE = {
    "id": "users",
    "title": "Users",
    "titles": {
        "de": "Benutzer", "es": "Usuarios", "fr": "Utilisateurs", "it": "Utenti", "ja": "ユーザー",
        "ko": "사용자", "pt": "Usuários", "ro": "Utilizatori", "ru": "Пользователи", "zh": "用户",
    },
    "icon": "👥",
    "group": "access",
    "order": 5,
    "permission": "users:read",
    "search": "/?q=",
}

#: The signed-in user's Account page (profile, password change): the Users build, which renders it for this id,
#: served again at ``/qd/modules/account`` and listed in the Console's account menu. No permission: every user.
ACCOUNT_CONSOLE_PAGE = {
    "id": "account",
    "title": "Account",
    "titles": {
        "de": "Konto", "es": "Cuenta", "fr": "Compte", "it": "Account", "ja": "アカウント",
        "ko": "계정", "pt": "Conta", "ro": "Cont", "ru": "Учётная запись", "zh": "账户",
    },
    "icon": "👤",
    "group": "account",
    "order": 0,
}
DEFAULT_CLEANUP_INTERVAL_MS = 5 * 60 * 1000
#: Re-check interval (seconds) of events/logs sockets opened through the
#: external auth adapter: the server's ``shell.session_check_interval``
#: (default 30), at most 60, as for shells.
DEFAULT_SESSION_CHECK_INTERVAL = 30.0
MAX_SESSION_CHECK_INTERVAL = 60.0
LOGS_READ = "logs:read"
GUARD_ONLY_NEEDS_NO_QD_ROUTES = "guard-only needs qd_routes=False"


def _is_own_entry(existing: Any, entry: dict[str, str]) -> bool:
    return (
        existing is not None
        and getattr(existing, "surface", None) == "cli"
        and getattr(existing, "description", None) == entry["description"]
    )


@dataclass
class QdUsersPlugin:
    """The built users plugin.

    ``prefix`` / ``router`` make it mountable via
    ``QdServerResult.mount_plugin``.  Call :meth:`startup` from the app's
    lifespan (or startup hook) and :meth:`shutdown` on exit.
    """

    #: The event types the plugin publishes, added to the event catalog when mounted.
    events = USERS_EVENTS

    prefix: str
    router: APIRouter
    auth_service: AuthService
    users_service: UsersService
    user_store: IUserStore
    session_store: ISessionStore
    credential_store: ICredentialStore
    group_store: IGroupStore
    audit_store: IAuditStore
    api_token_store: Optional[IApiTokenStore] = None
    default_admin_password: Optional[str] = None
    cleanup_interval_ms: int = DEFAULT_CLEANUP_INTERVAL_MS
    #: Protect every CLI server route/socket when mounted (B1).
    protect_server: bool = True
    #: FastAPI dependency: authenticated caller (``AuthContext``) — for
    #: host-app routes.  401 / 403 (password change required).
    require_auth: Any = None
    #: ``require_permission("perm")`` → FastAPI dependency (403 if missing).
    require_permission: Any = None
    #: FastAPI dependency for CLI routes of other plugins (e.g. the admin
    #: API): ``require_auth`` that also refuses ``host`` API tokens (403
    #: ``forbidden: host tokens cannot use CLI routes``).
    require_qd_auth: Any = None
    #: ``require_host_token("perm")`` → FastAPI dependency accepting only
    #: ``host`` API tokens (403 ``forbidden: a host token is required``),
    #: then checking the permission when given.
    require_host_token: Any = None
    #: ``require_auth`` without setting ``request.state.qd_caller``: for
    #: guards that set it themselves once they fully passed (public-api).
    authenticate: Any = None
    #: Guard-only mode (``set_guard_only()``): no routes, no seeding, no
    #: server protection; the guards validate tokens of shared stores.
    guard_only: bool = False
    #: API tokens the host creates, lists and revokes for its users,
    #: including ``host`` tokens (accepted only by ``require_auth`` /
    #: ``require_permission``).
    api_tokens: Optional[ApiTokenManager] = None
    _extra_public: list = field(default_factory=list, repr=False)
    _base_paths: list = field(default_factory=list, repr=False)
    #: The server's ``qd_route_prefixes`` (live list), set when mounted.
    _server_qd_prefixes: Optional[list] = field(default=None, repr=False)
    #: The server's ``public_paths`` (live list), set when mounted.
    _server_public_paths: Optional[list] = field(default=None, repr=False)
    #: The server's ``public_qd_routes`` (live list), set when mounted.
    _server_public_qd_routes: Optional[list] = field(default=None, repr=False)
    #: The server's ``route_permissions`` (live list), set when mounted.
    _server_route_permissions: Optional[list] = field(default=None, repr=False)
    #: The server's download tickets of the filesystem API (``QdServerResult.download_tickets``), once mounted.
    _download_tickets: Optional[Any] = field(default=None, repr=False)
    #: The server's ``self_service_routes`` (live list), set when mounted.
    _server_self_service_routes: Optional[list] = field(default=None, repr=False)
    _protected_apps: list = field(default_factory=list, repr=False)
    _cleanup_task: Optional[asyncio.Task] = field(default=None, repr=False)
    #: ``(socket manager, permission)`` of the server's events/logs sockets.
    _session_sockets: list = field(default_factory=list, repr=False)
    _session_check_interval: Optional[float] = field(default=None, repr=False)
    _external_check_task: Optional[asyncio.Task] = field(default=None, repr=False)
    #: The audit plugin the users plugin records its events in, mounted with
    #: it (or joining the audit plugin the host mounted, see :meth:`on_mount`).
    audit_plugin: Optional[QdAuditPlugin] = None
    #: Link requests (``/link``): terminals linked through the browser.
    link_service: Optional[LinkService] = None
    #: The Console's Users, Account and API tokens pages, when the package carries their builds (not in
    #: guard-only mode).
    console_pages: list = field(default_factory=list)
    #: The choice providers ``groups`` and ``users`` (registered by ``mount_plugin``).
    choices: list = field(default_factory=list)
    #: The ``users`` config provider (sessions, lockout, passwords), registered by ``mount_plugin``.
    config_providers: list = field(default_factory=list)
    _link_limiter: Optional[LinkRateLimiter] = field(default=None, repr=False)
    _seeded: bool = field(default=False, repr=False)
    #: Guard-only: mounted on a server without CLI routes (the guards work).
    _guard_only_mounted: bool = field(default=False, repr=False)
    _seed_lock: Optional[asyncio.Lock] = field(default=None, repr=False)

    def caller_context(self, user_id: Optional[str], name: str, permissions: list[str]) -> AuthContext:
        """A caller of another plugin as this plugin's services see them (``users_service.update_group(ctx, ...)``): its rules
        (the permissions the caller holds) apply unchanged.  Used by the setup wizard of the admin plugin to grant permissions."""
        return AuthContext(user=User(id=user_id or "", name=name), groups=[], permissions=list(permissions))

    async def ensure_seeded(self) -> None:
        """Seed built-in groups and the root user once (idempotent).  In
        guard-only mode nothing is seeded, and until the plugin is mounted on
        a server without CLI routes the guards answer 500 (fail closed)."""
        if self.guard_only:
            if not self._guard_only_mounted:
                logger.error(GUARD_ONLY_NEEDS_NO_QD_ROUTES)
                raise QdGuardError(500, "internal server error")
            return
        if self._seeded:
            return
        if self._seed_lock is None:
            self._seed_lock = asyncio.Lock()
        async with self._seed_lock:
            if self._seeded:
                return
            await self.auth_service.seed(self.default_admin_password)
            self._seeded = True

    @property
    def flow_steps(self) -> Any:
        """The step ``users.notify`` for the flows plugin (shared as ``flows.steps:users`` when mounted); notifications come from the server."""
        from .flow_steps import create_users_flow_steps

        return {"plugin": "users", "steps": create_users_flow_steps(lambda: self.user_store, lambda: self.group_store, lambda: getattr(self, "_notifications", None))}

    @property
    def mcp_providers(self) -> list[Any]:
        """The ``users_*`` MCP tools (read-only), served when the server's MCP endpoint is on."""
        try:
            from .mcp_tools import UsersMcpToolProvider
        except ImportError:  # without the server package
            return []
        return [UsersMcpToolProvider(self.auth_service)]

    @property
    def auth(self) -> AuthService:
        return self.auth_service

    @property
    def external_auth(self) -> bool:
        """The host's auth adapter signs users in: the password form and the plugin's sessions are not used."""
        return self.auth_service.external_auth

    @property
    def options(self) -> AuthServiceOptions:
        """The options the plugin was built with (read-only users, origins, proxy hops: what the identity plugin builds on)."""
        return self.auth_service.options

    def set_token_usage_provider(self, provider: TokenUsageProvider | None) -> None:
        """Add ``usage`` to the token views (``GET /tokens`` and
        :meth:`ApiTokenManager.list`): ``await provider(token_ids)`` returns
        ``{token_id: {"today", "last30Days", "days"}}``.  ``None`` removes
        it.  The public-api plugin sets one."""
        if provider is not None and not callable(provider):
            raise TypeError("token usage provider must be callable")
        self.auth_service.token_usage_provider = provider

    def add_self_service_route(self, method: str, path: str) -> None:
        """Registers a route a signed-in caller without the server access permission may still use (see
        ``server_access_permission``): the exact ``method`` (``"*"`` = any) and ``path``, or a prefix ending in
        ``/*``.  It still needs a sign-in.  The identity plugin registers its link routes like this, through the
        server's ``add_self_service_route``."""
        self.auth_service.server_access.add_self_service_route(method, path)

    def allow_anonymous(self, path: str, methods: list[str] | None = None) -> None:
        """Exempt an exact path from server protection (e.g. another plugin's
        login endpoint)."""
        self._extra_public.append(
            (path, frozenset(m.upper() for m in methods) if methods else None),
        )

    def protect(self, app: Any, *, enforce: bool = True) -> None:
        """Install the server-protection middleware on ``app`` (innermost,
        so CORS stays outermost).  Must be called before the app starts.
        ``enforce=False`` (``set_protect_server(False)``) authenticates
        nothing and only refuses ``host`` API tokens on the CLI's routes and
        sockets."""
        if any(a is app for a in self._protected_apps):
            return
        from starlette.middleware import Middleware

        app.user_middleware.append(Middleware(
            ServerProtectionMiddleware,
            auth_service=self.auth_service,
            ensure_ready=self.ensure_seeded,
            extra_public=self._extra_public,
            base_paths=self._base_paths,
            qd_prefixes=lambda: self._server_qd_prefixes,
            enforce=enforce,
            public_paths=lambda: self._server_public_paths,
            public_qd_routes=lambda: self._server_public_qd_routes,
            route_permissions=lambda: self._server_route_permissions,
            download_tickets=lambda: self._download_tickets,
        ))
        app.middleware_stack = None
        self._protected_apps.append(app)

    def set_cache(self, cache: Any) -> None:
        """The server's cache, the namespace ``users`` (``QdServerResult.mount_plugin``): the principal cache lives on its ``local`` view."""
        self.auth_service.set_cache(cache)

    def on_mount(self, server: Any) -> None:
        """Hook called by ``QdServerResult.mount_plugin``: scopes user events
        to the user's own event sockets, closes events/logs sockets whose session
        ended, adopts the server's allowed origins (CSRF), protects the whole
        server unless disabled and owns access to the remote shell (``users``
        shell mode)."""
        options = getattr(server, "options", None)
        # The server's notifications, for the flow step users.notify
        self._notifications = getattr(getattr(server, "builder", None), "notifications", None)
        # Fail closed: guard-only installs no protection, so the CLI's routes
        # must not be served at all.
        if self.guard_only and getattr(options, "qd_routes", True) is not False:
            raise ValueError(GUARD_ONLY_NEEDS_NO_QD_ROUTES)
        if self.guard_only:
            self._guard_only_mounted = True
        manager = getattr(server, "event_socket_manager", None)
        if manager is not None and hasattr(manager, "send_to_user"):
            self.auth_service.user_event_sender = manager.send_to_user
        # user:*, group:*, token:* and session:* events go to the server's bus.
        bus = getattr(server, "event_bus", None)
        if self.auth_service.event_bus is None and bus is not None:
            self.auth_service.event_bus = bus
        # The server now requires authentication: scoped events never reach
        # sockets without a user (read on every event).
        if manager is not None and hasattr(manager, "set_authentication_required"):
            manager.set_authentication_required(lambda: True)
        if manager is not None and hasattr(manager, "set_login_required"):
            manager.set_login_required(lambda: self.protect_server and not self.guard_only)
        # The host application signs users in (read by the Qodalis Console).
        if self.auth_service.external_auth and hasattr(options, "external_authentication"):
            options.external_authentication = True
        # The server's live list (the ``cors`` config provider changes it at
        # runtime), else a copy of its options' list (older servers)
        live = getattr(server, "allowed_origins", None)
        origins = getattr(options, "allowed_origins", None)
        if self.auth_service.options.allowed_origins is None:
            if isinstance(live, list):
                self.auth_service.options.allowed_origins = live
            elif origins:
                self.auth_service.options.allowed_origins = list(origins)
        # A custom CLI API base path is protected like the default ones.
        base_path = getattr(options, "base_path", None)
        if isinstance(base_path, str) and base_path.strip("/"):
            base = _normalize_base(base_path)
            if base not in self._base_paths:
                self._base_paths.append(base)
        prefixes = getattr(server, "qd_route_prefixes", None)
        if isinstance(prefixes, list):
            self._server_qd_prefixes = prefixes
        public = getattr(server, "public_paths", None)
        if isinstance(public, list):
            self._server_public_paths = public
        public_qd = getattr(server, "public_qd_routes", None)
        if isinstance(public_qd, list):
            self._server_public_qd_routes = public_qd
        declared = getattr(server, "route_permissions", None)
        if isinstance(declared, list):
            self._server_route_permissions = declared
        tickets = getattr(server, "download_tickets", None)
        if tickets is not None and hasattr(tickets, "identity_of"):
            # A download ticket keeps who it was issued to and asks this plugin for the live caller on every use
            tickets.identity_of = self.auth_service.ticket_identity
            tickets.resolve_identity = self.auth_service.resolve_ticket_identity
            self._download_tickets = tickets
        self_service = getattr(server, "self_service_routes", None)
        if isinstance(self_service, list) and self_service is not self._server_self_service_routes:
            self._server_self_service_routes = self_service
            self.auth_service.server_access.sources.append(lambda: self_service)
        # Without protection the middleware still refuses host tokens on the
        # CLI's routes (they authenticate nothing else then).  A guard-only
        # plugin (on a server without CLI routes) has nothing to protect.
        if not self.guard_only:
            self.protect(server.app, enforce=self.protect_server)
        # Events/logs sockets are bound to their session: closed (4401
        # "session ended") on logout, revoke, disable/delete and expiry.
        # Those of adapter identities are re-checked through the adapter
        # (see startup()).
        # Plugin service ``server.access``: whether a caller (a ``QdCaller``) may use the server at all (the shell runner asks it)
        server.builder.plugin_services.set("server.access", lambda caller: self.auth_service.server_access.caller_has_access(list(caller.permissions or [])))
        for name, permission in (("event_socket_manager", None), ("log_socket_manager", LOGS_READ)):
            sockets = getattr(server, name, None)
            if sockets is not None and hasattr(sockets, "set_session_check"):
                sockets.set_session_check(self.auth_service.is_context_active)
                if hasattr(sockets, "set_revalidate"):
                    # What an events socket may receive follows its principal's permissions as they are now (contract 21.1)
                    sockets.set_revalidate(self.auth_service.revalidate_context, lambda ctx: self.auth_service.server_access.has_access(ctx))
                self.auth_service.add_change_listener(sockets.request_recheck)
                if hasattr(sockets, "close_ended_sessions") and not any(
                    s is sockets for s, _ in self._session_sockets
                ):
                    self._session_sockets.append((sockets, permission))
        shell_options = getattr(options, "shell", None)
        interval = getattr(shell_options, "session_check_interval", None)
        if isinstance(interval, (int, float)):
            self._session_check_interval = float(interval)
        # Remote shell: users mode (ticket + shell:execute, session-bound).
        set_shell_provider = getattr(server, "set_shell_access_provider", None)
        if callable(set_shell_provider):
            set_shell_provider(UsersShellAccess(self.auth_service))
        self._adopt_permission_catalog(server)
        # The host-token-only guards answer {"error": ...} on host routes.
        install_guard_error_handler(server.app)
        if not self.guard_only:
            self._mount_audit(server)

    def _adopt_permission_catalog(self, server: Any) -> None:
        """Use the server's permission catalog (``server.builder.permissions``,
        core 1.0.0b29 and later) and add the plugin's entries to it, once.  On
        an older core the plugin keeps its own catalog."""
        catalog = getattr(getattr(server, "builder", None), "permissions", None)
        if catalog is None or not all(callable(getattr(catalog, m, None)) for m in ("add", "all", "find")):
            return
        # Skipped only on a remount (all twelve entries are the plugin's own);
        # a host or plugin that registered any of them itself fails startup.
        if not all(_is_own_entry(catalog.find(e["name"]), e) for e in USERS_PERMISSION_ENTRIES):
            catalog.add(USERS_PERMISSION_ENTRIES, "cli")
        self.auth_service.permission_catalog = catalog

    def _mount_audit(self, server: Any) -> None:
        """Mount the audit plugin with the users plugin, so a host that only
        mounts the users plugin keeps its audit log.  When the host mounted an
        audit plugin of its own, this one joins it: one log, in the store set
        on either side (the default in-memory store otherwise).  Without server
        protection the users plugin still guards the audit API (``audit:read``
        / ``audit:clear``)."""
        audit = self.audit_plugin
        mount = getattr(server, "mount_plugin", None)
        if audit is None or not callable(mount):
            return
        if not self.protect_server and audit.authorize is None:
            audit.authorize = self.authorize_audit
        mount(audit)

    async def authorize_audit(self, request: Request, permission: str) -> Any:
        """The users plugin's guard of the audit API (a session or token with
        ``permission``), used when it does not protect the whole server."""
        ctx = await self.require_qd_auth(request)
        if not ctx.can(permission):
            raise UsersApiError(403, f"missing permission: {permission}")
        return ctx

    async def socket_access_state(self, ctx: Any, permission: str) -> Any:
        """See :meth:`AuthService.socket_access_state` (for plugins with their own long-lived sockets)."""
        return await self.auth_service.socket_access_state(ctx, permission)

    def add_change_listener(self, listener: Any) -> None:
        """Call ``listener()`` after sessions, users, groups or permissions change (must not block)."""
        self.auth_service.add_change_listener(listener)

    def remove_change_listener(self, listener: Any) -> None:
        self.auth_service.remove_change_listener(listener)

    @property
    def external_socket_check_interval(self) -> float:
        """Seconds between re-checks of events/logs sockets opened through the
        external auth adapter: the server's ``shell.session_check_interval``
        (default 30), capped at 60 like the shell re-check."""
        value = self._session_check_interval
        if not value or value <= 0:
            return DEFAULT_SESSION_CHECK_INTERVAL
        return min(value, MAX_SESSION_CHECK_INTERVAL)

    async def startup(self) -> None:
        """Seed and start the background tasks on the running loop: the
        session sweep and, with an external auth adapter, the re-check of
        the events/logs sockets opened through it.  Nothing in guard-only
        mode."""
        # Guard-only: the stores are the token-issuing service's to sweep.
        if self.guard_only:
            return
        await self.ensure_seeded()
        loop = asyncio.get_running_loop()
        if self._cleanup_task is None or self._cleanup_task.done():
            self._cleanup_task = loop.create_task(self._cleanup_loop())
        if self.auth_service.external_auth and (
            self._external_check_task is None or self._external_check_task.done()
        ):
            self._external_check_task = loop.create_task(self._external_socket_loop())

    async def shutdown(self) -> None:
        """Stop the background tasks."""
        tasks = [self._cleanup_task, self._external_check_task]
        self._cleanup_task = self._external_check_task = None
        for task in tasks:
            if task is None:
                continue
            task.cancel()
            try:
                await task
            except (asyncio.CancelledError, RuntimeError):
                pass

    def dispose(self) -> None:
        """Synchronous best-effort stop (prefer :meth:`shutdown`)."""
        tasks = [self._cleanup_task, self._external_check_task]
        self._cleanup_task = self._external_check_task = None
        for task in tasks:
            if task is not None:
                try:
                    task.cancel()
                except RuntimeError:
                    pass  # loop already closed

    async def recheck_external_sockets(self) -> None:
        """Run the external auth adapter again for every events/logs socket
        opened through it (on the snapshot of the request it accepted) and
        close with 4401 ``session ended`` those whose user is gone, another
        user, disabled, or no longer holds the socket's permission
        (``logs:read`` for logs), or when the adapter raises.  Sockets with a
        stored session or API token are left alone."""
        checks = []
        for sockets, permission in self._session_sockets:
            async def check(ctx: Any, permission: str | None = permission) -> bool:
                return await self.auth_service.is_external_socket_active(ctx, permission)

            checks.append(sockets.close_ended_sessions(check))
        if checks:
            await asyncio.gather(*checks)

    async def _external_socket_loop(self) -> None:
        # One check at a time: the next sleep starts after the previous check
        # finished, so a slow adapter never stacks checks.
        while True:
            await asyncio.sleep(self.external_socket_check_interval)
            try:
                await self.recheck_external_sockets()
            except Exception:
                logger.exception("External-auth socket check error")

    def sweep_links(self) -> None:
        """Drop expired link requests and stale rate-limit windows."""
        try:
            if self.link_service is not None:
                self.link_service.sweep()
            if self._link_limiter is not None:
                self._link_limiter.sweep()
        except Exception:
            logger.exception("Link request cleanup error")

    async def _cleanup_loop(self) -> None:
        interval = max(self.cleanup_interval_ms, 1) / 1000
        while True:
            await asyncio.sleep(interval)
            self.sweep_links()
            try:
                await self.auth_service.cleanup_sessions()
            except Exception:
                logger.exception("Session cleanup error")


class QdUsersBuilder:
    """Fluent builder for the users plugin."""

    def __init__(self) -> None:
        self._user_store: IUserStore | None = None
        self._session_store: ISessionStore | None = None
        self._credential_store: ICredentialStore | None = None
        self._audit_store: IAuditStore | None = None
        self._group_store: IGroupStore | None = None
        self._api_token_store: IApiTokenStore | None = None
        self._principal_cache_seconds: int | None = None
        self._allow_non_expiring_tokens = False
        self._allow_api_tokens = False
        self._read_only_users = False
        self._read_only_groups = False
        self._auth_adapter: ExternalAuthAdapter | None = None
        self._default_admin_password: str | None = None
        self._session_timeout_ms = DEFAULT_SESSION_TIMEOUT_MS
        self._max_session_lifetime_ms = DEFAULT_MAX_SESSION_LIFETIME_MS
        self._rate_limit_attempts = DEFAULT_RATE_LIMIT_ATTEMPTS
        self._rate_limit_window_ms = DEFAULT_RATE_LIMIT_WINDOW_MS
        self._trust_proxy = False
        self._allowed_origins: list[str] | None = None
        self._protect_server = True
        self._server_access_permission: str | None = None
        self._min_password_length = DEFAULT_MIN_PASSWORD_LENGTH
        self._max_login_attempts = DEFAULT_MAX_LOGIN_ATTEMPTS
        self._lockout_ms = DEFAULT_LOCKOUT_MS
        self._cleanup_interval_ms = DEFAULT_CLEANUP_INTERVAL_MS
        self._link_approval_url = DEFAULT_LINK_APPROVAL_URL
        self._guard_only = False
        self._console_dir: str | bool | None = None
        self._users_console_dir: str | bool | None = None
        self._config_store: Any = None

    def set_config_store(self, store: Any) -> QdUsersBuilder:
        """Keeps the ``users`` config provider's changes in ``store`` (its own
        store) instead of the server's default one; the host's store for the
        provider's id (``config stores={...}``,
        ``builder.set_config_store(store, id)``) still wins."""
        self._config_store = store
        return self

    def set_user_store(self, store: IUserStore) -> QdUsersBuilder:
        self._user_store = store
        return self

    def set_session_store(self, store: ISessionStore) -> QdUsersBuilder:
        self._session_store = store
        return self

    def set_credential_store(self, store: ICredentialStore) -> QdUsersBuilder:
        self._credential_store = store
        return self

    def set_audit_store(self, store: IAuditStore) -> QdUsersBuilder:
        """Keep the audit log in ``store``: the same as setting the store of
        the audit plugin (``QdAuditBuilder().set_store(store)``)."""
        self._audit_store = store
        return self

    def set_principal_cache_seconds(self, seconds: int) -> QdUsersBuilder:
        """Seconds a resolved principal (user, groups, permissions) is kept, 0 to 60 (default 10; 0 turns it off)."""
        self._principal_cache_seconds = seconds
        return self

    def set_group_store(self, store: IGroupStore) -> QdUsersBuilder:
        self._group_store = store
        return self

    def set_api_token_store(self, store: IApiTokenStore) -> QdUsersBuilder:
        """Replace the API token store (default in-memory)."""
        self._api_token_store = store
        return self

    def set_allow_non_expiring_tokens(self, allow: bool = True) -> QdUsersBuilder:
        """Allow API tokens that never expire (``expiresInDays: null``;
        default ``False``)."""
        self._allow_non_expiring_tokens = allow
        return self

    def set_allow_api_tokens(self, allow: bool = True) -> QdUsersBuilder:
        """With an external auth adapter (:meth:`set_auth_adapter`), also
        accept the plugin's API tokens: ``qd_pat_`` bearer tokens are checked
        before the adapter, and users signed in by the host create tokens
        (``POST /tokens``) and approve terminal links
        (``POST /link/code/{code}/approve``); both answer ``501`` without it.
        The token's user is read from the user store by id, so the store must
        find the adapter's users and report ``disabled``; keep the tokens in a
        persistent store (:meth:`set_api_token_store`).  Ignored without an
        adapter (tokens are always on).  Default ``False``."""
        self._allow_api_tokens = allow
        return self

    def set_read_only_users(self, read_only: bool = True) -> QdUsersBuilder:
        """The host application owns the users (e.g. a read-only
        ``IUserStore`` over its own accounts): creating, updating and deleting
        users, password changes and group membership changes answer ``501``
        without calling the stores, no ``root`` user is seeded, and the
        current session reports ``usersReadOnly: true``."""
        self._read_only_users = read_only
        return self

    def set_read_only_groups(self, read_only: bool = True) -> QdUsersBuilder:
        """The host application owns the groups: creating, updating and
        deleting groups answer ``501`` without calling the store, the built-in
        groups are not seeded, and the current session reports
        ``groupsReadOnly: true``."""
        self._read_only_groups = read_only
        return self

    def set_link_approval_url(self, url: str) -> QdUsersBuilder:
        """The page where users approve a terminal's link request
        (``server add`` in the web CLI): an http(s) URL or a root-relative
        path, ``{code}`` replaced by the code (otherwise ``?code=`` is
        appended).  Defaults to the Qodalis Console's ``/qd/admin/link``.
        Raises ``ValueError`` for anything else (e.g. ``//host``)."""
        self._link_approval_url = validate_link_approval_url(url)
        return self

    def set_auth_adapter(self, adapter: ExternalAuthAdapter | None) -> QdUsersBuilder:
        """Delegate authentication to the host app (see README).

        ``adapter(request)`` returns an :class:`ExternalAuthResult` or
        ``None``, either directly or as an awaitable: plain functions,
        ``async def`` functions and objects with a sync or async ``__call__``
        are all accepted.  ``None`` turns external auth off again."""
        if adapter is not None and not callable(adapter):
            raise TypeError("auth adapter must be callable (sync or async)")
        self._auth_adapter = adapter
        return self

    def set_default_admin_password(self, password: str | None) -> QdUsersBuilder:
        """Password of the seeded ``root`` user.  When not set, a random
        password is generated, logged once, and must be changed at first
        login."""
        self._default_admin_password = password
        return self

    def set_max_session_lifetime(self, lifetime_ms: int) -> QdUsersBuilder:
        """Absolute session lifetime (default 12 hours)."""
        self._max_session_lifetime_ms = lifetime_ms
        return self

    def set_rate_limit(self, attempts: int, window_ms: int = DEFAULT_RATE_LIMIT_WINDOW_MS) -> QdUsersBuilder:
        """Per-IP limit for login / verify-password / self password change
        (default 20 per minute)."""
        self._rate_limit_attempts = attempts
        self._rate_limit_window_ms = window_ms
        return self

    def set_trust_proxy(self, trust: bool | int = True) -> QdUsersBuilder:
        """Take the client IP from ``X-Forwarded-For`` behind trusted proxies.

        ``False``/``0`` uses the socket peer (header ignored), ``True`` = 1
        trusted hop, an int ``n`` = ``n`` hops: the client is the entry at
        ``len - n`` (the rightmost for one proxy), the leftmost if there are
        fewer than ``n`` entries.  Only enable behind a reverse proxy.
        """
        self._trust_proxy = trust
        return self

    def set_allowed_origins(self, origins: list[str] | None) -> QdUsersBuilder:
        """Origins accepted for bearer-less state-changing requests (CSRF,
        adapter mode).  Defaults to the server's ``allowed_origins``."""
        self._allowed_origins = list(origins) if origins is not None else None
        return self

    def set_protect_server(self, protect: bool) -> QdUsersBuilder:
        """Protect every CLI server route and socket (default ``True``)."""
        self._protect_server = protect
        return self

    def set_server_access_permission(self, permission: str | None) -> QdUsersBuilder:
        """A permission to use the server at all (default none).  A signed-in caller without it (through their groups;
        ``*`` holds everything) is refused on every route and socket the plugin protects with 403 ``{"error":
        "forbidden: this account cannot use this server", "code": "server_access"}``, except the self-service routes
        (own account, sign-out, own password, own API tokens, the identity plugin's link routes and those registered
        with ``add_self_service_route``).  Also the ``serverAccessPermission`` setting of the ``users`` config
        provider (changeable at run time).  Needs server protection."""
        self._server_access_permission = permission.strip() if isinstance(permission, str) and permission.strip() else None
        return self

    def set_console_dir(self, directory: str | bool) -> QdUsersBuilder:
        """Where the Console's API tokens page is (``@qodalis/console-module-tokens``'s build); by default the
        copy in this package (``console/``, ``scripts/copy_console.py``). ``False`` leaves the page out."""
        self._console_dir = directory
        return self

    def set_users_console_dir(self, directory: str | bool) -> QdUsersBuilder:
        """Where the Console's Users and Account pages are (``@qodalis/console-module-users``'s build, served at
        ``/qd/modules/users`` and ``/qd/modules/account``); by default the copy in this package
        (``console_users``, ``scripts/copy_console.py``). ``False`` leaves both pages out."""
        self._users_console_dir = directory
        return self

    def set_guard_only(self, on: bool = True) -> QdUsersBuilder:
        """Guard-only mode, for a service that only validates tokens (e.g. a
        public API next to the service that runs the CLI): no users routes
        (sign-in, users, groups, sessions, tokens, permissions, link, audit),
        no seeding (no ``root``, no built-in groups) and no server
        protection (``host`` tokens are still refused on CLI routes).  The
        guards (``require_auth``, ``require_permission``,
        ``require_host_token``, the public-api guard) authenticate
        ``qd_pat_`` tokens against the stores set here, shared with the
        service that creates them.  Create and revoke tokens from one service
        only: the name and 20-token checks run in the creating process.

        Mount it on a server without CLI routes
        (``QdServerOptions(qd_routes=False)``): on any other server
        ``mount_plugin`` raises ``ValueError("guard-only needs
        qd_routes=False")``, so the CLI routes are never left open."""
        self._guard_only = on
        return self

    def set_session_timeout(self, timeout_ms: int) -> QdUsersBuilder:
        """Idle session timeout in milliseconds (default 30 minutes)."""
        self._session_timeout_ms = timeout_ms
        return self

    def set_min_password_length(self, length: int) -> QdUsersBuilder:
        self._min_password_length = length
        return self

    def set_max_login_attempts(self, attempts: int) -> QdUsersBuilder:
        self._max_login_attempts = attempts
        return self

    def set_lockout(self, lockout_ms: int) -> QdUsersBuilder:
        """Lockout duration after too many failed logins (default 5 minutes)."""
        self._lockout_ms = lockout_ms
        return self

    def set_cleanup_interval(self, interval_ms: int) -> QdUsersBuilder:
        """Interval of the background expired-session sweep (default 5 min)."""
        self._cleanup_interval_ms = interval_ms
        return self

    def build(
        self,
        broadcast_fn: BroadcastFn | None = None,
        event_bus: IQdEventBus | None = None,
    ) -> QdUsersPlugin:
        """Build the plugin.  ``user:*``, ``group:*``, ``token:*`` and
        ``session:*`` events go to ``event_bus`` (default: the server's, set
        when mounted).  ``broadcast_fn`` receives JSON-encoded events (e.g.
        ``session-kicked``, and the others without a bus); it may be sync or
        async."""
        audit_builder = QdAuditBuilder()
        if self._audit_store is not None:
            audit_builder.set_store(self._audit_store)
        audit_plugin = audit_builder.build()
        # The stores tell the principal cache about every change made through them (stores/invalidating.py)
        holder: list = []

        def drop() -> Any:
            return (lambda target: holder[0].invalidate_principals(**target)) if holder else None

        user_store = invalidating_user_store(self._user_store or InMemoryUserStore(), drop)
        session_store = invalidating_session_store(self._session_store or InMemorySessionStore(), drop)
        group_store = invalidating_group_store(self._group_store or InMemoryGroupStore(), drop)
        api_token_store = invalidating_api_token_store(self._api_token_store or InMemoryApiTokenStore(), drop)
        auth_service = AuthService(
            user_store,
            session_store,
            self._credential_store or InMemoryCredentialStore(),
            audit_plugin.store,
            group_store,
            options=AuthServiceOptions(
                session_timeout_ms=self._session_timeout_ms,
                max_session_lifetime_ms=self._max_session_lifetime_ms,
                min_password_length=self._min_password_length,
                max_login_attempts=self._max_login_attempts,
                lockout_ms=self._lockout_ms,
                rate_limit_attempts=self._rate_limit_attempts,
                rate_limit_window_ms=self._rate_limit_window_ms,
                trust_proxy=self._trust_proxy,
                allowed_origins=self._allowed_origins,
                allow_non_expiring_tokens=self._allow_non_expiring_tokens,
                api_tokens_with_external_auth=self._allow_api_tokens,
                server_access_permission=self._server_access_permission,
                read_only_users=self._read_only_users,
                read_only_groups=self._read_only_groups,
            ),
            broadcast_fn=broadcast_fn,
            auth_adapter=self._auth_adapter,
            api_token_store=api_token_store,
        )
        holder.append(auth_service)
        if self._principal_cache_seconds is not None:
            auth_service.principal_cache_seconds = self._principal_cache_seconds
        auth_service.event_bus = event_bus
        # Only a protected server applies the server access rule
        auth_service.server_access.enforced = self._protect_server and not self._guard_only
        auth_service.audit_recorded = audit_plugin.publish_recorded
        users_service = UsersService(auth_service)

        router = APIRouter()
        plugin = QdUsersPlugin(
            prefix=PREFIX,
            router=router,
            auth_service=auth_service,
            users_service=users_service,
            user_store=auth_service.user_store,
            session_store=auth_service.session_store,
            credential_store=auth_service.credential_store,
            group_store=auth_service.group_store,
            audit_store=auth_service.audit_store,
            api_token_store=auth_service.api_token_store,
            default_admin_password=self._default_admin_password,
            cleanup_interval_ms=self._cleanup_interval_ms,
            protect_server=self._protect_server and not self._guard_only,
            audit_plugin=audit_plugin,
            api_tokens=ApiTokenManager(auth_service),
            guard_only=self._guard_only,
            choices=create_users_choices(auth_service.user_store, auth_service.group_store, auth_service.api_token_store),
            config_providers=[create_users_config_provider(auth_service, UsersConfigFacts(
                protect_server=self._protect_server and not self._guard_only,
                sign_in="guard-only" if self._guard_only else "external" if self._auth_adapter is not None else "users",
                allow_non_expiring_tokens=self._allow_non_expiring_tokens,
                api_tokens_with_external_auth=self._allow_api_tokens,
                users_read_only=self._read_only_users,
                groups_read_only=self._read_only_groups,
            )).set_store(self._config_store)],
        )
        if not self._guard_only:
            package_dir = os.path.dirname(os.path.abspath(__file__))
            pages = []
            if self._users_console_dir is not False:
                users_dir = self._users_console_dir if isinstance(self._users_console_dir, str) \
                    else os.path.join(package_dir, "console_users")
                users_page = module_page_of(package_dir, users_dir, f"{CONSOLE_MODULES_PREFIX}/users", USERS_CONSOLE_PAGE)
                if users_page:
                    # The same build, at the Account page's own prefix
                    account_page = console_module_page(users_dir, f"{CONSOLE_MODULES_PREFIX}/account", ACCOUNT_CONSOLE_PAGE)
                    pages += [users_page, account_page]
            tokens_page = module_page_of(
                package_dir, self._console_dir, f"{CONSOLE_MODULES_PREFIX}/tokens", TOKENS_CONSOLE_PAGE,
            )
            plugin.console_pages = pages + ([tokens_page] if tokens_page else [])

        # The users plugin records its events in the audit plugin's store,
        # also after it joined the host's audit plugin (another store).
        def follow_audit_store(store: IAuditStore) -> None:
            auth_service.audit_store = store
            plugin.audit_store = store

        audit_plugin.on_store_changed(follow_audit_store)

        # Requests made before startup() (e.g. apps without a lifespan) still
        # see the seeded built-ins.
        get_auth, require_permission, get_auth_pending, get_qd_auth = create_auth_dependencies(
            auth_service, ensure_ready=plugin.ensure_seeded,
        )
        # Host routes (require_auth / require_permission) accept host tokens;
        # the plugin's own routes refuse them.
        plugin.require_auth = get_auth
        plugin.require_permission = require_permission
        plugin.require_qd_auth = get_qd_auth
        plugin.authenticate = get_auth.authenticate

        def require_host_token(permission: str | None = None) -> Any:
            return host_token_dependency(get_auth.authenticate, permission)

        plugin.require_host_token = require_host_token
        if self._guard_only:
            return plugin
        get_qd_auth_pending = server_access_checked(qd_only(get_auth_pending), auth_service)

        def require_qd_permission(permission: str) -> Any:
            return permission_dependency(get_qd_auth, permission)

        router.include_router(create_sessions_router(
            auth_service, get_qd_auth, require_qd_permission,
            ensure_ready=plugin.ensure_seeded, get_auth_pending=get_qd_auth_pending,
        ))
        router.include_router(create_users_router(
            auth_service, users_service, get_qd_auth, require_qd_permission,
            get_auth_pending=get_qd_auth_pending,
        ))
        router.include_router(create_groups_router(
            auth_service, users_service, get_qd_auth, require_qd_permission,
        ))
        router.include_router(create_tokens_router(auth_service, get_qd_auth))
        router.include_router(create_permissions_router(auth_service, get_qd_auth))
        plugin.link_service = LinkService(auth_service, self._link_approval_url)
        plugin._link_limiter = LinkRateLimiter()
        router.include_router(create_link_router(
            auth_service, plugin.link_service, get_qd_auth, plugin._link_limiter,
        ))
        return plugin

