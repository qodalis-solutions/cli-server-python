"""The OpenAI provider of the ai plugin: it only translates between ``IQdAiProvider`` and the Chat Completions API (``POST {baseUrl}/chat/completions``, streaming
with ``stream_options.include_usage``) over ``httpx``: the API of OpenAI and of the endpoints that copy it (Azure OpenAI, local servers, gateways).  It keeps no
state, stores nothing and never runs a tool.  The translation is pure functions: ``to_openai_body`` (the request to the JSON body), ``from_openai_stream`` (the
server-sent lines to events) and ``from_openai_response`` (a whole answer to events), driven by the shared vectors (``providers.openai``).  The API key is never
put in an error, a log line or an event.  A stop (the ``signal``) ends the call at once, also while it waits for the server."""

from __future__ import annotations

import asyncio
import base64
import json
import math
import re
from datetime import date, datetime, timezone
from email.utils import parsedate_to_datetime
from typing import Any, AsyncIterable, AsyncIterator, Callable, Optional
from urllib.parse import quote, urlsplit

import httpx

from qodalis_server_abstractions import QdResolvedConnection
from qodalis_server_ai.model import AiCapabilityError, AiProviderError

from .models import is_chat_model_id, model_capabilities, model_from_api, openai_capabilities
from .transport import CLIENT_TIMEOUT, Aborted, close, failure_code, or_abort, read_lines

AiChatEvent = dict[str, Any]
AiChatRequest = dict[str, Any]
AiModelInfo = dict[str, Any]
Json = dict[str, Any]

OPENAI_DEFAULT_BASE_URL = "https://api.openai.com/v1"
#: The longest tool call id Azure OpenAI accepts; the OpenAI documentation names no limit.
MAX_CALL_ID = 40
MODELS_TIMEOUT_S = 15.0
MAX_MESSAGE_CHARS = 500
NO_OUTPUT = "(no output)"
#: What ``encodeURIComponent`` leaves as it is.
URI_COMPONENT_SAFE = "-_.!~*'()"


# ---------------------------------------------------------------------------------------------------------------------------------------------------
# Request
# ---------------------------------------------------------------------------------------------------------------------------------------------------

class CallIds:
    """The ids of tool calls on the wire: only ``[a-zA-Z0-9_-]`` and at most 40 characters.  The core may have renamed a repeated id to ``<id>~n``, so every other
    character becomes ``_``, a long id is cut, and a different id that lands on an id already used gets ``_2``, ``_3``, ... (inside the 40).  The same map serves
    a request's assistant tool calls and their tool messages."""

    def __init__(self) -> None:
        self._by_original: dict[str, str] = {}
        self._used: set[str] = set()

    def map(self, original: str) -> str:
        known = self._by_original.get(original)
        if known is not None:
            return known
        base = re.sub(r"[^a-zA-Z0-9_-]", "_", original) or "_"
        candidate = base[:MAX_CALL_ID]
        n = 2
        while candidate in self._used:
            suffix = f"_{n}"
            candidate = base[:MAX_CALL_ID - len(suffix)] + suffix
            n += 1
        self._used.add(candidate)
        self._by_original[original] = candidate
        return candidate


_TEXT_FILE = re.compile(r"^(?:text/.+|application/(?:json|xml|x-yaml|yaml|csv))$", re.I)


def _user_content(parts: list[Json]) -> Any:
    """The content of a user message: a string for one text part, else the parts; ``None`` when nothing is left."""
    items: list[Json] = []
    for part in parts:
        kind = part.get("kind")
        if kind == "text":
            if part["text"].strip():
                items.append({"type": "text", "text": part["text"]})
        elif kind == "image":
            items.append({"type": "image_url", "image_url": {"url": f"data:{part['mediaType']};base64,{part['data']}"}})
        elif kind == "file":
            if part["mediaType"] == "application/pdf":
                items.append({"type": "file", "file": {"filename": part["name"], "file_data": f"data:application/pdf;base64,{part['data']}"}})
            elif _TEXT_FILE.match(part["mediaType"]):
                items.append({"type": "text", "text": f"File {part['name']}:\n{base64.b64decode(part['data']).decode('utf-8', errors='replace')}"})
            else:
                raise AiCapabilityError("files", f"the file {part['name']} ({part['mediaType']}) cannot be sent to OpenAI: only PDF and text files can")
    if not items:
        return None
    return items[0]["text"] if len(items) == 1 and items[0]["type"] == "text" else items


