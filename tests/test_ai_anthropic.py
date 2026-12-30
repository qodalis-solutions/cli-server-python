"""The Anthropic provider: the translation cases of the shared vectors (``providers.anthropic``, built from the documentation, no network), the HTTP side
with an ``httpx.MockTransport`` (headers, errors, models, the tester, stop) and the entry point.  Ported from Node ``ai-anthropic.test.ts``."""

from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
from typing import Any, AsyncIterator, Callable, Optional

import httpx
import pytest
from fastapi.testclient import TestClient

from qodalis_server import QdServerOptions, create_qd_server
from qodalis_server_abstractions import QdResolvedConnection
from qodalis_server_ai import plugin as ai_entry
from qodalis_server_ai.model import AI_SERVICE, AiProviderError
from qodalis_server_ai.service import AiService
from qodalis_server_ai_anthropic import plugin as anthropic_entry
from qodalis_server_ai_anthropic.models import anthropic_capabilities, model_capabilities
from qodalis_server_ai_anthropic.provider import ANTHROPIC_API_VERSION, anthropic_provider, from_anthropic_stream, to_anthropic_body

ROOT = Path(__file__).resolve().parents[1]
VECTORS = json.loads((Path(__file__).parent / "fixtures" / "2026-12-30-ai-assistant-vectors.json").read_text(encoding="utf-8"))["providers"]["anthropic"]
KEY = "sk-ant-api03-TEST-SECRET-KEY-0123456789"


def connection(**settings: Any) -> QdResolvedConnection:
    return QdResolvedConnection(name="claude", type="anthropic", kind="ai", settings={"apiKey": KEY, **settings})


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
    return {"model": "claude-opus-5-6", "system": "sys", "messages": [{"role": "user", "parts": [{"kind": "text", "text": "hi"}]}], "tools": [], "maxOutputTokens": 100, **extra}


def new_signal() -> asyncio.Event:
    return asyncio.Event()


# --- the vectors: the request body ------------------------------------------------------------------------------------------------------------------------

@pytest.mark.parametrize("case", VECTORS["requestCases"], ids=lambda c: c["name"][:60])
def test_vectors_request_body(case: dict[str, Any]) -> None:
    assert case["source"] == "documentation"
    assert to_anthropic_body(case["request"]) == case["body"]


def test_does_not_change_the_request_it_is_given() -> None:
    case = next(c for c in VECTORS["requestCases"] if c["name"].startswith("a call id the core renamed"))
    before = json.dumps(case["request"])
    to_anthropic_body(case["request"])
    assert json.dumps(case["request"]) == before


def test_refuses_a_file_type_it_cannot_send_naming_files() -> None:
    bad = request(messages=[{"role": "user", "parts": [{"kind": "file", "name": "a.zip", "mediaType": "application/zip", "data": "UEs="}]}])
    with pytest.raises(Exception, match="files|zip"):
        to_anthropic_body(bad)


# --- the vectors: the stream ------------------------------------------------------------------------------------------------------------------------------

@pytest.mark.parametrize("case", VECTORS["streamCases"], ids=lambda c: c["name"][:60])
async def test_vectors_stream(case: dict[str, Any]) -> None:
    assert case["source"] == "documentation"
    events, error = await collect(from_anthropic_stream(lines_of(case["lines"])))
    assert events == case["events"]
    if case.get("error"):
        assert isinstance(error, AiProviderError) and error.code == case["error"]["code"]
    else:
        assert error is None


async def test_accepts_data_without_a_space_and_comment_lines() -> None:
    lines = ["event: message_start", 'data:{"type":"message_start","message":{"usage":{"input_tokens":1,"output_tokens":1}}}', ": a comment", "", "event: message_delta",
             'data: {"type":"message_delta","delta":{"stop_reason":"end_turn"},"usage":{"output_tokens":2}}', "", 'data: {"type":"message_stop"}', ""]
    events, _ = await collect(from_anthropic_stream(lines_of(lines)))
    assert events == [{"type": "usage", "input": 1, "output": 2}, {"type": "end", "reason": "stop"}]


