# qodalis-cli-server-plugin-messaging

Messaging for Qodalis servers: `ICliMessaging.send` for email, push and chat through provider plugins, with queued and
retried delivery, provider failover, idempotency keys, templates per key and language, a delivery log, a suppression list, provider
webhooks and unsubscribe links — the Python port of the contract in
`web-cli/docs/superpowers/specs/2026-12-14-messaging-plugin-design.md` (the Node and .NET servers have the same API).

```python
from qodalis_cli_messaging import CliMessagingBuilder, TemplateDefault

plugin = (
    CliMessagingBuilder()
    .use_database(databases, "main")                       # or no database: in memory
    .secret("keep-me-across-restarts").public_url("https://api.example.com")
    .add_template(TemplateDefault("welcome", "email", "Hi {{ name }}", subject="Welcome {{ name | upper }}"))
    .dev_provider("capture")                               # a provider of last resort for development
    .build()
)
result.mount_plugin(jobs_plugin)   # first: the daily cleanup is a job
result.mount_plugin(plugin)
await plugin.service.send({"channel": "email", "to": ["ana@example.com"], "template": "welcome", "data": {"name": "Ana"}})
```

Other plugins take the service from `context.services.get("messaging")` (`send`, `register_template`). Added as a plugin entry
(`builder.add_plugin(messaging)`) the settings are `database`, `secret`, `publicUrl`, `perRecipientPerHour`, `retentionDays`,
`maxAttachmentBytes` (default 10485760: the most decoded bytes of attachments one message takes; a send over it is a 400 `attachments_too_large`), `providerTimeoutSeconds` and `devProvider`; `recipient_resolver` (an async `(user_id, channel) -> [address]`) and `configure(builder)` come from code.

## Attachments

