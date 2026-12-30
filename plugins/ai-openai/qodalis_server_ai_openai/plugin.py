"""The entry point of the ai-openai plugin (``qodalis_server.plugins``, ``builder.add_plugin``): the OpenAI-compatible model provider for the ai plugin.  It adds
the connection type ``openai`` (kind ``ai``: an API key, a base URL and, advanced, an organization and an Azure API version), the tester of that type and the
provider on the shared ``ai`` service.  It has no settings of its own: the model is chosen in the ai plugin.  The code option ``http_client`` (an
``httpx.AsyncClient``) replaces the one the provider makes for each call (tests)."""

from __future__ import annotations

import time
from typing import Any

from qodalis_server_abstractions import QdPluginEntryInfo
from qodalis_server_abstractions.config import QdConfigSettingDefinition
from qodalis_server_abstractions.connections import QdConnectionTesterResult, QdConnectionTypeDescriptor
from qodalis_server_ai.model import AiProviderError

from .provider import OPENAI_DEFAULT_BASE_URL, list_openai_models, openai_provider, scrub_key

#: The plugin, for ``builder.add_plugin`` (the Plugin store's record says it for an installed copy).
plugin = QdPluginEntryInfo(id="ai-openai", package="qodalis-server-plugin-ai-openai", title="AI: OpenAI", icon="🤖", requires={"ai": "*"})

#: After the ai plugin (66), whose service it registers on.
order = 67

OPENAI_CONNECTION_TYPE = "openai"


def connection_fields() -> list[QdConfigSettingDefinition]:
    return [
        QdConfigSettingDefinition(key="apiKey", label="API key", type="secret", placeholder="sk-...",
                                  description="The key of the API (platform.openai.com, or the key of the Azure resource). It is sent to the base URL below. Empty for a local server that takes none"),
        QdConfigSettingDefinition(key="baseUrl", label="Base URL", type="url", default=OPENAI_DEFAULT_BASE_URL, placeholder=OPENAI_DEFAULT_BASE_URL, endpoint=True,
                                  description="Where the API is reached. Set it for an endpoint that copies the API (a local server, a gateway) or for Azure OpenAI (the deployment URL, with the API version below)"),
        QdConfigSettingDefinition(key="organization", label="Organization", type="string", advanced=True,
                                  description="The OpenAI organization (org-...) the usage is billed to; empty: the default one of the key"),
        QdConfigSettingDefinition(key="apiVersion", label="API version", type="string", advanced=True,
                                  description="Azure OpenAI only: the api-version of the requests, for example 2024-10-21. When set the key is sent in the api-key header"),
    ]


async def create_plugin(context: Any) -> Any:
    ai = context.services.get("ai") if context.services is not None and context.services.has("ai") else None
    if ai is None:
        raise RuntimeError("the ai plugin is not loaded: add it before ai-openai")
    client = context.options.get("http_client")
    provider = openai_provider(http_client=client)

    async def tester(connection: Any) -> QdConnectionTesterResult:
        started = time.monotonic()
        try:
            models = await list_openai_models(connection, client)
            return QdConnectionTesterResult(ok=True, message=f"{len(models)} model{'' if len(models) == 1 else 's'} available", latency_ms=round((time.monotonic() - started) * 1000))
        except Exception as error:  # noqa: BLE001 - a failure is a result
            key = connection.settings.get("apiKey") if isinstance(connection.settings.get("apiKey"), str) else None
            message = str(error) if isinstance(error, AiProviderError) else "the API could not be reached"
            return QdConnectionTesterResult(ok=False, message=scrub_key(message, key), latency_ms=round((time.monotonic() - started) * 1000))

    builder = context.builder
    if hasattr(builder, "add_connection_type"):
        builder.add_connection_type(QdConnectionTypeDescriptor(id=OPENAI_CONNECTION_TYPE, title="OpenAI", kind="ai", fields=connection_fields()))
        builder.add_connection_tester(OPENAI_CONNECTION_TYPE, tester)
    ai.register_provider(provider)
    return None
