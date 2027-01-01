"""The Ollama provider: the translation cases of the shared vectors (``providers.ollama``, built from the documentation, no network), the HTTP side with an
``httpx.MockTransport`` (show before chat, the bearer key, the context size, errors, models, a stop, the tester) and the entry point.  Ported from Node
``ai-ollama.test.ts``."""

from __future__ import annotations

import asyncio
import errno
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
from qodalis_server_ai_ollama import plugin as ollama_entry
from qodalis_server_ai_ollama.models import table_capabilities
from qodalis_server_ai_ollama.provider import from_ollama_stream, model_from_show, ollama_provider, think_for, to_ollama_body

ROOT = Path(__file__).resolve().parents[1]
VECTORS = json.loads((Path(__file__).parent / "fixtures" / "2026-12-30-ai-assistant-vectors.json").read_text(encoding="utf-8"))["providers"]["ollama"]
KEY = "ollama-TEST-SECRET-KEY-0123456789abcdef"
BASE = "http://localhost:11434"
SHOW = VECTORS["capabilityCases"][1]["show"]  # llama3.1:8b: tools, context 131072 (32768 sent)
TEXT_LINES = VECTORS["streamCases"][0]["lines"]


def connection(**settings: Any) -> QdResolvedConnection:
    return QdResolvedConnection(name="local", type="ollama", kind="ai", settings={**settings})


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


def js(value: Any, status: int = 200) -> httpx.Response:
    return httpx.Response(status, content=json.dumps(value).encode("utf-8"), headers={"content-type": "application/json"})


def ndjson(lines: list[str]) -> httpx.Response:
    return httpx.Response(200, content=("\n".join(lines) + "\n").encode("utf-8"), headers={"content-type": "application/x-ndjson"})


def refused() -> httpx.ConnectError:
    error = httpx.ConnectError("fetch failed")
    error.__cause__ = ConnectionRefusedError(errno.ECONNREFUSED, "Connection refused")
    return error


def request(**extra: Any) -> dict[str, Any]:
    return {"model": "llama3.2", "system": "sys", "messages": [{"role": "user", "parts": [{"kind": "text", "text": "hi"}]}], "tools": [], "maxOutputTokens": 100, **extra}


def new_signal() -> asyncio.Event:
    return asyncio.Event()


def body_of(case: dict[str, Any]) -> dict[str, Any]:
    options = case["options"]
    return to_ollama_body(case["request"], num_ctx=options.get("numCtx"), think=options.get("think"))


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


# --- the vectors: the request body ------------------------------------------------------------------------------------------------------------------------

@pytest.mark.parametrize("case", VECTORS["requestCases"], ids=lambda c: c["name"][:60])
def test_vectors_request_body(case: dict[str, Any]) -> None:
    assert case["source"] == "documentation"
    assert body_of(case) == case["body"]


def test_does_not_change_the_request_it_is_given() -> None:
    for case in VECTORS["requestCases"]:
        before = json.dumps(case["request"])
        body_of(case)
        assert json.dumps(case["request"]) == before


def test_no_message_is_empty_and_every_tool_message_follows_its_assistant_message_and_names_the_tool_of_one_of_its_calls() -> None:
    for case in VECTORS["requestCases"]:
        open_names: list[str] = []
        for m in body_of(case)["messages"]:
            if m["role"] == "tool":
                assert open_names
                assert m["tool_name"] == open_names.pop(0)
                assert len(str(m["content"])) > 0
            else:
                assert open_names == []
                if m["role"] == "assistant":
                    assert m.get("content") or m.get("tool_calls")
                    open_names = [t["function"]["name"] for t in m.get("tool_calls", [])]
                else:
                    assert len(str(m["content"])) > 0 or len(m.get("images", [])) > 0
        assert open_names == []


def test_refuses_a_file_type_it_cannot_send_naming_files() -> None:
    bad = request(messages=[{"role": "user", "parts": [{"kind": "file", "name": "a.pdf", "mediaType": "application/pdf", "data": "JVBERg=="}]}])
    with pytest.raises(Exception, match="(?i)files|pdf"):
        to_ollama_body(bad, num_ctx=8192)


# --- the vectors: the stream ------------------------------------------------------------------------------------------------------------------------------

