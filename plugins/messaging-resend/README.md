# qodalis-cli-server-plugin-messaging-resend

Resend email provider for the Qodalis CLI messaging plugin. Install it next to `qodalis-cli-server-plugin-messaging`; the
plugin finds the `resend` provider type through the `qodalis_cli.messaging.providers` entry point.

Settings: `apiKey` (secret), `from`, `webhookSecret` (secret, the Svix `whsec_...` signing secret) and `baseUrl`
(default `https://api.resend.com`). The webhook URL is `/api/qcli/messaging/webhooks/<provider id>`.

Attachments are supported (Resend's `attachments: [{ filename, content (base64), content_type }]`); the messaging plugin's `maxAttachmentBytes` setting (10 MB) limits their size (Resend itself takes up to 40 MB per email).
