"""The Anthropic provider of the ai plugin: it only translates between ``IQdAiProvider`` and the Messages API (``POST /v1/messages``, streaming, API version
2026-10-21) over ``httpx``.  It keeps no state, stores nothing and never runs a tool.  The translation is two pure functions: ``to_anthropic_body`` (the
request to the JSON body) and ``from_anthropic_stream`` (the server-sent lines to events), both driven by the shared vectors (``providers.anthropic``).
The API key is never put in an error, a log line or an event.  A stop (the ``signal``) ends the call at once, also while it waits for the server."""

from __future__ import annotations

import asyncio
import base64
import json
import math
import re
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from typing import Any, AsyncIterable, AsyncIterator, Optional
from urllib.parse import quote, urlsplit

import httpx

from qodalis_server_abstractions import QdResolvedConnection
from qodalis_server_ai.model import AiCapabilityError, AiProviderError

from .models import anthropic_capabilities, model_from_api
from .transport import CLIENT_TIMEOUT, Aborted, close, failure_code, or_abort, read_lines

AiChatEvent = dict[str, Any]
AiChatRequest = dict[str, Any]
AiModelInfo = dict[str, Any]
Block = dict[str, Any]

#: The ``anthropic-version`` header: the current version of the API (the one that removed ``temperature``, ``top_p`` and ``top_k``, which this provider never sends).
ANTHROPIC_API_VERSION = "2026-10-21"
ANTHROPIC_DEFAULT_BASE_URL = "https://api.anthropic.com"
#: The most ``cache_control`` marks a request may carry.
MAX_CACHE_MARKS = 4
MODELS_PAGE_SIZE = 1000
MODELS_MAX_PAGES = 10
MODELS_TIMEOUT_S = 15.0
#: What `encodeURIComponent` leaves as it is.
URI_COMPONENT_SAFE = "-_.!~*'()"
MAX_MESSAGE_CHARS = 500


# ---------------------------------------------------------------------------------------------------------------------------------------------------
# Request
# ---------------------------------------------------------------------------------------------------------------------------------------------------

class CallIds:
    """The ids of tool calls on the wire.  The API takes ``[a-zA-Z0-9_-]`` in a tool_use id; the core may have renamed a repeated id to ``<id>~n``, so every
    other character becomes ``_`` and a different id that lands on an id already used gets ``_2``, ``_3``, ...  The same map serves a request's ``tool_use`` and
    ``tool_result``."""

    def __init__(self) -> None:
        self._by_original: dict[str, str] = {}
        self._used: set[str] = set()

    def map(self, original: str) -> str:
        known = self._by_original.get(original)
        if known is not None:
            return known
        base = re.sub(r"[^a-zA-Z0-9_-]", "_", original) or "_"
        candidate = base
        n = 2
        while candidate in self._used:
            candidate = f"{base}_{n}"
            n += 1
        self._used.add(candidate)
        self._by_original[original] = candidate
        return candidate


_TEXT_FILE = re.compile(r"^(?:text/.+|application/(?:json|xml|x-yaml|yaml|csv))$", re.I)


def _user_blocks(parts: list[dict[str, Any]]) -> list[Block]:
    blocks: list[Block] = []
    for part in parts:
        kind = part.get("kind")
        if kind == "text":
            if part["text"].strip():
                blocks.append({"type": "text", "text": part["text"]})
        elif kind == "image":
            blocks.append({"type": "image", "source": {"type": "base64", "media_type": part["mediaType"], "data": part["data"]}})
        elif kind == "file":
            if part["mediaType"] == "application/pdf":
                blocks.append({"type": "document", "source": {"type": "base64", "media_type": "application/pdf", "data": part["data"]}, "title": part["name"]})
            elif _TEXT_FILE.match(part["mediaType"]):
                text = base64.b64decode(part["data"]).decode("utf-8", errors="replace")
                blocks.append({"type": "document", "source": {"type": "text", "media_type": "text/plain", "data": text}, "title": part["name"]})
            else:
                raise AiCapabilityError("files", f"the file {part['name']} ({part['mediaType']}) cannot be sent to Anthropic: only PDF and text files can")
    return blocks