def _tool_content(message: Json) -> str:
    if message.get("isError"):
        return f"Error: {message['text']}" if message.get("text") else "Error"
    return message.get("text") or NO_OUTPUT


def _wire_messages(request: AiChatRequest) -> list[Json]:
    ids = CallIds()
    out: list[Json] = []
    if request.get("system"):
        out.append({"role": "system", "content": request["system"]})
    messages = request["messages"]
    for index, message in enumerate(messages):
        role = message["role"]
        if role == "tool":
            continue  # sent with the assistant message that made its call; one that has none is left out
        if role == "user":
            content = _user_content(message.get("parts", []))
            if content is not None:
                out.append({"role": "user", "content": content})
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
        # A call nobody answered would make the API refuse the request
        answered = [c for c in calls if c["callId"] in results]
        if not text and not answered:
            continue
        wire: Json = {"role": "assistant"}
        if text:
            wire["content"] = text
        if answered:
            wire["tool_calls"] = [{"id": ids.map(c["callId"]), "type": "function", "function": {"name": c["name"], "arguments": json.dumps(c["args"] if c.get("args") is not None else {}, ensure_ascii=False, separators=(",", ":"))}} for c in answered]
        out.append(wire)
        for c in answered:
            out.append({"role": "tool", "tool_call_id": ids.map(c["callId"]), "content": _tool_content(results[c["callId"]])})
    return out


def _is_strict_schema(schema: Any, root: bool = True) -> bool:
    """Whether a schema meets the rules of strict structured outputs: every object closed (``additionalProperties: false``) with every property required."""
    if schema is None or not isinstance(schema, (dict, list)):
        return True
    if isinstance(schema, list):
        return all(_is_strict_schema(s, False) for s in schema)
    if root and schema.get("type") != "object":
        return False
    properties = schema.get("properties")
    if schema.get("type") == "object" or isinstance(properties, (dict, list)):
        if schema.get("additionalProperties") is not False:
            return False
        required = schema["required"] if isinstance(schema.get("required"), list) else []
        if not all(k in required for k in (properties if isinstance(properties, dict) else {})):
            return False
    return all(_is_strict_schema(value, False) for value in schema.values())


def to_openai_body(request: AiChatRequest, stream: bool = True) -> dict[str, Any]:
    """The body of ``POST /chat/completions`` for a request.  Pure: the same request always gives the same body.  ``stream=False`` is the body for a model that
    cannot stream: no ``stream``, no ``stream_options``."""
    body: dict[str, Any] = {"model": request["model"], "max_completion_tokens": request["maxOutputTokens"]}
    if stream:
        body["stream"] = True
        body["stream_options"] = {"include_usage": True}
    capabilities = model_capabilities(request["model"])
    has_tools = bool(request.get("tools"))
    # GPT-6 Sol and Luna take function calling in Chat Completions only with the reasoning off
    if has_tools and capabilities and capabilities.get("toolsNeedNoReasoning"):
        body["reasoning_effort"] = "none"
    elif request.get("effort") == "off":
        # ``none`` on the models that take it (the rows with toolsNeedNoReasoning), else the lowest level, ``low``
        body["reasoning_effort"] = "none" if capabilities and capabilities.get("toolsNeedNoReasoning") else "low"
    elif request.get("effort"):
        body["reasoning_effort"] = request["effort"]
    if request.get("responseSchema"):
        body["response_format"] = {"type": "json_schema", "json_schema": {"name": "response", "schema": request["responseSchema"], "strict": _is_strict_schema(request["responseSchema"])}}
    if has_tools:
        body["tools"] = [{"type": "function", "function": {"name": t["name"], "description": t["description"], "parameters": t["inputSchema"]}} for t in request["tools"]]
    # cacheBreakpoints are not sent: the API caches a stable prefix by itself
    body["messages"] = _wire_messages(request)
    return body


