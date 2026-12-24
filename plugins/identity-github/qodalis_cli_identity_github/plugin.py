"""The identity-github plugin's entry point (``qodalis_cli.plugins``, ``builder.add_plugin``): "Continue with GitHub" for the identity
plugin.  It registers the GitHub provider on the shared ``identity`` service.  Settings: provider ``identity-github`` (``clientId``,
``clientSecret``, ``enabled``, ``allowedOrganizations``); ``base_url``, ``api_url``, ``scopes``, ``timeout_ms`` and ``http_client`` are
code options."""

from __future__ import annotations

from typing import Any

from qodalis_cli_server_abstractions import CliPluginEntryInfo

from .github import GITHUB_SETTINGS_ID, github_identity_provider, github_setting_definitions

#: The plugin, for ``builder.add_plugin`` (the marketplace's record says it for an installed copy).
plugin = CliPluginEntryInfo(
    id="identity-github", package="qodalis-cli-server-plugin-identity-github", title="Identity: GitHub", icon="🐙",
    requires={"identity": "*"},
)

#: After the identity plugin (72), whose service it registers on.
order = 73


def settings() -> list:
    """Its settings (code options of the same keys are their defaults)."""
    return github_setting_definitions()


def _option(options: dict[str, Any], *names: str) -> Any:
    for n in names:
        if options.get(n) is not None:
            return options[n]
    return None


async def create_plugin(context: Any) -> Any:
    identity = context.services.get("identity") if context.services is not None and context.services.has("identity") else None
    if identity is None:
        raise RuntimeError("the identity plugin is not loaded: add it before identity-github")
    provider = await context.settings(id=GITHUB_SETTINGS_ID, title="Identity: GitHub", description="Sign in with GitHub", settings=settings())
    o = context.options
    kwargs: dict[str, Any] = {}
    for key, names in (("base_url", ("base_url", "baseUrl")), ("api_url", ("api_url", "apiUrl")), ("scopes", ("scopes",)),
                       ("timeout_ms", ("timeout_ms", "timeoutMs")), ("http_client", ("http_client",))):
        value = _option(o, *names)
        if value is not None:
            kwargs[key] = value
    identity.add_provider(github_identity_provider(settings=provider, **kwargs))
    return None