def _thinking_blocks(message: dict[str, Any]) -> list[Block]:
    """The thinking and redacted thinking blocks of an Anthropic answer, from the ``providerData`` the core stored with it (none for another provider's)."""
    stored = message.get("providerData")
    if not isinstance(stored, dict) or stored.get("type") != "anthropic":
        return []
    data = stored.get("data")
    items = data.get("thinking") if isinstance(data, dict) else None
    if not isinstance(items, list):
        return []
    blocks: list[Block] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        if item.get("type") == "thinking" and isinstance(item.get("thinking"), str) and isinstance(item.get("signature"), str):
            blocks.append({"type": "thinking", "thinking": item["thinking"], "signature": item["signature"]})
        elif item.get("type") == "redacted_thinking" and isinstance(item.get("data"), str):
            blocks.append({"type": "redacted_thinking", "data": item["data"]})
    return blocks


def _is_thinking(block: Block) -> bool:
    return block.get("type") in ("thinking", "redacted_thinking")


def _assistant_blocks(message: dict[str, Any], ids: CallIds, drop_thinking: bool) -> list[Block]:
    blocks: list[Block] = []
    for part in message.get("parts", []):
        if part.get("kind") == "text":
            if part["text"].strip():
                blocks.append({"type": "text", "text": part["text"]})
        elif part.get("kind") == "tool-call":
            args = part.get("args")
            blocks.append({"type": "tool_use", "id": ids.map(part["callId"]), "name": part["name"], "input": args if args is not None else {}})
        # ``reasoning`` is for display: what the model needs back is the signed blocks of providerData
    if drop_thinking:
        return blocks
    # An answer with only thinking (cut off by max_tokens, say) stays: leaving out part of a run of signed blocks is a 400.  A request may not end on it:
    # ``to_anthropic_body`` removes it when it is the last message.
    return [*_thinking_blocks(message), *blocks]


def to_anthropic_body(request: AiChatRequest, drop_thinking: bool = False) -> dict[str, Any]:
    """The body of ``POST /v1/messages`` for a request.  Pure: the same request always gives the same body.  ``drop_thinking`` leaves every ``thinking`` and
    ``redacted_thinking`` block out of the history (the recovery from a rejected thinking history)."""
    ids = CallIds()
    messages: list[dict[str, Any]] = []
    #: Per message of the request: the block its content ended with, as (message, block) of the wire messages.
    last_block: dict[int, tuple[int, int]] = {}
    tool_group: Optional[dict[str, Any]] = None
    for index, message in enumerate(request["messages"]):
        if message["role"] == "tool":
            # Every result of one assistant turn goes in one user message, ahead of any text
            block: Block = {"type": "tool_result", "tool_use_id": ids.map(message["callId"])}
            if message.get("text"):
                block["content"] = message["text"]
            if message.get("isError"):
                block["is_error"] = True
            if tool_group is None or not messages or messages[-1] is not tool_group:
                tool_group = {"role": "user", "content": []}
                messages.append(tool_group)
            tool_group["content"].append(block)
            last_block[index] = (len(messages) - 1, len(tool_group["content"]) - 1)
            continue
        content = _user_blocks(message.get("parts", [])) if message["role"] == "user" else _assistant_blocks(message, ids, drop_thinking)
        if not content:
            continue
        messages.append({"role": message["role"], "content": content})
        # cache_control never goes on a thinking block (400): a message of thinking alone takes no mark
        if not _is_thinking(content[-1]):
            last_block[index] = (len(messages) - 1, len(content) - 1)
    # A request must not end on a thinking block (400)
    if messages and messages[-1]["role"] == "assistant" and all(_is_thinking(b) for b in messages[-1]["content"]):
        messages.pop()

    # cacheBreakpoints are indexes of request messages; the API takes at most four marks, the last ones win
    marks: dict[tuple[int, int], tuple[int, int]] = {}
    for index in request.get("cacheBreakpoints") or []:
        at = last_block.get(index) if isinstance(index, int) and not isinstance(index, bool) else None
        if at is not None and at[0] < len(messages):
            marks[at] = at
    for m, b in sorted(marks.values())[-MAX_CACHE_MARKS:]:
        messages[m]["content"][b] = {**messages[m]["content"][b], "cache_control": {"type": "ephemeral"}}

    body: dict[str, Any] = {"model": request["model"], "max_tokens": request["maxOutputTokens"], "stream": True}
    if request.get("system"):
        body["system"] = request["system"]
    effort = request.get("effort")
    if effort and effort != "off":
        body["thinking"] = {"type": "adaptive", "display": "summarized"}
    output: dict[str, Any] = {}
    if effort and effort != "off":
        output["effort"] = effort
    if request.get("responseSchema"):
        output["format"] = {"type": "json_schema", "schema": request["responseSchema"]}
    if output:
        body["output_config"] = output
    if request.get("tools"):
        body["tools"] = [{"name": t["name"], "description": t["description"], "input_schema": t["inputSchema"]} for t in request["tools"]]
    body["messages"] = messages
    return body


