"""The messaging plugin's entry point (``qodalis_cli.plugins``, ``builder.add_plugin``): ``ICliMessaging.send`` with queued,
retried delivery and failover, templates, the delivery log, suppressions and provider webhooks, with the Console's Messaging
page, the ``messaging`` commands, MCP tools and the admin API (``/api/v1/qcli/messaging``).  With a ``database`` setting the data
is kept in that database of the databases plugin (``QcliMessage*`` tables), else in memory.  Other plugins use it as
``context.services.get("messaging")``; provider packages (``messaging-smtp`` ...) are found by themselves."""

from __future__ import annotations

from typing import Any

from qodalis_cli_server_abstractions import CliPluginEntryInfo
from qodalis_cli_server_abstractions.config import CliConfigConnectionDeclaration, CliConfigSettingDefinition, CliConfigValidation, add_config_hints
from qodalis_cli_server_abstractions.connections import chosen_sql_name

from .builder import CliMessagingBuilder

plugin = CliPluginEntryInfo(
    id="messaging", package="qodalis-cli-server-plugin-messaging", title="Messaging", icon="✉️",
    optional={"databases": "*"},
)


def _settings() -> list[CliConfigSettingDefinition]:
    restart = {"requires_restart": True}
    return [
        CliConfigSettingDefinition(key="database", label="Database", type="connection", requires_restart=True,
                                   description="The database that keeps the messages; empty: the default SQL connection; None: in memory (lost on a restart)",
                                   connection=CliConfigConnectionDeclaration(kind="sql", optional=True, none_label="None (in memory)", legacy={"emptyMeans": "none"})),
        CliConfigSettingDefinition(key="secret", label="Secret", description="Encrypts stored provider secrets and signs unsubscribe links; keep it the same across restarts",
                                   type="secret", default="", validation=CliConfigValidation(max=200)),
        CliConfigSettingDefinition(key="publicUrl", label="Public URL",
                                   description="https://api.example.com: the unsubscribe links of marketing email start with it",
                                   type="string", default="", validation=CliConfigValidation(max=500)),
        CliConfigSettingDefinition(key="perRecipientPerHour", label="Messages per recipient per hour",
                                   description="Per channel and address; transactional high-priority messages are exempt; 0 turns the limit off",
                                   type="number", default=20, validation=CliConfigValidation(min=0, max=100000)),
        CliConfigSettingDefinition(key="retentionDays", label="Retention (days)",
                                   description="Delivered, sent and failed messages older than this are deleted daily",
                                   type="number", default=90, validation=CliConfigValidation(min=1, max=3650)),
        CliConfigSettingDefinition(key="maxAttachmentBytes", label="Largest attachments (bytes)",
                                   description="The most decoded bytes of attachments one message takes (10485760 = 10 MB); a send over it is refused with attachments_too_large",
                                   type="number", default=10485760, validation=CliConfigValidation(min=1, max=104857600)),
        CliConfigSettingDefinition(key="providerTimeoutSeconds", label="Provider timeout (seconds)",
                                   description="The time limit of every call to a provider; a timeout is a temporary error",
                                   type="number", default=30, validation=CliConfigValidation(min=1, max=300), **restart),
        CliConfigSettingDefinition(key="devProvider", label="Development provider",
                                   description="console: log every message; capture: keep it in the capture inbox; empty: none (add providers in the Console or code)",
                                   type="enum", default="", validation=CliConfigValidation(options=["", "console", "capture"])),
    ]


def settings() -> list[CliConfigSettingDefinition]:
    """The settings with the hints of the form: groups, units, placeholders, visibility and choices (keys, defaults and stored values unchanged)."""
    return add_config_hints(_settings(), {
        "publicUrl": {"placeholder": "https://api.example.com"},
        "perRecipientPerHour": {"unit": "messages"},
        "retentionDays": {"unit": "days"},
        "maxAttachmentBytes": {"unit": "bytes"},
        "providerTimeoutSeconds": {"unit": "seconds"},
    })


def legacy_settings() -> list[CliConfigSettingDefinition]:
    """The settings of a server without connections (a host that loads the plugin before the connections service exists): the database is a name."""
    return [CliConfigSettingDefinition(key="database", label="Database",
                                   description="The name of a database of the databases plugin that keeps the messages; empty: in memory (lost on a restart)",
                                   type="string", default="", validation=CliConfigValidation(max=64), requires_restart=True) if s.key == "database" else s for s in settings()]


async def create_plugin(context: Any) -> Any:
    provider = await context.settings(title="Messaging", description="Email, SMS, push and chat through providers", settings=settings() if getattr(context, "connections", None) is not None else legacy_settings())

    def text(key: str) -> str:
        return str(provider.value("settings", key) or "").strip()

    def number(key: str) -> Any:
        value = provider.value("settings", key)
        return value if isinstance(value, (int, float)) and not isinstance(value, bool) else None

    builder = CliMessagingBuilder().set_audit(context.audit).set_logger(context.logger)
    # The connection the setting names (empty: the default SQL one; none: no database); a server without connections reads the old name
    named = text("database")
    database = chosen_sql_name(getattr(context, "connections", None), named)
    if database and not named and not (context.options.get("databases") or context.services.has("databases")):
        context.logger.warning("messaging: the databases plugin is not loaded: the messages stay in memory")
        database = ""
    if database:
        databases = context.options.get("databases") or context.services.get("databases")
        if databases is None:
            return context.needs_configuration("the databases plugin (install databases, or add it before messaging)")
        builder.use_database(databases, database)
    if text("secret"):
        builder.secret(text("secret"))
    if text("publicUrl"):
        builder.public_url(text("publicUrl"))
    if number("perRecipientPerHour") is not None:
        builder.per_recipient_per_hour(int(number("perRecipientPerHour")))
    if number("retentionDays"):
        builder.retention_days(int(number("retentionDays")))
    if number("maxAttachmentBytes"):
        builder.max_attachment_bytes(int(number("maxAttachmentBytes")))
    if number("providerTimeoutSeconds"):
        builder.provider_timeout(float(number("providerTimeoutSeconds")))
    if text("devProvider") in ("console", "capture"):
        builder.dev_provider(text("devProvider"))
    scheduler = context.services.get("jobs.scheduler") if context.services.has("jobs.scheduler") else None
    if scheduler is not None:
        builder.use_jobs(scheduler)
    resolver = context.options.get("recipient_resolver") or context.options.get("recipientResolver")
    if callable(resolver):
        builder.set_recipient_resolver(resolver)
    configure = context.options.get("configure")
    if callable(configure):
        configure(builder)
    result = builder.build()
    bus = getattr(context, "event_bus", None)
    if bus is not None:
        result.service.event_bus = bus
    context.services.set("messaging", result.service)
    # The flow step messaging.send, for the flows plugin (read when it mounts and on server:plugins-changed)
    from .flow_steps import create_messaging_flow_steps

    context.services.set("flows.steps:messaging", create_messaging_flow_steps(result.service))
    await result.start()
    return result