@pytest.mark.parametrize("case", VECTORS["streamCases"], ids=lambda c: c["name"][:60])
async def test_vectors_stream(case: dict[str, Any]) -> None:
    assert case["source"] == "documentation"
    events, error = await collect(from_ollama_stream(lines_of(case["lines"])))
    assert events == case["events"]
    if case.get("error"):
        assert isinstance(error, AiProviderError) and error.code == case["error"]["code"]
    else:
        assert error is None


async def test_accepts_carriage_returns_at_the_line_ends() -> None:
    case = VECTORS["streamCases"][0]
    events, _ = await collect(from_ollama_stream(lines_of([line + "\r" for line in case["lines"]])))
    assert events == case["events"]


async def test_two_parallel_calls_to_the_same_tool_get_different_ids_always_the_same_ones_for_the_same_response() -> None:
    case = VECTORS["streamCases"][3]
    for _ in range(2):
        events, _ = await collect(from_ollama_stream(lines_of(case["lines"])))
        assert [e["callId"] for e in events if e["type"] == "tool-call"] == ["call_0", "call_1", "call_2"]


# --- the vectors: capabilities from show ------------------------------------------------------------------------------------------------------------------

@pytest.mark.parametrize("case", VECTORS["capabilityCases"], ids=lambda c: c["name"][:60])
def test_vectors_capabilities_from_show(case: dict[str, Any]) -> None:
    assert case["source"] == "documentation"
    model = model_from_show(case["tag"], case["show"], case["settings"])
    assert model.chat == case["chat"]
    assert model.num_ctx == case["numCtx"]
    assert model.send_num_ctx == case["sendNumCtx"]
    assert model.info == {"id": case["tag"]["name"], "title": case["tag"]["name"], "listed": case["listed"], "capabilities": case["capabilities"]}
    assert "prices" not in model.info["capabilities"]
    assert model.thinking == case["thinking"]
    for effort in ("off", "low", "medium", "high"):
        assert think_for(effort, model) == case["think"][effort]
    assert think_for(None, model) is None


def test_when_show_lists_capabilities_tools_are_true_only_when_it_says_tools_the_table_is_not_asked() -> None:
    for case in (c for c in VECTORS["capabilityCases"] if isinstance((c.get("show") or {}).get("capabilities"), list)):
        model = model_from_show(case["tag"], case["show"], case["settings"])
        assert model.info["capabilities"]["tools"] == ("tools" in case["show"]["capabilities"])
        assert model.info["listed"] == "api"


def test_the_table_a_family_of_the_documentation_whole_name_only_namespace_and_tag_dropped_nothing_for_another_model() -> None:
    assert table_capabilities("qwen3:8b") == {"tools": True, "images": False, "reasoning": True}
    assert table_capabilities("qwen3.8:7b") == {"tools": True, "images": True, "reasoning": True}
    assert table_capabilities("qwen3-coder:30b") is None
    assert table_capabilities("qwen3")["tools"] is True
    assert table_capabilities("hf.co/someone/gpt-oss:20b") == {"tools": True, "images": False, "reasoning": True}
    assert table_capabilities("llama3.1:8b") == {"tools": True, "images": False, "reasoning": False}
    assert table_capabilities("llama2:7b") is None
    assert table_capabilities("molmo3:7b") == {"tools": False, "images": True, "reasoning": False}


# --- the vectors: errors ----------------------------------------------------------------------------------------------------------------------------------

@pytest.mark.parametrize("case", VECTORS["errorCases"], ids=lambda c: c["name"][:60])
async def test_vectors_errors(case: dict[str, Any]) -> None:
    assert case["source"] == "documentation"
    fake = Fake(js(SHOW), httpx.Response(case["status"], content=case["body"].encode("utf-8"), headers=case["headers"]))
    events, error = await collect(ollama_provider(http_client=fake.client).chat(request(), connection(apiKey=KEY), new_signal()))
    assert events == []
    assert isinstance(error, AiProviderError)
    assert error.code == case["code"]
    assert error.retry_after_ms == case.get("retryAfterMs")
    assert KEY not in str(error)


@pytest.mark.parametrize("case", VECTORS["networkCases"], ids=lambda c: c["name"][:60])
async def test_vectors_network(case: dict[str, Any]) -> None:
    fake = Fake(refused())
    _, error = await collect(ollama_provider(http_client=fake.client).chat(request(), connection(baseUrl=case["baseUrl"], apiKey=KEY), new_signal()))
    assert isinstance(error, AiProviderError) and error.code == case["code"]
    assert case["baseUrl"] in str(error)
    assert KEY not in str(error)
    assert "ECONNREFUSED" in str(error)