# ---------------------------------------------------------------------------------------------------------------------------------------------------
# Errors
# ---------------------------------------------------------------------------------------------------------------------------------------------------

def scrub_key(text: str, key: Optional[str] = None) -> str:
    """Takes the key out of a text: the connection's own key and anything shaped like an Anthropic key."""
    out = text.replace(key, "[key]") if key else text
    out = re.sub(r"sk-ant-[A-Za-z0-9_-]+", "[key]", out)
    return f"{out[:MAX_MESSAGE_CHARS]}..." if len(out) > MAX_MESSAGE_CHARS else out


#: The wording the API is known to use when the input does not fit the context window (the documentation names no message for it).
TOO_LONG = re.compile(r"prompt is too long|input is too long|exceeds? the (?:maximum )?context|context (?:window|length|limit)|too many (?:input )?tokens|maximum context", re.I)

#: The message of the 400 for a thinking block that fails the preserved-thinking prefix check.  The documentation (build-with-claude/preserved-thinking/
#: fix-bound-to-a-different-conversation, "Handle the error in code") says to match this sentence only: the rest of the message can change.
BOUND_TO_OTHER_CONVERSATION = re.compile(r"The block is bound to a different conversation")


def _by_error_type(type_: Optional[str], message: str) -> Optional[str]:
    if type_ in ("authentication_error", "permission_error", "billing_error"):
        return "auth"
    if type_ == "rate_limit_error":
        return "rate_limited"
    if type_ == "overloaded_error":
        return "overloaded"
    if type_ == "request_too_large":
        return "context_too_long"
    if type_ == "invalid_request_error":
        return "context_too_long" if TOO_LONG.search(message) else "bad_request"
    if type_ == "not_found_error":
        return "bad_request"
    if type_ in ("api_error", "timeout_error"):
        return "unavailable"
    return None


def _retry_after_ms(value: Optional[str]) -> Optional[int]:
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


def _error_message_of(text: str) -> str:
    """The ``error.message`` of an error body (empty when the body is not the API's JSON)."""
    try:
        message = json.loads(text)["error"]["message"]
    except (ValueError, KeyError, TypeError):
        return ""
    return message if isinstance(message, str) else ""


def _stream_error(error: Any) -> AiProviderError:
    """An error of the stream (``event: error``): the HTTP status is already 200, the kind is in the error's type."""
    error = error if isinstance(error, dict) else {}
    type_ = error.get("type") if isinstance(error.get("type"), str) else None
    message = error.get("message") if isinstance(error.get("message"), str) else ""
    return AiProviderError(_by_error_type(type_, message) or "unavailable", scrub_key(f"Anthropic API error{f' {type_}' if type_ else ''}{f': {message}' if message else ''}"))


def _http_error(status: int, headers: httpx.Headers, text: str, key: str) -> AiProviderError:
    """An error answer of the API: the status decides, the body's type and message say what."""
    type_: Optional[str] = None
    message = ""
    error_code: Optional[str] = None
    try:
        error = json.loads(text)["error"]
        if isinstance(error.get("type"), str):
            type_ = error["type"]
        if isinstance(error.get("message"), str):
            message = error["message"]
        details = error.get("details")
        if isinstance(details, dict) and isinstance(details.get("error_code"), str):
            error_code = details["error_code"]
    except (ValueError, KeyError, TypeError, AttributeError):
        pass  # not JSON (a gateway's page): the status alone says it
    if status in (401, 402, 403):
        code = "auth"
    elif status == 413:
        code = "context_too_long"
    elif status == 429:
        code = "bad_request" if error_code == "enforced_spend_limit_reached" else "rate_limited"
    elif status == 529:
        code = "overloaded"
    elif status == 400:
        code = "context_too_long" if TOO_LONG.search(message) else "bad_request"
    elif status in (408, 409) or status >= 500:
        code = "unavailable"
    else:
        code = _by_error_type(type_, message) or "bad_request"
    retry = _retry_after_ms(headers.get("retry-after")) if code in ("rate_limited", "overloaded", "unavailable") else None
    return AiProviderError(code, scrub_key(f"Anthropic API error {status}{f' {type_}' if type_ else ''}{f': {message}' if message else ''}", key), retry)


