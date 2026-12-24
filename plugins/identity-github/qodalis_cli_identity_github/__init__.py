"""Qodalis CLI identity GitHub plugin: "Continue with GitHub" for the identity plugin (OAuth authorization code with PKCE)."""

from __future__ import annotations

#: The package's icon on the Qodalis Console's plugins page (``CliInstalledPlugin.icon``).
__plugin_icon__ = "🐙"

from .github import (
    DEFAULT_GITHUB_SCOPES,
    GITHUB_PROVIDER_ID,
    GITHUB_SETTINGS_ID,
    GitHubIdentityProvider,
    create_github_settings_provider,
    github_identity_provider,
    github_setting_definitions,
)

__all__ = [
    "DEFAULT_GITHUB_SCOPES", "GITHUB_PROVIDER_ID", "GITHUB_SETTINGS_ID", "GitHubIdentityProvider", "create_github_settings_provider",
    "github_identity_provider", "github_setting_definitions",
]
