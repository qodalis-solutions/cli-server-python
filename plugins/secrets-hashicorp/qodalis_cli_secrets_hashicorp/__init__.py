"""Qodalis CLI secrets-hashicorp plugin: HashiCorp Vault (KV 2 or 1) as an external backend of the secrets vault."""

from __future__ import annotations

#: The package's icon on the Qodalis Console's plugins page (``CliInstalledPlugin.icon``).
__plugin_icon__ = "🔐"

from .hashicorp import HASHICORP_BACKEND_ID, hashicorp_setting_definitions, hashicorp_vault_backend

__all__ = ["HASHICORP_BACKEND_ID", "hashicorp_setting_definitions", "hashicorp_vault_backend"]
