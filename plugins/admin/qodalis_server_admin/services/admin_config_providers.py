"""The admin plugin's config providers: ``auth`` (read-only), ``logs`` and ``console``."""

from __future__ import annotations

import os
from typing import Any, Callable

from qodalis_server_abstractions.config import (
    QdConfigEntry,
    QdConfigProviderStorage,
    QdConfigSection,
    QdConfigSectionDefinition,
    QdConfigSettingDefinition,
    QdConfigValidation,
    QdStoredConfigProvider,
    IQdConfigProvider,
)

from .admin_config import AdminConfig
from .log_ring_buffer import LOG_BUFFER_MAX_CAPACITY, LOG_BUFFER_MIN_CAPACITY, LOG_LEVELS, LogRingBuffer

#: How the Console signs users in: ``password``, ``users`` or ``external``.
ADMIN_SIGN_IN_MODES = ["password", "users", "external"]


class AdminAuthConfigProvider(IQdConfigProvider):
    """``auth`` (read-only): how the Qodalis Console signs users in: the mode,
    the static admin's username, whether the default credentials or an
    explicit JWT secret are in use, and the host's sign-in URL.  Never a
    password or the secret itself."""

    id = "auth"
    title = "Authentication"
    description = "How the Qodalis Console signs users in (read-only)"
    order = 10
    storage = QdConfigProviderStorage(kind="options", description="Read from the admin plugin's options", sources=[])

    def __init__(self, config: AdminConfig, mode: Callable[[], str]) -> None:
        self._config = config
        self._mode = mode

    def get_sections(self, context: Any = None) -> list[QdConfigSection]:
        mode = self._mode()
        config = self._config
        return [QdConfigSection(id="admin", title="Qodalis Console", entries=[
            QdConfigEntry(
                key="mode", label="Sign-in mode", type="enum", value=mode,
                description=(
                    "password: the static admin credentials; users: the users plugin's accounts; "
                    "external: the host application signs users in"
                ),
                validation=QdConfigValidation(options=list(ADMIN_SIGN_IN_MODES)),
            ),
            QdConfigEntry(
                key="username", label="Admin username", description="The static admin (password mode)",
                type="string", value=config.username,
                source="environment" if os.environ.get("QD_ADMIN_USERNAME") is not None else "default",
            ),
            QdConfigEntry(
                key="defaultCredentials", label="Default credentials",
                description="The well-known admin / admin credentials are in effect (password mode)",
                type="boolean", value=mode == "password" and config.uses_default_credentials(),
            ),
            QdConfigEntry(
                key="jwtSecretConfigured", label="JWT secret set",
                description="Whether JWT secret is explicitly set (otherwise random per start)",
                type="boolean", value=bool(config.jwt_secret),
                source="environment" if os.environ.get("QD_ADMIN_JWT_SECRET") is not None else "default",
            ),
            QdConfigEntry(
                key="signInUrl", label="Sign-in URL", description="Where the host application signs users in (external mode)",
                type="string", value=config.sign_in_url,
            ),
        ])]


