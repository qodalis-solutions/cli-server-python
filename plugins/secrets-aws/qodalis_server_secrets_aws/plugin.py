"""The secrets-aws plugin's entry point (``qodalis_server.plugins``, ``builder.add_plugin``): registers the backend ``aws-secrets-manager``."""

from __future__ import annotations

from typing import Any

from qodalis_server_abstractions import QdPluginEntryInfo

from .aws import aws_secrets_backend

#: The plugin, for ``builder.add_plugin`` (the marketplace's record says it for an installed copy).
plugin = QdPluginEntryInfo(
    id="secrets-aws", package="qodalis-server-plugin-secrets-aws", title="Secrets: AWS Secrets Manager", icon="☁️",
)

#: With the other secrets backends (the vault and its mounts exist by then).
order = 75


async def create_plugin(context: Any) -> Any:
    context.builder.add_secret_backend(aws_secrets_backend())
    return None
