"""The sign-in flow: attempts, callbacks, accounts, links (contract sections 4 and 12)."""

from __future__ import annotations

import inspect
import logging
import re
import time
import uuid
from collections import deque
from dataclasses import dataclass
from typing import Any, Callable, Optional, Union

from qodalis_cli_server_abstractions import register_plugin_health
from qodalis_cli_users import AuthContext, SessionMetadata, User, UsersApiError
from qodalis_cli_users._http import trusted_hops
from qodalis_cli_users.permissions import ADMIN_GROUP
from qodalis_cli_users.validation import EMAIL_MAX, EMAIL_RE

from .cookie import (
    COOKIE_MAX_AGE_SECONDS,
    COOKIE_NAME,
    COOKIE_PATH,
    INTENT_AAD,
    LINK_AAD,
    AttemptCookie,
    clear_cookie_header,
    derive_cookie_key,
    open_cookie,
    open_sealed,
    pkce_challenge,
    random_token,
    read_cookie,
    safe_equal,
    seal,
    seal_cookie,
    set_cookie_header,
)
from .model import (
    IDENTITY_ERROR_CODES,
    KNOWN_ICONS,
    PROVIDER_ID_PATTERN,
    AuthorizeContext,
    ICliIdentityProvider,
    ICliIdentityStore,
    IdentityLink,
    IdentityLinkConflictError,
    IdentityProfile,
    IdentityProviderError,
    IdentitySignUpHook,
    ProfileContext,
)
from .return_to import DEFAULT_RETURN_TO, normalize_origins, validate_return_to, with_query, with_token
from .settings import IdentitySettings

IDENTITY_PREFIX = COOKIE_PATH
#: Lifetime of a link intent.
INTENT_TTL_SECONDS = 120
#: ``/start`` and ``/callback``: attempts per client address per minute.
FLOW_RATE_LIMIT = 30
#: ``/link-intents``: per user per minute.
INTENT_RATE_LIMIT = 10
_MAX_TRACKED = 10_000

_LOGGER = logging.getLogger("qcli.plugin.identity")


def now_ms() -> int:
    return int(time.time() * 1000)


def err(status: int, code: str, message: str) -> UsersApiError:
    return UsersApiError(status, message, code)


class RateLimiter:
    """A sliding window per key."""

    def __init__(self, limit: int, window_ms: int) -> None:
        self.limit = limit
        self.window_ms = window_ms
        self._hits: dict[str, deque[int]] = {}

    def try_acquire(self, key: str) -> bool:
        now = now_ms()
        window = self._hits.setdefault(key, deque())
        while window and window[0] <= now - self.window_ms:
            window.popleft()
        if len(window) >= self.limit:
            return False
        window.append(now)
        while len(self._hits) > _MAX_TRACKED:
            self._hits.pop(next(iter(self._hits)))
        return True


    def sweep(self) -> None:
        now = now_ms()
        for key, window in list(self._hits.items()):
            while window and window[0] <= now - self.window_ms:
                window.popleft()
            if not window:
                del self._hits[key]


@dataclass
class StartResult:
    location: str
    set_cookie: str


@dataclass
class CallbackResult:
    location: str
    clear_cookie: str


def base_name(value: str) -> str:
    """A user name from a handle: lower-case, characters outside ``[a-z0-9._-]`` become ``-``, leading characters that are not a
    letter or digit are dropped, at most 60 characters; ``user`` when nothing is left."""
    name = re.sub(r"[^a-z0-9._-]", "-", value.lower())
    name = re.sub(r"^[^a-z0-9]+", "", name)[:60]
    return name or "user"


def placeholder_email(name: str, provider_id: str) -> str:
    """``<name>@<provider id>.users.invalid``: the address of an account whose provider gave no usable verified email."""
    return f"{name}@{provider_id}.users.invalid"