def create_logs_config_provider(buffer: LogRingBuffer) -> QdStoredConfigProvider:
    """``logs``: the admin log buffer (what the Console's Logs page and the
    logs socket show), changeable at runtime."""
    initial_capacity = buffer.capacity
    initial_level = buffer.min_level

    def whole(value: Any) -> str | None:
        return None if isinstance(value, int) or (isinstance(value, float) and value.is_integer()) else "must be a whole number"

    def apply_capacity(value: Any) -> None:
        buffer.resize(int(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else initial_capacity)

    def apply_level(value: Any) -> None:
        buffer.min_level = value if isinstance(value, str) else initial_level

    return QdStoredConfigProvider(
        id="logs",
        title="Logs",
        description="The log buffer of the Qodalis Console",
        order=80,
        sections=[QdConfigSectionDefinition(id="buffer", title="Log buffer", settings=[
            QdConfigSettingDefinition(
                key="capacity", label="Entries kept",
                description="How many log entries the server keeps in memory (the newest)",
                type="number", default=initial_capacity,
                validation=QdConfigValidation(min=LOG_BUFFER_MIN_CAPACITY, max=LOG_BUFFER_MAX_CAPACITY),
                validate=whole, apply=apply_capacity,
            ),
            QdConfigSettingDefinition(
                key="minLevel", label="Lowest level",
                description="Entries below this level are neither kept nor streamed",
                type="enum", default=initial_level,
                validation=QdConfigValidation(options=list(LOG_LEVELS)),
                apply=apply_level,
            ),
        ])],
    )


#: The most pages the ``console`` provider's ``hiddenPages`` holds.
CONSOLE_HIDDEN_PAGES_MAX = 100


class ConsoleConfigProvider(QdStoredConfigProvider):
    """``console`` (see :func:`create_console_config_provider`): a stored provider that also says which pages are hidden."""

    def hidden_pages(self) -> set[str]:
        """The ids hidden now (duplicates removed; the stored array keeps them as sent)."""
        value = self.value("navigation", "hiddenPages")
        return {i for i in value if isinstance(i, str)} if isinstance(value, list) else set()

    def redirect_root(self) -> bool:
        """Whether the server's root address (``/``) opens the Console now (the stored setting, else the builder's default)."""
        return self.value("address", "redirectRoot") is True

    def error_page(self, setting: str) -> str | None:
        """The customized page of a kind now (the stored setting, else the builder's default), or ``None`` for the built-in one."""
        value = self.value("errorPages", setting)
        return value if isinstance(value, str) and value.strip() else None

    def maintenance(self) -> bool:
        """Whether Maintenance is on now."""
        return self.value("errorPages", "maintenance") is True


def _validate_hidden_pages(value: Any) -> str | None:
    if not isinstance(value, list):
        return None
    # Explicit: Python's ``$`` also matches before a trailing newline, so the pattern alone would let "billing\n" pass
    if any(isinstance(i, str) and ("\n" in i or "\r" in i) for i in value):
        return "ids must not contain line breaks"
    if any(isinstance(i, str) and (len(i) < 1 or len(i) > 100) for i in value):
        return "each id must be 1 to 100 characters"
    return None


def create_console_config_provider(redirect_root: bool = False, error_page_refusal: Callable[[Any], str | None] | None = None) -> ConsoleConfigProvider:
    """``console``: settings of the Qodalis Console for every user.  Section ``address`` has ``redirectRoot`` (default ``redirect_root``, the builder's
    ``set_redirect_root``; a stored value wins): the server's root address redirects to the Console.  Section ``navigation`` has ``hiddenPages``: the
    Console pages (plugin ids) left out of the left menu; they stay reachable from the Plugins page and by their
    address.  At most 100 ids, each 1 to 100 characters of ``[A-Za-z0-9._-]``; duplicates stay in the stored value and
    are removed when it is read (:meth:`ConsoleConfigProvider.hidden_pages`)."""
    def page_setting(key: str, label: str, description: str) -> QdConfigSettingDefinition:
        def validate(value: Any) -> str | None:
            if value is None or value == "":
                return None
            if error_page_refusal is not None:
                return error_page_refusal(value)
            return None if isinstance(value, str) else "must be text"

        return QdConfigSettingDefinition(
            key=key, label=label, type="string", default=None, editor="html", validate=validate,
            description=(f"{description} One HTML document; the tokens {{{{path}}}}, {{{{status}}}}, {{{{serverName}}}} and {{{{homeUrl}}}} are filled in (escaped). "
                         "At most 256 KB; no script, iframe, object, embed, base, http-equiv or on... attributes. Empty: the built-in page."),
        )

    return ConsoleConfigProvider(
        id="console",
        title="Qodalis Console",
        description="Settings of the Qodalis Console for every user",
        order=85,
        sections=[QdConfigSectionDefinition(id="navigation", title="Navigation", settings=[
            QdConfigSettingDefinition(
                key="hiddenPages", label="Pages hidden from the menu",
                description=(
                    "Console pages (plugin ids) left out of the left menu for every user; they stay reachable from "
                    "the Plugins page and by their address"
                ),
                type="string[]", default=[], choices={"provider": "console-pages", "allowCustom": True},
                validation=QdConfigValidation(max=CONSOLE_HIDDEN_PAGES_MAX, pattern="^[A-Za-z0-9._-]+$"),
                validate=_validate_hidden_pages,
            ),
        ]), QdConfigSectionDefinition(id="address", title="Address", settings=[
            QdConfigSettingDefinition(
                key="redirectRoot", label="Open the Console at the server's address",
                description="For a server that only serves the Console: its root address (/) redirects to the Console.",
                type="boolean", default=bool(redirect_root),
            ),
        ]), QdConfigSectionDefinition(
            id="errorPages", title="Error pages",
            description=("The pages the server answers itself in a browser: an address nobody serves, no access, an error and maintenance. "
                         "Under /api and /ws, and for requests that do not accept HTML, the answers stay JSON."),
            settings=[
                page_setting("notFound", "404 Not found", "Shown for an address nobody serves."),
                page_setting("noAccess", "403 No access", "Shown when the server refuses the visitor."),
                page_setting("serverError", "500 Something went wrong", "Shown when a request fails; it never shows the cause."),
                page_setting("maintenancePage", "503 Maintenance", "Shown to every site and unmatched address while Maintenance is on."),
                QdConfigSettingDefinition(
                    key="maintenance", label="Maintenance", type="boolean", default=False,
                    description="While on, every site and unmatched address answers 503 with Retry-After; /qd, /api and /ws keep working.",
                ),
            ],
        )],
    )