# ---------------------------------------------------------------------------------------------------------------------------------------------------
# Errors
# ---------------------------------------------------------------------------------------------------------------------------------------------------

def scrub_key(text: str, key: Optional[str] = None) -> str:
    """Takes the key out of a text: the connection's own key, anything shaped like an OpenAI key and a bearer token."""
    out = text.replace(key, "[key]") if key else text
    out = re.sub(r"sk-[A-Za-z0-9_-]{16,}", "[key]", out)
    out = re.sub(r"Bearer\s+[A-Za-z0-9._~+/=-]{8,}", "Bearer [key]", out, flags=re.I)
    return f"{out[:MAX_MESSAGE_CHARS]}..." if len(out) > MAX_MESSAGE_CHARS else out


#: The wording of the context length error of OpenAI and of the endpoints that copy it (they do not all send the code).
TOO_LONG = re.compile(r"maximum context length|context[_ ]length|context window|too many (?:input )?tokens|prompt is too long|input is too long|reduce the length", re.I)
_BILLING = re.compile(r"credit_balance_exhausted|insufficient_quota")
_LIMIT = re.compile(r"spend_limit|usage_limit")


def _retry_after_ms(headers: httpx.Headers) -> Optional[int]:
    raw_ms = headers.get("retry-after-ms")
    if raw_ms:
        try:
            ms = float(raw_ms)
            if math.isfinite(ms) and ms >= 0:
                return int(math.floor(ms + 0.5))
        except ValueError:
            pass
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


def _parse_error(text: str) -> tuple[str, str, str]:
    """The ``(message, type, code)`` of an error body (empty strings when it is not the API's JSON)."""
    try:
        error = json.loads(text)["error"]
    except (ValueError, KeyError, TypeError):
        return "", "", ""
    if not isinstance(error, dict):
        return "", "", ""
    code = error.get("code")
    return (error["message"] if isinstance(error.get("message"), str) else "", error["type"] if isinstance(error.get("type"), str) else "", "" if code is None else str(code))


def _describe(prefix: str, message: str, type_: str, code: str) -> str:
    return f"{prefix}{f' {type_}' if type_ else ''}{f' ({code})' if code else ''}{f': {message}' if message else ''}"


def _http_error(status: int, headers: httpx.Headers, text: str, key: str) -> AiProviderError:
    """An error answer of the API: the status decides, the body's code and message say what."""
    message, type_, code_text = _parse_error(text)
    if status in (401, 403):
        code = "auth"
    elif status == 429:
        code = "auth" if _BILLING.search(code_text) or type_ == "insufficient_quota" else "bad_request" if _LIMIT.search(code_text) else "rate_limited"
    elif status == 413:
        code = "context_too_long"
    elif status == 400:
        code = "context_too_long" if code_text == "context_length_exceeded" or TOO_LONG.search(message) else "bad_request"
    elif code_text == "server_is_overloaded":
        code = "overloaded"
    elif status in (408, 409) or status >= 500:
        code = "unavailable"
    else:
        code = "bad_request"
    retry = _retry_after_ms(headers) if code in ("rate_limited", "overloaded", "unavailable") else None
    return AiProviderError(code, scrub_key(_describe(f"OpenAI API error {status}", message, type_, code_text), key), retry)


