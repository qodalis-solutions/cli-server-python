"""Helpers of the messaging plugin's tests: a fake clock, fake providers, builders over the memory and SQLite stores (and real
databases when MESSAGING_TEST_* is set), and a FastAPI app with a stand-in for the users plugin."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from typing import Any, Optional

import httpx
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from qodalis_server_messaging import (QdMessagingBuilder, MessagingService, OutboundMessage, ProviderError, ProviderSendResult,
                                   ProviderSettingDefinition, ProviderSettingsError, ProviderType, ProviderWebhookEvent)
from qodalis_server_messaging.model import MessagingError
from qodalis_server_users.server_protection import declared_permission
from qodalis_server_users.services.auth_service import has_permission

from .test_messaging_store import KINDS, make_store  # noqa: F401  (KINDS: the matrix; make_store registers the tables to drop)

ADMIN = "/api/v1/qd/messaging"
PUBLIC = "/api/qd/messaging"
T0 = datetime(2026, 12, 14, 10, 0, 0, tzinfo=timezone.utc)


class Clock:
    def __init__(self, start: datetime = T0) -> None:
        self.value = start

    def now(self) -> datetime:
        return self.value

    def advance(self, **kwargs: float) -> None:
        self.value += timedelta(**kwargs)


class FakeProvider:
    """A provider that follows a script: each ``send`` takes the next outcome (a ``ProviderError``, a result or an exception);
    when the script is empty it succeeds with ``status``."""

    type = "fake"

    def __init__(self, provider_id: str = "fake", channels: tuple[str, ...] = ("email", "push", "chat", "sms"), status: str = "sent",
                 script: Optional[list[Any]] = None) -> None:
        self.id = provider_id
        self.channels = channels
        self.status = status
        self.script = list(script or [])
        self.sent: list[OutboundMessage] = []
        self.events: list[ProviderWebhookEvent] = []
        self.tested = 0

    async def send(self, message: OutboundMessage) -> ProviderSendResult:
        self.sent.append(message)
        if self.script:
            outcome = self.script.pop(0)
            if isinstance(outcome, BaseException):
                raise outcome
            if isinstance(outcome, ProviderSendResult):
                return outcome
        return ProviderSendResult(f"{self.id}-{len(self.sent)}", self.status)

    def parse_webhook(self, request: Any) -> list[ProviderWebhookEvent]:
        if request.headers.get("x-sig") != "ok":
            raise MessagingError("invalid signature", 401)
        return list(self.events)

    async def test(self) -> None:
        self.tested += 1


def temporary(text: str = "boom", retry_after: Optional[float] = None) -> ProviderError:
    return ProviderError(text, False, "temporary", retry_after)


def permanent(text: str = "rejected", invalid: Optional[list[str]] = None) -> ProviderError:
    return ProviderError(text, True, "permanent", None, invalid)


def secret_type() -> ProviderType:
    """A provider type with a secret and an endpoint setting, for the Console-made providers."""

    def create(provider_id: str, settings: dict[str, Any], deps: Any) -> Any:
        if not str(settings.get("host") or "").strip():
            raise ProviderSettingsError("host")
        p = FakeProvider(provider_id, ("email",))
        p.settings = settings  # type: ignore[attr-defined]
        return p

    return ProviderType("fake-smtp", "Fake SMTP", ("email",), [
        ProviderSettingDefinition("host", "Host", "string", required=True),
        ProviderSettingDefinition("port", "Port", "number", default=587),
        ProviderSettingDefinition("password", "Password", "string", secret=True),
        ProviderSettingDefinition("from", "From", "string"),
    ], create)


def build(kind: str = "memory", clock: Optional[Clock] = None, *providers: Any, secret: Optional[str] = None, **options: Any):
    """A built plugin (worker off: tests call ``service.tick()``) with the given providers in order (priority 10, 20, ...)."""
    builder = QdMessagingBuilder().use_store(make_store(kind)).set_clock((clock or Clock()).now).tick_seconds(0).discover_provider_packages(False)
    if secret:
        builder.secret(secret)
    for key, value in options.items():
        getattr(builder, key)(value)
    for n, provider in enumerate(providers, 1):
        builder.add_provider(provider, n * 10)
    return builder.build()


async def started(kind: str = "memory", clock: Optional[Clock] = None, *providers: Any, **options: Any):
    plugin = build(kind, clock, *providers, **options)
    await plugin.start()
    return plugin


class FakeAuth:
    """Pure ASGI middleware standing for the users plugin: ``X-User`` (name; the id is ``id-<name>``) and ``X-Perms`` make the caller;
    the admin routes enforce the plugin's declared route permissions (401/403)."""

    def __init__(self, app: Any, plugin: Any) -> None:
        self.app = app
        self.plugin = plugin

    async def __call__(self, scope: dict, receive: Any, send: Any) -> None:
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        headers = {k.decode().lower(): v.decode() for k, v in scope["headers"]}
        user = headers.get("x-user")
        perms = [p for p in headers.get("x-perms", "").split(",") if p]
        ctx = None
        if user:
            ctx = SimpleNamespace(user=SimpleNamespace(name=user, id=f"id-{user}"), permissions=perms,
                                  can=lambda p, _perms=perms: has_permission(_perms, p))
            scope.setdefault("state", {})["qd_auth"] = ctx
        if scope["path"].startswith(ADMIN):
            needed = declared_permission(scope["path"], scope["method"], self.plugin.route_permissions)
            if ctx is None:
                return await _reply(send, 401, b'{"error":"unauthorized"}')
            if needed and not ctx.can(needed):
                return await _reply(send, 403, b'{"error":"missing permission"}')
        await self.app(scope, receive, send)


async def _reply(send: Any, status: int, body: bytes) -> None:
    await send({"type": "http.response.start", "status": status, "headers": [(b"content-type", b"application/json")]})
    await send({"type": "http.response.body", "body": body})


def make_app(plugin: Any) -> FastAPI:
    app = FastAPI()
    app.include_router(plugin.router, prefix=plugin.prefix)
    for prefix, router in plugin.extra_routers:
        app.include_router(router, prefix=prefix)
    app.add_middleware(FakeAuth, plugin=plugin)
    return app


def client_of(plugin: Any, **kwargs: Any) -> AsyncClient:
    return AsyncClient(transport=ASGITransport(app=make_app(plugin)), base_url="http://test", **kwargs)


def user(*perms: str, name: str = "ed") -> dict[str, str]:
    return {"X-User": name, "X-Perms": ",".join(perms)}


ALL = ("messaging:send", "messaging:read", "messaging:manage", "messaging:admin")
ADMINISTRATOR = user(*ALL)
SENDER = user("messaging:send", name="sender")
READER = user("messaging:read", name="reader")
MANAGER = user("messaging:read", "messaging:manage", name="manager")
