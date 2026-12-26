"""Builds the identity plugin: sign-in, sign-up and linking with external providers (each provider is its own plugin).

Example::

    identity = (
        CliIdentityBuilder()
        .set_public_url("https://plugins.qodalis.com")
        .allow_sign_up(groups=["publishers"])
        .add_provider(github_identity_provider(client_id=..., client_secret=...))
        .build(users_plugin)
    )
    server.mount_plugin(identity)
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Any, Callable, Optional, Union

from fastapi import APIRouter

from .commands import CliIdentityCommandProcessor
from .controller import create_identity_router
from .memory_store import InMemoryIdentityStore
from .model import ICliIdentityProvider, ICliIdentityStore, IdentitySignUpHook
from .service import IDENTITY_PREFIX, IdentityService
from .settings import IdentitySettings, create_identity_settings_provider, read_identity_settings

logger = logging.getLogger("qcli.plugin.identity")


class _IdentityModule:
    """The ``identity`` terminal command, as a module."""

    name = "identity"
    version = "1.0.0"
    description = "Sign-in providers and linked accounts"
    icon = "🪪"
    permissions: list = []
    config_providers: list = []

    def __init__(self, processor: Any) -> None:
        self.processors = [processor]

    @property
    def author(self) -> Any:
        from qodalis_cli_server_abstractions.cli_command_author import DEFAULT_LIBRARY_AUTHOR

        return DEFAULT_LIBRARY_AUTHOR


@dataclass
class CliIdentityPlugin:
    """What ``build(users_plugin)`` returns: mount it with ``server.mount_plugin(plugin)``."""

    #: ``/api/v1/qcli/identity``.
    prefix: str
    router: APIRouter
    service: IdentityService
    store: ICliIdentityStore
    #: False when the users plugin is in guard-only or external-auth mode: the plugin serves no routes.
    active: bool = True
    #: The ``identity`` terminal command (none when the plugin is not active).
    module: Any = None
    #: The ``identity`` settings, and the settings of the providers added in code.
    config_providers: list = field(default_factory=list)
    #: The routes that need no sign-in (``GET /providers`` and each provider's ``start`` and ``callback``), added to the server's
    #: ``public_cli_routes`` when mounted and, for a provider added later, at that moment.
    public_routes: list[str] = field(default_factory=list)
    #: The signed-in routes of the caller's own account, self-service for the users plugin's ``server_access_permission``
    #: (``"METHOD /path"``, registered on the server when mounted): an account that cannot use the server may still link
    #: or unlink its sign-in methods.
    self_service_routes: list[str] = field(default_factory=lambda: [
        f"GET {IDENTITY_PREFIX}/links",
        f"POST {IDENTITY_PREFIX}/link-intents",
        f"POST {IDENTITY_PREFIX}/links/confirm",
        f"DELETE {IDENTITY_PREFIX}/links/*",
    ])
    _server_routes: Optional[list] = field(default=None, repr=False)
    _users: Any = field(default=None, repr=False)
    _unsubscribe: Optional[Callable[[], None]] = field(default=None, repr=False)
    _settings: Optional[Callable[[], IdentitySettings]] = field(default=None, repr=False)

    def _open_route(self, route: str) -> None:
        if route not in self.public_routes:
            self.public_routes.append(route)
        if self._server_routes is not None and route not in self._server_routes:
            self._server_routes.append(route)

    def add_provider(self, provider: ICliIdentityProvider) -> None:
        """Registers a provider after the plugin was built (a provider plugin that loads later).  Once mounted, its ``start`` and
        ``callback`` routes are made public through the server's live ``public_cli_routes``."""
        self.service.add_provider(provider)
        if not self.active:
            return
        self.config_providers.extend(getattr(provider, "config_providers", None) or [])
        for route in (f"{IDENTITY_PREFIX}/{provider.id}/start", f"{IDENTITY_PREFIX}/{provider.id}/callback"):
            self._open_route(route)

    def on_mount(self, server: Any) -> None:
        """Opens the public routes on the server's gate (its live ``public_cli_routes`` list); lists each sign-in provider in the health list."""
        if not self.active:
            return
        services = getattr(getattr(server, "builder", None), "plugin_services", None)
        if services is not None:
            # Each sign-in provider is listed in the health list (``identity:<provider id>``, contract 37)
            self.service.set_health_services(services)
        routes = getattr(server, "public_cli_routes", None)
        if isinstance(routes, list):
            self._server_routes = routes
            for route in self.public_routes:
                if route not in routes:
                    routes.append(route)
        # A deleted user's links go with them (the memory store has no cascading key)
        bus = getattr(server, "event_bus", None)
        if bus is not None and self._unsubscribe is None:
            store = self.store

            async def on_user_deleted(event: Any) -> None:
                data = getattr(event, "data", None)
                if data is None and isinstance(event, dict):
                    data = event.get("data", event)
                user_id = (data or {}).get("userId") if isinstance(data, dict) else None
                if isinstance(user_id, str) and user_id:
                    await store.remove_all_for_user(user_id)

            from qodalis_cli_server_abstractions.events import CliEventSubscribeOptions, event_group_declaration

            # A group: one copy removes the links of a deleted user, wherever the user was deleted (an idempotent delete, tried again on failure)
            try:
                self._unsubscribe = bus.subscribe("user:deleted", on_user_deleted, CliEventSubscribeOptions(group="identity.links", source="qodalis-cli-server-plugin-identity", max_attempts=5, **event_group_declaration("identity.links")))
            except ValueError:
                # A second identity plugin on one bus: the first one acts for the group
                pass

    def dispose(self) -> None:
        self.service.clear_health()
        if self._unsubscribe is not None:
            self._unsubscribe()
            self._unsubscribe = None
        if self.active and self._users is not None:
            self._users.auth_service.set_sign_in_policy(None)


