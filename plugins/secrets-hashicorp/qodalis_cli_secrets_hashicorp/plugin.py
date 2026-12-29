"""The secrets-hashicorp plugin's entry point (``qodalis_cli.plugins``, ``builder.add_plugin``): registers the backend ``hashicorp-vault`` so a
mount can attach a Vault KV engine to a folder of the secrets vault."""

from __future__ import annotations

from typing import Any

from qodalis_cli_server_abstractions import CliPluginEntryInfo

from .hashicorp import hashicorp_vault_backend

#: The plugin, for ``builder.add_plugin`` (the marketplace's record says it for an installed copy).
plugin = CliPluginEntryInfo(
    id="secrets-hashicorp", package="qodalis-cli-server-plugin-secrets-hashicorp", title="Secrets: HashiCorp Vault", icon="🔐",
)

#: After the core's own plugins (the vault and its mounts exist by then).
order = 74


async def create_plugin(context: Any) -> Any:
    now = context.options.get("now") if getattr(context, "options", None) else None
    context.builder.add_secret_backend(hashicorp_vault_backend(now=now) if now else hashicorp_vault_backend())
    return None
