"""The entry point of the logs-seq plugin (``qodalis_server.plugins``, ``builder.add_plugin``): the server's ``logging`` output is shipped to Seq, and (with
``readHistory``) the Console's Logs page and ``admin logs`` read their history from there through the plugin service ``logs.store``.  The Seq URL, API key (a secret),
service name and minimum level are settings read while the server starts; without a URL the plugin is ``needs-configuration`` and does nothing (no handler is
installed).  It works without the admin plugin (a worker that only writes: ``readHistory`` off).  A graceful shutdown takes the handler off and sends what is queued.

Code options that are not settings: ``queue_limit``, ``batch_size``, ``flush_interval_seconds``, ``request_timeout_seconds`` and ``transport`` (an ``httpx`` transport)."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter

from qodalis_server_abstractions import LOGS_STORE_SERVICE, QdPluginEntryInfo
from qodalis_server_abstractions.config import QdConfigSettingDefinition, QdConfigValidation
from qodalis_server_abstractions.logs import QD_LOG_LEVELS

from .options import SeqLogsOptions
from .seq_logs import start_seq_logs

plugin = QdPluginEntryInfo(id="logs-seq", package="qodalis-server-plugin-logs-seq", title="Logs on Seq", icon="📜", description="The server's logs shipped to Seq")

#: The default load order, as the .NET plugin.
order = 50


def settings() -> list[QdConfigSettingDefinition]:
    restart = {"requires_restart": True}
    return [
        QdConfigSettingDefinition(key="serverUrl", label="Seq URL", description="e.g. http://seq:5341", type="string", required=True, default="",
                                   validation=QdConfigValidation(pattern="^(|https?://\\S+)$"), **restart),
        QdConfigSettingDefinition(key="apiKey", label="API key", description="Kept as a secret, never returned", type="secret", **restart),
        QdConfigSettingDefinition(key="serviceName", label="Service name", description="Empty: the application's name", type="string", default="", **restart),
        QdConfigSettingDefinition(key="minimumLevel", label="Minimum level", type="enum", default="INFO", validation=QdConfigValidation(options=list(QD_LOG_LEVELS)), **restart),
        QdConfigSettingDefinition(key="readHistory", label="Read history", description="The Console's Logs page reads Seq", type="boolean", default=True, **restart),
    ]


class _LogsSeqPlugin:
    """A plugin result without routes: the server calls ``dispose`` on its graceful shutdown, which takes the logging handler off and sends what is queued."""

    prefix = "/logs-seq"
    qd_routes = False

    def __init__(self, handle: Any) -> None:
        self.router = APIRouter()
        self.handle = handle

    def dispose(self) -> None:
        self.handle.stop()


async def create_plugin(context: Any) -> Any:
    provider = await context.settings(title="Logs on Seq", description="The server's logs shipped to Seq", settings=settings())

    def text(key: str) -> str:
        return str(provider.value("settings", key) or "").strip()

    server_url = text("serverUrl")
    if not server_url:
        context.logger.warning("logs-seq: no Seq URL (the setting serverUrl): the logs are not shipped")
        return context.needs_configuration(provider.missing_required())
    o = context.options

    def option(name: str, default: Any) -> Any:
        value = o.get(name)
        return default if value is None else value

    handle = start_seq_logs(SeqLogsOptions(
        server_url=server_url,
        api_key=text("apiKey"),
        service_name=text("serviceName"),
        minimum_level=text("minimumLevel"),
        read_history=provider.value("settings", "readHistory") is not False,
        queue_limit=option("queue_limit", 10_000),
        batch_size=option("batch_size", 500),
        flush_interval_seconds=option("flush_interval_seconds", 2.0),
        request_timeout_seconds=option("request_timeout_seconds", 10.0),
        transport=o.get("transport"),
    ))
    # The admin plugin looks the store up at each request, so it does not matter which of the two loads first
    if handle.store is not None:
        if context.provide is not None:
            context.provide(LOGS_STORE_SERVICE, handle.store)
        else:
            context.services.set(LOGS_STORE_SERVICE, handle.store)
    return _LogsSeqPlugin(handle)
