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


def _validate_hidden_pages(value: Any) -> str | None:
    if not isinstance(value, list):
        return None
    # Explicit: Python's ``$`` also matches before a trailing newline, so the pattern alone would let "billing\n" pass
    if any(isinstance(i, str) and ("\n" in i or "\r" in i) for i in value):
        return "ids must not contain line breaks"
    if any(isinstance(i, str) and (len(i) < 1 or len(i) > 100) for i in value):
        return "each id must be 1 to 100 characters"
    return None


def create_console_config_provider(redirect_root: bool = False) -> ConsoleConfigProvider:
    """``console``: settings of the Qodalis Console for every user.  Section ``address`` has ``redirectRoot`` (default ``redirect_root``, the builder's
    ``set_redirect_root``; a stored value wins): the server's root address redirects to the Console.  Section ``navigation`` has ``hiddenPages``: the
    Console pages (plugin ids) left out of the left menu; they stay reachable from the Plugins page and by their
    address.  At most 100 ids, each 1 to 100 characters of ``[A-Za-z0-9._-]``; duplicates stay in the stored value and
    are removed when it is read (:meth:`ConsoleConfigProvider.hidden_pages`)."""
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
        ])],
    )
