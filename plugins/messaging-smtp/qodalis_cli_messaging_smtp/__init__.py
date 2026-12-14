"""SMTP email provider for the Qodalis CLI messaging plugin (port of the Node ``@qodalis/cli-server-plugin-messaging-smtp``)."""

from .provider import PROVIDER_TYPE, SmtpProvider, SmtpSettings, smtp_settings_of, to_provider_error

__all__ = ["PROVIDER_TYPE", "SmtpProvider", "SmtpSettings", "smtp_settings_of", "to_provider_error"]
