"""The identity plugin's entry point (``qodalis_cli.plugins``, ``builder.add_plugin``): sign-in, sign-up and linking with external
providers, on top of the users plugin.  The plugin ships no provider: each one is its own plugin (``identity-github``) and registers
itself on the shared ``identity`` service, so the order of the entries is users, identity, then the providers.  The links are kept in
memory (the Python users plugin has no database store).  Settings: provider ``identity`` (sign-up, groups, link by email, email domains,
password form); ``public_url``, ``secret``, ``allowed_return_origins``, ``on_sign_up``, ``store`` and ``providers`` are code options (the
first three also the environment: ``QCLI_IDENTITY_PUBLIC_URL``, ``QCLI_IDENTITY_SECRET``, ``QCLI_IDENTITY_RETURN_ORIGINS``, comma separated)."""

from __future__ import annotations

import os
from typing import Any

from qodalis_cli_server_abstractions import CliPluginEntryInfo

from .builder import CliIdentityBuilder
from .settings import identity_setting_definitions

#: The plugin, for ``builder.add_plugin`` (the marketplace's record says it for an installed copy).
plugin = CliPluginEntryInfo(
    id="identity", package="qodalis-cli-server-plugin-identity", title="Identity", icon="🪪",
    requires={"users": "*"}, provides=["identity"],
)

#: After the users plugin and its stores, before the provider plugins (73).
order = 72

#: The service the identity plugin is shared as (a provider plugin calls ``add_provider`` on it).
IDENTITY_SERVICE = "identity"
#: A store another plugin shares (an ``ICliIdentityStore``); the identity plugin takes it.
IDENTITY_STORE_SERVICE = "identity.store"


def settings() -> list:
    """Its settings (code options of the same keys are their defaults)."""
    return identity_setting_definitions()


def _list(value: str | None) -> list[str]:
    return [v.strip() for v in (value or "").split(",") if v.strip()]


def _option(options: dict[str, Any], *names: str) -> Any:
    for n in names:
        if options.get(n) is not None:
            return options[n]
    return None


async def create_plugin(context: Any) -> Any:
    users = context.services.get("users") if context.services is not None and context.services.has("users") else None
    if users is None:
        raise RuntimeError("the users plugin is not loaded: add it before identity")
    provider = await context.settings(id="identity", title="Identity", description="Sign-in with external providers: sign-up, linking and the password form", settings=settings())
    opt = context.options
    builder = CliIdentityBuilder().use_settings_provider(provider).set_logger(context.logger)
    public_url = _option(opt, "public_url", "publicUrl") or os.environ.get("QCLI_IDENTITY_PUBLIC_URL")
    if public_url:
        builder.set_public_url(public_url)
    secret = _option(opt, "secret") or os.environ.get("QCLI_IDENTITY_SECRET")
    if secret:
        builder.set_secret(secret)
    origins = _option(opt, "allowed_return_origins", "allowedReturnOrigins")
    builder.allow_return_origins(*(origins if isinstance(origins, (list, tuple)) else _list(os.environ.get("QCLI_IDENTITY_RETURN_ORIGINS"))))
    hook = _option(opt, "on_sign_up", "onSignUp")
    if callable(hook):
        builder.on_sign_up(hook)
    store = opt.get("store")
    if store is None and context.services.has(IDENTITY_STORE_SERVICE):
        store = context.services.get(IDENTITY_STORE_SERVICE)
    if store is not None:
        builder.set_store(store)
    for p in opt.get("providers") or []:
        builder.add_provider(p)
    result = builder.build(users)
    if callable(context.provide):
        context.provide(IDENTITY_SERVICE, result)
    else:
        context.services.set(IDENTITY_SERVICE, result)
    return result