class CliIdentityBuilder:
    def __init__(self) -> None:
        self._public_url: Optional[str] = None
        self._secret: Union[str, bytes, None] = None
        self._origins: list[str] = []
        self._defaults: dict[str, Any] = {}
        self._hook: Optional[IdentitySignUpHook] = None
        self._store: Optional[ICliIdentityStore] = None
        self._settings_provider: Any = None
        self._logger: Any = None
        self._providers: list[ICliIdentityProvider] = []

    def set_public_url(self, url: str) -> "CliIdentityBuilder":
        """The address providers redirect to (``https://plugins.qodalis.com``); default: the request's own origin."""
        self._public_url = url
        return self

    def set_secret(self, secret: Union[str, bytes]) -> "CliIdentityBuilder":
        """The key material of the attempt cookie (default: random per process; set it when several processes share an address)."""
        self._secret = secret
        return self

    def allow_return_origins(self, *origins: str) -> "CliIdentityBuilder":
        """Origins other than the server's own a ``returnTo`` may point at (default none)."""
        self._origins.extend(origins)
        return self

    def allow_sign_up(self, groups: Optional[list[str]] = None) -> "CliIdentityBuilder":
        """A person who signs in with a provider and has no account gets one (default off), in these groups (default ``users``)."""
        self._defaults["signUp"] = True
        if groups is not None:
            self._defaults["signUpGroups"] = list(groups)
        return self

    def allow_email_domains(self, *domains: str) -> "CliIdentityBuilder":
        """Sign-up only for these email domains (default any)."""
        self._defaults["allowedEmailDomains"] = list(domains)
        return self

    def link_by_email(self, on: bool = True) -> "CliIdentityBuilder":
        """Link a sign-in to the one user whose email equals the provider's verified email (default off: see the README)."""
        self._defaults["linkByEmail"] = on
        return self

    def password_sign_in(self, on: bool) -> "CliIdentityBuilder":
        """Whether the password form works (default true; members of ``admin`` can always use it)."""
        self._defaults["passwordSignIn"] = on
        return self

    def on_sign_up(self, hook: IdentitySignUpHook) -> "CliIdentityBuilder":
        """Called before a sign-up creates a user: ``False`` refuses, ``{"groups"?, "name"?}`` changes the new user (sync or async)."""
        self._hook = hook
        return self

    def set_store(self, store: ICliIdentityStore) -> "CliIdentityBuilder":
        """Where the links are kept (default memory: the users plugin has no database store in Python)."""
        self._store = store
        return self

    def add_provider(self, provider: ICliIdentityProvider) -> "CliIdentityBuilder":
        self._providers.append(provider)
        return self

    def use_settings_provider(self, provider: Any) -> "CliIdentityBuilder":
        """The settings provider to read (the plugin entry hands it the server's); by default one is built and returned in ``config_providers``."""
        self._settings_provider = provider
        return self

    def set_logger(self, log: Any) -> "CliIdentityBuilder":
        self._logger = log
        return self

    def build(self, users: Any) -> CliIdentityPlugin:
        log = self._logger or logger
        settings_provider = self._settings_provider or create_identity_settings_provider(self._defaults)
        settings = lambda: read_identity_settings(settings_provider)  # noqa: E731
        store = self._store or InMemoryIdentityStore()
        service = IdentityService(users, store=store, settings=settings, public_url=self._public_url, secret=self._secret,
                                  allowed_return_origins=self._origins, on_sign_up=self._hook, logger=log)
        active = not users.guard_only and not users.external_auth
        if not active:
            log.warning("[identity] the users plugin is in %s mode: the host owns sign-in, so the identity routes are not started",
                        "guard-only" if users.guard_only else "external-auth")
            return CliIdentityPlugin(prefix=IDENTITY_PREFIX, router=APIRouter(), service=service, store=store, active=False, self_service_routes=[])

        if self._secret is None:
            log.warning("[identity] no secret is set: sign-in attempts only survive within this process; set the identity secret when the server runs as several processes")

        plugin = CliIdentityPlugin(
            prefix=IDENTITY_PREFIX, router=create_identity_router(service, users), service=service, store=store, active=True,
            module=_IdentityModule(CliIdentityCommandProcessor(service, users)),
            config_providers=[] if self._settings_provider else [settings_provider],
            public_routes=[f"{IDENTITY_PREFIX}/providers"], _users=users, _settings=settings,
        )
        for provider in self._providers:
            plugin.add_provider(provider)

        # The password form can be turned off for everyone but the operators
        def policy(user: Any, method: str) -> Optional[dict[str, Any]]:
            if settings().password_sign_in or service.is_operator(user):
                return None
            return {"code": "password_sign_in_disabled", "message": "password sign-in is disabled", "status": 403}

        users.auth_service.set_sign_in_policy(policy)
        return plugin
