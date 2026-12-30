"""The model providers of the plugins that joined (``register``) and the cache of the models each connection lists."""

from __future__ import annotations

import time
from typing import Any, Callable, Optional

from qodalis_server_abstractions import QdResolvedConnection

from .model import AiModelInfo, IQdAiProvider

#: How long the list of models of a connection is kept (spec section 2.1).
MODELS_CACHE_MS = 10 * 60_000


class AiProviders:
    def __init__(self, now: Optional[Callable[[], float]] = None) -> None:
        """``now``: the clock in milliseconds (tests)."""
        self._by_type: dict[str, IQdAiProvider] = {}
        self._cache: dict[str, tuple[float, list[AiModelInfo]]] = {}
        self._now = now or (lambda: time.time() * 1000)

    def register(self, provider: IQdAiProvider) -> None:
        """Adds a provider; one provider reads one connection type."""
        taken = self._by_type.get(provider.connection_type)
        if taken is not None:
            raise ValueError(f"the connection type {provider.connection_type} already has a provider ({taken.type})")
        self._by_type[provider.connection_type] = provider
        self.invalidate()

    def for_connection(self, connection: QdResolvedConnection) -> Optional[IQdAiProvider]:
        """The provider that reads the connection's type."""
        return self._by_type.get(connection.type)

    def all(self) -> list[IQdAiProvider]:
        return list(self._by_type.values())

    async def models(self, connection: QdResolvedConnection, manual: list[AiModelInfo]) -> list[AiModelInfo]:
        """The models of a connection: the provider's list (cached 10 minutes per connection) with the manual models on top: a manual model replaces
        the one with its id, the others come after.  An empty list for a connection without a provider."""
        provider = self.for_connection(connection)
        if provider is None:
            return []
        cached = self._cache.get(connection.name)
        if cached is None or self._now() - cached[0] >= MODELS_CACHE_MS:
            cached = (self._now(), await provider.models(connection))
            self._cache[connection.name] = cached
        out = list(cached[1])
        for model in manual:
            at = next((i for i, m in enumerate(out) if m["id"] == model["id"]), -1)
            if at >= 0:
                out[at] = model
            else:
                out.append(model)
        return out

    def cached_models(self, connection_name: str) -> Optional[list[AiModelInfo]]:
        """The last list a connection's provider gave (even an expired one), without asking: what a synchronous check reads."""
        cached = self._cache.get(connection_name)
        return cached[1] if cached else None

    def invalidate(self) -> None:
        """Forgets the cached lists (after a settings or connection change)."""
        self._cache.clear()


__all__ = ["MODELS_CACHE_MS", "AiProviders"]
