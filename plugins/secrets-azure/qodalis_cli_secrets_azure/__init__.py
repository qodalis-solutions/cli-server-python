"""Qodalis CLI secrets-azure plugin: Azure Key Vault as an external backend of the secrets vault (client credentials, no SDK)."""

from __future__ import annotations

#: The package's icon on the Qodalis Console's plugins page (``CliInstalledPlugin.icon``).
__plugin_icon__ = "🔑"

from .azure import AZURE_BACKEND_ID, azure_key_vault_backend, azure_setting_definitions

__all__ = ["AZURE_BACKEND_ID", "azure_key_vault_backend", "azure_setting_definitions"]
