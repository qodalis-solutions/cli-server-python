# qodalis-cli-server-plugin-messaging-smtp

SMTP email provider for the Qodalis CLI messaging plugin (`qodalis-cli-server-plugin-messaging`). Install it and the messaging plugin
finds it through the `qodalis_cli.messaging.providers` entry point; create a provider of type `smtp` with the settings `host`, `port`
(587), `security` (`none`, `starttls` (default, refuses to send without the upgrade) or `tls`), `user`, `password`, `from` and
`rejectUnauthorized`. Built on `aiosmtplib`, so nothing blocks the event loop.

Errors: 4xx replies, network errors and a refused login are temporary; 550, 551 and 553 recipient refusals are permanent and name the
invalid addresses (suppression); other 5xx replies are permanent without suppression.

Attachments are supported (MIME parts with the file name, the decoded bytes and the content type); the messaging plugin's `maxAttachmentBytes` setting (10 MB) limits their size, and your SMTP server may limit the message more.
