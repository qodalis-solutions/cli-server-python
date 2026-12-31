# qodalis-server-plugin-ai

The AI assistant of the Qodalis server for Python. A person with the permission `ai:use` writes a request in plain language (in the Console panel, the Console page
`/x/ai` or the terminal command `ai`) and the server carries it out with its own tools and commands, **as that person**. Nothing changes without the
person's approval of the real arguments.

This is the core plugin: the provider contract and the registry the provider plugins join, the conversation loop, the approvals, the
stores, the HTTP API at `/api/v1/qd/ai`, the budgets and the settings. The model itself comes from a provider plugin: `qodalis-server-plugin-ai-anthropic`, `-ai-openai` or
`-ai-ollama`.

## Install

```bash
pip install qodalis-server-plugin-ai qodalis-server-plugin-ai-anthropic   # or -ai-openai, or -ai-ollama
```

Both load by themselves once installed (the `qodalis_server.plugins` entry point). In code:

```python
from qodalis_server import QdServerOptions, create_qd_server
from qodalis_server_ai import plugin as ai_entry
from qodalis_server_ai_anthropic import plugin as anthropic_entry

create_qd_server(QdServerOptions(configure=lambda b: (b.add_plugin(ai_entry, {"database": "main"}), b.add_plugin(anthropic_entry))))
```

1. Add the core plugin and one provider plugin.
2. In the Console, create a connection of the provider's type (kind `ai`) and, on the plugin's settings, choose it and a `model` that supports tools.
   Without a connection and a model the plugin is `needs-configuration`: as for every plugin it is not loaded (its routes answer 404, the Plugins page says "needs configuration"); it loads after the settings are saved and the server is restarted. `GET /status` answers `configured: false` only from a loaded plugin whose connection later stops resolving.
3. Give the people who may use it the permission `ai:use`. The plugin has no preselected group.

Add the databases plugin first to keep conversations in a database (tables `QdAiConversations`, `QdAiMessages`, `QdAiApprovals`, `QdAiEvents`, `QdAiUsage`,
migration source `qd-ai`). Without a database they are kept in memory and lost on a restart; an attention notice says so. The users plugin is optional:
**on a server without an auth provider the assistant is as open as the rest of that server.** All conversations belong to the anonymous administrator and
no permission is checked.

## Permissions

| Permission | Allows |
|---|---|
| `ai:use` | Talk to the assistant, see one's own conversations and usage. Every route of the API needs it. |
| `ai:admin` | See which model provider and model the assistant uses, list the provider's models (`GET /models`). Without it no response names a provider, a model, a URL or a key. |
| `ai:audit` | Read other people's conversations and the usage of everyone. |

A tool call runs with the person's own permissions. A permission lost in the middle of a conversation is lost for the next call. A turn that outlives the
request is checked again before every model call and tool call; when the session ended or the token was revoked, the conversation becomes `interrupted`
(`identity_ended`) and the person's next request can **Continue** it.

## Settings

| Key | Default | |
|---|---|---|
| `connection` | none | The model provider (connection kind `ai`). Required. |
| `model` | none | The assistant's model. Required; it must support tools (the form names the missing capability). |
| `smallModel` | the model | The model for titles, summaries and short completions. |
| `effort` | `medium` | `off` (no reasoning, fastest), `low`, `medium` or `high`, for a model that reasons. |
| `models` | `[]` | Models added or corrected by hand (id and capabilities). They win over the provider's table. |
| `database` | the default SQL connection, when the databases plugin is loaded; else memory | The SQL connection that keeps conversations and usage. `None (in memory)` keeps them in memory. A connection that is unknown, or named without the databases plugin, fails the plugin. Needs a restart. |
| `instructions` | empty | Text added to the end of the assistant's instructions (at most 8000 characters). |
| `tools` | `[]` (all) | Allow-list of the tools the assistant may use (names, a trailing `*` allowed). |
| `exclude` | `[]` | Deny-list, applied after `tools`. A tool that is excluded never reaches the model. |
| `alwaysAsk` | `plugins_install`, `plugins_update` | Tools that ask for approval every time, even when classified `read` and even after a conversation grant. |
| `shell` | `false` | The assistant may use the shell tools (each one asks for approval). See below. |
| `maxSteps` | `25` | The most model calls in one turn (1 to 200). |
| `dailyTokensPerUser` | `2000000` | Billable tokens one person may use per UTC day. `0`: no limit. |
| `monthlyTokens` | `0` | Billable tokens the whole server may use per UTC month. `0`: no limit. |
| `retentionDays` | `90` | Conversations not updated for this many days are deleted. `0`: keep them. |

Billable tokens of a model call: `input + output + cacheWrite + ceil(cacheRead / 10)`, where `input` excludes cached tokens. A budget is checked before
each model call, so a call may pass it by one call's worth.

The assistant cannot change its own settings, limits or lists: a call to `config_set`, `plugins_settings_set` or a `config` command that targets the
plugins `ai` or `ai-*` is refused before any approval. This is a guard, not the security boundary; the boundary is the person's own permissions plus the
approval.

## Approvals

For each tool call the plugin decides, in this order:

1. The shell tools (except `shell_read`): **ask**.
2. A tool classed `destructive`: **ask**.
3. A tool in `alwaysAsk`: **ask**.
4. A tool classed `read`: **run**.
5. A tool classed `change` that the person allowed for this conversation: **run**.
6. Otherwise: **ask**.

The class of a call comes from the tool: its `classify` function when it has one, else its annotations (`destructiveHint` is `destructive`,
`readOnlyHint` is `read`, anything else is `change`). A command is `change` unless its processor says `readOnly` or `destructive`. `data_query` is
classified per statement: a read when the statement only reads, a change or a destructive call otherwise.

