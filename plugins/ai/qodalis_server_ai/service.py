"""The service ``ai`` that other plugins get by name: the provider plugins register on it.  (The model calls without tools come with a later task.)"""

from __future__ import annotations

from typing import Optional

from .model import IQdAiProvider
from .providers import AiProviders


class AiService:
    def __init__(self, providers: Optional[AiProviders] = None) -> None:
        self.providers = providers or AiProviders()

    def register_provider(self, provider: IQdAiProvider) -> None:
        """Adds a model provider (a provider plugin calls it from its ``create_plugin``)."""
        self.providers.register(provider)
