# qodalis-server-plugin-ai-ollama

The Ollama model provider for the AI assistant of the [Qodalis server for Python](https://github.com/qodalis-solutions/server-python). It only translates between the provider contract of the `ai` plugin and Ollama's own
chat API (`POST /api/chat`, newline-delimited JSON) over `httpx`: it runs no tools and keeps no conversation. Qodalis Solutions, MIT.

## Use

```bash
pip install qodalis-server-plugin-ai qodalis-server-plugin-ai-ollama
```

Add it after the `ai` plugin (it loads by itself once installed, through the `qodalis_server.plugins` entry point; in code:
`builder.add_plugin(ai_entry)` then `builder.add_plugin(ollama_entry)`). The code option `http_client` (an `httpx.AsyncClient`) replaces the client the
provider makes for each call (tests pass one over a mock transport).

Then, in the Console, create a connection of type **Ollama** (kind `ai`) and choose it, and a model, on the AI assistant's page. The connection's fields:

| Field | |
|---|---|
| `baseUrl` | Where Ollama is reached; default `http://localhost:11434`. The paths `/api/chat`, `/api/tags` and `/api/show` are added. Changing it stops the stored key being reused. |
| `apiKey` | Optional secret. A local server takes none and then no `Authorization` header is sent. For a protected endpoint (a proxy in front of Ollama) or the hosted API at `https://ollama.com` it is sent as `Authorization: Bearer <key>` to the base URL, and only there. It is never shown, logged or put in an error. |

The connection's **Test** lists the models with `GET /api/tags`. A server that cannot be reached is `unavailable` and the message names the base URL.

## Models

The list is what the server has pulled (`GET /api/tags`), each model read with `POST /api/show`:

- `tools`, `images` (`vision`) and `reasoning` (`thinking`) are true only when `show` reports the capability. A model without `tools` is listed with
  `tools: false` and cannot be the assistant's model (pull one that has the `tools` capability, for example `llama3.1`, `qwen3` or `gpt-oss`).
- Embedding models (no `completion` capability) are left out. A model whose `show` cannot be read is still listed, with conservative capabilities.
- A server whose `show` lists no capabilities (an older one) or cannot be read gets the plugin's table of known families (`models.py`, from the capability filters of
  ollama.com/search and the documentation: llama3.1+, qwen3, gpt-oss, ...), listed as `table`; a model in no row has `tools: false`. What `show` lists always wins.
- There is no price: running Ollama on your own machine costs nothing the plugin can see, so usage is counted in tokens only.
- Structured output (`format` with a JSON schema) is reported for every model except the cloud ones, which do not take it.

### The context size

The context belongs to the operator of the Ollama server (`OLLAMA_CONTEXT_LENGTH`, the app's slider or a Modelfile `PARAMETER num_ctx`, else a default of 4k, 32k
or 256k by VRAM), and a request whose `num_ctx` differs from the loaded model's reloads it. So the plugin reports, as the context the assistant fits its
history in (it summarises at 70% of it), the size the server really applies, found in this order:

1. the connection's **`contextLength`** (advanced): reported, cut to the model's own maximum, and sent as `options.num_ctx`;
2. else what `show` says the server applies (`serving_context_length`, present when the server's configuration makes it known): reported, and **`num_ctx` is not
   sent**, so the operator's setting is kept and nothing is reloaded;
3. else nothing is known: the model's own context length, at most 32768 (8192 when `show` says nothing), is reported **and sent**.

A quarter of the context, at most 8192, is kept for the answer (`maxOutput`); the rest is the `contextWindow`. **If your server's `show` does not say its size
(case 3), set `contextLength`** to the size the server applies or that you want: otherwise the plugin's own number is used and may differ from the server's
default. A small context (8192 gives a window of 6144, 70% of it about 4300 tokens) can barely hold the tool descriptions; give the assistant at least 32768.
Ollama truncates a prompt that does not fit instead of refusing it, so `context_too_long` rarely fires: the fit is done by the assistant, from this number.

## What is sent

- Streaming with `stream: true`, `options.num_predict` = the answer limit, tools as function tools, a response schema as `format`.
- The system prompt as a `system` message; images in `images` (base64); text files as text. A PDF or another file type is refused (`files`).
- **Tool calls have no id in Ollama.** The plugin names the calls of a response `call_0`, `call_1`, ... in the order received, and sends the results back as
  `tool` messages with `tool_name`, in the order of the calls (Ollama pairs a result with its call by name and position), so two calls to the same tool are
  paired correctly. Tool calls arrive whole; they are passed on after the last line.
- Thinking: for a model that reports `thinking`, an effort sets `think` (the level of that name when the model's levels have it, else `true`); `off` sets `think: false` (or the level `off`; nothing when the model has neither); no effort leaves
  the model's default. The streamed `thinking` is shown as reasoning and goes back with the model's next request (`message.thinking`).
- Usage: `prompt_eval_count` (minus `prompt_eval_cached_count`, which is reported as the cache read) and `eval_count`; a server that sends none gives zeros.

Errors map to the contract: `401`, `402` and `403` are `auth`; `429` is `rate_limited` (with `Retry-After`); `503` (the request queue is full) is
`overloaded`; `404` (the model is not pulled), `400` and other `4xx` are `bad_request`, a prompt that does not fit (`413`, or the wording of the error) is
`context_too_long`; `5xx`, a lost connection and an `error` line in the stream are `unavailable`. A stream that ends without its final `done` line is
`unavailable` (the assistant retries it).

A stop of the turn ends the call at once, also while it waits for the server or for the next bytes of the stream.

## What leaves the server

Every request goes from the server to the base URL of the connection (`http://localhost:11434` by default) and nowhere else:

- `POST /api/chat`: the conversation (the person's messages, the assistant's, the **results of the tools**, images), the assistant's instructions (which name the server, its version and installed plugins, the person's name and language and the page they are on) and the definitions of the tools the person may use.
- `GET /api/tags` and `POST /api/show`: the model names only.
- The optional key goes only in the `Authorization: Bearer` header of those requests. Secret values are redacted from tool results before they are sent.

With Ollama on the same machine or in the same network, the data stays there. With a remote Ollama, a proxy in front of it or the hosted API at `https://ollama.com`, it goes to that address. The person never talks to Ollama directly: the Console and the terminal talk to the Qodalis server only.