def _network_error(error: BaseException, url: str, key: str) -> AiProviderError:
    """What a failed request becomes: the origin and the system's error code, never the key (nor the request)."""
    try:
        parts = urlsplit(url)
        origin = f"{parts.scheme}://{parts.hostname}{f':{parts.port}' if parts.port else ''}" if parts.scheme and parts.hostname else "the API"
    except ValueError:
        origin = "the API"
    code = failure_code(error)
    return AiProviderError("unavailable", scrub_key(f"could not reach the Anthropic API at {origin}{f' ({code})' if code else ''}", key))


# ---------------------------------------------------------------------------------------------------------------------------------------------------
# Stream
# ---------------------------------------------------------------------------------------------------------------------------------------------------

def _end_reason(stop: Any) -> str:
    if stop == "tool_use":
        return "tool-calls"
    if stop in ("max_tokens", "model_context_window_exceeded"):
        return "length"
    if stop == "refusal":
        return "refused"
    return "stop"


def _is_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


async def from_anthropic_stream(lines: AsyncIterable[str]) -> AsyncIterator[AiChatEvent]:
    """The events of one answer from the server-sent lines of its stream (``event:``/``data:`` lines and blanks, as received).  A tool call is yielded whole when
    its block closes.  Thinking blocks are kept in the order received and handed back in ``end.providerData`` as ``{thinking: [...]}``.  Raises an
    ``AiProviderError`` for an ``error`` event and for a stream that ends before ``message_stop``."""
    active: dict[Any, dict[str, Any]] = {}
    thinking: list[dict[str, str]] = []
    usage: dict[str, int] = {}
    stop: Any = None
    explanation: Optional[str] = None
    failure: Optional[str] = None
    finished = False

    def absorb(u: Any) -> None:
        if not isinstance(u, dict):
            return
        for source, target in (("input_tokens", "input"), ("output_tokens", "output"), ("cache_read_input_tokens", "cacheRead"), ("cache_creation_input_tokens", "cacheWrite")):
            if _is_number(u.get(source)):
                usage[target] = u[source]

    async for raw in lines:
        line = raw[:-1] if raw.endswith("\r") else raw
        if not line.startswith("data:"):
            continue
        payload = line[5:]
        if payload.startswith(" "):
            payload = payload[1:]
        try:
            event = json.loads(payload)
        except ValueError:
            continue
        kind = event.get("type") if isinstance(event, dict) else None
        if kind == "message_start":
            absorb((event.get("message") or {}).get("usage") if isinstance(event.get("message"), dict) else None)
        elif kind == "content_block_start":
            block = event.get("content_block") if isinstance(event.get("content_block"), dict) else {}
            index = event.get("index")
            if block.get("type") == "text":
                if isinstance(block.get("text"), str) and block["text"]:
                    yield {"type": "text", "delta": block["text"]}
            elif block.get("type") == "thinking":
                text = block["thinking"] if isinstance(block.get("thinking"), str) else ""
                active[index] = {"kind": "thinking", "thinking": text, "signature": block["signature"] if isinstance(block.get("signature"), str) else ""}
                if text:
                    yield {"type": "reasoning", "delta": text}
            elif block.get("type") == "redacted_thinking":
                active[index] = {"kind": "redacted", "data": block["data"] if isinstance(block.get("data"), str) else ""}
            elif block.get("type") == "tool_use":
                active[index] = {"kind": "tool", "id": str(block.get("id") if block.get("id") is not None else ""), "name": str(block.get("name") if block.get("name") is not None else ""), "json": ""}
            else:
                active[index] = {"kind": "other"}
        elif kind == "content_block_delta":
            delta = event.get("delta") if isinstance(event.get("delta"), dict) else {}
            block = active.get(event.get("index"))
            if delta.get("type") == "text_delta":
                if isinstance(delta.get("text"), str) and delta["text"]:
                    yield {"type": "text", "delta": delta["text"]}
            elif delta.get("type") == "thinking_delta" and block and block["kind"] == "thinking":
                if isinstance(delta.get("thinking"), str) and delta["thinking"]:
                    block["thinking"] += delta["thinking"]
                    yield {"type": "reasoning", "delta": delta["thinking"]}
            elif delta.get("type") == "signature_delta" and block and block["kind"] == "thinking":
                if isinstance(delta.get("signature"), str):
                    block["signature"] = delta["signature"]
            elif delta.get("type") == "input_json_delta" and block and block["kind"] == "tool":
                if isinstance(delta.get("partial_json"), str):
                    block["json"] += delta["partial_json"]
        elif kind == "content_block_stop":
            block = active.pop(event.get("index"), None)
            if block is None:
                pass
            elif block["kind"] == "thinking":
                thinking.append({"type": "thinking", "thinking": block["thinking"], "signature": block["signature"]})
            elif block["kind"] == "redacted":
                thinking.append({"type": "redacted_thinking", "data": block["data"]})
            elif block["kind"] == "tool":
                try:
                    args: Any = {} if block["json"].strip() == "" else json.loads(block["json"])
                except ValueError:
                    args = None
                if not isinstance(args, dict):
                    failure = failure or f"the model sent tool arguments that are not valid JSON ({block['name']})"
                else:
                    yield {"type": "tool-call", "callId": block["id"], "name": block["name"], "args": args}
        elif kind == "message_delta":
            delta = event.get("delta") if isinstance(event.get("delta"), dict) else {}
            if delta.get("stop_reason") is not None:
                stop = delta["stop_reason"]
            details = delta.get("stop_details")
            if isinstance(details, dict) and isinstance(details.get("explanation"), str):
                explanation = details["explanation"]
            absorb(event.get("usage"))
        elif kind == "message_stop":
            finished = True
        elif kind == "error":
            raise _stream_error(event.get("error"))
        # ping and the events of a newer API are ignored
        if finished:
            break
    if not finished:
        raise AiProviderError("unavailable", "the Anthropic stream ended before the answer was complete")

    if "input" in usage or "output" in usage:
        out: AiChatEvent = {"type": "usage", "input": usage.get("input", 0), "output": usage.get("output", 0)}
        if "cacheRead" in usage:
            out["cacheRead"] = usage["cacheRead"]
        if "cacheWrite" in usage:
            out["cacheWrite"] = usage["cacheWrite"]
        yield out
    if failure:
        yield {"type": "end", "reason": "error", "message": failure}
        return
    reason = _end_reason(stop)
    end: AiChatEvent = {"type": "end", "reason": reason}
    if reason == "refused" and explanation:
        end["message"] = explanation
    if thinking:
        end["providerData"] = {"thinking": thinking}
    yield end


