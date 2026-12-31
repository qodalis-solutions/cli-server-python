# qodalis-server-plugin-ai-openai

The OpenAI-compatible model provider for the AI assistant of the [Qodalis server for Python](https://github.com/qodalis-solutions/server-python). It only translates between the provider contract of the `ai` plugin and the
Chat Completions API (`POST {baseUrl}/chat/completions`, streaming) over `httpx`: it runs no tools and keeps no conversation. It serves the API of
OpenAI and the endpoints that copy it: Azure OpenAI, local servers (Ollama's `/v1`, LM Studio, vLLM) and gateways. Qodalis Solutions, MIT.

## Use

```bash
pip install qodalis-server-plugin-ai qodalis-server-plugin-ai-openai
```

Add it after the `ai` plugin (it loads by itself once installed, through the `qodalis_server.plugins` entry point; in code:
`builder.add_plugin(ai_entry)` then `builder.add_plugin(openai_entry)`). The code option `http_client` (an `httpx.AsyncClient`) replaces the client the
provider makes for each call (tests pass one over a mock transport).

Then, in the Console, create a connection of type **OpenAI** (kind `ai`) and choose it, and a model, on the AI assistant's page. The connection's fields:

| Field | |
|---|---|
| `apiKey` | The API key (secret). It lives in the vault and is never shown, logged or sent anywhere but the base URL. Required for OpenAI and Azure, optional for a local server that takes none. |
| `baseUrl` | Where the API is reached; default `https://api.openai.com/v1`. The path stays as you write it (`/chat/completions` and `/models` are added). Changing it stops the stored key being reused. |
| `organization` | Advanced. Sent as `OpenAI-Organization`. |
| `apiVersion` | Advanced, Azure OpenAI. Adds `?api-version=` to every URL and sends the key as `api-key` instead of `Authorization: Bearer`. |

The connection's **Test** lists the models with the key.

### Azure OpenAI

Set `baseUrl` to `https://<resource>.openai.azure.com/openai/deployments/<deployment>`, `apiVersion` to the version you use (for example `2024-10-21`) and
the resource's key. The deployment's models list is not served at that address, so the built-in table is offered; add your deployment's model by hand on the
AI assistant's page if it is not in it. For the `/openai/v1` endpoint of Azure leave `apiVersion` empty and use `baseUrl` `https://<resource>.openai.azure.com/openai/v1`.

## Models

The list comes from `GET {baseUrl}/models` (embedding, speech, image and moderation models and shut down models left out). A model the plugin knows (the
current GPT-6, GPT-5.x, GPT-4.1 and GPT-4o families) gets its capabilities and prices from a built-in table; **a model it does not know still works**: it
is listed with `tools: false` until an administrator adds it by hand on the AI assistant's page. Models documented as shut down are not in the table.
Behind an endpoint without a listing the table is offered.

- The table's `contextWindow` is the documented maximum **input** of the model (922,000 of the 1.05M window, 272,000 of 400K), not the full window, because the
  assistant summarises the history at 70% of it.
- Chat Completions takes no tool calls from GPT-6 Astra, GPT-6.1 Sol and GPT-6.1 Terra (Responses API only), so the table gives them no tools. GPT-6 Sol and
  GPT-6 Luna take them only with `reasoning_effort` `none`: the plugin sends `none` whenever such a request has tools, whatever effort is set.
- Prices are the short-context rates; they include the cache write rate of GPT-5.6 and later.
- `files` is true for the models that take images (a PDF goes in a `file` part): a heuristic, the model pages do not list it.

## What is sent

- Streaming with `stream_options.include_usage`; a model the table flags without streaming is called without `stream` and gives one text event.
- `max_completion_tokens` (the deprecated `max_tokens` is refused by reasoning models), `reasoning_effort` with an effort (`off` is `none` on the models that take it, else `low`), tools as function tools (not strict),
  a response schema as `response_format` `json_schema` (strict when the schema is closed and fully required).
- The system prompt as a `system` message. Images as `image_url` data URLs, PDFs as `file` parts, text files as text.
- The API caches a stable prefix by itself; cached tokens and, for GPT-5.6 and later, the tokens written to the cache are read from the usage
  (`prompt_tokens_details.cached_tokens`, `cache_write_tokens`; input is the prompt without both) and priced. No cache marks are sent.
- Tool call ids are kept to `[a-zA-Z0-9_-]` and 40 characters on the way out (the same on the call and its result). A request never has an empty message, a
  tool result without its call or a call without its result.
- Chat Completions carries no reasoning between turns, so nothing is stored for the next request; the reasoning text some compatible endpoints stream
  (`reasoning_content`) is shown and not sent back.

Errors map to the contract (`auth`, `rate_limited` with `retry-after-ms` or `retry-after`, `overloaded`, `context_too_long`, `bad_request`, `unavailable`);
an exhausted balance is `auth`, a spend limit `bad_request`. The key is removed from every message. A stop of the turn ends the call at once, also while it waits for the server.

## What leaves the server

Every request goes from the server to the base URL of the connection (`https://api.openai.com/v1` by default) and nowhere else:

- `POST {baseUrl}/chat/completions`: the conversation (the person's messages, the assistant's, the **results of the tools**, attachments), the assistant's instructions (which name the server, its version and installed plugins, the person's name and language and the page they are on) and the definitions of the tools the person may use.
- `GET {baseUrl}/models`: no conversation data, only the key and the connection's headers (`OpenAI-Organization`, `api-version` with Azure).
- The key goes only in the `Authorization: Bearer` header (the `api-key` header with an `apiVersion`) of those requests, and the optional `organization` in `OpenAI-Organization`. Secret values are redacted from tool results before they are sent.

The person never talks to the provider directly: the Console and the terminal talk to the Qodalis server only. With the default address the data goes to OpenAI; with Azure OpenAI, a gateway or a local server (LM Studio, vLLM, Ollama's `/v1`) it goes to the address you set, and to nowhere else.
