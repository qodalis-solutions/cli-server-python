# qodalis-cli-server-plugin-messaging-telegram

Telegram bot provider for the Qodalis CLI messaging plugin. Channel `chat`; the recipients are chat ids.

Install it next to the messaging plugin: the provider type `telegram` is found through the entry point group
`qodalis_cli.messaging.providers`. Settings: `botToken` (secret, from @BotFather) and an optional `baseUrl`
(default `https://api.telegram.org`, for tests). `data.parseMode` (`Markdown`, `MarkdownV2`, `HTML`) sets the parse mode.

Attachments are supported: after the text message, one `sendDocument` (multipart, `chat_id` and `document` with the file name and type) per attachment, to each chat; a failure is handled like the text's (permanent errors suppress the chat, 429 honours `retry_after`). A temporary failure of a file retries the whole message, so the text can arrive twice. Telegram bots send files up to 50 MB; `maxAttachmentBytes` (10 MB) applies first.