async def test_the_chat_request_failing_to_connect_after_show_worked_is_unavailable_too_and_names_the_base_url() -> None:
    fake = Fake(js(SHOW), httpx.ConnectError(f"fetch failed ({KEY})"))
    _, error = await collect(ollama_provider(http_client=fake.client).chat(request(), connection(apiKey=KEY), new_signal()))
    assert isinstance(error, AiProviderError) and error.code == "unavailable"
    assert BASE in str(error) and KEY not in str(error)


async def test_a_base_url_with_credentials_never_shows_them_in_a_message() -> None:
    fake = Fake(httpx.ConnectError("fetch failed"))
    _, error = await collect(ollama_provider(http_client=fake.client).chat(request(), connection(baseUrl="http://user:hunter2@gpu.local:11434/"), new_signal()))
    assert "http://gpu.local:11434" in str(error) and "hunter2" not in str(error)


async def test_a_base_url_never_shows_its_query_either() -> None:
    fake = Fake(httpx.ConnectError("fetch failed"))
    _, error = await collect(ollama_provider(http_client=fake.client).chat(request(), connection(baseUrl="http://gpu.local:11434/proxy?token=abc123"), new_signal()))
    assert "http://gpu.local:11434/proxy" in str(error) and "abc123" not in str(error)


async def test_a_model_that_does_not_exist_is_refused_by_show_with_a_bad_request_that_names_it() -> None:
    fake = Fake(httpx.Response(404, content=json.dumps({"error": "model 'nope' not found"}).encode()))
    _, error = await collect(ollama_provider(http_client=fake.client).chat(request(model="nope"), connection(), new_signal()))
    assert isinstance(error, AiProviderError) and error.code == "bad_request" and "nope" in str(error)
    assert len(fake.calls) == 1


async def test_the_key_appears_in_no_thrown_message_even_when_the_server_echoes_it() -> None:
    body = json.dumps({"error": f"unauthorized: Bearer {KEY} is not valid ({KEY})"})
    fake = Fake(js(SHOW), httpx.Response(401, content=body.encode()))
    _, error = await collect(ollama_provider(http_client=fake.client).chat(request(), connection(apiKey=KEY), new_signal()))
    assert isinstance(error, AiProviderError) and error.code == "auth"
    assert KEY not in str(error) and "TEST-SECRET" not in str(error) and KEY not in repr(error)


async def test_a_key_in_an_error_object_of_the_stream_is_scrubbed_too() -> None:
    fake = Fake(js(SHOW), ndjson([json.dumps({"error": f"trouble with {KEY}"})]))
    _, error = await collect(ollama_provider(http_client=fake.client).chat(request(), connection(apiKey=KEY), new_signal()))
    assert isinstance(error, AiProviderError) and error.code == "unavailable" and KEY not in str(error)


async def test_a_mid_stream_transport_failure_is_unavailable_without_the_key() -> None:
    class Broken(httpx.AsyncByteStream):
        async def __aiter__(self) -> AsyncIterator[bytes]:
            yield (TEXT_LINES[0] + "\n").encode("utf-8")
            raise httpx.ReadError(f"boom {KEY}")

    fake = Fake(js(SHOW), httpx.Response(200, stream=Broken()))
    events, error = await collect(ollama_provider(http_client=fake.client).chat(request(), connection(apiKey=KEY), new_signal()))
    assert isinstance(error, AiProviderError) and error.code == "unavailable" and KEY not in str(error)
    assert events == [{"type": "text", "delta": "The"}]


async def test_a_stop_before_the_answer_ends_the_stream_without_an_error() -> None:
    signal = new_signal()

    def blocked(_request: httpx.Request) -> httpx.Response:
        signal.set()
        raise httpx.ConnectError("aborted")

    events, error = await collect(ollama_provider(http_client=Fake(blocked).client).chat(request(), connection(), signal))
    assert events == [] and error is None