def _stream_error(raw: Any) -> AiProviderError:
    """An error object of the stream (``data: {"error": ...}``): the HTTP status is already 200, the kind is in the code and type."""
    if isinstance(raw, dict):
        message, type_, code_text = str(raw.get("message") if raw.get("message") is not None else ""), str(raw.get("type") if raw.get("type") is not None else ""), str(raw.get("code") if raw.get("code") is not None else "")
    else:
        message, type_, code_text = str(raw if raw is not None else ""), "", ""
    code = "unavailable"
    if code_text == "server_is_overloaded":
        code = "overloaded"
    elif "rate_limit" in code_text or type_ == "rate_limit_error":
        code = "rate_limited"
    elif code_text == "context_length_exceeded" or TOO_LONG.search(message):
        code = "context_too_long"
    elif code_text == "invalid_api_key":
        code = "auth"
    return AiProviderError(code, scrub_key(_describe("OpenAI API error", message, type_, code_text)))


def _network_error(error: BaseException, url: str, key: str) -> AiProviderError:
    """What a failed request becomes: the origin and the system's error code, never the key (nor the request)."""
    try:
        parts = urlsplit(url)
        origin = f"{parts.scheme}://{parts.hostname}{f':{parts.port}' if parts.port else ''}" if parts.scheme and parts.hostname else "the API"
    except ValueError:
        origin = "the API"
    code = failure_code(error)
    return AiProviderError("unavailable", scrub_key(f"could not reach the API at {origin}{f' ({code})' if code else ''}", key))


# ---------------------------------------------------------------------------------------------------------------------------------------------------
# Answer
# ---------------------------------------------------------------------------------------------------------------------------------------------------

def _num(value: Any) -> Optional[float]:
    return value if isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value) and value >= 0 else None


def _text_of(value: Any) -> str:
    return value if isinstance(value, str) else ""


class Answer:
    """What an answer (streamed or whole) collects until it can end: the tool calls by index, the usage, the refusal and the finish reason."""

    def __init__(self) -> None:
        self.calls: dict[int, dict[str, Any]] = {}
        self.last: Optional[int] = None
        self.refusal = ""
        self.finish: Optional[str] = None
        self.usage: Optional[Json] = None

    def _next_slot(self) -> int:
        return 0 if not self.calls else max(self.calls) + 1

    def add_tool_call(self, fragment: Json) -> None:
        """A fragment of a tool call: keyed by ``index``; an endpoint without one starts a call with each new id and goes on with the last one."""
        fn = fragment.get("function") if isinstance(fragment.get("function"), dict) else {}
        call_id = fragment["id"] if isinstance(fragment.get("id"), str) and fragment["id"] else None
        index = fragment.get("index")
        if isinstance(index, (int, float)) and not isinstance(index, bool):
            slot = int(index)
        elif call_id and (self.calls.get(self.last if self.last is not None else -1) or {}).get("id") != call_id:
            slot = self._next_slot()
        else:
            slot = self.last if self.last is not None else 0
        known = self.calls.get(slot)
        # some endpoints send index 0 for every call: a new id on a started call is a new call
        if known and known.get("id") and call_id and call_id != known["id"]:
            slot = self._next_slot()
        call = self.calls.get(slot)
        if call is None:
            call = {"name": "", "args": ""}
            self.calls[slot] = call
        self.last = slot
        if call_id and not call.get("id"):
            call["id"] = call_id
        if isinstance(fn.get("name"), str) and fn["name"] and not call["name"]:
            call["name"] = fn["name"]
        arguments = fn.get("arguments")
        if isinstance(arguments, str):
            call["args"] += arguments
        elif isinstance(arguments, dict):
            call["args"] += json.dumps(arguments, ensure_ascii=False, separators=(",", ":"))

    def events(self) -> list[AiChatEvent]:
        """The events after the text: the whole tool calls in index order, the usage, the end."""
        out: list[AiChatEvent] = []
        failure: Optional[str] = None
        emitted = 0
        for slot in sorted(self.calls):
            call = self.calls[slot]
            if not call["name"]:
                failure = failure or "the model sent a tool call without a name"
                continue
            try:
                args: Any = {} if call["args"].strip() == "" else json.loads(call["args"])
            except ValueError:
                args = None
            valid = isinstance(args, dict)
            if not valid:
                failure = failure or f"the model sent tool arguments that are not valid JSON ({call['name']})"
            emitted += 1
            out.append({"type": "tool-call", "callId": call.get("id") or f"call_{slot}", "name": call["name"], "args": args if valid else {}})
        out.append(self._usage_event())
        if failure:
            out.append({"type": "end", "reason": "error", "message": failure})
        elif emitted == 0 and self.refusal:
            out.append({"type": "end", "reason": "refused", "message": self.refusal})
        elif self.finish == "content_filter":
            out.append({"type": "end", "reason": "refused", "message": "the content filter stopped the answer"})
        elif self.finish == "length":
            out.append({"type": "end", "reason": "length"})
        else:
            # some endpoints end tool calls with ``stop``
            out.append({"type": "end", "reason": "tool-calls" if emitted > 0 else "stop"})
        return out

    def _usage_event(self) -> AiChatEvent:
        usage = self.usage
        if not usage:
            return {"type": "usage", "input": 0, "output": 0}
        details = usage.get("prompt_tokens_details") if isinstance(usage.get("prompt_tokens_details"), dict) else {}
        cached = _num(details.get("cached_tokens"))
        # GPT-5.6 and later write the cache by default; ordinary input is the prompt without what was read from and written to the cache
        written = _num(details.get("cache_write_tokens"))
        out: AiChatEvent = {"type": "usage", "input": max(0, (_num(usage.get("prompt_tokens")) or 0) - (cached or 0) - (written or 0)), "output": _num(usage.get("completion_tokens")) or 0}
        if cached is not None:
            out["cacheRead"] = cached
        if written is not None:
            out["cacheWrite"] = written
        return out


