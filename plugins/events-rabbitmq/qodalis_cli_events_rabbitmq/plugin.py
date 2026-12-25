"""The entry point of the events-rabbitmq plugin (``qodalis_cli.plugins``, ``builder.add_plugin``): the server's events travel over RabbitMQ, so every copy sees
the others' events (broadcast) and a group of copies acts once on each event, with retry queues and dead letters in the broker.  Messages are CloudEvents signed with
``secret`` (at least 32 characters): without the url and the secret the plugin needs configuration and the server stays on the memory transport."""

from __future__ import annotations

import os
from typing import Any

from fastapi import APIRouter

from qodalis_cli_server_abstractions import CliPluginEntryInfo
from qodalis_cli_server_abstractions.config import CliConfigSettingDefinition, CliConfigValidation

from .transport import RabbitEventTransport

plugin = CliPluginEntryInfo(id="events-rabbitmq", package="qodalis-cli-server-plugin-events-rabbitmq", title="Events on RabbitMQ", icon="🐇")

order = 40


def settings() -> list[CliConfigSettingDefinition]:
    restart = {"requires_restart": True}
    return [
        CliConfigSettingDefinition(key="url", label="Broker URL", type="secret", required=True, **restart,
                                   description="amqp://user:password@host:5672 (amqps:// for TLS); kept as a secret, never returned. Default: the environment variable QCLI_RABBITMQ_URL"),
        CliConfigSettingDefinition(key="secret", label="Signing secret", type="secret", required=True, **restart,
                                   description="Signs every event message (HMAC-SHA256) so a copy never acts on a message it did not get from a copy of this server; at least 32 characters, "
                                               "the same on every copy. Default: the environment variable QCLI_EVENTS_SECRET"),
        CliConfigSettingDefinition(key="exchange", label="Exchange", type="string", default="qcli.events", validation=CliConfigValidation(max=100), **restart,
                                   description="The topic exchange (and the prefix of the queues). Default qcli.events, or qcli.events.<id> with a deployment id (QCLI_DEPLOYMENT_ID). "
                                               "Every deployment that shares this broker needs its own"),
        CliConfigSettingDefinition(key="prefetch", label="Prefetch", type="number", default=10, validation=CliConfigValidation(min=1, max=200), **restart,
                                   description="Deliveries of a group one copy handles at the same time when the group sets no limit of its own"),
    ]


def events_exchange(setting: str, deployment_id: str = "") -> str:
    """The exchange: the setting when given, else ``qcli.events`` with the deployment id (``qcli.events.<id>``) when there is one."""
    if setting and setting != "qcli.events":
        return setting
    return f"qcli.events.{deployment_id}" if deployment_id else "qcli.events"


class _TransportPlugin:
    """A plugin result without routes: the server takes the transport from it (``event_transport``)."""

    prefix = "/events-rabbitmq"
    cli_routes = False

    def __init__(self, transport: RabbitEventTransport) -> None:
        self.router = APIRouter()
        self.event_transport = transport


async def create_plugin(context: Any) -> Any:
    provider = await context.settings(title="Events on RabbitMQ", description="The broker the server's events travel over", settings=settings())

    def text(key: str) -> str:
        return str(provider.value("settings", key) or "").strip()

    url = text("url") or os.environ.get("QCLI_RABBITMQ_URL", "").strip()
    secret = text("secret") or os.environ.get("QCLI_EVENTS_SECRET", "").strip()
    if not url or len(secret) < 32:
        context.logger.warning("events-rabbitmq: %s: the events stay in memory",
                               "no broker url (setting url or QCLI_RABBITMQ_URL)" if not url else "the signing secret (setting secret or QCLI_EVENTS_SECRET) must be at least 32 characters")
        missing = provider.missing_required()
        return context.needs_configuration(missing or ["url" if not url else "secret"])
    prefetch = provider.value("settings", "prefetch")
    options: dict[str, Any] = {"exchange": events_exchange(text("exchange"), getattr(context, "deployment_id", "") or "")}
    if isinstance(prefetch, (int, float)) and prefetch > 0:
        options["prefetch"] = int(prefetch)
    if context.options.get("driver") is not None:
        options["driver"] = context.options["driver"]
    return _TransportPlugin(RabbitEventTransport(url, secret, **options))
