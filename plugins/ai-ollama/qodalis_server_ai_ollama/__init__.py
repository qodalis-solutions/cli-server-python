"""Qodalis CLI AI Ollama plugin: the Ollama model provider (local, self-hosted and Ollama cloud) for the ai plugin."""

from __future__ import annotations

#: The package's icon on the Qodalis Console's plugins page (``QdInstalledPlugin.icon``).
__plugin_icon__ = "🦙"

from .provider import OLLAMA_DEFAULT_BASE_URL, from_ollama_stream, model_from_show, ollama_provider, think_for, to_ollama_body

__all__ = ["OLLAMA_DEFAULT_BASE_URL", "from_ollama_stream", "model_from_show", "ollama_provider", "think_for", "to_ollama_body"]
