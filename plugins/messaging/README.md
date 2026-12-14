# qodalis-cli-server-plugin-messaging

Messaging for Qodalis CLI servers: `ICliMessaging.send` for email, push and chat through provider plugins, with queued and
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
`providerTimeoutSeconds` and `devProvider`; `recipient_resolver` (an async `(user_id, channel) -> [address]`) and `configure(builder)` come from code.

## Delivery

An asyncio worker (a tick every 2 s, woken by each send) delivers queued messages that are due, a batch of 50, oldest first. A worker
**claims** a row (a conditional update, locked on the databases that lock) and delivers the row it claimed; rows stuck in `sending` for
10 minutes are requeued by every process every minute. Per provider: the first try + 5 retries (30 s, 2 m, 10 m, 30 m, 2 h; a
provider's Retry-After replaces the delay), then the next provider (ascending `priority`), then `failed`. A permanent error fails at once
and suppresses the addresses the provider names (`invalidAddresses`). Provider auth errors are temporary. The message keeps its current
provider by id. Statuses: `queued`, `sending`, `sent`, `delivered`, `bounced`, `complained`, `failed`, `suppressed`, `rate_limited`,
`cancelled`; webhooks only move a message forward. Push and chat messages are split per recipient (`send` answers `{id, status, ids}`).

## Providers

`console`, `capture` (the fake inbox, `GET /capture`) and `webhook` (chat, HMAC-signed JSON) are built in; `smtp`, `resend`, `fcm` and
`telegram` are separate packages that register their types by themselves (entry point group `qodalis_cli.messaging.providers`).
Providers are made in code (`add_provider`, read-only in the Console) or in the Console (stored; secrets sealed with AES-256-GCM
(`enc1:`) when a `secret` is set, masked as `••••` + the last 4 characters of secrets of 12+ characters; changing an endpoint setting
needs the secrets again; stored providers never read files). A provider package implements `ProviderType(type, title, channels, settings,
create)`; `create(id, settings, deps)` raises `ProviderSettingsError(field)` and returns an object with `id`, `type`, `channels`,
`async send(OutboundMessage) -> ProviderSendResult` and optionally `parse_webhook(request)` and `async test()`. `deps.http` is the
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
`GET|DELETE /capture`. Permissions `messaging:send`, `messaging:read` (log, stats, capture; addresses masked, no bodies, no error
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
