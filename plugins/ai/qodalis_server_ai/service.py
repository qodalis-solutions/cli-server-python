"""The service ``ai`` that other plugins get by name: the provider plugins register on it, and any plugin can ask the assistant's model for one answer
(``complete``, with no tools) or what the model can do (``capabilities``)."""

from __future__ import annotations

import asyncio
from typing import Any, Optional

from .completion import AiCompletion
from .errors import AiError
from .model import IQdAiProvider
from .providers import AiProviders
from .sentences import SENTENCES


class AiService:
    def __init__(self, providers: Optional[AiProviders] = None) -> None:
        self.providers = providers or AiProviders()
        self._completion: Optional[AiCompletion] = None
        self._warming: set[asyncio.Task[Any]] = set()

    def bind(self, completion: AiCompletion) -> None:
        """Gives the service the model calls of the plugin (called once the plugin is configured)."""
        self._completion = completion

    def register_provider(self, provider: IQdAiProvider) -> None:
        """Adds a model provider (a provider plugin calls it from its ``create_plugin``)."""
        self.providers.register(provider)
        # The first list of models is asked now, so that ``capabilities`` knows the model by the time it is needed
        if self._completion is not None:
            try:
                task = asyncio.get_running_loop().create_task(self._completion.refresh())
            except RuntimeError:
                return
            self._warming.add(task)
            task.add_done_callback(self._warming.discard)

    async def complete(self, request: dict[str, Any], caller: Any, signal: Optional[asyncio.Event] = None) -> dict[str, Any]:
        """One model call without tools.  It counts against the budget of ``caller`` and writes a usage row with ``request["purpose"]``.  With ``schema`` the
        answer is parsed and checked (``structured``), with one repair call for a model that cannot answer in a schema by itself.  Raises
        ``AiCapabilityError`` when the request needs a capability the model lacks (naming it), and ``AiError`` (``not_configured``, ``budget_user``, ...) otherwise."""
        if self._completion is None:
            raise AiError("not_configured", SENTENCES["notConfigured"], 503)
        return await self._completion.complete(request, caller, signal)

    def capabilities(self, model: str = "assistant") -> Optional[dict[str, Any]]:
        """What the model can do; ``None`` when the assistant is not configured."""
        return self._completion.capabilities(model) if self._completion is not None else None

    async def refresh(self) -> None:
        """Asks the provider for its models now (kept 10 minutes), so that ``capabilities`` is exact."""
        if self._completion is not None:
            await self._completion.refresh()
