"""The entry point of the events-rabbitmq plugin (``qodalis_server.plugins``, ``builder.add_plugin``): the server's events travel over RabbitMQ, so every copy sees
the others' events (broadcast) and a group of copies acts once on each event, with retry queues and dead letters in the broker.  Messages are CloudEvents signed with
``secret`` (at least 32 characters): without the url and the secret the plugin needs configuration and the server stays on the memory transport.  The broker
is a connection of kind ``rabbitmq``: the one the setting ``connection`` names, else the environment variable ``QD_RABBITMQ_URL``, else the default RabbitMQ
connection.  A host that loads the plugin before the connections service exists keeps the old setting ``url``."""

from __future__ import annotations

import os
from typing import Any

from fastapi import APIRouter

from qodalis_server_abstractions import QdPluginEntryInfo
from qodalis_server_abstractions.config import QdConfigConnectionDeclaration, QdConfigSettingDefinition, QdConfigValidation, add_config_hints
from qodalis_server_abstractions.connections import QdConnectionTesterResult, chosen_sql_name, scrub_connection_message
from qodalis_server_abstractions.connection_errors import connection_target, describe_connection_error, preflight_connection

from .transport import RabbitEventTransport

plugin = QdPluginEntryInfo(id="events-rabbitmq", package="qodalis-server-plugin-events-rabbitmq", title="Events on RabbitMQ", icon="🐇", optional={"databases": "*"})

order = 40


def _settings() -> list[QdConfigSettingDefinition]:
    restart = {"requires_restart": True}
    return [
        QdConfigSettingDefinition(key="connection", label="Broker", type="connection", required=True, **restart,
                                   description="The RabbitMQ connection (kind rabbitmq). Empty: the environment variable QD_RABBITMQ_URL, else the default RabbitMQ connection",
                                   connection=QdConfigConnectionDeclaration(kind="rabbitmq", optional=True, none_label="None (the events stay in memory)", legacy={"from": "url", "type": "rabbitmq"})),
        QdConfigSettingDefinition(key="secret", label="Signing secret", type="secret", required=True, **restart,
                                   description="Signs every event message (HMAC-SHA256) so a copy never acts on a message it did not get from a copy of this server; at least 32 characters, "
                                               "the same on every copy. Default: the environment variable QD_EVENTS_SECRET"),
        QdConfigSettingDefinition(key="exchange", label="Exchange", type="string", default="qd.events", validation=QdConfigValidation(max=100), **restart,
                                   description="The topic exchange (and the prefix of the queues). Default qd.events.<id> (the deployment id, QD_DEPLOYMENT_ID, is `default` when not set). "
                                               "Every deployment that shares this broker needs its own"),
        QdConfigSettingDefinition(key="scheduleDatabase", label="Database for delayed events", type="connection", requires_restart=True,
                                   description="The database where delayed events (publish with a delay) wait until they are due; empty: the default SQL connection; None: a delayed "
                                               "publish is refused (409 delay_needs_database)",
                                   connection=QdConfigConnectionDeclaration(kind="sql", optional=True, none_label="None (delayed events refused)", legacy={"emptyMeans": "none"})),
        QdConfigSettingDefinition(key="prefetch", label="Prefetch", type="number", default=10, validation=QdConfigValidation(min=1, max=200), **restart,
                                   description="Deliveries of a group one copy handles at the same time when the group sets no limit of its own"),
    ]


def settings() -> list[QdConfigSettingDefinition]:
    """The settings with the hints of the form: groups, units, placeholders, visibility and choices (keys, defaults and stored values unchanged)."""
    return add_config_hints(_settings(), {
        "exchange": {"placeholder": "qd.events.default"},
    })


def legacy_settings() -> list[QdConfigSettingDefinition]:
    """The settings of a server without connections (a host that loads the plugin before the connections service exists): the broker is a secret url, the database a name."""
    restart = {"requires_restart": True}
    old = {
        "connection": (QdConfigSettingDefinition(key="url", label="Broker URL", type="secret", required=True, **restart,
                                   description="amqp://user:password@host:5672 (amqps:// for TLS); kept as a secret, never returned. Default: the environment variable QD_RABBITMQ_URL")),
        "scheduleDatabase": (QdConfigSettingDefinition(key="scheduleDatabase", label="Database for delayed events", type="string", default="", validation=QdConfigValidation(max=64), **restart,
                                   description="The name of a database of the databases plugin where delayed events (publish with a delay) wait until they are due. Without one, a delayed "
                                               "publish is refused (409 delay_needs_database)")),
    }
    return [old.get(s.key, s) for s in settings()]


def rabbitmq_connection_tester(driver: Any = None, load: Any = None) -> Any:
    """What tries a RabbitMQ connection: connects with the driver and closes.  ``driver`` (or ``load()``) is a test's own."""

    async def tester(resolved: Any) -> QdConnectionTesterResult:
        if not resolved.connection_string:
            return QdConnectionTesterResult(ok=False, message="this connection has no connection string to open")
        connection = None
        try:
            module = driver if driver is not None else load() if load is not None else __import__("aio_pika")
            connection = await module.connect(resolved.connection_string, timeout=3) if driver is None else await module.connect(resolved.connection_string)
            return QdConnectionTesterResult(ok=True)
        except ImportError:
            return QdConnectionTesterResult(ok=False, message="the aio-pika package is not installed")
        except Exception as exc:  # noqa: BLE001 - a failure is a result
            return QdConnectionTesterResult(ok=False, message=scrub_connection_message(resolved, await preflight_connection(resolved) or describe_connection_error(exc, connection_target(resolved), 10)))
        finally:
            if connection is not None:
                try:
                    await connection.close()
                except Exception:  # noqa: BLE001 - the test result is what counts
                    pass

    return tester