# ---------------------------------------------------------------------------------------------------------------------------------------------------
# Provider
# ---------------------------------------------------------------------------------------------------------------------------------------------------

def _key_of(connection: QdResolvedConnection) -> str:
    key = connection.settings.get("apiKey")
    if not isinstance(key, str) or not key.strip():
        raise AiProviderError("auth", "the connection has no API key")
    return key.strip()


def _url_of(connection: QdResolvedConnection, path: str) -> str:
    """The URL of an API path under the connection's base URL (``https://api.anthropic.com`` unless ``baseUrl`` says otherwise; a trailing ``/v1`` is accepted)."""
    configured = connection.settings.get("baseUrl")
    base = (configured.strip() if isinstance(configured, str) and configured.strip() else ANTHROPIC_DEFAULT_BASE_URL).rstrip("/")
    return f"{base if base.endswith('/v1') else f'{base}/v1'}{path}"


def _headers(key: str, as_json: bool) -> dict[str, str]:
    headers = {"x-api-key": key, "anthropic-version": ANTHROPIC_API_VERSION}
    headers.update({"content-type": "application/json", "accept": "text/event-stream"} if as_json else {"accept": "application/json"})
    return headers


async def list_anthropic_models(connection: QdResolvedConnection, client: Optional[httpx.AsyncClient] = None) -> list[AiModelInfo]:
    """The models of the API (``GET /v1/models``, every page, retired ones left out), each with its capabilities from the table (or the conservative ones of an
    id the table does not know).  Raises an ``AiProviderError`` when the API refuses; used by ``models()`` and by the connection's tester."""
    key = _key_of(connection)
    models: list[AiModelInfo] = []
    after: Optional[str] = None
    owned = client is None
    http = client or httpx.AsyncClient(timeout=CLIENT_TIMEOUT)
    try:
        for _ in range(MODELS_MAX_PAGES):
            cursor = f"&after_id={quote(after, safe=URI_COMPONENT_SAFE)}" if after else ""
            url = f"{_url_of(connection, '/models')}?limit={MODELS_PAGE_SIZE}{cursor}"
            try:
                response = await http.get(url, headers=_headers(key, False), timeout=httpx.Timeout(MODELS_TIMEOUT_S, connect=10))
            except (httpx.HTTPError, httpx.InvalidURL, OSError) as error:
                raise _network_error(error, url, key) from None
            if response.status_code >= 300 or response.status_code < 200:
                raise _http_error(response.status_code, response.headers, response.text, key)
            try:
                data = response.json()
            except ValueError:
                data = None
            if not isinstance(data, dict) or not isinstance(data.get("data"), list):
                raise AiProviderError("unavailable", "the Anthropic API answered the list of models in a form that is not understood")
            for entry in data["data"]:
                if isinstance(entry, dict) and isinstance(entry.get("id"), str) and entry.get("lifecycle") != "retired":
                    models.append(model_from_api(entry))
            if not data.get("has_more") or not data.get("last_id"):
                break
            after = data["last_id"]
    finally:
        if owned:
            await http.aclose()
    return models