# --- the vectors: errors ----------------------------------------------------------------------------------------------------------------------------------

@pytest.mark.parametrize("case", VECTORS["errorCases"], ids=lambda c: c["name"][:60])
async def test_vectors_errors(case: dict[str, Any]) -> None:
    assert case["source"] == "documentation"
    fake = Fake(httpx.Response(case["status"], content=case["body"].encode("utf-8"), headers=case["headers"]))
    events, error = await collect(anthropic_provider(http_client=fake.client).chat(request(), connection(), new_signal()))
    assert events == []
    assert isinstance(error, AiProviderError)
    assert error.code == case["code"]
    assert error.retry_after_ms == case.get("retryAfterMs")


@pytest.mark.parametrize("case", VECTORS["networkCases"], ids=lambda c: c["name"][:60])
async def test_vectors_network(case: dict[str, Any]) -> None:
    fake = Fake(httpx.ConnectError(f"could not reach https://api.anthropic.com with {KEY}"))
    _, error = await collect(anthropic_provider(http_client=fake.client).chat(request(), connection(), new_signal()))
    assert isinstance(error, AiProviderError) and error.code == case["code"]
    assert KEY not in str(error)


async def test_a_stop_before_the_answer_ends_the_stream_without_an_error() -> None:
    signal = new_signal()

    def blocked(_request: httpx.Request) -> httpx.Response:
        signal.set()
        raise httpx.ConnectError("aborted")

    fake = Fake(blocked)
    events, error = await collect(anthropic_provider(http_client=fake.client).chat(request(), connection(), signal))
    assert events == [] and error is None


class Hanging(httpx.AsyncByteStream):
    """A body that sends its first chunk and then waits for ever (a provider read in progress)."""

    def __init__(self, first: bytes) -> None:
        self.first = first
        self.closed = False

    async def __aiter__(self) -> AsyncIterator[bytes]:
        yield self.first
        await asyncio.Event().wait()

    async def aclose(self) -> None:
        self.closed = True


async def test_a_stop_interrupts_a_read_that_is_waiting_for_bytes() -> None:
    first = "\n".join(VECTORS["streamCases"][0]["lines"][:5]).encode("utf-8") + b"\n"
    body = Hanging(first)
    fake = Fake(httpx.Response(200, stream=body))
    signal = new_signal()
    stream = anthropic_provider(http_client=fake.client).chat(request(), connection(), signal)
    task = asyncio.ensure_future(collect(stream))
    await asyncio.sleep(0.05)
    assert not task.done()
    signal.set()
    events, error = await asyncio.wait_for(task, 2)
    assert error is None
    assert body.closed


