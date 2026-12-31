"""The Ollama provider of the ai plugin: it only translates between ``IQdAiProvider`` and Ollama's own HTTP API over ``httpx``: ``POST {baseUrl}/api/chat``
(newline-delimited JSON), the models of ``GET {baseUrl}/api/tags`` and what ``POST {baseUrl}/api/show`` reports per model.  It keeps no state, stores nothing
and never runs a tool.  The translation is pure functions: ``to_ollama_body`` (the request to the JSON body), ``from_ollama_stream`` (the lines of the body to
events), ``model_from_show`` (a model's ``show`` to its capabilities) and ``think_for`` (the effort to the ``think`` value), driven by the shared vectors
(``providers.ollama``).  The API key, when the endpoint is protected or hosted, is sent as a bearer token and is never put in an error, a log line or an event.

The context size is the operator's: Ollama applies ``OLLAMA_CONTEXT_LENGTH``, the app's setting or a Modelfile ``num_ctx`` (else a default by VRAM), and a
request whose ``num_ctx`` differs reloads the model.  So the reported context is the size the server really applies, in this order: the connection's
``contextLength`` (sent as ``options.num_ctx``), else ``serving_context_length`` of ``show`` (the server's own configured limit; ``num_ctx`` is not sent),
else the model's own context length at most 32768, 8192 when unknown (sent, since nothing else is known).  A quarter of it (at most 8192) is kept for the
answer; the rest is ``contextWindow``.  The capabilities are what ``show`` lists; the table of ``models.py`` is used only for a server whose ``show`` lists
none.  A stop (the ``signal``) ends the call at once, also while it waits for the server."""

from __future__ import annotations

import asyncio
import base64
import json
import math
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from typing import Any, AsyncIterable, AsyncIterator, Optional
from urllib.parse import urlsplit

import httpx

from qodalis_server_abstractions import QdResolvedConnection
from qodalis_server_ai.model import AiCapabilityError, AiProviderError

from .models import table_capabilities
from .transport import CLIENT_TIMEOUT, Aborted, close, failure_code, or_abort, read_lines

AiChatEvent = dict[str, Any]
AiChatRequest = dict[str, Any]
AiModelInfo = dict[str, Any]
Json = dict[str, Any]

OLLAMA_DEFAULT_BASE_URL = "http://localhost:11434"
#: The most context a request asks for: memory grows with it, and a model's own maximum is often far above what a machine holds.
OLLAMA_MAX_CONTEXT = 32_768
#: The context asked for a model whose ``show`` says nothing usable.
OLLAMA_FALLBACK_CONTEXT = 8_192
MAX_OUTPUT = 8_192
TAGS_TIMEOUT_S = 15.0
SHOW_TIMEOUT_S = 10.0
SHOW_PARALLEL = 4
MAX_MESSAGE_CHARS = 500
NO_OUTPUT = "(no output)"


def _num(value: Any) -> Optional[float]:
    return value if isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value) and value >= 0 else None


# ---------------------------------------------------------------------------------------------------------------------------------------------------
# Models: what ``show`` reports
# ---------------------------------------------------------------------------------------------------------------------------------------------------

@dataclass
class OllamaModel:
    #: ``{id, title, listed, capabilities}``.
    info: AiModelInfo
    #: False for a model that cannot chat (an embedding model): left out of the list.
    chat: bool
    #: The context size the server applies for this model (what ``contextWindow`` is made of).
    num_ctx: int
    #: Whether ``chat()`` sends it as ``options.num_ctx`` (not when the server's own configured size is the one reported).
    send_num_ctx: bool
    #: The ``thinking`` object of ``show``: ``{values?, default?}``.
    thinking: Optional[Json] = field(default=None)


def _context_length(show: Json) -> Optional[int]:
    info = show.get("model_info")
    if not isinstance(info, dict):
        return None
    arch = info.get("general.architecture")
    own = _num(info.get(f"{arch}.context_length")) if isinstance(arch, str) else None
    if own:
        return int(own)
    for key, value in info.items():
        if key.endswith(".context_length") and _num(value):
            return int(value)
    return None