async def test_a_stop_in_the_middle_of_the_body_closes_the_request_and_throws_nothing() -> None:
    body = Chunked([(TEXT_LINES[0] + "\n" + TEXT_LINES[1] + "\n").encode("utf-8")], then_wait=True)
    signal = new_signal()
    events: list[dict[str, Any]] = []

    async def run() -> None:
        async for e in ollama_provider(http_client=Fake(js(SHOW), httpx.Response(200, stream=body)).client).chat(request(), connection(), signal):
            events.append(e)
            signal.set()

    await asyncio.wait_for(run(), 2)
    assert events == [{"type": "text", "delta": "The"}]
    assert body.closed


async def test_a_stop_interrupts_a_read_that_is_waiting_for_bytes() -> None:
    body = Chunked([(TEXT_LINES[0] + "\n").encode("utf-8")], then_wait=True)
    signal = new_signal()
    task = asyncio.ensure_future(collect(ollama_provider(http_client=Fake(js(SHOW), httpx.Response(200, stream=body)).client).chat(request(), connection(), signal)))
    await asyncio.sleep(0.05)
    assert not task.done()
    signal.set()
    events, error = await asyncio.wait_for(task, 2)
    assert error is None and body.closed


async def test_a_stop_interrupts_the_wait_for_show_and_for_the_chat_headers() -> None:
    for gated in ("show", "chat"):
        gate = asyncio.Event()

        class Slow(httpx.AsyncBaseTransport):
            async def handle_async_request(self, req: httpx.Request) -> httpx.Response:
                if req.url.path.endswith("/api/show") and gated == "chat":
                    return httpx.Response(200, content=json.dumps(SHOW).encode())
                await gate.wait()
                return httpx.Response(200)

        signal = new_signal()
        task = asyncio.ensure_future(collect(ollama_provider(http_client=httpx.AsyncClient(transport=Slow())).chat(request(), connection(), signal)))
        await asyncio.sleep(0.05)
        assert not task.done()
        signal.set()
        events, error = await asyncio.wait_for(task, 2)
        assert events == [] and error is None


# --- chat over HTTP ---------------------------------------------------------------------------------------------------------------------------------------

async def test_reads_show_then_posts_api_chat_with_the_body_the_models_context_size_and_no_authorization_header_without_a_key() -> None:
    fake = Fake(js(SHOW), ndjson(TEXT_LINES))
    req = request(system="be brief")
    events, error = await collect(ollama_provider(http_client=fake.client).chat(req, connection(), new_signal()))
    assert error is None
    assert events == VECTORS["streamCases"][0]["events"]
    show, chat = fake.calls
    assert str(show.url) == f"{BASE}/api/show" and show.method == "POST"
    assert fake.body(0) == {"model": "llama3.2"}
    assert str(chat.url) == f"{BASE}/api/chat" and chat.method == "POST"
    assert chat.headers["content-type"] == "application/json"
    assert "authorization" not in chat.headers and "authorization" not in show.headers
    assert fake.body(1) == to_ollama_body(req, num_ctx=32768)
    assert fake.body(1)["stream"] is True
    assert fake.body(1)["options"] == {"num_ctx": 32768, "num_predict": 100}
    assert "think" not in fake.body(1)


async def test_sends_the_key_as_a_bearer_token_on_every_request_when_the_connection_has_one() -> None:
    fake = Fake(js(SHOW), ndjson(TEXT_LINES))
    await collect(ollama_provider(http_client=fake.client).chat(request(), connection(apiKey=KEY, baseUrl="https://ollama.com"), new_signal()))
    assert [str(c.url) for c in fake.calls] == ["https://ollama.com/api/show", "https://ollama.com/api/chat"]
    for call in fake.calls:
        assert call.headers["authorization"] == f"Bearer {KEY}"


async def test_an_empty_api_key_sends_no_authorization_header() -> None:
    fake = Fake(js(SHOW), ndjson(TEXT_LINES))
    await collect(ollama_provider(http_client=fake.client).chat(request(), connection(apiKey="  "), new_signal()))
    for call in fake.calls:
        assert "authorization" not in call.headers


@pytest.mark.parametrize("base_url,url", [
    ("http://gpu.local:11434/", "http://gpu.local:11434/api/chat"),
    ("http://gateway.local/ollama", "http://gateway.local/ollama/api/chat"),
    ("", f"{BASE}/api/chat"),
])
async def test_base_url_a_trailing_slash_is_tolerated_empty_is_the_local_address_a_path_is_kept(base_url: str, url: str) -> None:
    fake = Fake(js(SHOW), ndjson(TEXT_LINES))
    await collect(ollama_provider(http_client=fake.client).chat(request(), connection(baseUrl=base_url), new_signal()))
    assert str(fake.calls[1].url) == url


