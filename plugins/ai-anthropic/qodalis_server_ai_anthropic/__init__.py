"""Qodalis CLI AI Anthropic plugin: the Anthropic model provider (the Messages API) for the ai plugin."""

from __future__ import annotations

#: The package's icon on the Qodalis Console's plugins page (``QdInstalledPlugin.icon``).
__plugin_icon__ = "🧠"

from .provider import ANTHROPIC_API_VERSION, ANTHROPIC_DEFAULT_BASE_URL, anthropic_provider, from_anthropic_stream, to_anthropic_body

__all__ = ["ANTHROPIC_API_VERSION", "ANTHROPIC_DEFAULT_BASE_URL", "anthropic_provider", "from_anthropic_stream", "to_anthropic_body"]
