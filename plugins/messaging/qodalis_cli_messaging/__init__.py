"""Qodalis CLI messaging plugin: ``ICliMessaging.send`` with queued, retried delivery and provider failover, idempotency keys,
templates per type and language with a safe variable syntax, a delivery log, a suppression list, provider webhooks, the admin API,
terminal commands, MCP tools and the Console page.  Providers: ``console``, ``capture`` and ``webhook`` are built in; ``smtp``,
``resend``, ``fcm`` and ``telegram`` are separate packages."""

from __future__ import annotations

#: The package's icon on the Qodalis Console's plugins page (``CliInstalledPlugin.icon``).
__plugin_icon__ = "✉️"

from .builder import CLEANUP_JOB_ID, MESSAGING_PERMISSION_ENTRIES, CliMessagingBuilder, CliMessagingPlugin, discover_provider_types
from .builtin_providers import BUILTIN_PROVIDER_TYPES, CAPTURE_PROVIDER_TYPE, CONSOLE_PROVIDER_TYPE, WEBHOOK_PROVIDER_TYPE
from .commands import CliMessagingCommandProcessor
from .console_page import MESSAGING_CONSOLE_PAGE, MESSAGING_CONSOLE_PREFIX, messaging_page
from .controller import create_messaging_router
from .memory_store import MemoryMessagingStore
from .model import (BACKOFF_SECONDS, CHANNELS, DEFAULT_MAX_ATTACHMENT_BYTES, MAX_ATTACHMENTS, MessageAttachment, MESSAGING_ADMIN, MESSAGING_MANAGE, MESSAGING_MIGRATION_SOURCE, MESSAGING_PREFIX,
                    MESSAGING_PUBLIC_PREFIX, MESSAGING_READ, MESSAGING_SEND, MESSAGING_STATUS_EVENT, ICliMessageProvider,
                    MessagingError, OutboundMessage, ProviderDeps, ProviderError, ProviderSendResult, ProviderSettingDefinition,
                    ProviderSettingsError, ProviderType, ProviderWebhookEvent, ProviderWebhookRequest)
from .public_controller import create_public_messaging_router
from .service import SYSTEM_CALLER, MessagingCaller, MessagingService, TemplateDefault
from .store import MessageQuery, MessagingStore
from .template import TemplateSyntaxError, check_template, compile_template, render_template

__all__ = [
    "BACKOFF_SECONDS", "BUILTIN_PROVIDER_TYPES", "DEFAULT_MAX_ATTACHMENT_BYTES", "MAX_ATTACHMENTS", "MessageAttachment", "CAPTURE_PROVIDER_TYPE", "CHANNELS", "CLEANUP_JOB_ID", "CONSOLE_PROVIDER_TYPE",
    "CliMessagingBuilder", "CliMessagingCommandProcessor", "CliMessagingPlugin", "ICliMessageProvider", "MESSAGING_ADMIN",
    "MESSAGING_CONSOLE_PAGE", "MESSAGING_CONSOLE_PREFIX", "MESSAGING_MANAGE", "MESSAGING_MIGRATION_SOURCE",
    "MESSAGING_PERMISSION_ENTRIES", "MESSAGING_PREFIX", "MESSAGING_PUBLIC_PREFIX", "MESSAGING_READ", "MESSAGING_SEND",
    "MESSAGING_STATUS_EVENT", "MemoryMessagingStore", "MessageQuery", "MessagingCaller", "MessagingError", "MessagingService",
    "MessagingStore", "OutboundMessage", "ProviderDeps", "ProviderError", "ProviderSendResult", "ProviderSettingDefinition",
    "ProviderSettingsError", "ProviderType", "ProviderWebhookEvent", "ProviderWebhookRequest", "SYSTEM_CALLER", "TemplateDefault",
    "TemplateSyntaxError", "WEBHOOK_PROVIDER_TYPE", "check_template", "compile_template", "create_messaging_router",
    "create_public_messaging_router", "discover_provider_types", "messaging_page", "render_template",
]
