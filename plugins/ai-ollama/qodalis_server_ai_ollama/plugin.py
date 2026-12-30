"""The entry point of the ai-ollama plugin (``qodalis_server.plugins``, ``builder.add_plugin``): the Ollama model provider for the ai plugin.  It adds the
connection type ``ollama`` (kind ``ai``: a base URL and an optional API key for a protected or hosted endpoint), the tester of that type and the provider on the
shared ``ai`` service.  It has no settings of its own: the model is chosen in the ai plugin.  The code option ``http_client`` (an ``httpx.AsyncClient``)
replaces the one the provider makes for each call (tests)."""

from __future__ import annotations

import time
from typing import Any

from qodalis_server_abstractions import QdPluginEntryInfo
from qodalis_server_abstractions.config import QdConfigSettingDefinition, QdConfigValidation
from qodalis_server_abstractions.connections import QdConnectionTesterResult, QdConnectionTypeDescriptor
from qodalis_server_ai.model import AiProviderError

from .provider import OLLAMA_DEFAULT_BASE_URL, list_ollama_tags, ollama_provider, scrub_key

#: The plugin, for ``builder.add_plugin`` (the Plugin store's record says it for an installed copy).
plugin = QdPluginEntryInfo(id="ai-ollama", package="qodalis-server-plugin-ai-ollama", title="AI: Ollama", icon="🦙", requires={"ai": "*"})

#: After the ai plugin (66), whose service it registers on.
order = 67

OLLAMA_CONNECTION_TYPE = "ollama"


def connection_fields() -> list[QdConfigSettingDefinition]:
    return [
        QdConfigSettingDefinition(key="baseUrl", label="Base URL", type="url", default=OLLAMA_DEFAULT_BASE_URL, placeholder=OLLAMA_DEFAULT_BASE_URL, endpoint=True,
                                  description="Where Ollama is reached: the address of its server (the default is a server on this machine), or https://ollama.com for the hosted API"),
        QdConfigSettingDefinition(key="apiKey", label="API key", type="secret",
                                  description="Only for a protected or hosted endpoint (an Ollama API key, or the token of a proxy in front of Ollama). It is sent to the base URL above as a bearer token. Empty for a local server, which takes none"),
        QdConfigSettingDefinition(key="contextLength", label="Context length", type="number", advanced=True, validation=QdConfigValidation(min=512),
                                  description="The context size, in tokens, the assistant may fill and that is sent to Ollama as num_ctx. Empty: the size the Ollama server applies (OLLAMA_CONTEXT_LENGTH, its app setting or the model file) when it says it, else the model's own length up to 32768. Set it when the server does not say its size. A larger size needs more memory, and a size that differs from the one a loaded model uses reloads it"),
    ]


async def create_plugin(context: Any) -> Any:
    ai = context.services.get("ai") if context.services is not None and context.services.has("ai") else None
    if ai is None:
        raise RuntimeError("the ai plugin is not loaded: add it before ai-ollama")
    client = context.options.get("http_client")
    provider = ollama_provider(http_client=client)

    async def tester(connection: Any) -> QdConnectionTesterResult:
        started = time.monotonic()
        try:
            models = await list_ollama_tags(connection, client)
            return QdConnectionTesterResult(ok=True, message=f"{len(models)} model{'' if len(models) == 1 else 's'} available", latency_ms=round((time.monotonic() - started) * 1000))
        except Exception as error:  # noqa: BLE001 - a failure is a result
            key = connection.settings.get("apiKey") if isinstance(connection.settings.get("apiKey"), str) else None
            message = str(error) if isinstance(error, AiProviderError) else "Ollama could not be reached"
            return QdConnectionTesterResult(ok=False, message=scrub_key(message, key), latency_ms=round((time.monotonic() - started) * 1000))

    builder = context.builder
    if hasattr(builder, "add_connection_type"):
        builder.add_connection_type(QdConnectionTypeDescriptor(id=OLLAMA_CONNECTION_TYPE, title="Ollama", kind="ai", fields=connection_fields()))
        builder.add_connection_tester(OLLAMA_CONNECTION_TYPE, tester)
    ai.register_provider(provider)
    return None