class AnthropicProvider:
    type = "anthropic"
    title = "Anthropic"
    connection_type = "anthropic"

    def __init__(self, http_client: Optional[httpx.AsyncClient] = None) -> None:
        #: The ``httpx.AsyncClient`` to use (tests give one over a mock transport); default one per call.
        self._client = http_client

    async def models(self, connection: QdResolvedConnection) -> list[AiModelInfo]:
        try:
            return await list_anthropic_models(connection, self._client)
        except AiProviderError as error:
            # A gateway in front of the API may not serve the listing: the table is what is known then
            if error.code == "bad_request" and re.search(r"API error (?:404|405)\b", str(error)):
                return anthropic_capabilities()
            raise

    async def chat(self, request: AiChatRequest, connection: QdResolvedConnection, signal: asyncio.Event) -> AsyncIterator[AiChatEvent]:
        key = _key_of(connection)
        url = _url_of(connection, "/messages")
        body = json.dumps(to_anthropic_body(request), ensure_ascii=False, separators=(",", ":"))
        owned = self._client is None
        http = self._client or httpx.AsyncClient(timeout=CLIENT_TIMEOUT)
        response: Optional[httpx.Response] = None
        try:
            # At most one retry, and only before anything was yielded: the rejection comes as the HTTP answer, ahead of the stream
            attempt = 0
            while True:
                try:
                    http_request = http.build_request("POST", url, headers=_headers(key, True), content=body.encode("utf-8"))
                    response = await or_abort(http.send(http_request, stream=True), signal)
                except Aborted:
                    return
                except (httpx.HTTPError, httpx.InvalidURL, OSError) as error:
                    if signal.is_set():
                        return
                    raise _network_error(error, url, key) from None
                if 200 <= response.status_code < 300:
                    break
                try:
                    text = (await or_abort(response.aread(), signal)).decode("utf-8", errors="replace")
                except Aborted:
                    return
                except (httpx.HTTPError, OSError):
                    text = ""
                status, headers = response.status_code, response.headers
                await close(response)
                response = None
                if attempt == 0 and status == 400 and BOUND_TO_OTHER_CONVERSATION.search(_error_message_of(text)):
                    # The signed blocks no longer match what came before them (the core replaced the oldest turns by a summary, say) and every later turn would send
                    # them again: send the history without them, as the documentation says, and let a second failure be mapped as usual
                    stripped = json.dumps(to_anthropic_body(request, drop_thinking=True), ensure_ascii=False, separators=(",", ":"))
                    if stripped != body:
                        body = stripped
                        attempt += 1
                        continue
                raise _http_error(status, headers, text, key)
            try:
                async for event in from_anthropic_stream(read_lines(response, signal)):
                    yield event
            except AiProviderError as error:
                if signal.is_set():
                    return
                raise AiProviderError(error.code, scrub_key(str(error), key), error.retry_after_ms) from None
            except Exception:  # noqa: BLE001 - a transport failure in the middle of the answer
                if signal.is_set():
                    return
                raise AiProviderError("unavailable", "the connection to the Anthropic API was lost") from None
        finally:
            if response is not None:
                await close(response)
            if owned:
                await http.aclose()


def anthropic_provider(http_client: Optional[httpx.AsyncClient] = None) -> AnthropicProvider:
    return AnthropicProvider(http_client)