def pick_user_name(source: dict[str, Optional[str]], taken: Any, provider_id: str) -> Optional[str]:
    """The name of a new user: the base from the hook's name, else the login, else the email's local part, else ``user`` (see
    :func:`base_name`); ``-2``, ``-3``, ... until neither the name nor its placeholder address is in ``taken`` (the lower-case names and
    emails of the existing users).  ``None`` after 50 tries."""
    email = source.get("email")
    base = base_name((source.get("name") or "").strip() or (source.get("login") or "").strip() or (email.split("@")[0] if email else "") or "user")
    for n in range(1, 51):
        name = base if n == 1 else f"{base[:64 - len(str(n)) - 1]}-{n}"
        if name.lower() not in taken and placeholder_email(name, provider_id).lower() not in taken:
            return name
    return None


def _first_values(request: Any) -> dict[str, str]:
    """The first value of each query key."""
    out: dict[str, str] = {}
    for key in request.query_params.keys():
        values = request.query_params.getlist(key)
        if values:
            out[key] = values[0]
    return out


def _single(request: Any, name: str) -> Any:
    """The query value of ``name``: ``None`` when absent, the string when there is one, a list when it is repeated."""
    values = request.query_params.getlist(name)
    if not values:
        return None
    return values[0] if len(values) == 1 else values


def _normalize_profile(raw: IdentityProfile) -> IdentityProfile:
    """The profile as the flow stores it: trimmed, the email lower-cased, an avatar only over https; raises without a subject."""
    subject = raw.subject.strip() if isinstance(getattr(raw, "subject", None), str) else ""
    if not subject or len(subject) > 255:
        raise ValueError("the provider returned no usable subject")

    def text(v: Any, limit: int = 255) -> Optional[str]:
        return v.strip()[:limit] if isinstance(v, str) and v.strip() else None

    email = text(raw.email, 254)
    avatar = text(raw.avatar_url, 1024)
    return IdentityProfile(
        subject=subject,
        login=text(raw.login),
        email=email.lower() if email else None,
        name=text(raw.name),
        avatar_url=avatar if avatar and avatar.lower().startswith("https://") else None,
    )