async def from_openai_stream(lines: AsyncIterable[str]) -> AsyncIterator[AiChatEvent]:
    """The events of one answer from the server-sent lines of its stream (``data:`` lines, blanks and comments, as received).  The tool calls come out whole after
    the last chunk, in index order, then the usage (zeros for an endpoint that sends none) and the end.  Raises an ``AiProviderError`` for an error object and for
    a stream that ends before a finish reason."""
    answer = Answer()
    async for raw in lines:
        line = raw[:-1] if raw.endswith("\r") else raw
        if not line.startswith("data:"):
            continue
        payload = line[5:].strip()
        if payload == "[DONE]":
            break
        try:
            event = json.loads(payload)
        except ValueError:
            continue
        if not isinstance(event, dict):
            continue
        if "error" in event and event["error"] not in (None, False, 0, ""):
            raise _stream_error(event["error"])
        if isinstance(event.get("usage"), dict):
            answer.usage = event["usage"]
        choices = event.get("choices")
        choice = next((c for c in choices if isinstance(c, dict) and ("index" not in c or c["index"] == 0)), None) if isinstance(choices, list) else None
        if choice is None:
            continue
        delta = choice.get("delta") if isinstance(choice.get("delta"), dict) else {}
        reasoning = _text_of(delta.get("reasoning_content")) or _text_of(delta.get("reasoning"))
        if reasoning:
            yield {"type": "reasoning", "delta": reasoning}
        if _text_of(delta.get("content")):
            yield {"type": "text", "delta": delta["content"]}
        answer.refusal += _text_of(delta.get("refusal"))
        if isinstance(delta.get("tool_calls"), list):
            for fragment in delta["tool_calls"]:
                if isinstance(fragment, dict):
                    answer.add_tool_call(fragment)
        if isinstance(choice.get("finish_reason"), str):
            answer.finish = choice["finish_reason"]
    if answer.finish is None:
        raise AiProviderError("unavailable", "the stream of the API ended before the answer was complete")
    for event in answer.events():
        yield event