@pytest.mark.parametrize("show,num_ctx", [
    (VECTORS["capabilityCases"][0]["show"], 8192),
    (SHOW, 32768),
    ({"not": "show"}, 8192),
    (VECTORS["capabilityCases"][9]["show"], 2048),
])
async def test_the_model_with_a_small_context_is_asked_for_its_own_one_a_bigger_one_for_32768_an_unreadable_show_for_8192(show: Any, num_ctx: int) -> None:
    fake = Fake(js(show), ndjson(TEXT_LINES))
    await collect(ollama_provider(http_client=fake.client).chat(request(), connection(), new_signal()))
    assert fake.body(1)["options"]["num_ctx"] == num_ctx


async def test_a_server_that_says_the_context_it_applies_is_not_given_num_ctx_the_connection_setting_context_length_is_sent_and_wins() -> None:
    serving = next(c for c in VECTORS["capabilityCases"] if c["sendNumCtx"] is False)["show"]
    a = Fake(js(serving), ndjson(TEXT_LINES))
    await collect(ollama_provider(http_client=a.client).chat(request(), connection(), new_signal()))
    assert a.body(1)["options"] == {"num_predict": 100}
    b = Fake(js(serving), ndjson(TEXT_LINES))
    await collect(ollama_provider(http_client=b.client).chat(request(), connection(contextLength=16384), new_signal()))
    assert b.body(1)["options"] == {"num_ctx": 16384, "num_predict": 100}
    c = Fake(js(serving), ndjson(TEXT_LINES))
    await collect(ollama_provider(http_client=c.client).chat(request(), connection(contextLength="24000"), new_signal()))
    assert c.body(1)["options"]["num_ctx"] == 24000


async def test_show_answering_something_odd_does_not_stop_the_chat_the_conservative_context_is_sent() -> None:
    fake = Fake(httpx.Response(400, content=b"bad"), ndjson(TEXT_LINES))
    events, _ = await collect(ollama_provider(http_client=fake.client).chat(request(), connection(), new_signal()))
    assert events == VECTORS["streamCases"][0]["events"]
    assert fake.body(1)["options"]["num_ctx"] == 8192


async def test_the_effort_becomes_think_from_what_show_says_a_level_true_or_nothing_a_model_without_thinking_never_gets_think() -> None:
    gpt_oss = VECTORS["capabilityCases"][4]["show"]
    qwen = VECTORS["capabilityCases"][3]["show"]
    for show, think in ((gpt_oss, "high"), (qwen, True), (SHOW, None)):
        fake = Fake(js(show), ndjson(TEXT_LINES))
        await collect(ollama_provider(http_client=fake.client).chat(request(effort="high"), connection(), new_signal()))
        assert fake.body(1).get("think") == think
    none = Fake(js(gpt_oss), ndjson(TEXT_LINES))
    await collect(ollama_provider(http_client=none.client).chat(request(), connection(), new_signal()))
    assert "think" not in none.body(1)


async def test_yields_the_first_events_before_the_body_is_complete() -> None:
    gate = asyncio.Event()

    class Gated(httpx.AsyncByteStream):
        async def __aiter__(self) -> AsyncIterator[bytes]:
            yield (TEXT_LINES[0] + "\n").encode("utf-8")
            await gate.wait()
            yield ("\n".join(TEXT_LINES[1:]) + "\n").encode("utf-8")

    stream = ollama_provider(http_client=Fake(js(SHOW), httpx.Response(200, stream=Gated())).client).chat(request(), connection(), new_signal())
    first = await asyncio.wait_for(stream.__anext__(), 2)
    assert first == {"type": "text", "delta": "The"}
    gate.set()
    rest = [e async for e in stream]
    assert rest[-1] == {"type": "end", "reason": "stop"}