def events_exchange(setting: str, deployment_id: str = "") -> str:
    """The exchange: the setting when given, else ``qd.events.<id>`` (the deployment id is ``default`` without the option, contract 25)."""
    if setting and setting != "qd.events":
        return setting
    return f"qd.events.{deployment_id or 'default'}"


def until_it_works(make: Any) -> Any:
    """``async def ready()``: runs ``make()`` once and shares its result; a run that failed is never remembered, so the next call tries again (a database that
    was down at start must not break delayed events until a restart)."""
    import asyncio

    state: dict[str, Any] = {}

    async def ready() -> None:
        task = state.get("task")
        if task is not None and task.done() and (task.cancelled() or task.exception() is not None):
            del state["task"]
        if "task" not in state:
            state["task"] = asyncio.ensure_future(make())
        # shielded: a caller that is cancelled must not cancel the run the others wait for
        await asyncio.shield(state["task"])

    return ready


class _TransportPlugin:
    """A plugin result without routes: the server takes the transport from it (``event_transport``)."""

    prefix = "/events-rabbitmq"
    qd_routes = False

    def __init__(self, transport: RabbitEventTransport) -> None:
        self.router = APIRouter()
        self.event_transport = transport


async def create_plugin(context: Any) -> Any:
    connections = getattr(context, "connections", None)
    provider = await context.settings(title="Events on RabbitMQ", description="The broker the server's events travel over", settings=settings() if connections is not None else legacy_settings())

    def text(key: str) -> str:
        return str(provider.value("settings", key) or "").strip()

    env = os.environ.get("QD_RABBITMQ_URL", "").strip()
    if connections is not None:
        context.builder.add_connection_tester("rabbitmq", rabbitmq_connection_tester())
        # The connection the setting names, else the environment variable, else the default RabbitMQ connection, else what an upgrade that failed left under the old key
        chosen = text("connection")
        resolved = connections.for_setting("connection") if chosen != "none" else None
        named = resolved if chosen else None
        by_default = resolved if not chosen else None
        url = (named.connection_string if named else "") or env or (by_default.connection_string if by_default else "") or str(provider.legacy_value("url") or "").strip()
    else:
        url = text("url") or env
    secret = text("secret") or os.environ.get("QD_EVENTS_SECRET", "").strip()
    if not url or len(secret) < 32:
        context.logger.warning("events-rabbitmq: %s: the events stay in memory",
                               "no broker url (setting url or QD_RABBITMQ_URL)" if not url else "the signing secret (setting secret or QD_EVENTS_SECRET) must be at least 32 characters")
        missing = provider.missing_required()
        none = not url and connections is not None and text("connection") == "none"
        return context.needs_configuration(
            ["settings.connection: no connection chosen"] if none else missing or ([("connection" if connections is not None else "url")] if not url else ["secret"]))
    prefetch = provider.value("settings", "prefetch")
    options: dict[str, Any] = {"exchange": events_exchange(text("exchange"), getattr(context, "deployment_id", "") or "")}
    if isinstance(prefetch, (int, float)) and prefetch > 0:
        options["prefetch"] = int(prefetch)
    # Delayed events wait in a table of a database of the databases plugin (contract 28.1); there is no broker-side delay scheme
    # The connection the setting names (empty: the default SQL one; none: delayed events are refused); a server without connections reads the old name
    schedule_named = text("scheduleDatabase")
    schedule_database = chosen_sql_name(connections, schedule_named, "scheduleDatabase")
    if schedule_database:
        databases = context.services.get("databases")
        runner = databases.database(schedule_database) if databases is not None else None
        if runner is None and not schedule_named and databases is None:
            pass  # a default SQL connection nobody chose and no databases plugin: delayed events stay refused, quietly
        elif runner is None:
            context.logger.warning("events-rabbitmq: the databases plugin has no database named %s: delayed events are refused", schedule_database)
        else:
            from qodalis_server_databases import QdMigrationRunner, QdMigrationDatabaseOptions, QdMigrationRunOptions, DatabaseScheduledEventStore, scheduled_events_migrations

            source = scheduled_events_migrations(runner.options.table_prefix, runner.options.schema, runner.options.tables)
            try:
                runner.add_source(source)
            except ValueError:
                pass  # already added
            own = QdMigrationRunner(f"{schedule_database}:scheduled", QdMigrationDatabaseOptions(
                runner.options.connection, table_prefix=runner.options.table_prefix, schema=runner.options.schema, tables=runner.options.tables))
            own.add_source(source)
            async def up() -> None:
                run = await own.up(QdMigrationRunOptions(trigger="startup", wait=True))
                if getattr(run, "status", None) == "failed":
                    raise RuntimeError(f"scheduled events schema: {getattr(run, 'error', '')}")

            ready = until_it_works(up)

            try:
                await ready()
            except Exception as err:  # noqa: BLE001
                context.logger.warning("events-rabbitmq: the scheduled events table is not ready: %s", err)
            options["scheduled_events"] = DatabaseScheduledEventStore(
                runner.options.connection, runner.options.table_prefix, runner.options.schema, runner.options.tables, ready)
    if context.options.get("driver") is not None:
        options["driver"] = context.options["driver"]
    return _TransportPlugin(RabbitEventTransport(url, secret, **options))