An approval is bound to the exact arguments (`argsHash`, a SHA-256 of the canonical JSON). The person may edit the arguments; the call then runs with the
edited ones and the model is told. "Run, don't ask again for this in this conversation" adds the tool to the conversation's grants; it is never offered
for `destructive` calls or the shell. A tool in `alwaysAsk` asks every time: "don't ask again" is not offered for it (its approvals answer `canGrant: false`). Edited arguments never carry the mask back: a value sent as the approval showed it (redacted) is the original again. A tool tells how a call would act with a **preview** (output
blocks: text, table, key-value, code, diff, callout) that the person sees in the approval card. A preview is for the person only: it is never sent to the
model. Approving and denying are audited (`ai.approval.approved`, `ai.approval.denied`); the action itself is audited by its feature, marked with
`metadata.via: 'ai'` and the conversation id in `metadata.viaId`.

## Tools the model gets

The model gets what the person may use (`QdTools.list` for the person), filtered by `tools` and `exclude`. Up to 40 tools are sent in full. With more, the
model gets its built-in tools, the tools of the page the person is on and the ones it found with `tools_search` (the answer lists names and descriptions, 12 tools by default, at most 20).

Built-in tools (all `read`): `tools_search`, `guide_search`, `guide_read` (the operator guide bundled with the plugin) and `server_info`.

**Shell.** The shell tools (`shell_run`, `shell_start`, `shell_read`, `shell_stop`) reach the assistant only when all three hold: the server has the shell
on (`enableShell`, in the `users` or `anonymous` access mode), the person has `shell:execute`, and the setting `shell` is on. They are not on the MCP
endpoint unless `QdMcpOptions(shell=True)` is set. `shell_run` takes an optional whole number `timeoutSeconds` (default 60 seconds, also when it is 0 or less; capped by the shell's maximum duration).

## What leaves the server

The conversation, the assistant's instructions (with the server's name, version and installed plugins, the person's name and language, the page they are
on), the tool definitions and the **results of the tools** are sent to the model provider you chose, at the address of its connection. Attachments are sent
too. Secret values are redacted from a tool result before it is stored or sent. The provider key never leaves the server and is never in a response, a
log above debug level, an audit entry or an event. The person never talks to the provider directly. `exclude` keeps tools, and so their data, away from
the model; the data explorer's masking and read-only rules apply as for any caller. What each provider plugin sends and where is in its README.

## HTTP API

Prefix `/api/v1/qd/ai`. Lists take `page` and `size` and answer `{ items, total }`.

| Method and path | Permission | Does |
|---|---|---|
| `GET /status` | `ai:use` | `{ configured, assistant: { capabilities }, shell, budget: { usedToday, dailyLimit }, canAdmin }` (`providerType`, `model`, `smallModel` only with `ai:admin`) |
| `GET /models` | `ai:admin` | The models of the chosen connection with their capabilities |
| `GET /conversations`, `POST /conversations` | `ai:use` | The person's conversations (`q` searches titles; `user=<id>` with `ai:audit`), a new one |
| `GET /conversations/{id}`, `/messages` | owner or `ai:audit` | One conversation with its pending approvals; its messages |
| `PATCH`, `DELETE /conversations/{id}` | owner | Rename; delete (409 while running) |
| `POST /conversations/{id}/messages` | owner | `{ text, attachments?, context? }` answers `202 { turnId, seq }` |
| `GET /conversations/{id}/events?after=<seq>` | owner or `ai:audit` | Server-sent events from `seq + 1` (a comment line every 20 seconds) |
| `POST /conversations/{id}/approvals/{approvalId}` | owner | `{ decision: 'approve' \| 'deny', scope?, args?, reason? }` |
| `POST /conversations/{id}/stop`, `/continue` | owner | Stop the turn; run an `interrupted` conversation again |
| `GET /usage`, `GET /usage/all` | `ai:use`, `ai:audit` | Usage by day and model; by person (each with `userName`, the name of the latest conversation). Every sum has `cost`, `null` when no price is known |

Events: `turn`, `text`, `reasoning`, `tool-call`, `tool-result`, `approval`, `approval-decided`, `usage`, `title`, `done`. Error codes (HTTP and `done.code`):
`not_configured`, `turn_running`, `too_many_turns` (two running turns per person), `budget_user`, `budget_server`, `capability_missing`, `provider_auth`,
`provider_unavailable`, `context_too_long`, `approval_stale`, `identity_ended`, `attachment_refused`, `not_found`.

## Restart

On a graceful shutdown (the restart service, `admin restart`, a deploy) the plugin stops its provider calls, gives running tool calls a grace period to finish
and sets each turn it owns to `restarting`. The grace is the restart's drain timeout minus 2 seconds (8 seconds with the default of 10), at least 1 second,
so the open streams always hear `restarting` before uvicorn closes them. The plugin option `shutdownGraceMs` sets it by hand.
Another copy of the server (or this one after the restart) continues it when the person's identity still
holds. After a crash the conversation is `interrupted` and the person sees **Continue**. Conversations that wait for an approval are untouched.

## Provider plugins

A provider plugin requires `ai`, gets the service by name and registers its provider:

```python
ai = context.services.get("ai")
ai.register_provider(my_provider)  # type, title, connection_type, models(connection), chat(request, connection, signal)
```

A provider only translates: it keeps no state, stores nothing and never calls a tool. The types (`AiChatRequest`, `AiChatEvent`, `AiModelInfo`,
`AiProviderError`, ...) are in `qodalis_server_ai.model`. `scripted_provider` (type `test`, connection type `ai-test`) in `qodalis_server_ai.testing` answers from a script, for tests.

The data of a conversation is the same as the Node server's: both read each other's rows.

## License

MIT. Qodalis Solutions.
