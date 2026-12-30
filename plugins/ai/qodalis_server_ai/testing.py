"""A provider that answers from a script, for the tests of the core and of the provider plugins (no network)."""

from __future__ import annotations

import asyncio
from typing import Any, AsyncIterator, Callable, Union

from qodalis_server_abstractions import QdResolvedConnection

from .model import AiChatEvent, AiChatRequest, AiModelInfo

#: One answer of the script: the events of a call, a function of the request that gives them, or an exception to raise.
ScriptStep = Union[list[AiChatEvent], Callable[[AiChatRequest], list[AiChatEvent]], BaseException]

CAPABILITIES = {
    "tools": True, "parallelTools": True, "streaming": True, "images": True, "files": True, "reasoning": True, "structuredOutput": True, "promptCaching": True,
    "contextWindow": 100_000, "maxOutput": 8192,
}


class ScriptedProvider:
    """Type ``test``, connection type ``ai-test``, one model ``test-model`` with every capability; ``requests`` keeps every request it got."""

    type = "test"
    title = "Scripted test provider"
    connection_type = "ai-test"

    def __init__(self, script: list[ScriptStep]) -> None:
        self._steps = list(script)
        self.requests: list[AiChatRequest] = []

    async def models(self, connection: QdResolvedConnection) -> list[AiModelInfo]:
        return [{"id": "test-model", "title": "Test model", "capabilities": dict(CAPABILITIES), "listed": "table"}]

    async def chat(self, request: AiChatRequest, connection: QdResolvedConnection, signal: asyncio.Event) -> AsyncIterator[AiChatEvent]:
        self.requests.append(request)
        if not self._steps:
            raise RuntimeError("the script has no step for this call")
        step = self._steps.pop(0)
        if isinstance(step, BaseException):
            raise step
        for event in step(request) if callable(step) else step:
            if signal.is_set():
                return
            yield event


def scripted_provider(script: list[ScriptStep]) -> ScriptedProvider:
    return ScriptedProvider(script)
