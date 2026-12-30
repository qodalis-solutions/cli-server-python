"""The contract of a model provider (``IQdAiProvider``) and the records of the ai plugin.

Everything that is stored or crosses to a provider is a JSON-shaped ``dict`` with the same camelCase keys as the Node server's (a conversation's
columns hold JSON that both servers read): conversations, messages, approvals, events and usage rows, and a provider's request and events.  A
provider only translates: it keeps no state, stores nothing and never calls a tool.
"""

from __future__ import annotations

from typing import Any, AsyncIterator, Literal, Optional, Protocol, runtime_checkable

from qodalis_server_abstractions import QdResolvedConnection

#: The HTTP prefix of the plugin's API.
AI_PREFIX = "/api/v1/qd/ai"
#: The name of the plugin service the provider plugins get (``context.services.get("ai")``) and call ``register_provider`` on.
AI_SERVICE = "ai"

Record = dict[str, Any]
AiModelInfo = dict[str, Any]
AiChatRequest = dict[str, Any]
AiChatEvent = dict[str, Any]
AiPart = dict[str, Any]
AiToolClass = Literal["read", "change", "destructive"]
AiConversationStatus = Literal["idle", "running", "waiting_approval", "restarting", "interrupted"]
AiApprovalStatus = Literal["pending", "approved", "denied", "expired"]


@runtime_checkable
class IQdAiProvider(Protocol):
    """``type`` is ``anthropic``, ``openai``, ``ollama`` or a third party's id; ``connection_type`` the connection type it reads.  ``models`` gives
    the ``AiModelInfo`` dicts (``id``, ``title?``, ``capabilities``, ``listed``: ``api``, ``table`` or ``manual``); ``chat`` is an async generator
    of events (``text``, ``reasoning``, ``tool-call``, ``usage``, ``end``) that stops when ``signal`` (an ``asyncio.Event``) is set."""

    type: str
    title: str
    connection_type: str

    async def models(self, connection: QdResolvedConnection) -> list[AiModelInfo]: ...

    def chat(self, request: AiChatRequest, connection: QdResolvedConnection, signal: Any) -> AsyncIterator[AiChatEvent]: ...


class AiProviderError(Exception):
    """What a provider raises: the core retries ``rate_limited``, ``overloaded`` and ``unavailable`` and shows the rest.  ``code`` is ``auth``,
    ``rate_limited``, ``overloaded``, ``context_too_long``, ``bad_request`` or ``unavailable``."""

    def __init__(self, code: str, message: str, retry_after_ms: Optional[int] = None) -> None:
        super().__init__(message)
        self.code = code
        self.retry_after_ms = retry_after_ms


class AiCapabilityError(Exception):
    """A request needs a capability the model does not have (``capability`` names it: ``tools``, ``images``, ...)."""

    def __init__(self, capability: str, message: Optional[str] = None) -> None:
        super().__init__(message or f"the model has no {capability} capability")
        self.capability = capability


def billable_tokens(usage: dict[str, Any]) -> int:
    """Billable tokens of one call: ``input + output + cacheWrite + ceil(cacheRead / 10)``."""
    return int(usage["input"]) + int(usage["output"]) + int(usage["cacheWrite"]) + -(-int(usage["cacheRead"]) // 10)