def _thinking_of(show: Json) -> Optional[Json]:
    t = show.get("thinking")
    if not isinstance(t, dict):
        return None
    out: Json = {}
    if isinstance(t.get("values"), list):
        out["values"] = [v for v in t["values"] if isinstance(v, (bool, str))]
    if isinstance(t.get("default"), (bool, str)):
        out["default"] = t["default"]
    return out if "values" in out or "default" in out else None


def _is_cloud(tag: Json) -> bool:
    return bool(tag.get("remote_host") or tag.get("remote_model")) or bool(re.search(r"[:-]cloud$", tag["name"]))


def _whole_setting(value: Any) -> Optional[int]:
    """A positive whole number setting (a number, or text of one); anything else is unset."""
    n: Any = value
    if isinstance(value, str) and value.strip():
        try:
            n = float(value)
        except ValueError:
            return None
    if isinstance(n, bool) or not isinstance(n, (int, float)) or not math.isfinite(n) or n != int(n) or n <= 0:
        return None
    return int(n)


def model_from_show(tag: Json, show: Any, settings: Optional[Json] = None) -> OllamaModel:
    """A model from its list entry and its ``show`` (``None`` or not a dict when ``show`` could not be read: a working model with conservative capabilities,
    ``tools`` false).  ``tools``, ``images`` (``vision``) and ``reasoning`` (``thinking``) are true only when ``capabilities`` says so; for a server whose
    ``show`` lists no capabilities the table of known families is used (``listed: 'table'``), and a model in no row has none.  ``settings`` are the
    connection's: ``contextLength``."""
    settings = settings or {}
    data: Json = show if isinstance(show, dict) else {}
    listed = [c for c in data["capabilities"] if isinstance(c, str)] if isinstance(data.get("capabilities"), list) else None
    known = None if listed is not None else table_capabilities(tag["name"])
    tools = ("tools" in listed) if listed is not None else bool(known and known["tools"])
    maximum = _context_length(data)
    configured = _whole_setting(settings.get("contextLength"))
    serving = _whole_setting(data.get("serving_context_length"))
    send_num_ctx = True
    if configured:
        num_ctx = min(configured, maximum) if maximum else configured
    elif serving:
        num_ctx = serving
        send_num_ctx = False
    else:
        num_ctx = min(maximum or OLLAMA_FALLBACK_CONTEXT, OLLAMA_MAX_CONTEXT)
    max_output = min(MAX_OUTPUT, num_ctx // 4)
    capabilities: Json = {
        "tools": tools,
        "parallelTools": tools,
        "streaming": True,
        "images": ("vision" in listed) if listed is not None else bool(known and known["images"]),
        "files": False,
        "reasoning": ("thinking" in listed) if listed is not None else bool(known and known["reasoning"]),
        # the cloud models do not take a format
        "structuredOutput": not _is_cloud(tag),
        # the server keeps its prompt cache by itself; no marks are sent
        "promptCaching": False,
        "contextWindow": num_ctx - max_output,
        "maxOutput": max_output,
    }
    return OllamaModel(
        info={"id": tag["name"], "title": tag["name"], "listed": "table" if known else "api", "capabilities": capabilities},
        chat=listed is None or "completion" in listed,
        num_ctx=num_ctx,
        send_num_ctx=send_num_ctx,
        thinking=_thinking_of(data),
    )


def think_for(effort: Optional[str], model: Optional[OllamaModel]) -> Any:
    """The ``think`` value for an effort (``off`` is ``False``, or the level ``off``, or nothing when the model has neither): the level of that name when the model's levels have it, else ``True`` for a model with an on/off control (or one that
    says nothing about its controls), else nothing.  A model without the thinking capability never gets ``think`` (Ollama refuses it), and no effort leaves the
    model's default."""
    if not effort or model is None or not model.info["capabilities"]["reasoning"]:
        return None
    values = (model.thinking or {}).get("values")
    # ``off``: thinking off where the model has a way to say it (no levels known, a boolean, or a level named off), else nothing
    if effort == "off":
        if values is None or any(v is False for v in values):
            return False
        return "off" if "off" in values else None
    if values is None:
        return True
    if effort in values:
        return effort
    return True if any(v is True for v in values) else None


# ---------------------------------------------------------------------------------------------------------------------------------------------------
# Request
# ---------------------------------------------------------------------------------------------------------------------------------------------------

_TEXT_FILE = re.compile(r"^(?:text/.+|application/(?:json|xml|x-yaml|yaml|csv))$", re.I)


def _user_message(parts: list[Json]) -> Optional[Json]:
    """The user message: its text parts joined by a blank line, its images in ``images``; ``None`` when nothing is left."""
    texts: list[str] = []
    images: list[str] = []
    for part in parts:
        kind = part.get("kind")
        if kind == "text":
            if part["text"].strip():
                texts.append(part["text"])
        elif kind == "image":
            images.append(part["data"])
        elif kind == "file":
            if not _TEXT_FILE.match(part["mediaType"]):
                raise AiCapabilityError("files", f"the file {part['name']} ({part['mediaType']}) cannot be sent to Ollama: only text files can")
            texts.append(f"File {part['name']}:\n{base64.b64decode(part['data']).decode('utf-8', errors='replace')}")
    content = "\n\n".join(texts)
    if not content and not images:
        return None
    wire: Json = {"role": "user", "content": content}
    if images:
        wire["images"] = images
    return wire


def _tool_content(message: Json) -> str:
    if message.get("isError"):
        return f"Error: {message['text']}" if message.get("text") else "Error"
    return message.get("text") or NO_OUTPUT


def _wire_messages(request: AiChatRequest) -> list[Json]:
    """The messages of the request.  Ollama has no call ids: a result is a ``tool`` message that names the tool and is paired with a call by its position, so
    each assistant message is followed by the results of its calls in the order of the calls (matched by the core's call ids, which never reach the server),
    and a call nobody answered, with its result missing, is left out."""
    out: list[Json] = []
    if request.get("system"):
        out.append({"role": "system", "content": request["system"]})
    messages = request["messages"]
    for index, message in enumerate(messages):
        role = message["role"]
        if role == "tool":
            continue  # sent with the assistant message that made its call; one that has none is left out
        if role == "user":
            wire = _user_message(message.get("parts", []))
            if wire is not None:
                out.append(wire)
            continue
        text = "".join(p["text"] if p.get("kind") == "text" and p["text"].strip() else "" for p in message.get("parts", []))
        calls: list[Json] = []
        for part in message.get("parts", []):
            if part.get("kind") == "tool-call" and not any(c["callId"] == part["callId"] for c in calls):
                calls.append(part)
        # The results of this turn: the tool messages after it, up to the next assistant message, wherever they stand
        results: dict[str, Json] = {}
        j = index + 1
        while j < len(messages) and messages[j]["role"] != "assistant":
            nxt = messages[j]
            if nxt["role"] == "tool" and any(c["callId"] == nxt["callId"] for c in calls) and nxt["callId"] not in results:
                results[nxt["callId"]] = nxt
            j += 1
        answered = [c for c in calls if c["callId"] in results]
        if not text and not answered:
            continue
        wire = {"role": "assistant", "content": text}
        data = message.get("providerData")
        # The thinking of this provider's own answer goes back (gpt-oss and others continue better with it); another provider's data is not for Ollama
        if isinstance(data, dict) and data.get("type") == "ollama" and isinstance(data.get("data"), dict) and isinstance(data["data"].get("thinking"), str) and data["data"]["thinking"]:
            wire["thinking"] = data["data"]["thinking"]
        if answered:
            wire["tool_calls"] = [{"type": "function", "function": {"index": i, "name": c["name"], "arguments": c["args"] if c.get("args") is not None else {}}} for i, c in enumerate(answered)]
        out.append(wire)
        for c in answered:
            out.append({"role": "tool", "tool_name": c["name"], "content": _tool_content(results[c["callId"]])})
    return out


def to_ollama_body(request: AiChatRequest, num_ctx: Optional[int] = None, think: Any = None) -> dict[str, Any]:
    """The body of ``POST /api/chat`` for a request.  Pure: the same request and options always give the same body.  ``num_ctx`` is the context size to ask for
    (``options.num_ctx``; not given: the server applies its own), ``think`` the ``think`` value when the model takes one (``think_for``)."""
    body: dict[str, Any] = {"model": request["model"], "stream": True}
    if think is not None:
        body["think"] = think
    if request.get("responseSchema"):
        body["format"] = request["responseSchema"]
    body["options"] = {**({"num_ctx": num_ctx} if num_ctx is not None else {}), "num_predict": request["maxOutputTokens"]}
    if request.get("tools"):
        body["tools"] = [{"type": "function", "function": {"name": t["name"], "description": t["description"], "parameters": t["inputSchema"]}} for t in request["tools"]]
    # cacheBreakpoints are not sent: the server keeps the prompt cache by itself
    body["messages"] = _wire_messages(request)
    return body


# ---------------------------------------------------------------------------------------------------------------------------------------------------
# Errors
# ---------------------------------------------------------------------------------------------------------------------------------------------------

def scrub_key(text: str, key: Optional[str] = None) -> str:
    """Takes the key out of a text: the connection's own key and any bearer token."""
    out = text.replace(key, "[key]") if key else text
    out = re.sub(r"Bearer\s+[A-Za-z0-9._~+/=-]{8,}", "Bearer [key]", out, flags=re.I)
    return f"{out[:MAX_MESSAGE_CHARS]}..." if len(out) > MAX_MESSAGE_CHARS else out


#: The wording of the errors that say the prompt does not fit.
TOO_LONG = re.compile(r"context (?:length|window|size)|too long|too many tokens|maximum context|exceeds? the (?:maximum|limit|model)", re.I)


def _retry_after_ms(headers: httpx.Headers) -> Optional[int]:
    value = headers.get("retry-after")
    if not value:
        return None
    try:
        seconds = float(value)
        if math.isfinite(seconds) and seconds >= 0:
            return int(math.floor(seconds * 1000 + 0.5))
    except ValueError:
        pass
    try:
        at = parsedate_to_datetime(value)
    except (TypeError, ValueError):
        return None
    if at.tzinfo is None:
        at = at.replace(tzinfo=timezone.utc)
    return max(0, int((at - datetime.now(timezone.utc)).total_seconds() * 1000))


def _error_text(text: str) -> str:
    """The text of an error body: ``{"error": "text"}``, an object with ``message`` (the compatible endpoints), or a short plain text; a gateway's page says nothing."""
    try:
        error = json.loads(text)
    except ValueError:
        plain = text.strip()
        return plain[:200] if plain and not plain.startswith("<") else ""
    error = error.get("error") if isinstance(error, dict) else None
    if isinstance(error, str):
        return error
    if isinstance(error, dict) and isinstance(error.get("message"), str):
        return error["message"]
    return ""


def _http_error(status: int, headers: httpx.Headers, text: str, key: str) -> AiProviderError:
    """An error answer of the API: the status decides, the body says what."""
    message = _error_text(text)
    if status in (401, 402, 403):
        code = "auth"
    elif status == 413:
        code = "context_too_long"
    elif status == 400:
        code = "context_too_long" if TOO_LONG.search(message) else "bad_request"
    elif status == 429:
        code = "rate_limited"
    elif status == 503:
        code = "overloaded"
    elif status == 404:
        code = "bad_request"
    elif status in (408, 499) or status >= 500:
        code = "unavailable"
    else:
        code = "bad_request"
    retry = _retry_after_ms(headers) if code in ("rate_limited", "overloaded", "unavailable") else None
    return AiProviderError(code, scrub_key(f"Ollama error {status}{f': {message}' if message else ''}", key), retry)


def _stream_error(raw: Any, key: str = "") -> AiProviderError:
    """An ``{"error": ...}`` line of the stream: the HTTP status is already 200."""
    message = raw if isinstance(raw, str) else raw["message"] if isinstance(raw, dict) and isinstance(raw.get("message"), str) else ""
    return AiProviderError("context_too_long" if TOO_LONG.search(message) else "unavailable", scrub_key(f"Ollama error{f': {message}' if message else ''}", key))


def display_url(base: str) -> str:
    """The base URL as a message may show it: no credentials, no query, no trailing slash."""
    try:
        parts = urlsplit(base)
        if not parts.scheme or not parts.hostname:
            return "the base URL"
        host = f"[{parts.hostname}]" if ":" in parts.hostname else parts.hostname
        return f"{parts.scheme}://{host}{f':{parts.port}' if parts.port else ''}{parts.path}".rstrip("/")
    except ValueError:
        return "the base URL"


def _network_error(error: BaseException, base: str, key: str) -> AiProviderError:
    """What a failed request becomes: the base URL and the system's error code, never the key (nor the request)."""
    code = failure_code(error)
    return AiProviderError("unavailable", scrub_key(f"could not reach Ollama at {display_url(base)}{f' ({code})' if code else ''}", key))


# ---------------------------------------------------------------------------------------------------------------------------------------------------
# Answer
# ---------------------------------------------------------------------------------------------------------------------------------------------------

async def from_ollama_stream(lines: AsyncIterable[str]) -> AsyncIterator[AiChatEvent]:
    """The events of one answer from the lines of its body (one JSON object per line, as received).  Text and thinking come out as they arrive; the tool calls,
    which arrive whole, come out after the last line with the ids ``call_0``, ``call_1``, ... (Ollama gives none), then the usage (zeros without counts) and the
    end.  Raises an ``AiProviderError`` for an ``error`` line and, as the OpenAI provider does, ``unavailable`` for a body that ends without a ``done`` line."""
    calls: list[Json] = []
    thinking = ""
    done: Optional[Json] = None
    async for raw in lines:
        line = raw.strip()
        if not line:
            continue
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if not isinstance(event, dict):
            continue
        if event.get("error") is not None:
            raise _stream_error(event["error"])
        message = event["message"] if isinstance(event.get("message"), dict) else {}
        if isinstance(message.get("thinking"), str) and message["thinking"]:
            thinking += message["thinking"]
            yield {"type": "reasoning", "delta": message["thinking"]}
        if isinstance(message.get("content"), str) and message["content"]:
            yield {"type": "text", "delta": message["content"]}
        if isinstance(message.get("tool_calls"), list):
            for entry in message["tool_calls"]:
                if not isinstance(entry, dict):
                    continue
                fn = entry["function"] if isinstance(entry.get("function"), dict) else entry
                calls.append({"name": fn["name"] if isinstance(fn.get("name"), str) else "", "args": fn.get("arguments")})
        if event.get("done") is True:
            done = event
            break
    # a body that stops before its done line is a cut transport (errors.mdx: incomplete even with HTTP 200): raised, so the core retries it
    if done is None:
        raise AiProviderError("unavailable", "the stream of Ollama ended before the answer was complete")
    failure: Optional[str] = None
    emitted = 0
    for slot, call in enumerate(calls):
        if not call["name"]:
            failure = failure or "the model sent a tool call without a name"
            continue
        args = call["args"]
        if isinstance(args, str):
            try:
                args = {} if args.strip() == "" else json.loads(args)
            except ValueError:
                args = None
        elif args is None:
            args = {}
        valid = isinstance(args, dict)
        if not valid:
            failure = failure or f"the model sent tool arguments that are not a JSON object ({call['name']})"
        emitted += 1
        yield {"type": "tool-call", "callId": f"call_{slot}", "name": call["name"], "args": args if valid else {}}
    cached = _num(done.get("prompt_eval_cached_count"))
    usage: AiChatEvent = {"type": "usage", "input": max(0, (_num(done.get("prompt_eval_count")) or 0) - (cached or 0)), "output": _num(done.get("eval_count")) or 0}
    if cached is not None:
        usage["cacheRead"] = cached
    yield usage
    if failure:
        yield {"type": "end", "reason": "error", "message": failure}
    else:
        end: AiChatEvent = {"type": "end", "reason": "length" if done.get("done_reason") == "length" else "tool-calls" if emitted > 0 else "stop"}
        if thinking:
            end["providerData"] = {"thinking": thinking}
        yield end


# ---------------------------------------------------------------------------------------------------------------------------------------------------
# Provider
# ---------------------------------------------------------------------------------------------------------------------------------------------------

def _setting(connection: QdResolvedConnection, name: str) -> Optional[str]:
    value = connection.settings.get(name)
    return value.strip() if isinstance(value, str) and value.strip() else None


def _base_of(connection: QdResolvedConnection) -> str:
    return (_setting(connection, "baseUrl") or OLLAMA_DEFAULT_BASE_URL).rstrip("/")


def _key_of(connection: QdResolvedConnection) -> str:
    """The key of the connection: optional (a local server takes none); a protected or hosted endpoint takes it as a bearer token."""
    return _setting(connection, "apiKey") or ""


def _headers(key: str, accept: str, as_json: bool) -> dict[str, str]:
    headers = {"accept": accept}
    if as_json:
        headers["content-type"] = "application/json"
    if key:
        headers["authorization"] = f"Bearer {key}"
    return headers


async def _send(http: httpx.AsyncClient, request: httpx.Request, signal: Optional[asyncio.Event], timeout_s: Optional[float], stream: bool = False) -> httpx.Response:
    """Sends a request; a stop (``signal``) interrupts the wait (``Aborted``), and so does ``timeout_s`` (``httpx.TimeoutException``)."""
    work = http.send(request, stream=stream)
    if timeout_s is not None:
        work = asyncio.wait_for(work, timeout_s)  # type: ignore[assignment]
    if signal is None:
        return await work
    return await or_abort(work, signal)


async def list_ollama_tags(connection: QdResolvedConnection, client: Optional[httpx.AsyncClient] = None) -> list[Json]:
    """The entries of ``GET {baseUrl}/api/tags``.  Raises an ``AiProviderError`` when the server refuses or cannot be reached; used by ``models()`` and the tester."""
    base, key = _base_of(connection), _key_of(connection)
    owned = client is None
    http = client or httpx.AsyncClient(timeout=CLIENT_TIMEOUT)
    try:
        try:
            response = await _send(http, http.build_request("GET", f"{base}/api/tags", headers=_headers(key, "application/json", False)), None, TAGS_TIMEOUT_S)
            text = response.text if response.status_code >= 300 else ""
        except (httpx.HTTPError, httpx.InvalidURL, OSError, asyncio.TimeoutError) as error:
            raise _network_error(error, base, key) from None
        if not 200 <= response.status_code < 300:
            raise _http_error(response.status_code, response.headers, text, key)
        try:
            body = response.json()
        except ValueError:
            body = None
    finally:
        if owned:
            await http.aclose()
    if not isinstance(body, dict) or not isinstance(body.get("models"), list):
        raise AiProviderError("unavailable", "Ollama answered the list of models in a form that is not understood")
    return [m for m in body["models"] if isinstance(m, dict) and isinstance(m.get("name"), str) and m["name"] != ""]


async def _read_show(connection: QdResolvedConnection, model: str, http: httpx.AsyncClient, signal: Optional[asyncio.Event] = None) -> Any:
    """``POST /api/show`` for a model: its answer, ``None`` when it is not readable.  A refusal that says something about the connection or the model (auth, a
    missing model, a busy or broken server) is raised, so a chat does not start on a model that cannot answer.  A stop raises ``Aborted``."""
    base, key = _base_of(connection), _key_of(connection)
    try:
        request = http.build_request("POST", f"{base}/api/show", headers=_headers(key, "application/json", True), content=json.dumps({"model": model}).encode("utf-8"))
        response = await _send(http, request, signal, SHOW_TIMEOUT_S)
    except Aborted:
        raise
    except (httpx.HTTPError, httpx.InvalidURL, OSError, asyncio.TimeoutError) as error:
        if signal is not None and signal.is_set():
            raise Aborted() from None
        raise _network_error(error, base, key) from None
    if not 200 <= response.status_code < 300:
        status = response.status_code
        if status in (401, 402, 403, 404, 408, 429) or status >= 500:
            raise _http_error(status, response.headers, response.text, key)
        return None
    try:
        return response.json()
    except ValueError:
        return None


class OllamaProvider:
    type = "ollama"
    title = "Ollama"
    connection_type = "ollama"

    def __init__(self, http_client: Optional[httpx.AsyncClient] = None) -> None:
        #: The ``httpx.AsyncClient`` to use (tests give one over a mock transport); default one per call.
        self._client = http_client

    async def models(self, connection: QdResolvedConnection) -> list[AiModelInfo]:
        tags = await list_ollama_tags(connection, self._client)
        owned = self._client is None
        http = self._client or httpx.AsyncClient(timeout=CLIENT_TIMEOUT)
        gate = asyncio.Semaphore(SHOW_PARALLEL)

        async def one(tag: Json) -> OllamaModel:
            async with gate:
                try:
                    show = await _read_show(connection, tag["name"], http)
                except Exception:  # noqa: BLE001 - one model that cannot be read is still a model: conservative capabilities
                    show = None
            return model_from_show(tag, show, connection.settings)

        try:
            models = await asyncio.gather(*(one(t) for t in tags))
        finally:
            if owned:
                await http.aclose()
        return [m.info for m in models if m.chat]

    async def chat(self, request: AiChatRequest, connection: QdResolvedConnection, signal: asyncio.Event) -> AsyncIterator[AiChatEvent]:
        base, key = _base_of(connection), _key_of(connection)
        owned = self._client is None
        http = self._client or httpx.AsyncClient(timeout=CLIENT_TIMEOUT)
        response: Optional[httpx.Response] = None
        try:
            try:
                model = model_from_show({"name": request["model"]}, await _read_show(connection, request["model"], http, signal), connection.settings)
            except Aborted:
                return
            body = json.dumps(to_ollama_body(request, num_ctx=model.num_ctx if model.send_num_ctx else None, think=think_for(request.get("effort"), model)), ensure_ascii=False, separators=(",", ":"))
            try:
                http_request = http.build_request("POST", f"{base}/api/chat", headers=_headers(key, "application/x-ndjson", True), content=body.encode("utf-8"))
                response = await _send(http, http_request, signal, None, stream=True)
            except Aborted:
                return
            except (httpx.HTTPError, httpx.InvalidURL, OSError) as error:
                if signal.is_set():
                    return
                raise _network_error(error, base, key) from None
            if not 200 <= response.status_code < 300:
                try:
                    text = (await or_abort(response.aread(), signal)).decode("utf-8", errors="replace")
                except Aborted:
                    return
                except (httpx.HTTPError, OSError):
                    text = ""
                raise _http_error(response.status_code, response.headers, text, key)
            try:
                async for event in from_ollama_stream(read_lines(response, signal)):
                    if signal.is_set():
                        return
                    yield event
            except AiProviderError as error:
                if signal.is_set():
                    return
                raise AiProviderError(error.code, scrub_key(str(error), key), error.retry_after_ms) from None
            except Exception:  # noqa: BLE001 - a transport failure in the middle of the answer
                if signal.is_set():
                    return
                raise AiProviderError("unavailable", f"the connection to Ollama at {display_url(base)} was lost") from None
        finally:
            if response is not None:
                await close(response)
            if owned:
                await http.aclose()


def ollama_provider(http_client: Optional[httpx.AsyncClient] = None) -> OllamaProvider:
    return OllamaProvider(http_client)
