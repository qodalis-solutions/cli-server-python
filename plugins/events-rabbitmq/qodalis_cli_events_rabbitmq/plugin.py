"""The entry point of the events-rabbitmq plugin (``qodalis_cli.plugins``, ``builder.add_plugin``): the server's events travel over RabbitMQ, so every copy sees
the others' events (broadcast) and a group of copies acts once on each event, with retry queues and dead letters in the broker.  Messages are CloudEvents signed with
``secret`` (at least 32 characters): without the url and the secret the plugin needs configuration and the server stays on the memory transport."""

from __future__ import annotations

import os
from typing import Any

from fastapi import APIRouter

from qodalis_cli_server_abstractions import CliPluginEntryInfo
from qodalis_cli_server_abstractions.config import CliConfigSettingDefinition, CliConfigValidation

from .transport import GroupStateStore, RabbitEventTransport

plugin = CliPluginEntryInfo(id="events-rabbitmq", package="qodalis-cli-server-plugin-events-rabbitmq", title="Events on RabbitMQ", icon="🐇", optional={"databases": "*"})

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
                                   description="The topic exchange (and the prefix of the queues). Default qcli.events.<id> (the deployment id, QCLI_DEPLOYMENT_ID, is `default` when not set). "
                                               "Every deployment that shares this broker needs its own"),
        CliConfigSettingDefinition(key="scheduleDatabase", label="Database for delayed events", type="string", default="", validation=CliConfigValidation(max=64), **restart,
                                   description="The name of a database of the databases plugin where delayed events (publish with a delay) wait until they are due. Without one, a delayed "
                                               "publish is refused (409 delay_needs_database)"),
        CliConfigSettingDefinition(key="prefetch", label="Prefetch", type="number", default=10, validation=CliConfigValidation(min=1, max=200), **restart,
                                   description="Deliveries of a group one copy handles at the same time when the group sets no limit of its own"),
    ]


def events_exchange(setting: str, deployment_id: str = "") -> str:
    """The exchange: the setting when given, else ``qcli.events.<id>`` (the deployment id is ``default`` without the option, contract 25)."""
    if setting and setting != "qcli.events":
        return setting
    return f"qcli.events.{deployment_id or 'default'}"


def group_state_store(store: Any, plugin_id: str) -> GroupStateStore:
    """The paused groups kept in the plugins' config store (contract 28.2 and 30): one entry per group (``paused.<group>``), read at start and every 60 s,
    written on a pause or resume.  ``durable`` is false when that store is in memory, so the answer of a pause tells the person it does not survive a restart."""
    prefix = "paused."

    class _Store:
        durable = getattr(store, "source", "runtime") != "runtime"

        async def read(self) -> list:
            values = (await store.read(plugin_id, "groups")).values
            return [key[len(prefix):] for key, value in values.items() if key.startswith(prefix) and value is True]

        async def set(self, group: str, paused: bool) -> None:
            await store.write(plugin_id, "groups", {f"{prefix}{group}": True if paused else None})

    return _Store()  # type: ignore[return-value]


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
    # Delayed events wait in a table of a database of the databases plugin (contract 28.1); there is no broker-side delay scheme
    schedule_database = text("scheduleDatabase")
    if schedule_database:
        databases = context.services.get("databases")
        runner = databases.database(schedule_database) if databases is not None else None
        if runner is None:
            context.logger.warning("events-rabbitmq: the databases plugin has no database named %s: delayed events are refused", schedule_database)
        else:
            from qodalis_cli_databases import CliMigrationRunner, CliMigrationDatabaseOptions, CliMigrationRunOptions, DatabaseScheduledEventStore, scheduled_events_migrations

            source = scheduled_events_migrations(runner.options.table_prefix, runner.options.schema, runner.options.tables)
            try:
                runner.add_source(source)
            except ValueError:
                pass  # already added
            own = CliMigrationRunner(f"{schedule_database}:scheduled", CliMigrationDatabaseOptions(
                runner.options.connection, table_prefix=runner.options.table_prefix, schema=runner.options.schema, tables=runner.options.tables))
            own.add_source(source)
            state: dict[str, Any] = {}

            async def ready() -> None:
                if "task" not in state:
                    async def up() -> None:
                        run = await own.up(CliMigrationRunOptions(trigger="startup", wait=True))
                        if getattr(run, "status", None) == "failed":
                            raise RuntimeError(f"scheduled events schema: {getattr(run, 'error', '')}")

                    import asyncio

                    state["task"] = asyncio.ensure_future(up())
                await state["task"]

            try:
                await ready()
            except Exception as err:  # noqa: BLE001
                context.logger.warning("events-rabbitmq: the scheduled events table is not ready: %s", err)
            options["scheduled_events"] = DatabaseScheduledEventStore(
                runner.options.connection, runner.options.table_prefix, runner.options.schema, runner.options.tables, ready)
    # The paused groups live in the plugins' settings store, one entry per group (contract 30)
    settings_store = getattr(context, "settings_file", None)
    if settings_store is not None:
        options["group_states"] = group_state_store(settings_store, plugin.id)
    if context.options.get("driver") is not None:
        options["driver"] = context.options["driver"]
    return _TransportPlugin(RabbitEventTransport(url, secret, **options))