async def test_works_on_a_body_that_arrives_in_odd_chunks_and_keeps_a_multi_byte_character_cut_between_chunks() -> None:
    lines = [json.dumps({"message": {"role": "assistant", "content": "a×b"}, "done": False}, ensure_ascii=False),
             json.dumps({"message": {"role": "assistant", "content": ""}, "done": True, "done_reason": "stop", "prompt_eval_count": 3, "eval_count": 2})]
    data = ("\n".join(lines) + "\n").encode("utf-8")
    fake = Fake(js(SHOW), httpx.Response(200, stream=Chunked([data[i:i + 7] for i in range(0, len(data), 7)])))
    events, _ = await collect(ollama_provider(http_client=fake.client).chat(request(), connection(), new_signal()))
    assert events == [{"type": "text", "delta": "a×b"}, {"type": "usage", "input": 3, "output": 2}, {"type": "end", "reason": "stop"}]


async def test_a_body_that_ends_without_a_done_line_throws_unavailable_after_the_events_it_had() -> None:
    events, error = await collect(ollama_provider(http_client=Fake(js(SHOW), ndjson([TEXT_LINES[0]])).client).chat(request(), connection(), new_signal()))
    assert events == [{"type": "text", "delta": "The"}]
    assert isinstance(error, AiProviderError) and error.code == "unavailable"


async def test_a_response_without_a_body_is_unavailable() -> None:
    _, error = await collect(ollama_provider(http_client=Fake(js(SHOW), httpx.Response(200)).client).chat(request(), connection(), new_signal()))
    assert isinstance(error, AiProviderError) and error.code == "unavailable"


# --- models -----------------------------------------------------------------------------------------------------------------------------------------------

def tag(name: str, **extra: Any) -> dict[str, Any]:
    return {"name": name, "model": name, "modified_at": "2025-05-10T08:06:48.639712648-07:00", "size": 1, "digest": "abc", "details": {"family": "llama"}, **extra}


def tags(*models: Any) -> httpx.Response:
    return js({"models": list(models)})


async def test_models_lists_the_local_models_with_the_capabilities_show_reports_embedding_models_left_out_prices_absent() -> None:
    cases = VECTORS["capabilityCases"]
    fake = Fake(tags(tag("llama3.1:8b"), tag("llava:latest"), tag("nomic-embed-text:latest"), tag("gpt-oss:20b")),
                js(cases[1]["show"]), js(cases[0]["show"]), js(cases[8]["show"]), js(cases[4]["show"]))
    # the shows are asked four at a time: answer each by the model it names
    shows = {"llama3.1:8b": cases[1]["show"], "llava:latest": cases[0]["show"], "nomic-embed-text:latest": cases[8]["show"], "gpt-oss:20b": cases[4]["show"]}

    def answer(req: httpx.Request) -> httpx.Response:
        if req.url.path.endswith("/api/tags"):
            return tags(tag("llama3.1:8b"), tag("llava:latest"), tag("nomic-embed-text:latest"), tag("gpt-oss:20b"))
        return js(shows[json.loads(req.content)["model"]])

    fake = Fake(answer, answer, answer, answer, answer)
    models = await ollama_provider(http_client=fake.client).models(connection(apiKey=KEY))
    assert [m["id"] for m in models] == ["llama3.1:8b", "llava:latest", "gpt-oss:20b"]
    first = models[0]
    assert first["title"] == "llama3.1:8b" and first["listed"] == "api"
    for key, value in {"tools": True, "parallelTools": True, "streaming": True, "contextWindow": 24_576, "maxOutput": 8192}.items():
        assert first["capabilities"][key] == value
    assert models[1]["capabilities"]["tools"] is False and models[1]["capabilities"]["images"] is True
    assert models[1]["capabilities"]["contextWindow"] == 6144 and models[1]["capabilities"]["maxOutput"] == 2048
    assert models[2]["capabilities"]["tools"] is True and models[2]["capabilities"]["reasoning"] is True
    for m in models:
        assert "prices" not in m["capabilities"]
    assert str(fake.calls[0].url) == f"{BASE}/api/tags" and fake.calls[0].method == "GET"
    assert sorted(json.loads(c.content)["model"] for c in fake.calls[1:]) == ["gpt-oss:20b", "llama3.1:8b", "llava:latest", "nomic-embed-text:latest"]
    for c in fake.calls:
        assert c.headers["authorization"] == f"Bearer {KEY}"


async def test_a_model_whose_show_fails_is_still_listed_with_tools_false_and_the_conservative_context() -> None:
    fake = Fake(tags(tag("mystery:1b"), tag("other:2b")), httpx.Response(500, content=b"boom"), httpx.ConnectError("fetch failed"))
    models = await ollama_provider(http_client=fake.client).models(connection())
    assert sorted(m["id"] for m in models) == ["mystery:1b", "other:2b"]
    for m in models:
        assert m["listed"] == "api"
        for key, value in {"tools": False, "parallelTools": False, "streaming": True, "reasoning": False, "images": False, "contextWindow": 6144, "maxOutput": 2048}.items():
            assert m["capabilities"][key] == value


