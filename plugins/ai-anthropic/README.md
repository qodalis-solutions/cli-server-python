# qodalis-server-plugin-ai-anthropic

The Anthropic model provider for the AI assistant of the [Qodalis server for Python](https://github.com/qodalis-solutions/server-python). It only translates
between the provider contract of the `ai` plugin and the Anthropic Messages API (`POST /v1/messages`, streaming) over `httpx`: it runs no tools and keeps no
conversation. Qodalis Solutions, MIT.

## Use

```bash
pip install qodalis-server-plugin-ai qodalis-server-plugin-ai-anthropic
```

Add it after the `ai` plugin (it loads by itself once installed, through the `qodalis_server.plugins` entry point; in code:
`builder.add_plugin(ai_entry)` then `builder.add_plugin(anthropic_entry)`).

Then, in the Console, create a connection of type **Anthropic** (kind `ai`) with your API key and choose it, and a model, on the AI assistant's page.
The connection's fields:

| Field | |
|---|---|
| `apiKey` | The Anthropic API key (secret, required). It lives in the vault and is never shown, logged or sent anywhere but the base URL. |
| `baseUrl` | Advanced. Where the API is reached; empty: `https://api.anthropic.com`. Changing it stops the stored key being reused. |

The connection's **Test** lists the models with the key. The code option `http_client` (an `httpx.AsyncClient`) replaces the client the provider makes for
each call (tests pass one over a mock transport).

## Models

The list comes from `GET /v1/models` (retired models left out). A model the plugin knows (Fable, Opus, Sonnet and Haiku families) gets its capabilities
and prices from a built-in table; a model it does not know is listed with `tools: false` until an administrator adds it by hand on the AI assistant's page.
Behind a gateway without a listing the table is offered.

## What is sent

- Streaming, API version `2026-10-21`. `temperature`, `top_p` and `top_k` are never sent (the API refuses them).
- With an effort other than `off`, adaptive thinking (summarized) and `output_config.effort`; the signed thinking blocks of an answer come back to the API with the next
  request. When the API rejects them (`The block is bound to a different conversation`) the request is sent once more without any thinking block.
- Prompt caching marks (`cache_control`) on the messages the assistant asks for, at most four.
- A response schema becomes `output_config.format`.
- Images and PDF or text files are sent as image and document blocks.

Errors map to the contract (`auth`, `rate_limited` with the `retry-after`, `overloaded`, `context_too_long`, `bad_request`, `unavailable`). The key is
removed from every message. A stop of the turn ends the call at once, also while it waits for the server.

## What leaves the server

Every request goes from the server to the base URL of the connection (`https://api.anthropic.com` when empty) and nowhere else:

- `POST /v1/messages`: the conversation (the person's messages, the assistant's, the **results of the tools**, attachments), the assistant's instructions (which name the server, its version and installed plugins, the person's name and language and the page they are on) and the definitions of the tools the person may use.
- `GET /v1/models`: no conversation data, only the key and the `anthropic-version` header.
- The key goes only in the `x-api-key` header of those requests. Secret values are redacted from tool results before they are sent.

The person never talks to Anthropic directly: the Console and the terminal talk to the Qodalis server only. With a `baseUrl` of a gateway or proxy, that gateway sees the same data.
