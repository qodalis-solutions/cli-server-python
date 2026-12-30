"""Qodalis CLI AI OpenAI plugin: the OpenAI-compatible model provider (Chat Completions: OpenAI, Azure OpenAI, local servers and gateways) for the ai plugin."""

from __future__ import annotations

#: The package's icon on the Qodalis Console's plugins page (``QdInstalledPlugin.icon``).
__plugin_icon__ = "🤖"

from .provider import OPENAI_DEFAULT_BASE_URL, from_openai_response, from_openai_stream, openai_provider, to_openai_body

__all__ = ["OPENAI_DEFAULT_BASE_URL", "from_openai_response", "from_openai_stream", "openai_provider", "to_openai_body"]