async def test_a_stop_interrupts_the_wait_for_the_response_headers() -> None:
    gate = asyncio.Event()

    class Slow(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            await gate.wait()
            return httpx.Response(200)

    client = httpx.AsyncClient(transport=Slow())
    signal = new_signal()
    task = asyncio.ensure_future(collect(anthropic_provider(http_client=client).chat(request(), connection(), signal)))
    await asyncio.sleep(0.05)
    signal.set()
    events, error = await asyncio.wait_for(task, 2)
    assert events == [] and error is None


async def test_the_key_appears_in_no_thrown_message_even_when_the_api_echoes_it() -> None:
    body = json.dumps({"type": "error", "error": {"type": "authentication_error", "message": f"invalid x-api-key {KEY}"}})
    fake = Fake(httpx.Response(401, content=body.encode()))
    _, error = await collect(anthropic_provider(http_client=fake.client).chat(request(), connection(), new_signal()))
    assert isinstance(error, AiProviderError)
    assert KEY not in str(error) and "TEST-SECRET" not in str(error) and KEY not in repr(error)


async def test_a_key_in_a_stream_error_event_is_scrubbed_too() -> None:
    lines = ["event: error", "data: " + json.dumps({"type": "error", "error": {"type": "api_error", "message": f"trouble with {KEY}"}}), ""]
    _, error = await collect(anthropic_provider(http_client=Fake(sse(lines)).client).chat(request(), connection(), new_signal()))
    assert isinstance(error, AiProviderError) and error.code == "unavailable"
    assert KEY not in str(error)


async def test_a_connection_without_a_key_is_an_auth_error_before_any_request() -> None:
    fake = Fake()
    _, error = await collect(anthropic_provider(http_client=fake.client).chat(request(), connection(apiKey=""), new_signal()))
    assert isinstance(error, AiProviderError) and error.code == "auth"
    assert fake.calls == []


async def test_a_mid_stream_transport_failure_is_unavailable_without_the_key() -> None:
    class Broken(httpx.AsyncByteStream):
        async def __aiter__(self) -> AsyncIterator[bytes]:
            yield b"event: ping\n"
            raise httpx.ReadError(f"boom {KEY}")

    _, error = await collect(anthropic_provider(http_client=Fake(httpx.Response(200, stream=Broken())).client).chat(request(), connection(), new_signal()))
    assert isinstance(error, AiProviderError) and error.code == "unavailable"
    assert KEY not in str(error)


# --- the vectors: a rejected thinking history -------------------------------------------------------------------------------------------------------------

@pytest.mark.parametrize("case", VECTORS["retryCases"], ids=lambda c: c["name"][:60])
async def test_vectors_retry(case: dict[str, Any]) -> None:
    assert case["source"] == "documentation"
    answers: list[httpx.Response] = [httpx.Response(case["first"]["status"], content=case["first"]["body"].encode(), headers=case["first"]["headers"])]
    if case.get("second"):
        second = case["second"]
        answers.append(sse(second["lines"]) if second.get("lines") else httpx.Response(second["status"], content=second["body"].encode(), headers=second["headers"]))
    fake = Fake(*answers)
    events, error = await collect(anthropic_provider(http_client=fake.client).chat(case["request"], connection(), new_signal()))
    assert len(fake.calls) == (2 if case.get("second") else 1)
    assert fake.body(0) == to_anthropic_body(case["request"])
    if case.get("second"):
        assert fake.body(1) == case["secondBody"]
    if case.get("events"):
        assert error is None
        assert events == case["events"]
    else:
        assert events == []
        assert isinstance(error, AiProviderError)
        assert error.code == case["code"]
        assert error.retry_after_ms == case.get("retryAfterMs")
        assert KEY not in str(error)


# --- chat over HTTP ---------------------------------------------------------------------------------------------------------------------------------------

LINES = VECTORS["streamCases"][0]["lines"]


async def test_posts_messages_with_the_key_the_api_version_and_the_body_and_streams_the_events() -> None:
    fake = Fake(sse(LINES))
    req = request(system="be brief")
    events, error = await collect(anthropic_provider(http_client=fake.client).chat(req, connection(), new_signal()))
    assert error is None
    assert events == VECTORS["streamCases"][0]["events"]
    call = fake.calls[0]
    assert str(call.url) == "https://api.anthropic.com/v1/messages"
    assert call.method == "POST"
    assert call.headers["x-api-key"] == KEY
    assert call.headers["anthropic-version"] == ANTHROPIC_API_VERSION == "2026-10-21"
    assert call.headers["content-type"] == "application/json"
    assert fake.body() == to_anthropic_body(req)
    assert fake.body()["stream"] is True


@pytest.mark.parametrize("base_url,url", [
    ("http://gateway.local:8080/", "http://gateway.local:8080/v1/messages"),
    ("http://gateway.local/proxy/v1", "http://gateway.local/proxy/v1/messages"),
    ("", "https://api.anthropic.com/v1/messages"),
])
async def test_base_url_a_trailing_slash_and_a_v1_suffix_are_tolerated(base_url: str, url: str) -> None:
    fake = Fake(sse(LINES))
    await collect(anthropic_provider(http_client=fake.client).chat(request(), connection(baseUrl=base_url), new_signal()))
    assert str(fake.calls[0].url) == url


class Chunked(httpx.AsyncByteStream):
    def __init__(self, chunks: list[bytes]) -> None:
        self.chunks = chunks

    async def __aiter__(self) -> AsyncIterator[bytes]:
        for chunk in self.chunks:
            yield chunk


async def test_works_on_a_body_that_arrives_in_odd_chunks() -> None:
    data = ("\n".join(LINES) + "\n").encode("utf-8")
    fake = Fake(httpx.Response(200, stream=Chunked([data[i:i + 7] for i in range(0, len(data), 7)])))
    events, _ = await collect(anthropic_provider(http_client=fake.client).chat(request(), connection(), new_signal()))
    assert events == VECTORS["streamCases"][0]["events"]


async def test_a_multi_byte_character_cut_between_two_chunks_survives() -> None:
    case = next(c for c in VECTORS["streamCases"] if c["name"].startswith("reasoning:"))
    data = ("\n".join(case["lines"]) + "\n").encode("utf-8")
    at = data.index("×".encode("utf-8")) + 1
    fake = Fake(httpx.Response(200, stream=Chunked([data[:at], data[at:]])))
    events, _ = await collect(anthropic_provider(http_client=fake.client).chat(request(), connection(), new_signal()))
    assert events == case["events"]


# --- models -----------------------------------------------------------------------------------------------------------------------------------------------

def entry(id_: str, **extra: Any) -> dict[str, Any]:
    return {"type": "model", "id": id_, "display_name": id_, "created_at": "2026-01-01T00:00:00Z", "lifecycle": "active", "max_input_tokens": 1_000_000, "max_tokens": 128_000, **extra}


def page(data: list[Any], has_more: bool = False, last_id: Optional[str] = None) -> httpx.Response:
    return httpx.Response(200, content=json.dumps({"data": data, "has_more": has_more, "first_id": None, "last_id": last_id}).encode())


async def test_models_merges_the_api_list_with_the_table_and_gives_an_unknown_id_no_tools() -> None:
    fake = Fake(page([entry("claude-opus-5-6", display_name="Claude Opus 5.6"), entry("claude-brand-new-9", max_input_tokens=500_000, max_tokens=64_000,
                                                                                   capabilities={"image_input": {"supported": True}, "pdf_input": {"supported": False}, "structured_outputs": {"supported": True}})]))
    models = await anthropic_provider(http_client=fake.client).models(connection())
    known = next(m for m in models if m["id"] == "claude-opus-5-6")
    assert known["title"] == "Claude Opus 5.6" and known["listed"] == "api"
    for key, value in {"tools": True, "parallelTools": True, "streaming": True, "images": True, "files": True, "reasoning": True, "structuredOutput": True,
                       "promptCaching": True, "contextWindow": 1_000_000, "maxOutput": 128_000}.items():
        assert known["capabilities"][key] == value
    unknown = next(m for m in models if m["id"] == "claude-brand-new-9")
    assert unknown["listed"] == "api"
    for key, value in {"tools": False, "parallelTools": False, "streaming": True, "reasoning": False, "promptCaching": False, "images": True, "files": False,
                       "structuredOutput": True, "contextWindow": 500_000, "maxOutput": 64_000}.items():
        assert unknown["capabilities"][key] == value
    call = fake.calls[0]
    assert str(call.url).startswith("https://api.anthropic.com/v1/models?limit=1000")
    assert call.headers["x-api-key"] == KEY and call.headers["anthropic-version"] == "2026-10-21"


async def test_models_reads_every_page_and_leaves_out_retired_models() -> None:
    fake = Fake(page([entry("claude-sonnet-5-6")], True, "claude-sonnet-5-6"), page([entry("claude-haiku-5-5"), entry("claude-old-1", lifecycle="retired")]))
    models = await anthropic_provider(http_client=fake.client).models(connection())
    assert [m["id"] for m in models] == ["claude-sonnet-5-6", "claude-haiku-5-5"]
    assert "after_id=claude-sonnet-5-6" in str(fake.calls[1].url)


def test_a_dated_id_matches_the_table_by_its_prefix() -> None:
    assert model_capabilities("claude-haiku-4-5-20251001")["contextWindow"] == 200_000
    assert model_capabilities("claude-opus-5-6-20270101")["contextWindow"] == 1_000_000
    assert model_capabilities("claude-opus-5-60") is None
    assert model_capabilities("gpt-4") is None


def test_the_table_every_model_has_tools_prices_and_limits() -> None:
    everything = anthropic_capabilities()
    assert len(everything) > 10
    for m in everything:
        c = m["capabilities"]
        assert c["tools"] is True and c["streaming"] is True and c["promptCaching"] is True
        assert c["prices"]["currency"] == "USD" and c["prices"]["input"] > 0
        assert c["prices"]["cacheRead"] < c["prices"]["input"] < c["prices"]["cacheWrite"]
    assert model_capabilities("claude-opus-5-6")["prices"] == {"input": 4, "output": 20, "cacheRead": 0.2, "cacheWrite": 5, "currency": "USD"}
    assert model_capabilities("claude-haiku-4-5-20251001")["reasoning"] is False


async def test_with_no_models_endpoint_it_falls_back_to_the_table() -> None:
    fake = Fake(httpx.Response(404, content=b'{"type":"error","error":{"type":"not_found_error","message":"nope"}}'))
    models = await anthropic_provider(http_client=fake.client).models(connection(baseUrl="http://gateway.local"))
    assert len(models) == len(anthropic_capabilities())
    assert all(m["listed"] == "table" for m in models)


async def test_a_401_on_models_is_auth_and_the_key_is_not_in_it() -> None:
    fake = Fake(httpx.Response(401, content=json.dumps({"type": "error", "error": {"type": "authentication_error", "message": f"invalid x-api-key {KEY}"}}).encode()))
    with pytest.raises(AiProviderError) as caught:
        await anthropic_provider(http_client=fake.client).models(connection())
    assert caught.value.code == "auth" and KEY not in str(caught.value)


# --- the entry point --------------------------------------------------------------------------------------------------------------------------------------

def test_the_entry_declares_requires_ai_order_67_after_the_ai_plugin_and_a_manifest_that_says_so() -> None:
    info = anthropic_entry.plugin
    assert (info.id, info.package, info.requires) == ("ai-anthropic", "qodalis-server-plugin-ai-anthropic", {"ai": "*"})
    assert anthropic_entry.order == 67 and anthropic_entry.order > ai_entry.order
    manifest = json.loads((ROOT / "plugins" / "ai-anthropic" / "qodalis_server_ai_anthropic" / "qodalis.json").read_text(encoding="utf-8"))
    assert manifest["order"] == 67
    import tomllib
    project = tomllib.loads((ROOT / "plugins" / "ai-anthropic" / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    ai_project = tomllib.loads((ROOT / "plugins" / "ai" / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    assert project["name"] == "qodalis-server-plugin-ai-anthropic" and project["version"] == ai_project["version"]
    assert project["entry-points"]["qodalis_server.plugins"] == {"ai-anthropic": "qodalis_server_ai_anthropic.plugin:create_plugin"}
    assert any(d.startswith("httpx") for d in project["dependencies"])
    assert not any("anthropic" in d.split(">")[0].split("=")[0] for d in project["dependencies"])


def start(tmp_path: Any, *, with_ai: bool = True, http_client: Any = None) -> Any:
    def configure(b: Any) -> None:
        b.add_connection_type({"id": "ai-test", "title": "Test model", "kind": "ai", "fields": []})
        b.add_connection("main", "ai-test")
        if with_ai:
            b.add_plugin(ai_entry, {"connection": "main", "model": "test-model"})
        b.add_plugin(anthropic_entry, {"http_client": http_client} if http_client is not None else {})

    return create_qd_server(QdServerOptions(data_dir=str(tmp_path / "data"), allow_anonymous_admin=True, configure=configure))


def states(result: Any) -> dict[str, dict[str, Any]]:
    return {s.name: s.to_dict() for s in result.server_plugins.states()}


async def test_adds_the_connection_type_a_tester_and_the_provider_on_the_ai_service(tmp_path: Any) -> None:
    fake = Fake(
        httpx.Response(200, content=json.dumps({"data": [{"type": "model", "id": "claude-opus-5-6", "display_name": "Claude Opus 5.6", "lifecycle": "active"}], "has_more": False}).encode()),
        httpx.Response(401, content=json.dumps({"type": "error", "error": {"type": "authentication_error", "message": f"invalid x-api-key {KEY}"}}).encode()),
    )
    result = start(tmp_path, http_client=fake.client)
    with TestClient(result.app):
        assert states(result)["ai-anthropic"]["status"] == "loaded"
        kind = next(t for t in result.builder.connections.types() if t.id == "anthropic")
        assert kind.kind == "ai"
        fields = {f.key: f for f in kind.fields}
        assert [f.key for f in kind.fields] == ["apiKey", "baseUrl"]
        assert fields["apiKey"].type == "secret" and fields["apiKey"].validation.required is True
        assert fields["baseUrl"].type == "url" and fields["baseUrl"].advanced is True and fields["baseUrl"].endpoint is True
        service = result.builder.plugin_services.get(AI_SERVICE)
        assert isinstance(service, AiService)
        provider = next(p for p in service.providers.all() if p.type == "anthropic")
        assert provider.connection_type == "anthropic"
        ok = await result.builder.connections.test({"type": "anthropic", "settings": {"apiKey": KEY}})
        assert ok.ok is True and "1 model" in (ok.message or "")
        bad = await result.builder.connections.test({"type": "anthropic", "settings": {"apiKey": KEY}})
        assert bad.ok is False
        assert KEY not in json.dumps(bad.to_json())


def test_without_the_ai_plugin_it_does_not_load(tmp_path: Any) -> None:
    result = start(tmp_path, with_ai=False)
    with TestClient(result.app):
        assert states(result)["ai-anthropic"]["status"] != "loaded"


# --- fix round 1: the client's timeouts, a malformed base URL, a response that is not left open ----------------------------------------------------------

async def test_the_clients_the_provider_makes_use_the_timeouts_of_fetch_10_s_to_connect_300_s_for_the_headers_and_between_chunks(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[Any] = []
    real = httpx.AsyncClient

    class Spy(real):  # type: ignore[valid-type, misc]
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            seen.append(kwargs.get("timeout", "httpx default"))
            super().__init__(*args, transport=httpx.MockTransport(lambda _r: httpx.Response(200)), **kwargs)

    monkeypatch.setattr(httpx, "AsyncClient", Spy)
    provider = anthropic_provider()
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
    events, error = await collect(anthropic_provider(http_client=client).chat(request(), connection(baseUrl="http://api.example.test", apiKey=KEY), new_signal()))
    assert events == [] and isinstance(error, AiProviderError) and error.code == "unavailable"
    assert "secret-host" not in str(error) and KEY not in str(error)
    with pytest.raises(AiProviderError) as listed:
        await anthropic_provider(http_client=client).models(connection(baseUrl="http://api.example.test", apiKey=KEY))
    assert listed.value.code == "unavailable" and "secret-host" not in str(listed.value) and KEY not in str(listed.value)


@pytest.mark.parametrize("base_url", ["http://host:port/", "http://[::1/"])
async def test_a_malformed_base_url_is_an_unavailable_error_without_the_url_or_the_key(base_url: str) -> None:
    secret_url = base_url + "SECRET-IN-URL"
    events, error = await collect(anthropic_provider(http_client=httpx.AsyncClient(transport=httpx.MockTransport(lambda _r: httpx.Response(200)))).chat(request(), connection(baseUrl=secret_url, apiKey=KEY), new_signal()))
    assert events == []
    assert isinstance(error, AiProviderError) and error.code == "unavailable"
    assert "SECRET-IN-URL" not in str(error) and KEY not in str(error)
    with pytest.raises(AiProviderError) as listed:
        await anthropic_provider(http_client=httpx.AsyncClient(transport=httpx.MockTransport(lambda _r: httpx.Response(200)))).models(connection(baseUrl=secret_url, apiKey=KEY))
    assert listed.value.code == "unavailable" and "SECRET-IN-URL" not in str(listed.value) and KEY not in str(listed.value)


async def test_a_call_that_finishes_at_the_moment_of_the_stop_does_not_leave_its_response_open() -> None:
    from qodalis_server_ai_anthropic.transport import Aborted, or_abort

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