async def test_a_cloud_model_of_the_list_has_no_structured_output() -> None:
    case = next(c for c in VECTORS["capabilityCases"] if c["tag"].get("remote_host"))
    models = await ollama_provider(http_client=Fake(tags(tag(case["tag"]["name"], remote_host=case["tag"]["remote_host"])), js(case["show"])).client).models(connection())
    assert models[0]["capabilities"]["structuredOutput"] is False


async def test_an_empty_list_is_an_empty_list() -> None:
    assert await ollama_provider(http_client=Fake(tags()).client).models(connection()) == []


async def test_models_refuses_with_the_code_of_the_status_and_a_failed_connection_is_unavailable_and_names_the_base_url() -> None:
    with pytest.raises(AiProviderError) as denied:
        await ollama_provider(http_client=Fake(httpx.Response(401, content=json.dumps({"error": f"unauthorized {KEY}"}).encode())).client).models(connection(apiKey=KEY))
    assert denied.value.code == "auth" and KEY not in str(denied.value)
    with pytest.raises(AiProviderError) as down:
        await ollama_provider(http_client=Fake(httpx.ConnectError("fetch failed")).client).models(connection(baseUrl="http://gpu.local:11434"))
    assert down.value.code == "unavailable" and "http://gpu.local:11434" in str(down.value)


async def test_an_answer_that_is_not_a_list_is_unavailable() -> None:
    with pytest.raises(AiProviderError) as caught:
        await ollama_provider(http_client=Fake(js({"ok": True})).client).models(connection())
    assert caught.value.code == "unavailable"


# --- the entry point --------------------------------------------------------------------------------------------------------------------------------------