`attachments: [{"name", "contentType", "content"}]` in a send gives files to a message (`MessageAttachment` is `name, content_type,
content, size`). `content` is base64 text, or (calling `send` from code) `bytes`; the service keeps it as base64 and sets `size` from
the decoded bytes: a `size` you pass is ignored. Rules, each a 400 with `{error, code, field: "attachments"}`: at most 10
attachments (`too_many_attachments`); together at most `maxAttachmentBytes` decoded (`attachments_too_large`); `name` 1 to 200
characters without `/`, `\` or control characters, `contentType` a media type (default `application/octet-stream`), `content` valid
base64 (`invalid_attachment`).

Only providers with `attachments = True` get them: `console`, `capture`, `webhook`, `smtp`, `resend` and `telegram`; `fcm` does not. A
message with attachments goes through the failover chain of the capable providers only. When providers exist for the channel and
none supports attachments (or the named `provider` does not), the send fails with `attachments_unsupported` (400); the caller
decides what to do instead (the reports plugin sends links). Check first with `service.supports_attachments(channel, provider=None)`;
`GET /providers` reports `attachments` per provider.

A message record and the log keep `attachments: [{name, contentType, size}]` only. The content is stored apart (the
`QcliMessageAttachments` table, or memory), with the message's retention, so every retry, also after a restart, sends the files
again; for push and chat, which split a send into one message per recipient, each message keeps its own copy. `POST /send` reads its
request body up to 16 MB, inside the messaging route and so only after the server's authentication let the request through (an
anonymous request is a 401 before any body is read); the other messaging routes stop at 1 MB (413). Base64 adds a third, so a
`maxAttachmentBytes` above about 11 MB cannot be reached through the API.

## Delivery

An asyncio worker (a tick every 2 s, woken by each send) delivers queued messages that are due, a batch of 50, oldest first. A worker
**claims** a row (a conditional update, locked on the databases that lock) and delivers the row it claimed; rows stuck in `sending` for
10 minutes are requeued by every process every minute.  A stored provider created, changed or deleted on one copy is read by the others at once (internal event `messaging:providers-changed`, system subscription "Reloads the stored providers"); the one-minute reload stays as the safety net. Per provider: the first try + 5 retries (30 s, 2 m, 10 m, 30 m, 2 h; a
provider's Retry-After replaces the delay), then the next provider (ascending `priority`), then `failed`. A permanent error fails at once
and suppresses the addresses the provider names (`invalidAddresses`). Provider auth errors are temporary. The message keeps its current
provider by id. Statuses: `queued`, `sending`, `sent`, `delivered`, `bounced`, `complained`, `failed`, `suppressed`, `rate_limited`,
`cancelled`; webhooks only move a message forward. Push and chat messages are split per recipient (`send` answers `{id, status, ids}`).

## Providers

`console` (logs the message, attachments by name and size only), `capture` (the fake inbox, `GET /capture`, with its attachments: names,
types and sizes in the list, the bytes at `GET /capture/{id}/attachments/{index}`, `messaging:manage`) and `webhook` (chat,
HMAC-signed JSON: `{id, channel, to, subject, text, html, data, attachments?}`, each attachment `{name, contentType, size, content}`
in base64, inside the signed body) are built in; `smtp`, `resend`, `fcm` and
`telegram` are separate packages that register their types by themselves (entry point group `qodalis_cli.messaging.providers`).
Providers are made in code (`add_provider`, read-only in the Console) or in the Console (stored; secrets sealed with AES-256-GCM
(`enc1:`) when a `secret` is set, masked as `••••` + the last 4 characters of secrets of 12+ characters; changing an endpoint setting
needs the secrets again; stored providers never read files). A provider package implements `ProviderType(type, title, channels, settings,
create)`; `create(id, settings, deps)` raises `ProviderSettingsError(field)` and returns an object with `id`, `type`, `channels`,
`async send(OutboundMessage) -> ProviderSendResult` and optionally `parse_webhook(request)`, `async test()` and `attachments = True`
(says `send` handles `message.attachments`). `deps.http` is the
shared `httpx.AsyncClient` (tests give one over `httpx.MockTransport`).

## Templates

`{{ name }}` / `{{ a.b }}` (HTML-escaped in `html`), `{{{ raw }}}`, `{{#if x}}…{{else}}…{{/if}}`, `{{#each xs}}{{ this.y }}{{/each}}`,
filters `number:2`, `date:'yyyy-MM-dd'`, `upper`, `lower`. A syntax error is `400 {error, field, position, line, column}`. Lookup:
(key, channel, language), then the base language, then `en`; an override (stored) beats the default (code); the version starts at 1 and
counts saves.

## API

`/api/v1/qcli/messaging`: `POST /send` (202), `GET /messages`, `GET /messages/{id}`, `POST /messages/{id}/retry|cancel`, `GET /stats`,
`GET /templates`, `GET|PUT|DELETE /templates/{key}/{channel}/{language}`, `POST /templates/preview|test`, `GET|POST /providers`,
`PUT|DELETE /providers/{id}`, `POST /providers/{id}/test`, `GET|POST /suppressions`, `DELETE /suppressions/{channel}/{address}`,
`GET|DELETE /capture`, `GET /capture/{id}/attachments/{index}` (`messaging:manage`: the attachment's bytes). Errors are `{error, code?, field?,
position?}`. Permissions `messaging:send`, `messaging:read` (log, stats, capture; addresses masked, no bodies, no error
text), `messaging:manage` (everything visible, templates, retry, cancel), `messaging:admin` (providers, suppressions). Anonymous, under
`/api/qcli/messaging`: `POST /webhooks/{providerId}` (the provider verifies the signature on the raw body) and `GET|POST /unsubscribe?t=`.
Event `messaging:status` `{id, channel, status}` (audience `messaging:read`). Audit: `messaging.send`, `messaging.template.*`,
`messaging.provider.*`, `messaging.suppression.*`, `messaging.retry`, `messaging.cancel`.

## Terminal commands

`messaging send --channel email --to x@y [--template k --data '{...}' | --subject --text]`, `messaging log [--status failed] [--json]`,
`messaging show <id>`, `messaging retry <id>`, `messaging providers list|test <id>`, `messaging templates list|preview <key> --channel
--language --data`, `messaging suppress list|add|rm`. MCP tools: `messaging_send`, `messaging_log`, `messaging_message`, `messaging_providers`.

## Tests

`tests/test_messaging_*.py` (memory and SQLite). `MESSAGING_TEST_PG`, `MESSAGING_TEST_MYSQL` and `MESSAGING_TEST_MSSQL` (connection
strings) add the real databases to the store matrix; every test gets tables of its own and drops them.

## Health

Every provider that reaches outside the process (every type but `console` and `capture`) is listed in the server's health list at start as `messaging:<provider id>` (name `Messaging: <id>`, description `<type> provider`): `unknown` until its first send, `ok` after a send the provider accepted, `failing` after a temporary error (a permanent one is about the message, not the provider). The entry leaves the list when the provider is deleted or the plugin stops.
