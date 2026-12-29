"""The secrets-azure plugin's entry point (``qodalis_cli.plugins``, ``builder.add_plugin``): registers the backend ``azure-key-vault``."""

from __future__ import annotations

from typing import Any

from qodalis_cli_server_abstractions import CliPluginEntryInfo

from .azure import azure_key_vault_backend

#: The plugin, for ``builder.add_plugin`` (the marketplace's record says it for an installed copy).
plugin = CliPluginEntryInfo(
    id="secrets-azure", package="qodalis-cli-server-plugin-secrets-azure", title="Secrets: Azure Key Vault", icon="🔑",
)

#: With the other secrets backends (the vault and its mounts exist by then).
order = 76


async def create_plugin(context: Any) -> Any:
    context.builder.add_secret_backend(azure_key_vault_backend())
    return None
