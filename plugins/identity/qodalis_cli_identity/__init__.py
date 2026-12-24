"""Qodalis CLI identity plugin: sign-in, sign-up and linking with external providers (GitHub first, as its own plugin
``qodalis-cli-server-plugin-identity-github``) on top of the users plugin.  Contract:
``web-cli/docs/superpowers/specs/2026-12-23-identity-providers-design.md``."""

from __future__ import annotations

#: The package's icon on the Qodalis Console's plugins page (``CliInstalledPlugin.icon``).
__plugin_icon__ = "🪪"

from .builder import CliIdentityBuilder, CliIdentityPlugin
from .commands import CliIdentityCommandProcessor
from .cookie import (
    COOKIE_KEY_INFO,
    COOKIE_MAX_AGE_SECONDS,
    COOKIE_NAME,
    COOKIE_PATH,
    COOKIE_VERSION,
    AttemptCookie,
    INTENT_AAD,
    LINK_AAD,
    clear_cookie_header,
    derive_cookie_key,
    open_cookie,
    open_sealed,
    pkce_challenge,
    seal,
    seal_cookie,
    set_cookie_header,
)
from .memory_store import InMemoryIdentityStore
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
from .plugin import IDENTITY_SERVICE, IDENTITY_STORE_SERVICE
from .return_to import DEFAULT_RETURN_TO, validate_return_to, with_query, with_token
from .service import IDENTITY_PREFIX, IdentityService, base_name, pick_user_name, placeholder_email
from .settings import IDENTITY_SETTINGS_ID, IdentitySettings, identity_setting_definitions

__all__ = [
    "AttemptCookie", "AuthorizeContext", "CliIdentityBuilder", "CliIdentityCommandProcessor", "CliIdentityPlugin", "COOKIE_KEY_INFO",
    "COOKIE_MAX_AGE_SECONDS", "COOKIE_NAME", "COOKIE_PATH", "COOKIE_VERSION", "DEFAULT_RETURN_TO", "ICliIdentityProvider", "ICliIdentityStore",
    "IDENTITY_ERROR_CODES", "IDENTITY_PREFIX", "IDENTITY_SERVICE", "IDENTITY_SETTINGS_ID", "IDENTITY_STORE_SERVICE", "IdentityLink",
    "IdentityLinkConflictError", "IdentityProfile", "IdentityProviderError", "IdentityService", "IdentitySettings", "IdentitySignUpHook",
    "INTENT_AAD", "LINK_AAD", "InMemoryIdentityStore", "KNOWN_ICONS", "PROVIDER_ID_PATTERN", "ProfileContext", "base_name", "clear_cookie_header", "derive_cookie_key",
    "identity_setting_definitions", "open_cookie", "open_sealed", "pick_user_name", "pkce_challenge", "placeholder_email", "seal", "seal_cookie", "set_cookie_header", "validate_return_to", "with_query",
    "with_token",
]
