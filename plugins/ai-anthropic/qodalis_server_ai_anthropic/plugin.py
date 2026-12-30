"""The entry point of the ai-anthropic plugin (``qodalis_server.plugins``, ``builder.add_plugin``): the Anthropic model provider for the ai plugin.  It adds the
connection type ``anthropic`` (kind ``ai``: an API key and, advanced, a base URL), the tester of that type and the provider on the shared ``ai`` service.  It
has no settings of its own: the model is chosen in the ai plugin.  The code option ``http_client`` (an ``httpx.AsyncClient``) replaces the one the provider
makes for each call (tests)."""

from __future__ import annotations

import time
from typing import Any

from qodalis_server_abstractions import QdPluginEntryInfo
from qodalis_server_abstractions.config import QdConfigSettingDefinition, QdConfigValidation
from qodalis_server_abstractions.connections import QdConnectionTesterResult, QdConnectionTypeDescriptor
from qodalis_server_ai.model import AiProviderError

from .provider import ANTHROPIC_DEFAULT_BASE_URL, anthropic_provider, list_anthropic_models, scrub_key

#: The plugin, for ``builder.add_plugin`` (the Plugin store's record says it for an installed copy).
plugin = QdPluginEntryInfo(id="ai-anthropic", package="qodalis-server-plugin-ai-anthropic", title="AI: Anthropic", icon="🧠", requires={"ai": "*"})

#: After the ai plugin (66), whose service it registers on.
order = 67

ANTHROPIC_CONNECTION_TYPE = "anthropic"


def connection_fields() -> list[QdConfigSettingDefinition]:
    return [
        QdConfigSettingDefinition(key="apiKey", label="API key", type="secret", placeholder="sk-ant-...", validation=QdConfigValidation(required=True),
                                  description="The key of the Anthropic API (console.anthropic.com). It is sent to the base URL below"),
        QdConfigSettingDefinition(key="baseUrl", label="Base URL", type="url", placeholder=ANTHROPIC_DEFAULT_BASE_URL, advanced=True, endpoint=True,
                                  description=f"Where the API is reached; empty: {ANTHROPIC_DEFAULT_BASE_URL}. Set it for a gateway or proxy that speaks the same API"),
    ]


async def create_plugin(context: Any) -> Any:
    ai = context.services.get("ai") if context.services is not None and context.services.has("ai") else None
    if ai is None:
        raise RuntimeError("the ai plugin is not loaded: add it before ai-anthropic")
    client = context.options.get("http_client")
    provider = anthropic_provider(http_client=client)

    async def tester(connection: Any) -> QdConnectionTesterResult:
        started = time.monotonic()
        try:
            models = await list_anthropic_models(connection, client)
            return QdConnectionTesterResult(ok=True, message=f"{len(models)} model{'' if len(models) == 1 else 's'} available", latency_ms=round((time.monotonic() - started) * 1000))
        except Exception as error:  # noqa: BLE001 - a failure is a result
            key = connection.settings.get("apiKey") if isinstance(connection.settings.get("apiKey"), str) else None
            message = str(error) if isinstance(error, AiProviderError) else "the Anthropic API could not be reached"
            return QdConnectionTesterResult(ok=False, message=scrub_key(message, key), latency_ms=round((time.monotonic() - started) * 1000))

    builder = context.builder
    if hasattr(builder, "add_connection_type"):
        builder.add_connection_type(QdConnectionTypeDescriptor(id=ANTHROPIC_CONNECTION_TYPE, title="Anthropic", kind="ai", fields=connection_fields()))
        builder.add_connection_tester(ANTHROPIC_CONNECTION_TYPE, tester)
    ai.register_provider(provider)
    return None
