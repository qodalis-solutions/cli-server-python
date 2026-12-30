"""The OpenAI-compatible provider: the translation cases of the shared vectors (``providers.openai``, built from the documentation, no network), the HTTP side
with an ``httpx.MockTransport`` (headers, Azure, errors, models, a model without streaming, a stop, the tester) and the entry point.  Ported from Node
``ai-openai.test.ts``."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any, AsyncIterator, Optional

import httpx
import pytest
from fastapi.testclient import TestClient

from qodalis_server import QdServerOptions, create_qd_server
from qodalis_server_abstractions import QdResolvedConnection
from qodalis_server_ai import plugin as ai_entry
from qodalis_server_ai.model import AI_SERVICE, AiProviderError
from qodalis_server_ai.service import AiService
from qodalis_server_ai_openai import plugin as openai_entry
from qodalis_server_ai_openai.models import model_capabilities, openai_capabilities
from qodalis_server_ai_openai.provider import from_openai_response, from_openai_stream, openai_provider, to_openai_body

ROOT = Path(__file__).resolve().parents[1]
VECTORS = json.loads((Path(__file__).parent / "fixtures" / "2026-12-30-ai-assistant-vectors.json").read_text(encoding="utf-8"))["providers"]["openai"]
KEY = "sk-proj-TEST-SECRET-KEY-0123456789abcdef"


def connection(**settings: Any) -> QdResolvedConnection:
    return QdResolvedConnection(name="gpt", type="openai", kind="ai", settings={"apiKey": KEY, **settings})


async def lines_of(lines: list[str]) -> AsyncIterator[str]:
    for line in lines:
        yield line


async def collect(stream: AsyncIterator[dict[str, Any]]) -> tuple[list[dict[str, Any]], Optional[BaseException]]:
    events: list[dict[str, Any]] = []
    try:
        async for event in stream:
            events.append(event)
    except Exception as error:  # noqa: BLE001 - the error is what the test looks at
        return events, error
    return events, None


class Fake:
    """An ``httpx.AsyncClient`` over a mock transport that answers from a queue and keeps what it was asked."""

    def __init__(self, *answers: Any) -> None:
        self.queue = list(answers)
        self.calls: list[httpx.Request] = []
        self.client = httpx.AsyncClient(transport=httpx.MockTransport(self.handle))

    def handle(self, request: httpx.Request) -> httpx.Response:
        self.calls.append(request)
        if not self.queue:
            raise RuntimeError("no answer queued")
        nxt = self.queue.pop(0)
        if isinstance(nxt, BaseException):
            raise nxt
        return nxt(request) if callable(nxt) else nxt

    def body(self, at: int = 0) -> Any:
        return json.loads(self.calls[at].content)


def sse(lines: list[str]) -> httpx.Response:
    return httpx.Response(200, content=("\n".join(lines) + "\n").encode("utf-8"), headers={"content-type": "text/event-stream"})


def request(**extra: Any) -> dict[str, Any]:
    return {"model": "gpt-6.2-sol", "system": "sys", "messages": [{"role": "user", "parts": [{"kind": "text", "text": "hi"}]}], "tools": [], "maxOutputTokens": 100, **extra}


def new_signal() -> asyncio.Event:
    return asyncio.Event()


class Chunked(httpx.AsyncByteStream):
    def __init__(self, chunks: list[bytes], then_wait: bool = False) -> None:
        self.chunks = chunks
        self.then_wait = then_wait
        self.closed = False

    async def __aiter__(self) -> AsyncIterator[bytes]:
        for chunk in self.chunks:
            yield chunk
        if self.then_wait:
            await asyncio.Event().wait()

    async def aclose(self) -> None:
        self.closed = True


LINES = VECTORS["streamCases"][0]["lines"]


# --- the vectors: the request body ------------------------------------------------------------------------------------------------------------------------

@pytest.mark.parametrize("case", VECTORS["requestCases"], ids=lambda c: c["name"][:60])
def test_vectors_request_body(case: dict[str, Any]) -> None:
    assert case["source"] == "documentation"
    assert to_openai_body(case["request"]) == case["body"]


def test_does_not_change_the_request_it_is_given() -> None:
    for case in VECTORS["requestCases"]:
        before = json.dumps(case["request"])
        to_openai_body(case["request"])
        assert json.dumps(case["request"]) == before


def test_no_message_of_any_request_case_is_empty_and_every_tool_message_follows_its_call() -> None:
    for case in VECTORS["requestCases"]:
        messages = to_openai_body(case["request"])["messages"]
        open_calls: set[str] = set()
        for m in messages:
            if m["role"] == "tool":
                assert m["tool_call_id"] in open_calls
                open_calls.discard(m["tool_call_id"])
                assert len(str(m["content"])) > 0
            else:
                assert not open_calls
                if m["role"] == "assistant":
                    assert m.get("content") or m.get("tool_calls")
                    for t in m.get("tool_calls", []):
                        open_calls.add(t["id"])
                else:
                    assert len(m["content"]) > 0
        assert messages


def test_refuses_a_file_type_it_cannot_send_naming_files() -> None:
    bad = request(messages=[{"role": "user", "parts": [{"kind": "file", "name": "a.zip", "mediaType": "application/zip", "data": "UEs="}]}])
    with pytest.raises(Exception, match="files|zip"):
        to_openai_body(bad)


def test_sends_max_completion_tokens_never_max_tokens_and_no_stream_options_for_a_whole_answer() -> None:
    body = to_openai_body(request(), stream=False)
    assert body["max_completion_tokens"] == 100
    assert "max_tokens" not in body and "stream" not in body and "stream_options" not in body


# --- the vectors: the stream and the whole answer ---------------------------------------------------------------------------------------------------------

@pytest.mark.parametrize("case", VECTORS["streamCases"], ids=lambda c: c["name"][:60])
async def test_vectors_stream(case: dict[str, Any]) -> None:
    assert case["source"] == "documentation"
    events, error = await collect(from_openai_stream(lines_of(case["lines"])))
    assert events == case["events"]
    if case.get("error"):
        assert isinstance(error, AiProviderError) and error.code == case["error"]["code"]
    else:
        assert error is None


async def test_accepts_carriage_returns_at_the_line_ends() -> None:
    case = VECTORS["streamCases"][0]
    events, _ = await collect(from_openai_stream(lines_of([line + "\r" for line in case["lines"]])))
    assert events == case["events"]


@pytest.mark.parametrize("case", VECTORS["responseCases"], ids=lambda c: c["name"][:60])
def test_vectors_whole_answer(case: dict[str, Any]) -> None:
    assert case["source"] == "documentation"
    assert from_openai_response(case["response"]) == case["events"]


def test_an_answer_without_choices_is_unavailable() -> None:
    with pytest.raises(AiProviderError):
        from_openai_response({"id": "x", "choices": []})


# --- the vectors: errors ----------------------------------------------------------------------------------------------------------------------------------

@pytest.mark.parametrize("case", VECTORS["errorCases"], ids=lambda c: c["name"][:60])
async def test_vectors_errors(case: dict[str, Any]) -> None:
    assert case["source"] == "documentation"
    fake = Fake(httpx.Response(case["status"], content=case["body"].encode("utf-8"), headers=case["headers"]))
    events, error = await collect(openai_provider(http_client=fake.client).chat(request(), connection(), new_signal()))
    assert events == []
    assert isinstance(error, AiProviderError)
    assert error.code == case["code"]
    assert error.retry_after_ms == case.get("retryAfterMs")


@pytest.mark.parametrize("case", VECTORS["networkCases"], ids=lambda c: c["name"][:60])
async def test_vectors_network(case: dict[str, Any]) -> None:
    fake = Fake(httpx.ConnectError(f"could not reach https://api.openai.com with {KEY}"))
    _, error = await collect(openai_provider(http_client=fake.client).chat(request(), connection(), new_signal()))
    assert isinstance(error, AiProviderError) and error.code == case["code"]
    assert KEY not in str(error)


async def test_a_stop_before_the_answer_ends_the_stream_without_an_error() -> None:
    signal = new_signal()

    def blocked(_request: httpx.Request) -> httpx.Response:
        signal.set()
        raise httpx.ConnectError("aborted")

    events, error = await collect(openai_provider(http_client=Fake(blocked).client).chat(request(), connection(), signal))
    assert events == [] and error is None


async def test_a_stop_in_the_middle_of_the_body_closes_the_request_and_throws_nothing() -> None:
    first = (LINES[0] + "\n\n" + LINES[2] + "\n\n").encode("utf-8")
    body = Chunked([first], then_wait=True)
    signal = new_signal()
    events: list[dict[str, Any]] = []

    async def run() -> None:
        async for e in openai_provider(http_client=Fake(httpx.Response(200, stream=body)).client).chat(request(), connection(), signal):
            events.append(e)
            signal.set()

    await asyncio.wait_for(run(), 2)
    assert events == [{"type": "text", "delta": "Hello"}]
    assert body.closed


async def test_a_stop_interrupts_a_read_that_is_waiting_for_bytes() -> None:
    body = Chunked([(LINES[0] + "\n\n").encode("utf-8")], then_wait=True)
    signal = new_signal()
    task = asyncio.ensure_future(collect(openai_provider(http_client=Fake(httpx.Response(200, stream=body)).client).chat(request(), connection(), signal)))
    await asyncio.sleep(0.05)
    assert not task.done()
    signal.set()
    events, error = await asyncio.wait_for(task, 2)
    assert error is None and body.closed


async def test_a_stop_interrupts_the_wait_for_the_response_headers() -> None:
    gate = asyncio.Event()

    class Slow(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            await gate.wait()
            return httpx.Response(200)

    signal = new_signal()
    task = asyncio.ensure_future(collect(openai_provider(http_client=httpx.AsyncClient(transport=Slow())).chat(request(), connection(), signal)))
    await asyncio.sleep(0.05)
    signal.set()
    events, error = await asyncio.wait_for(task, 2)
    assert events == [] and error is None


async def test_a_stop_interrupts_a_whole_answer_that_is_slow_to_arrive() -> None:
    body = Chunked([b"{"], then_wait=True)
    signal = new_signal()
    caps = lambda id_: {**model_capabilities("gpt-4.1"), "streaming": False}  # noqa: E731
    task = asyncio.ensure_future(collect(openai_provider(http_client=Fake(httpx.Response(200, stream=body)).client, capabilities=caps).chat(request(model="x"), connection(), signal)))
    await asyncio.sleep(0.05)
    signal.set()
    events, error = await asyncio.wait_for(task, 2)
    assert events == [] and error is None


async def test_the_key_appears_in_no_thrown_message_even_when_the_api_or_a_custom_base_url_echoes_it() -> None:
    body = json.dumps({"error": {"message": f"Incorrect API key provided: {KEY}", "type": "invalid_request_error", "param": None, "code": "invalid_api_key"}})
    for settings in ({}, {"baseUrl": "http://gateway.local/v1"}):
        _, error = await collect(openai_provider(http_client=Fake(httpx.Response(401, content=body.encode())).client).chat(request(), connection(**settings), new_signal()))
        assert isinstance(error, AiProviderError)
        assert KEY not in str(error) and "TEST-SECRET" not in str(error) and KEY not in repr(error)


async def test_a_key_shaped_like_an_openai_key_is_scrubbed_even_when_it_is_not_the_connections_own() -> None:
    body = json.dumps({"error": {"message": "bad key sk-proj-OTHERKEY1234567890abcdef", "type": "invalid_request_error", "code": "invalid_api_key"}})
    _, error = await collect(openai_provider(http_client=Fake(httpx.Response(401, content=body.encode())).client).chat(request(), connection(), new_signal()))
    assert "OTHERKEY" not in str(error)


async def test_a_key_in_an_error_object_of_the_stream_is_scrubbed_too() -> None:
    lines = ["data: " + json.dumps({"error": {"message": f"trouble with {KEY}", "type": "server_error", "code": None}}), ""]
    _, error = await collect(openai_provider(http_client=Fake(sse(lines)).client).chat(request(), connection(), new_signal()))
    assert isinstance(error, AiProviderError) and error.code == "unavailable" and KEY not in str(error)


async def test_a_mid_stream_transport_failure_is_unavailable_without_the_key() -> None:
    class Broken(httpx.AsyncByteStream):
        async def __aiter__(self) -> AsyncIterator[bytes]:
            yield b": ping\n"
            raise httpx.ReadError(f"boom {KEY}")

    _, error = await collect(openai_provider(http_client=Fake(httpx.Response(200, stream=Broken())).client).chat(request(), connection(), new_signal()))
    assert isinstance(error, AiProviderError) and error.code == "unavailable" and KEY not in str(error)


async def test_a_connection_without_a_key_sends_no_authorization_header_for_a_local_endpoint_but_the_openai_address_needs_one() -> None:
    fake = Fake(sse(LINES))
    await collect(openai_provider(http_client=fake.client).chat(request(), connection(apiKey="", baseUrl="http://localhost:1234/v1"), new_signal()))
    assert "authorization" not in fake.calls[0].headers
    none = Fake()
    _, error = await collect(openai_provider(http_client=none.client).chat(request(), connection(apiKey=""), new_signal()))
    assert isinstance(error, AiProviderError) and error.code == "auth"
    assert none.calls == []


# --- chat over HTTP ---------------------------------------------------------------------------------------------------------------------------------------

async def test_posts_chat_completions_with_a_bearer_key_the_body_and_streams_the_events() -> None:
    fake = Fake(sse(LINES))
    req = request(system="be brief")
    events, error = await collect(openai_provider(http_client=fake.client).chat(req, connection(), new_signal()))
    assert error is None
    assert events == VECTORS["streamCases"][0]["events"]
    call = fake.calls[0]
    assert str(call.url) == "https://api.openai.com/v1/chat/completions"
    assert call.method == "POST"
    assert call.headers["authorization"] == f"Bearer {KEY}"
    assert call.headers["content-type"] == "application/json"
    assert "api-key" not in call.headers and "openai-organization" not in call.headers
    assert fake.body() == to_openai_body(req)
    assert fake.body()["stream"] is True and fake.body()["stream_options"] == {"include_usage": True}


@pytest.mark.parametrize("base_url,url", [
    ("http://gateway.local:8080/v1/", "http://gateway.local:8080/v1/chat/completions"),
    ("http://gateway.local/proxy", "http://gateway.local/proxy/chat/completions"),
    ("", "https://api.openai.com/v1/chat/completions"),
])
async def test_base_url_a_trailing_slash_is_tolerated_empty_is_the_openai_address_a_path_is_kept(base_url: str, url: str) -> None:
    fake = Fake(sse(LINES))
    await collect(openai_provider(http_client=fake.client).chat(request(), connection(baseUrl=base_url), new_signal()))
    assert str(fake.calls[0].url) == url


async def test_organization_sets_the_openai_organization_header() -> None:
    fake = Fake(sse(LINES))
    await collect(openai_provider(http_client=fake.client).chat(request(), connection(organization=" org-abc123 "), new_signal()))
    assert fake.calls[0].headers["openai-organization"] == "org-abc123"
    assert fake.calls[0].headers["authorization"] == f"Bearer {KEY}"


async def test_api_version_azure_puts_the_version_in_the_url_and_the_key_in_the_api_key_header() -> None:
    fake = Fake(sse(LINES))
    azure = connection(baseUrl="https://res.openai.azure.com/openai/deployments/my-gpt", apiVersion="2024-10-21")
    await collect(openai_provider(http_client=fake.client).chat(request(), azure, new_signal()))
    call = fake.calls[0]
    assert str(call.url) == "https://res.openai.azure.com/openai/deployments/my-gpt/chat/completions?api-version=2024-10-21"
    assert call.headers["api-key"] == KEY
    assert "authorization" not in call.headers


async def test_works_on_a_body_that_arrives_in_odd_chunks() -> None:
    data = ("\n".join(LINES) + "\n").encode("utf-8")
    fake = Fake(httpx.Response(200, stream=Chunked([data[i:i + 7] for i in range(0, len(data), 7)])))
    events, _ = await collect(openai_provider(http_client=fake.client).chat(request(), connection(), new_signal()))
    assert events == VECTORS["streamCases"][0]["events"]


async def test_a_multi_byte_character_cut_between_two_chunks_survives() -> None:
    text = "\n".join([
        "data: " + json.dumps({"choices": [{"index": 0, "delta": {"content": "a×b"}, "finish_reason": None}]}, ensure_ascii=False), "",
        "data: " + json.dumps({"choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]}), "", "data: [DONE]", "",
    ])
    data = text.encode("utf-8")
    at = data.index("×".encode("utf-8")) + 1
    events, _ = await collect(openai_provider(http_client=Fake(httpx.Response(200, stream=Chunked([data[:at], data[at:]]))).client).chat(request(), connection(), new_signal()))
    assert events[0] == {"type": "text", "delta": "a×b"}


async def test_yields_the_first_events_before_the_body_is_complete() -> None:
    gate = asyncio.Event()

    class Gated(httpx.AsyncByteStream):
        async def __aiter__(self) -> AsyncIterator[bytes]:
            yield (LINES[0] + "\n\n" + LINES[2] + "\n\n").encode("utf-8")
            await gate.wait()
            yield ("\n".join(LINES[3:]) + "\n").encode("utf-8")

    stream = openai_provider(http_client=Fake(httpx.Response(200, stream=Gated())).client).chat(request(), connection(), new_signal())
    first = await asyncio.wait_for(stream.__anext__(), 2)
    assert first == {"type": "text", "delta": "Hello"}
    gate.set()
    rest = [e async for e in stream]
    assert rest[-1] == {"type": "end", "reason": "stop"}


def no_stream(model_id: str) -> Optional[dict[str, Any]]:
    # no model still offered by the API is documented without streaming: the flag mechanism is tested with a fictional row
    return {**model_capabilities("gpt-4.1"), "streaming": False} if model_id == "fictional-no-stream" else model_capabilities(model_id)


async def test_a_model_flagged_without_streaming_is_called_without_stream_and_yields_one_text_event_usage_and_end() -> None:
    fake = Fake(httpx.Response(200, content=json.dumps(VECTORS["responseCases"][0]["response"]).encode(), headers={"content-type": "application/json"}))
    events, error = await collect(openai_provider(http_client=fake.client, capabilities=no_stream).chat(request(model="fictional-no-stream"), connection(), new_signal()))
    assert error is None
    assert events == VECTORS["responseCases"][0]["events"]
    assert "stream" not in fake.body() and "stream_options" not in fake.body()
    assert fake.calls[0].headers["accept"] == "application/json"


async def test_an_unknown_model_id_works_it_is_streamed_like_any_other() -> None:
    fake = Fake(sse(LINES))
    events, _ = await collect(openai_provider(http_client=fake.client).chat(request(model="llama3.3:70b"), connection(baseUrl="http://localhost:11434/v1"), new_signal()))
    assert events == VECTORS["streamCases"][0]["events"]
    assert fake.body()["model"] == "llama3.3:70b" and fake.body()["stream"] is True


async def test_a_body_that_is_not_json_for_a_whole_answer_is_unavailable() -> None:
    fake = Fake(httpx.Response(200, content=b"<html>"))
    _, error = await collect(openai_provider(http_client=fake.client, capabilities=no_stream).chat(request(model="fictional-no-stream"), connection(), new_signal()))
    assert isinstance(error, AiProviderError) and error.code == "unavailable"


# --- models -----------------------------------------------------------------------------------------------------------------------------------------------

def entry(id_: str, **extra: Any) -> dict[str, Any]:
    return {"id": id_, "object": "model", "created": 1686935002, "owned_by": "openai", "shutdown_date": None, **extra}


def listing(data: list[Any]) -> httpx.Response:
    return httpx.Response(200, content=json.dumps({"object": "list", "data": data}).encode())


async def test_models_merges_the_api_list_with_the_table_unknown_ids_get_no_tools_non_chat_models_are_left_out() -> None:
    fake = Fake(listing([entry("gpt-6.2-sol"), entry("gpt-5.4-2026-03-05"), entry("mystery-model-1"), entry("text-embedding-3-small"), entry("gpt-image-2.6-flare"),
                         entry("whisper-1"), entry("old-1", shutdown_date="2020-01-01")]))
    models = await openai_provider(http_client=fake.client).models(connection())
    assert [m["id"] for m in models] == ["gpt-6.2-sol", "gpt-5.4-2026-03-05", "mystery-model-1"]
    known = models[0]
    assert known["title"] == "GPT-6.2 Sol" and known["listed"] == "api"
    for key, value in {"tools": True, "parallelTools": True, "streaming": True, "images": True, "reasoning": True, "structuredOutput": True, "contextWindow": 922_000, "maxOutput": 128_000}.items():
        assert known["capabilities"][key] == value
    assert known["capabilities"]["prices"] == {"input": 2, "output": 10, "cacheRead": 0.1, "cacheWrite": 2.5, "currency": "USD"}
    assert models[1]["capabilities"]["contextWindow"] == 922_000
    assert models[2]["listed"] == "api"
    for key, value in {"tools": False, "parallelTools": False, "streaming": True, "reasoning": False, "images": False, "promptCaching": False}.items():
        assert models[2]["capabilities"][key] == value
    call = fake.calls[0]
    assert str(call.url) == "https://api.openai.com/v1/models"
    assert call.headers["authorization"] == f"Bearer {KEY}"


async def test_models_azure_the_api_version_in_the_query_and_the_api_key_header() -> None:
    fake = Fake(listing([entry("gpt-5.4")]))
    await openai_provider(http_client=fake.client).models(connection(baseUrl="https://res.openai.azure.com/openai", apiVersion="2024-10-21"))
    assert str(fake.calls[0].url) == "https://res.openai.azure.com/openai/models?api-version=2024-10-21"
    assert fake.calls[0].headers["api-key"] == KEY


def test_a_dated_id_matches_the_table_by_its_prefix() -> None:
    assert model_capabilities("gpt-5.5-2026-04-23")["contextWindow"] == 922_000
    assert model_capabilities("gpt-4o-2024-11-20")["contextWindow"] == 111_616
    assert model_capabilities("gpt-5.50") is None
    assert model_capabilities("claude-opus-5-6") is None


def test_the_table_prices_and_limits_are_set_and_models_that_cannot_call_tools_through_chat_completions_say_so() -> None:
    everything = openai_capabilities()
    assert len(everything) > 15
    for m in everything:
        c = m["capabilities"]
        assert m["listed"] == "table" and c["contextWindow"] > 0 and c["maxOutput"] > 0
        assert c["prices"]["currency"] == "USD" and c["prices"]["input"] > 0
        if "cacheRead" in c["prices"]:
            assert c["prices"]["cacheRead"] < c["prices"]["input"]
    assert model_capabilities("gpt-6-astra")["tools"] is False
    assert model_capabilities("gpt-6.1-sol")["tools"] is False
    assert model_capabilities("gpt-6.2-sol")["tools"] is True
    assert model_capabilities("gpt-4.1")["reasoning"] is False
    # Chat Completions takes tools only with reasoning_effort none on these (model pages gpt-6-sol and gpt-6-luna), not at all on the Terra
    assert model_capabilities("gpt-6.1-terra")["tools"] is False
    for id_ in ("gpt-6-sol", "gpt-6-luna-2026-06-01"):
        assert model_capabilities(id_)["tools"] is True and model_capabilities(id_)["toolsNeedNoReasoning"] is True
    assert "toolsNeedNoReasoning" not in model_capabilities("gpt-6.2-sol")


def test_the_table_has_no_model_documented_as_shut_down_and_the_context_window_is_the_documented_maximum_input() -> None:
    for id_ in ("gpt-5", "gpt-5-mini", "gpt-5-nano", "o1", "o3", "o3-mini", "o4-mini", "gpt-4", "gpt-4-turbo", "gpt-3.5-turbo"):
        assert model_capabilities(id_) is None
    assert model_capabilities("gpt-6.3-astra")["contextWindow"] == 922_000
    assert model_capabilities("gpt-5.4-mini")["contextWindow"] == 272_000
    assert model_capabilities("gpt-5.2")["contextWindow"] == 272_000
    assert model_capabilities("gpt-4.1")["contextWindow"] == 1_047_576 - 32_768


def test_cache_write_prices_are_those_of_the_pricing_page_for_models_that_write_the_cache_by_default() -> None:
    assert model_capabilities("gpt-6.3-astra")["prices"]["input"] == 8 and model_capabilities("gpt-6.3-astra")["prices"]["cacheWrite"] == 10
    assert model_capabilities("gpt-6-luna")["prices"]["cacheWrite"] == 0.125
    assert model_capabilities("gpt-5.6-sol")["prices"]["cacheWrite"] == 6.25
    assert "cacheWrite" not in model_capabilities("gpt-5.5")["prices"]
    for m in openai_capabilities():
        prices = m["capabilities"]["prices"]
        if "cacheWrite" in prices:
            assert prices["cacheWrite"] == pytest.approx(prices["input"] * 1.25, abs=1e-6)


async def test_with_no_models_endpoint_it_falls_back_to_the_table() -> None:
    fake = Fake(httpx.Response(404, content=b'{"error":{"code":"404","message":"Resource not found"}}'))
    models = await openai_provider(http_client=fake.client).models(connection(baseUrl="http://gateway.local"))
    assert len(models) == len(openai_capabilities())
    assert all(m["listed"] == "table" for m in models)


async def test_a_401_on_models_is_auth_and_the_key_is_not_in_it() -> None:
    body = json.dumps({"error": {"message": f"Incorrect API key provided: {KEY}", "type": "invalid_request_error", "code": "invalid_api_key"}})
    with pytest.raises(AiProviderError) as caught:
        await openai_provider(http_client=Fake(httpx.Response(401, content=body.encode())).client).models(connection())
    assert caught.value.code == "auth" and KEY not in str(caught.value)


async def test_an_answer_that_is_not_a_list_is_unavailable() -> None:
    with pytest.raises(AiProviderError) as caught:
        await openai_provider(http_client=Fake(httpx.Response(200, content=b'{"ok":true}')).client).models(connection())
    assert caught.value.code == "unavailable"


# --- the entry point --------------------------------------------------------------------------------------------------------------------------------------

def test_the_entry_declares_requires_ai_order_67_after_the_ai_plugin_and_a_manifest_that_says_so() -> None:
    import tomllib
    info = openai_entry.plugin
    assert (info.id, info.package, info.requires) == ("ai-openai", "qodalis-server-plugin-ai-openai", {"ai": "*"})
    assert openai_entry.order == 67 and openai_entry.order > ai_entry.order
    manifest = json.loads((ROOT / "plugins" / "ai-openai" / "qodalis_server_ai_openai" / "qodalis.json").read_text(encoding="utf-8"))
    assert manifest["order"] == 67
    project = tomllib.loads((ROOT / "plugins" / "ai-openai" / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    ai_project = tomllib.loads((ROOT / "plugins" / "ai" / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    assert project["name"] == "qodalis-server-plugin-ai-openai" and project["version"] == ai_project["version"]
    assert project["entry-points"]["qodalis_server.plugins"] == {"ai-openai": "qodalis_server_ai_openai.plugin:create_plugin"}
    assert any(d.startswith("httpx") for d in project["dependencies"])
    assert not any(d.split(">")[0].split("=")[0].strip() == "openai" for d in project["dependencies"])


def start(tmp_path: Any, *, with_ai: bool = True, http_client: Any = None) -> Any:
    def configure(b: Any) -> None:
        b.add_connection_type({"id": "ai-test", "title": "Test model", "kind": "ai", "fields": []})
        b.add_connection("main", "ai-test")
        if with_ai:
            b.add_plugin(ai_entry, {"connection": "main", "model": "test-model"})
        b.add_plugin(openai_entry, {"http_client": http_client} if http_client is not None else {})

    return create_qd_server(QdServerOptions(data_dir=str(tmp_path / "data"), allow_anonymous_admin=True, configure=configure))


def states(result: Any) -> dict[str, dict[str, Any]]:
    return {s.name: s.to_dict() for s in result.server_plugins.states()}


async def test_adds_the_connection_type_a_tester_and_the_provider_on_the_ai_service(tmp_path: Any) -> None:
    fake = Fake(
        httpx.Response(200, content=json.dumps({"object": "list", "data": [{"id": "gpt-6.2-sol", "object": "model", "created": 1, "owned_by": "openai"}]}).encode()),
        httpx.Response(401, content=json.dumps({"error": {"message": f"Incorrect API key provided: {KEY}", "type": "invalid_request_error", "code": "invalid_api_key"}}).encode()),
    )
    result = start(tmp_path, http_client=fake.client)
    with TestClient(result.app):
        assert states(result)["ai-openai"]["status"] == "loaded"
        kind = next(t for t in result.builder.connections.types() if t.id == "openai")
        assert kind.kind == "ai"
        fields = {f.key: f for f in kind.fields}
        assert [f.key for f in kind.fields] == ["apiKey", "baseUrl", "organization", "apiVersion"]
        assert fields["apiKey"].type == "secret" and not (fields["apiKey"].validation and fields["apiKey"].validation.required)
        assert fields["baseUrl"].type == "url" and fields["baseUrl"].endpoint is True and fields["baseUrl"].default == "https://api.openai.com/v1"
        assert fields["organization"].advanced is True and fields["apiVersion"].advanced is True
        service = result.builder.plugin_services.get(AI_SERVICE)
        assert isinstance(service, AiService)
        provider = next(p for p in service.providers.all() if p.type == "openai")
        assert provider.connection_type == "openai"
        ok = await result.builder.connections.test({"type": "openai", "settings": {"apiKey": KEY}})
        assert ok.ok is True and "1 model" in (ok.message or "")
        bad = await result.builder.connections.test({"type": "openai", "settings": {"apiKey": KEY}})
        assert bad.ok is False
        assert KEY not in json.dumps(bad.to_json())


def test_without_the_ai_plugin_it_does_not_load(tmp_path: Any) -> None:
    result = start(tmp_path, with_ai=False)
    with TestClient(result.app):
        assert states(result)["ai-openai"]["status"] != "loaded"


# --- fix round 1: the client's timeouts, a malformed base URL, a response that is not left open ----------------------------------------------------------

async def test_the_clients_the_provider_makes_use_the_timeouts_of_fetch_10_s_to_connect_300_s_for_the_headers_and_between_chunks(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[Any] = []
    real = httpx.AsyncClient

    class Spy(real):  # type: ignore[valid-type, misc]
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            seen.append(kwargs.get("timeout", "httpx default"))
            super().__init__(*args, transport=httpx.MockTransport(lambda _r: httpx.Response(200)), **kwargs)

    monkeypatch.setattr(httpx, "AsyncClient", Spy)
    provider = openai_provider()
    await collect(provider.chat(request(), connection(apiKey=KEY), new_signal()))
    with pytest.raises(AiProviderError):
        await provider.models(connection(apiKey=KEY))
    assert len(seen) >= 2
    assert seen == [httpx.Timeout(connect=10, read=300, write=None, pool=None)] * len(seen)


@pytest.mark.parametrize("failure", [httpx.ReadTimeout, httpx.ConnectTimeout])
async def test_a_read_or_connect_timeout_is_the_scrubbed_unavailable_error(failure: Any) -> None:
    secret = f"https://secret-host.example/{KEY}"

    def handler(_r: httpx.Request) -> httpx.Response:
        raise failure(f"timed out talking to {secret}")

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    events, error = await collect(openai_provider(http_client=client).chat(request(), connection(baseUrl="http://api.example.test", apiKey=KEY), new_signal()))
    assert events == [] and isinstance(error, AiProviderError) and error.code == "unavailable"
    assert "secret-host" not in str(error) and KEY not in str(error)
    with pytest.raises(AiProviderError) as listed:
        await openai_provider(http_client=client).models(connection(baseUrl="http://api.example.test", apiKey=KEY))
    assert listed.value.code == "unavailable" and "secret-host" not in str(listed.value) and KEY not in str(listed.value)


@pytest.mark.parametrize("base_url", ["http://host:port/", "http://[::1/"])
async def test_a_malformed_base_url_is_an_unavailable_error_without_the_url_or_the_key(base_url: str) -> None:
    secret_url = base_url + "SECRET-IN-URL"
    events, error = await collect(openai_provider(http_client=httpx.AsyncClient(transport=httpx.MockTransport(lambda _r: httpx.Response(200)))).chat(request(), connection(baseUrl=secret_url, apiKey=KEY), new_signal()))
    assert events == []
    assert isinstance(error, AiProviderError) and error.code == "unavailable"
    assert "SECRET-IN-URL" not in str(error) and KEY not in str(error)
    with pytest.raises(AiProviderError) as listed:
        await openai_provider(http_client=httpx.AsyncClient(transport=httpx.MockTransport(lambda _r: httpx.Response(200)))).models(connection(baseUrl=secret_url, apiKey=KEY))
    assert listed.value.code == "unavailable" and "SECRET-IN-URL" not in str(listed.value) and KEY not in str(listed.value)


async def test_a_call_that_finishes_at_the_moment_of_the_stop_does_not_leave_its_response_open() -> None:
    from qodalis_server_ai_openai.transport import Aborted, or_abort

    closed: list[bool] = []

    class Response:
        async def aclose(self) -> None:
            closed.append(True)

    async def work() -> Response:
        return Response()

    signal = new_signal()
    signal.set()
    with pytest.raises(Aborted):
        await or_abort(work(), signal)
    assert closed == [True]
