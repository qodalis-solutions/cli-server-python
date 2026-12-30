"""The AI assistant core for Qodalis CLI servers: the model provider contract and registry, the conversation stores, the approval rules and the turn."""

from __future__ import annotations

from .errors import AiError
from .memory_store import MemoryAiStore
from .model import AI_PREFIX, AI_SERVICE, AiCapabilityError, AiProviderError, IQdAiProvider, billable_tokens
from .providers import AiProviders
from .service import AiService
from .store import AiStore, PageRequest

__all__ = [
    "AI_PREFIX", "AI_SERVICE", "AiCapabilityError", "AiError", "AiProviderError", "AiProviders", "AiService", "AiStore", "IQdAiProvider", "MemoryAiStore", "PageRequest", "billable_tokens",
]

#: The package's icon on the Qodalis Console's plugins page.
__plugin_icon__ = "✨"