def from_openai_response(data: Any) -> list[AiChatEvent]:
    """The events of a whole answer (the JSON body of a call made without ``stream``): the text in one event, then what a stream gives after its last chunk."""
    choices = data.get("choices") if isinstance(data, dict) else None
    choice = choices[0] if isinstance(choices, list) and choices else None
    if not isinstance(choice, dict):
        raise AiProviderError("unavailable", "the API answered in a form that is not understood")
    message = choice.get("message") if isinstance(choice.get("message"), dict) else {}
    events: list[AiChatEvent] = []
    reasoning = _text_of(message.get("reasoning_content")) or _text_of(message.get("reasoning"))
    if reasoning:
        events.append({"type": "reasoning", "delta": reasoning})
    if _text_of(message.get("content")):
        events.append({"type": "text", "delta": message["content"]})
    answer = Answer()
    answer.refusal = _text_of(message.get("refusal"))
    answer.finish = choice["finish_reason"] if isinstance(choice.get("finish_reason"), str) else "stop"
    answer.usage = data.get("usage") if isinstance(data.get("usage"), dict) else None
    if isinstance(message.get("tool_calls"), list):
        for index, call in enumerate(message["tool_calls"]):
            if isinstance(call, dict):
                answer.add_tool_call({**call, "index": index})
    events.extend(answer.events())
    return events


# ---------------------------------------------------------------------------------------------------------------------------------------------------
# Provider
# ---------------------------------------------------------------------------------------------------------------------------------------------------

def _setting(connection: QdResolvedConnection, name: str) -> Optional[str]:
    value = connection.settings.get(name)
    return value.strip() if isinstance(value, str) and value.strip() else None


def _url_of(connection: QdResolvedConnection, path: str) -> str:
    """The URL of an API path under the connection's base URL (``https://api.openai.com/v1`` unless ``baseUrl`` says otherwise), with ``?api-version=`` for Azure."""
    base = (_setting(connection, "baseUrl") or OPENAI_DEFAULT_BASE_URL).rstrip("/")
    version = _setting(connection, "apiVersion")
    return f"{base}{path}{f'?api-version={quote(version, safe=URI_COMPONENT_SAFE)}' if version else ''}"


def _key_of(connection: QdResolvedConnection) -> str:
    """The key of the connection; required for the API of OpenAI and of Azure, optional for another address (a local server may take none)."""
    key = _setting(connection, "apiKey")
    if key:
        return key
    host = "api.openai.com"
    base = _setting(connection, "baseUrl")
    if base:
        try:
            host = urlsplit(base).hostname or ""
        except ValueError:
            host = ""
    if host == "api.openai.com" or _setting(connection, "apiVersion"):
        raise AiProviderError("auth", "the connection has no API key")
    return ""


def _headers(connection: QdResolvedConnection, key: str, accept: str, as_json: bool) -> dict[str, str]:
    headers = {"accept": accept}
    if as_json:
        headers["content-type"] = "application/json"
    if key:
        if _setting(connection, "apiVersion"):
            headers["api-key"] = key
        else:
            headers["authorization"] = f"Bearer {key}"
    organization = _setting(connection, "organization")
    if organization:
        headers["openai-organization"] = organization
    return headers


async def list_openai_models(connection: QdResolvedConnection, client: Optional[httpx.AsyncClient] = None) -> list[AiModelInfo]:
    """The models of the API (``GET {baseUrl}/models``; embeddings, speech, image and moderation models and shut down ones left out), each with its capabilities
    from the table (or the conservative ones of an id the table does not know).  Raises an ``AiProviderError`` when the API refuses; used by ``models()`` and the
    tester."""
    key = _key_of(connection)
    url = _url_of(connection, "/models")
    owned = client is None
    http = client or httpx.AsyncClient(timeout=CLIENT_TIMEOUT)
    try:
        try:
            response = await http.get(url, headers=_headers(connection, key, "application/json", False), timeout=httpx.Timeout(MODELS_TIMEOUT_S, connect=10))
        except (httpx.HTTPError, httpx.InvalidURL, OSError) as error:
            raise _network_error(error, url, key) from None
        if not 200 <= response.status_code < 300:
            raise _http_error(response.status_code, response.headers, response.text, key)
        try:
            data = response.json()
        except ValueError:
            data = None
    finally:
        if owned:
            await http.aclose()
    if not isinstance(data, dict) or not isinstance(data.get("data"), list):
        raise AiProviderError("unavailable", "the API answered the list of models in a form that is not understood")
    today = date.today().isoformat()
    return [model_from_api(m) for m in data["data"]
            if isinstance(m, dict) and isinstance(m.get("id"), str) and is_chat_model_id(m["id"]) and not (m.get("shutdown_date") and str(m["shutdown_date"]) <= today)]