def test_the_entry_declares_requires_ai_order_67_after_the_ai_plugin_and_a_manifest_that_says_so() -> None:
    import tomllib
    info = ollama_entry.plugin
    assert (info.id, info.package, info.requires) == ("ai-ollama", "qodalis-server-plugin-ai-ollama", {"ai": "*"})
    assert ollama_entry.order == 67 and ollama_entry.order > ai_entry.order
    assert not (ROOT / "plugins" / "ai-ollama" / "qodalis_server_ai_ollama" / "qodalis.json").exists()  # no settings, no manifest: the order lives in plugin.py
    project = tomllib.loads((ROOT / "plugins" / "ai-ollama" / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    ai_project = tomllib.loads((ROOT / "plugins" / "ai" / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    assert project["name"] == "qodalis-server-plugin-ai-ollama" and project["version"] == ai_project["version"]
    assert project["entry-points"]["qodalis_server.plugins"] == {"ai-ollama": "qodalis_server_ai_ollama.plugin:create_plugin"}
    assert any(d.startswith("httpx") for d in project["dependencies"])
    assert not any(d.split(">")[0].split("=")[0].strip() == "ollama" for d in project["dependencies"])


def start(tmp_path: Any, *, with_ai: bool = True, http_client: Any = None) -> Any:
    def configure(b: Any) -> None:
        b.add_connection_type({"id": "ai-test", "title": "Test model", "kind": "ai", "fields": []})
        b.add_connection("main", "ai-test")
        if with_ai:
            b.add_plugin(ai_entry, {"connection": "main", "model": "test-model"})
        b.add_plugin(ollama_entry, {"http_client": http_client} if http_client is not None else {})

    return create_qd_server(QdServerOptions(data_dir=str(tmp_path / "data"), allow_anonymous_admin=True, configure=configure))


def states(result: Any) -> dict[str, dict[str, Any]]:
    return {s.name: s.to_dict() for s in result.server_plugins.states()}


async def test_adds_the_connection_type_a_tester_and_the_provider_on_the_ai_service(tmp_path: Any) -> None:
    fake = Fake(
        js({"models": [{"name": "llama3.2:latest", "model": "llama3.2:latest"}, {"name": "qwen3:8b", "model": "qwen3:8b"}]}),
        httpx.Response(401, content=json.dumps({"error": f"unauthorized {KEY}"}).encode()),
        httpx.ConnectError("fetch failed"),
    )
    result = start(tmp_path, http_client=fake.client)
    with TestClient(result.app):
        assert states(result)["ai-ollama"]["status"] == "loaded"
        kind = next(t for t in result.builder.connections.types() if t.id == "ollama")
        assert kind.kind == "ai"
        fields = {f.key: f for f in kind.fields}
        assert [f.key for f in kind.fields] == ["baseUrl", "apiKey", "contextLength"]
        assert fields["baseUrl"].type == "url" and fields["baseUrl"].endpoint is True and fields["baseUrl"].default == BASE
        assert fields["apiKey"].type == "secret" and not (fields["apiKey"].validation and fields["apiKey"].validation.required)
        assert fields["contextLength"].type == "number" and fields["contextLength"].advanced is True and fields["contextLength"].validation.min == 512
        service = result.builder.plugin_services.get(AI_SERVICE)
        assert isinstance(service, AiService)
        provider = next(p for p in service.providers.all() if p.type == "ollama")
        assert provider.connection_type == "ollama"
        ok = await result.builder.connections.test({"type": "ollama", "settings": {}})
        assert ok.ok is True and "2 models" in (ok.message or "")
        bad = await result.builder.connections.test({"type": "ollama", "settings": {"apiKey": KEY}})
        assert bad.ok is False
        assert KEY not in json.dumps(bad.to_json())
        down = await result.builder.connections.test({"type": "ollama", "settings": {"baseUrl": "http://gpu.local:11434"}})
        assert down.ok is False and "http://gpu.local:11434" in (down.message or "")


def test_without_the_ai_plugin_it_does_not_load(tmp_path: Any) -> None:
    result = start(tmp_path, with_ai=False)
    with TestClient(result.app):
        assert states(result)["ai-ollama"]["status"] != "loaded"


# --- fix round 1: the client's timeouts, a malformed base URL, a response that is not left open ----------------------------------------------------------

async def test_the_clients_the_provider_makes_use_the_timeouts_of_fetch_10_s_to_connect_300_s_for_the_headers_and_between_chunks(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[Any] = []
    real = httpx.AsyncClient

    class Spy(real):  # type: ignore[valid-type, misc]
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            seen.append(kwargs.get("timeout", "httpx default"))
            super().__init__(*args, transport=httpx.MockTransport(lambda _r: httpx.Response(200)), **kwargs)

    monkeypatch.setattr(httpx, "AsyncClient", Spy)
    provider = ollama_provider()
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
    events, error = await collect(ollama_provider(http_client=client).chat(request(), connection(baseUrl="http://api.example.test", apiKey=KEY), new_signal()))
    assert events == [] and isinstance(error, AiProviderError) and error.code == "unavailable"
    assert "secret-host" not in str(error) and KEY not in str(error)
    with pytest.raises(AiProviderError) as listed:
        await ollama_provider(http_client=client).models(connection(baseUrl="http://api.example.test", apiKey=KEY))
    assert listed.value.code == "unavailable" and "secret-host" not in str(listed.value) and KEY not in str(listed.value)


@pytest.mark.parametrize("base_url", ["http://host:port/", "http://[::1/"])
async def test_a_malformed_base_url_is_an_unavailable_error_without_the_url_or_the_key(base_url: str) -> None:
    secret_url = base_url + "SECRET-IN-URL"
    events, error = await collect(ollama_provider(http_client=httpx.AsyncClient(transport=httpx.MockTransport(lambda _r: httpx.Response(200)))).chat(request(), connection(baseUrl=secret_url, apiKey=KEY), new_signal()))
    assert events == []
    assert isinstance(error, AiProviderError) and error.code == "unavailable"
    assert "SECRET-IN-URL" not in str(error) and KEY not in str(error)
    with pytest.raises(AiProviderError) as listed:
        await ollama_provider(http_client=httpx.AsyncClient(transport=httpx.MockTransport(lambda _r: httpx.Response(200)))).models(connection(baseUrl=secret_url, apiKey=KEY))
    assert listed.value.code == "unavailable" and "SECRET-IN-URL" not in str(listed.value) and KEY not in str(listed.value)


async def test_a_call_that_finishes_at_the_moment_of_the_stop_does_not_leave_its_response_open() -> None:
    from qodalis_server_ai_ollama.transport import Aborted, or_abort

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
