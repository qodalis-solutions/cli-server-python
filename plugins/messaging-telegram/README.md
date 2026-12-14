# qodalis-cli-server-plugin-messaging-telegram

Telegram bot provider for the Qodalis CLI messaging plugin. Channel `chat`; the recipients are chat ids.

Install it next to the messaging plugin: the provider type `telegram` is found through the entry point group
`qodalis_cli.messaging.providers`. Settings: `botToken` (secret, from @BotFather) and an optional `baseUrl`
(default `https://api.telegram.org`, for tests). `data.parseMode` (`Markdown`, `MarkdownV2`, `HTML`) sets the parse mode.