class OpenAiProvider:
    type = "openai"
    title = "OpenAI"
    connection_type = "openai"

    def __init__(self, http_client: Optional[httpx.AsyncClient] = None, capabilities: Optional[Callable[[str], Optional[dict[str, Any]]]] = None) -> None:
        #: The ``httpx.AsyncClient`` to use (tests give one over a mock transport); default one per call.
        self._client = http_client
        #: The capabilities of a model id (tests); default the table.
        self._capabilities = capabilities or model_capabilities

    async def models(self, connection: QdResolvedConnection) -> list[AiModelInfo]:
        try:
            return await list_openai_models(connection, self._client)
        except AiProviderError as error:
            # A gateway or an Azure deployment URL may not serve the listing: the table is what is known then
            if error.code == "bad_request" and re.search(r"API error (?:404|405)\b", str(error)):
                return openai_capabilities()
            raise

    async def chat(self, request: AiChatRequest, connection: QdResolvedConnection, signal: asyncio.Event) -> AsyncIterator[AiChatEvent]:
        key = _key_of(connection)
        url = _url_of(connection, "/chat/completions")
        known = self._capabilities(request["model"])
        streaming = not (known and known.get("streaming") is False)
        body = json.dumps(to_openai_body(request, stream=streaming), ensure_ascii=False, separators=(",", ":"))
        owned = self._client is None
        http = self._client or httpx.AsyncClient(timeout=CLIENT_TIMEOUT)
        response: Optional[httpx.Response] = None
        try:
            try:
                http_request = http.build_request("POST", url, headers=_headers(connection, key, "text/event-stream" if streaming else "application/json", True), content=body.encode("utf-8"))
                response = await or_abort(http.send(http_request, stream=True), signal)
            except Aborted:
                return
            except (httpx.HTTPError, httpx.InvalidURL, OSError) as error:
                if signal.is_set():
                    return
                raise _network_error(error, url, key) from None
            if not 200 <= response.status_code < 300:
                try:
                    text = (await or_abort(response.aread(), signal)).decode("utf-8", errors="replace")
                except Aborted:
                    return
                except (httpx.HTTPError, OSError):
                    text = ""
                raise _http_error(response.status_code, response.headers, text, key)
            try:
                if streaming:
                    async for event in from_openai_stream(read_lines(response, signal)):
                        yield event
                else:
                    try:
                        raw = await or_abort(response.aread(), signal)
                    except Aborted:
                        return
                    try:
                        data = json.loads(raw)
                    except ValueError:
                        data = None
                    for event in from_openai_response(data):
                        yield event
            except AiProviderError as error:
                if signal.is_set():
                    return
                raise AiProviderError(error.code, scrub_key(str(error), key), error.retry_after_ms) from None
            except Exception:  # noqa: BLE001 - a transport failure in the middle of the answer
                if signal.is_set():
                    return
                raise AiProviderError("unavailable", "the connection to the API was lost") from None
        finally:
            if response is not None:
                await close(response)
            if owned:
                await http.aclose()


def openai_provider(http_client: Optional[httpx.AsyncClient] = None, capabilities: Optional[Callable[[str], Optional[dict[str, Any]]]] = None) -> OpenAiProvider:
    return OpenAiProvider(http_client, capabilities)