class IdentityService:
    """Attempts, callbacks, accounts and links, on top of the users plugin."""

    def __init__(
        self,
        users: Any,
        *,
        store: ICliIdentityStore,
        settings: Callable[[], IdentitySettings],
        public_url: Optional[str] = None,
        secret: Union[str, bytes, None] = None,
        allowed_return_origins: Optional[list[str]] = None,
        on_sign_up: Optional[IdentitySignUpHook] = None,
        logger: Any = None,
    ) -> None:
        self.users = users
        self.auth = users.auth_service
        self.store = store
        self._settings = settings
        self._providers: list[ICliIdentityProvider] = []
        #: The health list (contract 37): one entry per sign-in provider, ``identity:<provider id>``.
        self._health_services: Any = None
        self._health_handles: dict[str, Any] = {}
        self._last_sweep = now_ms()
        import os

        self._key = derive_cookie_key(secret if secret is not None else os.urandom(32))
        self._allowed_origins = normalize_origins(allowed_return_origins)
        self._flow_limiter = RateLimiter(FLOW_RATE_LIMIT, 60_000)
        self._intent_limiter = RateLimiter(INTENT_RATE_LIMIT, 60_000)
        self._confirm_limiter = RateLimiter(INTENT_RATE_LIMIT, 60_000)
        self._public_url: Optional[str] = None
        if public_url is not None:
            if not re.match(r"^https?://[^/\s]+", public_url, re.IGNORECASE):
                raise ValueError("[identity] publicUrl must be an http(s) URL")
            self._public_url = public_url.rstrip("/")
        self._trust_proxy = self.auth.options.trust_proxy
        self.sign_up_hook = on_sign_up
        self.logger = logger or _LOGGER

    # ------------------------------------------------------------ providers

    def add_provider(self, provider: ICliIdentityProvider) -> None:
        pid = getattr(provider, "id", None)
        if not isinstance(pid, str) or not PROVIDER_ID_PATTERN.match(pid):
            raise ValueError(f"[identity] invalid provider id: {pid} (use {PROVIDER_ID_PATTERN.pattern})")
        title = getattr(provider, "title", None)
        if not isinstance(title, str) or not title.strip():
            raise ValueError(f"[identity] provider {pid} needs a title")
        if any(p.id == pid for p in self._providers):
            raise ValueError(f"[identity] provider already registered: {pid}")
        self._providers.append(provider)
        self._list_health(provider)

    def set_health_services(self, services: Any) -> None:
        """Gets the server's plugin services: every provider is listed in the health list, ``unknown`` until its first profile read."""
        self._health_services = services
        for provider in self._providers:
            self._list_health(provider)

    def _list_health(self, provider: ICliIdentityProvider) -> None:
        if self._health_services is None or provider.id in self._health_handles:
            return
        self._health_handles[provider.id] = register_plugin_health(
            self._health_services, f"identity:{provider.id}", f"Sign-in: {provider.title}", f"{provider.title} sign-in",
        )

    def clear_health(self) -> None:
        """Takes the entries out of the health list (the plugin stops)."""
        for handle in self._health_handles.values():
            handle.unregister()
        self._health_handles.clear()

    def registered(self) -> list[ICliIdentityProvider]:
        """Every registered provider, in registration order."""
        return list(self._providers)

    @staticmethod
    def is_usable(provider: ICliIdentityProvider) -> bool:
        """Configured and enabled."""
        return bool(provider.configured()) and bool(provider.enabled())

    def usable(self, provider_id: Any) -> Optional[ICliIdentityProvider]:
        if not isinstance(provider_id, str):
            return None
        return next((p for p in self._providers if p.id == provider_id and self.is_usable(p)), None)

    @staticmethod
    def view(provider: ICliIdentityProvider) -> dict[str, str]:
        icon = provider.icon if provider.icon in KNOWN_ICONS else "key"
        return {"id": provider.id, "title": provider.title, "icon": icon}

    def usable_views(self) -> list[dict[str, str]]:
        return [self.view(p) for p in self._providers if self.is_usable(p)]

    def public_info(self) -> dict[str, Any]:
        """``GET /providers``."""
        settings = self._settings()
        return {
            "providers": self.usable_views(),
            "signUp": settings.sign_up and not self.auth.options.read_only_users,
            "password": settings.password_sign_in,
        }

    # -------------------------------------------------------------- intents

    def create_intent(self, user_id: str, provider_id: str) -> dict[str, Any]:
        """A sealed link intent for ``user_id`` and the provider (valid 120 seconds; nothing is kept): the bearer may start a link flow
        for that user, which the signed-in user still has to confirm (:meth:`confirm_link`).  429 over 10 a minute per user."""
        self._maybe_sweep()
        if not self._intent_limiter.try_acquire(user_id):
            raise err(429, "rate_limited", "too many requests, try again later")
        return {"intent": seal(self._key, INTENT_AAD, {"userId": user_id, "provider": provider_id, "exp": now_ms() + INTENT_TTL_SECONDS * 1000}),
                "expiresIn": INTENT_TTL_SECONDS}

    def _read_intent(self, intent: Any, provider_id: str) -> Optional[str]:
        """The user id of an intent that opens, is not expired and is for this provider."""
        p = open_sealed(self._key, INTENT_AAD, intent) if isinstance(intent, str) else None
        exp = p.get("exp") if p else None
        if p and isinstance(p.get("userId"), str) and p["userId"] and p.get("provider") == provider_id and isinstance(exp, (int, float)) \
                and not isinstance(exp, bool) and exp > now_ms():
            return p["userId"]
        return None

    def _maybe_sweep(self) -> None:
        """Drops idle rate-limit entries, at most once a minute (no background task)."""
        now = now_ms()
        if now - self._last_sweep >= 60_000:
            self._last_sweep = now
            self.sweep()

    def sweep(self) -> None:
        self._flow_limiter.sweep()
        self._intent_limiter.sweep()
        self._confirm_limiter.sweep()

    # ---------------------------------------------------------------- start

    def _request_origin(self, request: Any) -> Optional[str]:
        """The request's origin without a default port (``https://host``, not ``https://host:443``)."""
        hops = trusted_hops(self._trust_proxy)

        def forwarded(headers: Any, name: str) -> Optional[str]:
            # The same hop rule as the client address: the entry `hops` from the right (the proxies wrote only those)
            if hops == 0:
                return None
            entries = [e.strip() for v in headers.getlist(name) for e in v.split(",")]
            return (entries[max(len(entries) - hops, 0)] or None) if entries else None

        try:
            headers = request.headers
            scheme = (forwarded(headers, "x-forwarded-proto") or request.url.scheme or "http").strip().lower()
            host = (forwarded(headers, "x-forwarded-host") or headers.get("host") or request.url.netloc or "").split(",")[0].strip()
        except Exception:  # noqa: BLE001
            return None
        if not host or scheme not in ("http", "https"):
            return None
        if (scheme == "https" and host.endswith(":443")) or (scheme == "http" and host.endswith(":80")):
            host = host.rsplit(":", 1)[0]
        return f"{scheme}://{host.lower()}"

    def _origin(self, request: Any) -> str:
        origin = self._public_url or self._request_origin(request)
        if not origin:
            raise err(400, "invalid_host", "the server address cannot be determined: set publicUrl")
        return origin

    def _is_secure(self, request: Any) -> bool:
        return (self._request_origin(request) or "").startswith("https:") or bool(self._public_url and self._public_url.startswith("https:"))

    def _redirect_uri(self, request: Any, provider: str) -> str:
        return f"{self._origin(request)}{IDENTITY_PREFIX}/{provider}/callback"

    def client_address(self, request: Any) -> str:
        return self.auth.client_ip(request)

    async def start(self, request: Any, provider_id: str) -> StartResult:
        """``GET /{provider}/start``: the provider's authorize URL and the cookie of the attempt."""
        self._maybe_sweep()
        if not self._flow_limiter.try_acquire(self.client_address(request)):
            raise err(429, "rate_limited", "too many requests, try again later")
        provider = self.usable(provider_id)
        if provider is None:
            raise err(404, "unknown_provider", "unknown provider")
        mode_in = _single(request, "mode")
        if mode_in is not None and mode_in not in ("signin", "link"):
            raise err(400, "invalid_mode", "mode must be signin or link")
        mode = "link" if mode_in == "link" else "signin"
        return_in = _single(request, "returnTo")
        return_to = DEFAULT_RETURN_TO if return_in is None else validate_return_to(return_in, self._allowed_origins)
        if not return_to:
            raise err(400, "invalid_return", "returnTo must be a path of this server or an allowed address")
        user_id: Optional[str] = None
        if mode == "link":
            user_id = self._read_intent(_single(request, "intent"), provider_id)
            if not user_id:
                raise err(400, "invalid_intent", "the link intent is missing, expired or already used")
        state = random_token()
        verifier = random_token()
        redirect_uri = self._redirect_uri(request, provider_id)
        try:
            location = provider.authorize_url(AuthorizeContext(redirect_uri, state, pkce_challenge(verifier)))
            if inspect.isawaitable(location):
                location = await location
        except Exception as exc:  # noqa: BLE001
            self.logger.error("[identity] %s: building the authorize URL failed: %s", provider_id, exc)
            raise err(502, "provider_error", "the provider could not be reached") from None
        attempt = AttemptCookie(state=state, verifier=verifier, provider=provider_id, return_to=return_to, mode=mode,
                                exp=now_ms() + COOKIE_MAX_AGE_SECONDS * 1000, user_id=user_id)
        return StartResult(location, set_cookie_header(seal_cookie(self._key, attempt), self._is_secure(request)))

    # ------------------------------------------------------------- callback

    def _read_attempt(self, request: Any) -> Optional[AttemptCookie]:
        attempt = open_cookie(self._key, read_cookie(request.headers.get("cookie"), COOKIE_NAME))
        return attempt if attempt is not None and attempt.exp > now_ms() else None

    async def callback(self, request: Any, provider_id: str) -> CallbackResult:
        """``GET /{provider}/callback``: always a redirect and always clears the cookie."""
        clear = clear_cookie_header(self._is_secure(request))
        attempt = self._read_attempt(request)
        return_to = (attempt and validate_return_to(attempt.return_to, self._allowed_origins)) or DEFAULT_RETURN_TO
        provider_param = provider_id if PROVIDER_ID_PATTERN.match(provider_id) else None

        async def failed(code: str, user: Optional[User] = None, profile: Optional[IdentityProfile] = None) -> CallbackResult:
            await self._audit(
                "identity.failed", request, provider_id, user,
                {"code": code, **({"login": profile.login} if profile and profile.login else {})},
                (user.name if user else None) or (profile.login if profile else None) or "", code,
            )
            return CallbackResult(with_query(return_to, {"identityError": code, **({"provider": provider_param} if provider_param else {})}), clear)

        try:
            if not self._flow_limiter.try_acquire(self.client_address(request)):
                return await failed("rate_limited")
            provider = self.usable(provider_id)
            query = _first_values(request)
            if attempt is None or provider is None or attempt.provider != provider_id or not safe_equal(attempt.state, query.get("state", "")):
                return await failed("invalid_state")
            if query.get("error"):
                return await failed("access_denied" if query["error"] == "access_denied" else "provider_error")
            try:
                raw = await provider.profile(ProfileContext(self._redirect_uri(request, provider_id), query, attempt.verifier))
                profile = _normalize_profile(raw)
                self._health_report(provider_id, None)
            except IdentityProviderError as exc:
                # A refusal about the person (a code they cannot use) says the provider answered; anything else is the provider failing
                self._health_report(provider_id, exc if exc.code == "provider_error" or exc.code not in IDENTITY_ERROR_CODES else None)
                if exc.code in IDENTITY_ERROR_CODES:
                    return await failed(exc.code)
                self.logger.error("[identity] %s: the profile could not be read: %s", provider_id, exc)
                return await failed("provider_error")
            except Exception as exc:  # noqa: BLE001
                self._health_report(provider_id, exc)
                self.logger.error("[identity] %s: the profile could not be read: %s", provider_id, exc)
                return await failed("provider_error")
            if attempt.mode == "link":
                return await self._finish_link(request, provider, profile, attempt, return_to, clear, failed)
            return await self._finish_sign_in(request, provider, profile, return_to, clear, failed)
        except Exception as exc:  # noqa: BLE001
            self.logger.error("[identity] %s: the callback failed: %s", provider_id, exc, exc_info=True)
            try:
                return await failed("provider_error")
            except Exception:  # noqa: BLE001
                return CallbackResult(with_query(return_to, {"identityError": "provider_error"}), clear)

    def _health_report(self, provider_id: str, error: Optional[BaseException]) -> None:
        handle = self._health_handles.get(provider_id)
        if handle is None:
            return
        if error is None:
            handle.ok()
        else:
            handle.failing(str(error) or type(error).__name__)

    async def get_user_by_id(self, user_id: str) -> Optional[User]:
        user = await self.users.user_store.get_user(user_id)
        return user if user is not None and user.id == user_id else None

    async def _finish_link(self, request: Any, provider: ICliIdentityProvider, profile: IdentityProfile, attempt: AttemptCookie,
                           return_to: str, clear: str, failed: Callable[..., Any]) -> CallbackResult:
        """Link mode: every check, no write.  The callback only proves which provider account the browser holds; the signed-in Console
        confirms the link (:meth:`confirm_link`) with the sealed code of this redirect (a forged callback cannot link an account)."""
        user = await self.get_user_by_id(attempt.user_id) if attempt.user_id else None
        if user is None:
            return await failed("invalid_state", None, profile)
        if user.disabled:
            return await failed("account_disabled", user, profile)
        conflict = await self._link_conflict(user.id, provider.id, profile.subject)
        if conflict:
            return await failed(conflict, user, profile)
        code = seal(self._key, LINK_AAD, {
            "userId": user.id, "provider": provider.id, "subject": profile.subject,
            **({"login": profile.login} if profile.login else {}), **({"email": profile.email} if profile.email else {}),
            "exp": now_ms() + INTENT_TTL_SECONDS * 1000,
        })
        return CallbackResult(with_query(return_to, {"identity": "confirm", "provider": provider.id, "code": code}), clear)

    async def _link_conflict(self, user_id: str, provider: str, subject: str) -> Optional[str]:
        """``already_linked`` (the account belongs to another user) or ``provider_already_linked`` (the user has another there), else ``None``."""
        existing = await self.store.find(provider, subject)
        if existing is not None and existing.user_id != user_id:
            if await self.get_user_by_id(existing.user_id) is None:
                # The owner no longer exists: their links go and never block
                await self.store.remove_all_for_user(existing.user_id)
            else:
                return "already_linked"
        own = next((l for l in await self.store.list_for_user(user_id) if l.provider == provider), None)
        return "provider_already_linked" if own is not None and own.subject != subject else None

    async def confirm_link(self, user_id: str, user_name: str, code: Any, ip: Optional[str] = None) -> dict[str, Any]:
        """``POST /links/confirm``: adds the link a callback proved.  400 ``invalid_code`` when the code does not open or is expired, 403 when
        it was started by another account, 409 ``already_linked`` / ``provider_already_linked``; the same account again refreshes the link.
        10 a minute per user."""
        self._maybe_sweep()
        if not self._confirm_limiter.try_acquire(user_id):
            raise err(429, "rate_limited", "too many requests, try again later")
        p = open_sealed(self._key, LINK_AAD, code) if isinstance(code, str) else None
        exp = p.get("exp") if p else None
        if not (p and isinstance(p.get("userId"), str) and isinstance(p.get("provider"), str) and isinstance(p.get("subject"), str)
                and isinstance(exp, (int, float)) and not isinstance(exp, bool) and exp > now_ms()):
            raise err(400, "invalid_code", "the link confirmation is missing, expired or invalid")
        if p["userId"] != user_id:
            raise err(403, "forbidden", "this link was started by another account")
        provider, subject = p["provider"], p["subject"]

        def text(v: Any) -> Optional[str]:
            return v if isinstance(v, str) and v else None

        found = next((x for x in self._providers if x.id == provider), None)
        title = found.title if found else provider
        conflict = await self._link_conflict(user_id, provider, subject)
        if conflict == "already_linked":
            raise err(409, conflict, f"this {title} account is already linked to another user")
        if conflict == "provider_already_linked":
            raise err(409, conflict, f"this account already has a {title} account linked: unlink it first")
        own = next((l for l in await self.store.list_for_user(user_id) if l.provider == provider), None)
        try:
            if own is not None:
                await self.store.touch(own.id, text(p.get("login")), text(p.get("email")), now_ms())
            else:
                await self._add_link(user_id, provider, IdentityProfile(subject=subject, login=text(p.get("login")), email=text(p.get("email"))))
        except IdentityLinkConflictError:
            raise err(409, "already_linked", f"this {title} account is already linked to another user") from None
        await self.auth.audit("identity.link", user_name, user_id=user_id, properties={"provider": provider, **({"login": text(p.get("login"))} if text(p.get("login")) else {})},
                              metadata={"remoteAddress": ip})
        return next(l for l in (await self.links_view(user_id))["links"] if l["provider"] == provider)

    async def _finish_sign_in(self, request: Any, provider: ICliIdentityProvider, profile: IdentityProfile, return_to: str, clear: str,
                              failed: Callable[..., Any]) -> CallbackResult:
        settings = self._settings()
        user: Optional[User] = None
        link = await self.store.find(provider.id, profile.subject)
        if link is not None:
            user = await self.get_user_by_id(link.user_id)
            if user is None:
                # The user was deleted and the store did not cascade
                await self.store.remove_all_for_user(link.user_id)
                link = None
        if user is None and settings.link_by_email and profile.email:
            same = [u for u in await self.users.user_store.get_users() if u.email.lower() == profile.email]
            if len(same) == 1:
                user = same[0]
                if not user.disabled and not any(l.provider == provider.id for l in await self.store.list_for_user(user.id)):
                    try:
                        link = await self._add_link(user.id, provider.id, profile)
                    except IdentityLinkConflictError:
                        pass
                elif not user.disabled:
                    # The account has another account of this provider linked: not this person's
                    return await failed("provider_already_linked", user, profile)
        if user is None:
            created = await self._sign_up(provider, profile, settings)
            if isinstance(created, str):
                return await failed(created, None, profile)
            user = created
            link = await self.store.find(provider.id, profile.subject)
            await self._audit("identity.signUp", request, provider.id, user, {"login": profile.login} if profile.login else {})
        if user.disabled:
            return await failed("account_disabled", user, profile)
        if link is not None:
            await self.store.touch(link.id, profile.login, profile.email, now_ms())
        result = await self.auth.create_session_for(
            user.id, SessionMetadata(remote_address=self.client_address(request), user_agent=request.headers.get("user-agent")),
            f"Login with {provider.title}",
        )
        await self._audit("identity.signIn", request, provider.id, user, {"login": profile.login} if profile.login else {})
        return CallbackResult(with_token(return_to, result.token), clear)

    async def _add_link(self, user_id: str, provider: str, profile: IdentityProfile) -> IdentityLink:
        now = now_ms()
        return await self.store.add(IdentityLink(id=str(uuid.uuid4()), user_id=user_id, provider=provider, subject=profile.subject,
                                                 login=profile.login, email=profile.email, created_at=now, last_used_at=now))

    async def _sign_up(self, provider: ICliIdentityProvider, profile: IdentityProfile, settings: IdentitySettings) -> Union[User, str]:
        """A new user and its link, or the code of the refusal."""
        if not settings.sign_up or self.auth.options.read_only_users:
            return "sign_up_disabled"
        if settings.allowed_email_domains:
            domain = profile.email.split("@")[1] if profile.email and "@" in profile.email else None
            if not domain or domain not in settings.allowed_email_domains:
                return "domain_not_allowed"
        hook = self.sign_up_hook(profile, provider.id) if self.sign_up_hook else None
        if inspect.isawaitable(hook):
            hook = await hook
        if hook is False:
            return "sign_up_refused"
        override = hook if isinstance(hook, dict) else {}
        everyone = await self.users.user_store.get_users()
        taken = {x for u in everyone for x in (u.name.lower(), u.email.lower())}
        # A verified email another account already has is not used (the account is not linked by email)
        email = profile.email if profile.email and profile.email not in taken and len(profile.email) <= EMAIL_MAX and EMAIL_RE.fullmatch(profile.email) else None
        groups = override.get("groups") if override.get("groups") is not None else settings.sign_up_groups
        data: dict[str, Any] = {}
        if profile.avatar_url:
            data["avatarUrl"] = profile.avatar_url
        display_name = profile.name or profile.login
        if display_name:
            data["displayName"] = display_name
        actor = _ProviderActor(f"identity:{provider.id}").context()
        for _ in range(50):
            name = pick_user_name({"name": override.get("name"), "login": profile.login, "email": profile.email}, taken, provider.id)
            if not name:
                break
            try:
                user = await self.users.users_service.create_user(actor, name=name, email=email or placeholder_email(name, provider.id), groups=list(groups), data=data or None)
            except UsersApiError as exc:
                if exc.status_code == 409:
                    taken.add(name.lower())
                    continue
                raise
            try:
                await self._add_link(user.id, provider.id, profile)
            except Exception:
                # Through the users plugin's own delete: its audit entry and event
                try:
                    await self.users.users_service.delete_user(actor, user)
                except Exception as undo:  # noqa: BLE001
                    self.logger.error("[identity] the new user %s could not be removed: %s", user.name, undo)
                raise
            return user
        raise RuntimeError("no free user name for the new account")

    # ---------------------------------------------------------------- links

    async def links_view(self, user_id: str) -> dict[str, Any]:
        """The links of a user and the usable providers (``GET /links``)."""
        links = await self.store.list_for_user(user_id)
        views = []
        for l in links:
            provider = next((p for p in self._providers if p.id == l.provider), None)
            view = self.view(provider) if provider else {"id": l.provider, "title": l.provider, "icon": "key"}
            views.append({**view, "provider": l.provider, **({"login": l.login} if l.login else {}), **({"email": l.email} if l.email else {}),
                          "createdAt": l.created_at, "lastUsedAt": l.last_used_at})
        return {"links": views, "providers": self.usable_views(), "hasPassword": await self.auth.has_password(user_id)}

    async def unlink(self, user_id: str, provider: str, actor_name: str, actor_id: Optional[str], enforce_last_method: bool, ip: Optional[str] = None,
                     actor_context: Optional[AuthContext] = None) -> None:
        """Removes a user's link, atomically.  Their own last way to sign in cannot go (409 ``last_sign_in_method``); an administrator
        removing it (``enforce_last_method`` false) may, but only for a user they can act on (the users routes' rule: a caller lacking the
        target's permissions is refused with 403 ``insufficient privileges for this user``; ``actor_context`` is who removes it)."""
        user = await self.get_user_by_id(user_id)
        if not enforce_last_method and actor_context is not None and user is not None:
            try:
                await self.auth.ensure_covers_user(actor_context, user)
            except UsersApiError as exc:
                raise err(exc.status_code, "forbidden", exc.message) from None
        keep_one = enforce_last_method and not await self.auth.has_password(user_id)
        result = await self.store.unlink(user_id, provider, keep_one)
        if result == "not_linked":
            raise err(404, "not_linked", "this account is not linked to that provider")
        if result == "last":
            raise err(409, "last_sign_in_method", "this is the only way to sign in to this account: set a password or link another provider first")
        await self.auth.audit(
            "identity.unlink", user.name if user else user_id, user_id=user_id, actor=actor_name, actor_id=actor_id,
            details=f"Unlinked {provider}", properties={"provider": provider}, metadata={"remoteAddress": ip},
        )

    @staticmethod
    def is_operator(user: User) -> bool:
        """The groups the identity plugin treats as the operator's (the password form stays open to them)."""
        return any(g.lower() == ADMIN_GROUP for g in (user.groups or []))

    async def _audit(self, event: str, request: Any, provider: str, user: Optional[User], properties: Optional[dict[str, Any]] = None,
                     username: Optional[str] = None, code: Optional[str] = None) -> None:
        try:
            await self.auth.audit(
                event,
                username if username is not None else (user.name if user else ""),
                user_id=user.id if user else None,
                details=code or None,
                properties={"provider": provider, **(properties or {})},
                metadata={"remoteAddress": self.client_address(request)},
            )
        except Exception as exc:  # noqa: BLE001
            self.logger.warning("[identity] audit failed: %s", exc)


class _ProviderActor:
    """The synthetic caller a sign-up creates the user as: ``identity:<provider id>`` with every permission."""

    def __init__(self, name: str) -> None:
        self.name = name

    def context(self) -> AuthContext:
        return AuthContext(user=User(id=self.name, name=self.name, email=""), groups=[], permissions=["*"])
