"""Output v2: the CliOutput API, the negotiation on /execute and /execute/stream,
prompts (event: prompt, POST /execute/stream/answer) and the derived text method."""

from __future__ import annotations

import asyncio
import json
from typing import Any

import pytest
from fastapi.testclient import TestClient

from qodalis_cli.abstractions import CliCommandProcessor, CliProcessCommand
from qodalis_cli.create_cli_server import CliServerOptions, create_cli_server
from qodalis_cli.services import CliPromptStreams
from qodalis_cli_server_abstractions import (
    CliCollectingOutput,
    CliOutput,
    CliPromptUnavailableError,
    CliStreamingOutput,
    camel_case_key,
    col,
    icon,
    span,
)


class TypedProcessor(CliCommandProcessor):
    command = "typed"
    description = "Writes v2 blocks"

    async def handle_output(self, command: CliProcessCommand, out: CliOutput) -> int | None:
        out.heading("Jobs", level=2, icon="clock")
        out.table(
            [{"name": "backup", "size": 1536, "on": True}],
            [col.text("Name"), col.bytes("Size"), col.bool("On")],
            row_command=lambda r: f"jobs show {r['name']}",
        )
        out.update("s", {"type": "text", "value": "1 running"})
        out.update("s", {"type": "text", "value": "2 running"})
        return None


class AskProcessor(CliCommandProcessor):
    command = "ask"
    description = "Asks a confirm"

    async def handle_output(self, command: CliProcessCommand, out: CliOutput) -> int | None:
        if not await out.confirm("Delete 14 runs?"):
            out.warning("Cancelled")
            return 1
        name = await out.input("Name?", default="x")
        out.success(f"Deleted ({name})")
        return None


class FailingOutputProcessor(CliCommandProcessor):
    command = "boom"
    description = "Fails"

    async def handle_output(self, command: CliProcessCommand, out: CliOutput) -> int | None:
        out.text("before")
        raise RuntimeError("kaput")


def _client(timeout: float = 300) -> TestClient:
    def configure(builder):
        builder.add_processor(TypedProcessor())
        builder.add_processor(AskProcessor())
        builder.add_processor(FailingOutputProcessor())

    result = create_cli_server(CliServerOptions(configure=configure, prompt_timeout_seconds=timeout))
    return TestClient(result.app)


def _events(text: str) -> list[tuple[str, Any]]:
    events = []
    for chunk in text.split("\n\n"):
        lines = [line for line in chunk.strip().split("\n") if line]
        if not lines:
            continue
        kind = next(line[7:] for line in lines if line.startswith("event: "))
        data = next(line[6:] for line in lines if line.startswith("data: "))
        events.append((kind, json.loads(data)))
    return events


# -- helpers -----------------------------------------------------------------


def test_column_and_span_helpers() -> None:
    assert camel_case_key("Last run") == "lastRun"
    assert col.status("State", {"ok": "success"}) == {
        "key": "state", "title": "State", "type": "status", "tones": {"ok": "success"},
    }
    assert col.number("Count", "n") == {"key": "n", "title": "Count", "type": "number"}
    assert span("x", tone="error", bold=True) == {"text": "x", "tone": "error", "bold": True}
    assert icon("check") == {"text": "", "icon": "check"}


def test_rich_text_value_joins_spans() -> None:
    out = CliCollectingOutput()
    out.rich([span("2", bold=True), span(" jobs failed", tone="error")])
    assert out.blocks == [{
        "type": "text", "value": "2 jobs failed",
        "spans": [{"text": "2", "bold": True}, {"text": " jobs failed", "tone": "error"}],
    }]


def test_table_from_objects_and_page() -> None:
    from qodalis_cli_server_abstractions import CliPageRequest

    out = CliCollectingOutput()
    out.table([{"name": "a"}, ["b"]], [col.text("Name")], page=CliPageRequest(skip=0, take=2), total=5,
              interactive=True, id="t")
    assert out.blocks == [{
        "type": "table", "headers": ["Name"], "rows": [["a"], ["b"]],
        "columns": [{"key": "name", "title": "Name", "type": "text"}],
        "interactive": True, "page": {"skip": 0, "take": 2, "total": 5, "hasMore": True}, "id": "t",
    }]


def test_panel_key_value_and_v1_downgrade() -> None:
    def build(inner: CliOutput) -> None:
        inner.key_value({"Uptime": {"value": 250, "type": "duration"}, "Name": "n"})

    v2 = CliCollectingOutput()
    v2.panel("Server", build, tone="info")
    assert v2.blocks == [{"type": "panel", "title": "Server", "tone": "info", "blocks": [
        {"type": "key-value", "entries": [{"key": "Uptime", "value": 250, "type": "duration"},
                                          {"key": "Name", "value": "n"}]},
    ]}]
    v1 = CliCollectingOutput(version=1)
    v1.panel("Server", build)
    assert v1.blocks == [
        {"type": "text", "value": "Server"},
        {"type": "key-value", "entries": [{"key": "Uptime", "value": "250 ms"}, {"key": "Name", "value": "n"}]},
    ]


def test_progress_handle() -> None:
    sent: list[dict] = []
    out = CliStreamingOutput(sent.append)
    progress = out.progress("Copying", total=10)
    progress.update(3)
    progress.done("Copied")
    assert sent == [
        {"type": "progress", "id": "progress-1", "label": "Copying", "total": 10},
        {"type": "progress", "id": "progress-1", "label": "Copying", "value": 3, "total": 10},
        {"type": "progress", "id": "progress-1", "label": "Copied", "value": 10, "total": 10, "done": True},
    ]
    v1: list[dict] = []
    out1 = CliStreamingOutput(v1.append, version=1)
    failing = out1.progress("Copying")
    failing.fail("Copy failed")
    assert v1 == [{"type": "text", "value": "Copy failed", "style": "error"}]


async def test_prompts_without_a_terminal() -> None:
    out = CliCollectingOutput(args={"yes": True})
    assert await out.confirm("Sure?") is True
    out = CliCollectingOutput()
    assert await out.confirm("Sure?", default=False) is False
    assert await out.select("Env?", ["a", "b"], default="b") == "b"
    with pytest.raises(CliPromptUnavailableError) as info:
        await out.confirm("Sure?")
    assert str(info.value) == "This command needs an answer (Sure?). Run it in an interactive terminal, or pass --yes"
    with pytest.raises(CliPromptUnavailableError) as info:
        await out.password("Password?")
    assert str(info.value) == "This command needs an answer (Password?). Run it in an interactive terminal"


async def test_prompt_handler_answers_and_cancels() -> None:
    asked: list[dict] = []
    answers = [{"value": True}, {"cancelled": True}, {"value": ["a"]}]

    async def handler(prompt: dict) -> dict:
        asked.append(prompt)
        return answers.pop(0)

    out = CliStreamingOutput(lambda b: None, interactive=True, prompt_handler=handler)
    assert await out.confirm("One?", default=False) is True
    assert await out.input("Two?") is None
    assert await out.multi_select("Three?", [{"label": "A", "value": "a"}]) == ["a"]
    assert asked == [
        {"id": "p1", "kind": "confirm", "message": "One?", "default": False},
        {"id": "p2", "kind": "input", "message": "Two?"},
        {"id": "p3", "kind": "multiselect", "message": "Three?", "options": [{"label": "A", "value": "a"}]},
    ]


async def test_text_method_is_derived_from_the_output_method() -> None:
    text = await TypedProcessor().handle_async(CliProcessCommand(command="typed"))
    assert text == "Jobs\nName | Size | On\nbackup | 1.5 KB | yes\n1 running"


async def test_prompt_streams_timeout_and_close() -> None:
    streams = CliPromptStreams(timeout_seconds=0.05)
    stream = streams.open("u1")
    sent: list[dict] = []
    assert await streams.ask(stream, {"id": "p1", "kind": "confirm", "message": "?"}, sent.append) == {"cancelled": True}
    assert sent[0]["streamId"] == stream.id and len(stream.id) == 22

    streams.timeout_seconds = 5
    task = asyncio.ensure_future(streams.ask(stream, {"id": "p2", "kind": "confirm", "message": "?"}, sent.append))
    await asyncio.sleep(0)
    assert streams.answer(stream.id, "p2", "u2", {"value": True}) == "unknown or finished stream"
    assert streams.answer(stream.id, "p1", "u1", {"value": True}) == "unknown or finished prompt"
    streams.close(stream.id)
    assert await task == {"cancelled": True}
    assert len(streams) == 0
    assert streams.answer(stream.id, "p2", "u1", {"value": True}) == "unknown or finished stream"


# -- routes ------------------------------------------------------------------


def test_capabilities_announce_v2_and_prompts() -> None:
    caps = _client().get("/api/v1/qcli/capabilities").json()
    assert caps["outputVersion"] == 2 and caps["prompts"] is True


def test_execute_v2_collects_the_last_version_of_each_id() -> None:
    body = _client().post("/api/v1/qcli/execute", json={"command": "typed", "outputVersion": 2}).json()
    assert body["exitCode"] == 0
    assert [o["type"] for o in body["outputs"]] == ["heading", "table", "text"]
    assert body["outputs"][1]["rowCommands"] == ["jobs show backup"]
    assert body["outputs"][2] == {"type": "text", "id": "s", "value": "2 running"}


def test_execute_without_version_downgrades() -> None:
    body = _client().post("/api/v1/qcli/execute", json={"command": "typed"}).json()
    assert body["outputs"] == [
        {"type": "text", "value": "Jobs"},
        {"type": "table", "headers": ["Name", "Size", "On"], "rows": [["backup", "1.5 KB", "yes"]]},
        {"type": "text", "value": "1 running"},
    ]


def test_prompt_unavailable_ends_with_exit_code_1() -> None:
    body = _client().post("/api/v1/qcli/execute", json={"command": "ask", "outputVersion": 2}).json()
    assert body["exitCode"] == 1
    assert body["outputs"] == [{
        "type": "text", "style": "error",
        "value": "This command needs an answer (Delete 14 runs?). Run it in an interactive terminal, or pass --yes",
    }]
    body = _client().post("/api/v1/qcli/execute", json={"command": "ask", "args": {"yes": True}}).json()
    assert body == {"exitCode": 0, "outputs": [{"type": "text", "value": "Deleted (x)", "style": "success"}]}


def test_stream_v1_and_v2() -> None:
    client = _client()
    v2 = _events(client.post("/api/v1/qcli/execute/stream",
                             json={"command": "typed", "outputVersion": 2}).text)
    assert [k for k, _ in v2] == ["output"] * 4 + ["done"]
    assert v2[2][1] == {"type": "text", "id": "s", "value": "1 running"}
    assert v2[3][1] == {"type": "text", "id": "s", "value": "2 running"}
    v1 = _events(client.post("/api/v1/qcli/execute/stream", json={"command": "typed"}).text)
    assert [d for _, d in v1][2:] == [{"type": "text", "value": "1 running"}, {"exitCode": 0}]


def test_stream_not_interactive_and_failure() -> None:
    client = _client()
    events = _events(client.post("/api/v1/qcli/execute/stream",
                                 json={"command": "ask", "outputVersion": 2}).text)
    assert events[-1] == ("done", {"exitCode": 1})
    assert events[0][1]["style"] == "error"
    events = _events(client.post("/api/v1/qcli/execute/stream", json={"command": "boom"}).text)
    assert events == [("output", {"type": "text", "value": "before"}),
                      ("error", {"message": "Error executing command: kaput"})]


async def test_interactive_prompt_answered() -> None:
    import httpx
    from fastapi import FastAPI

    from qodalis_cli.controllers.cli_controller import create_cli_router
    from qodalis_cli.services import CliCommandExecutorService, CliCommandRegistry

    registry = CliCommandRegistry()
    registry.register(AskProcessor())
    streams = CliPromptStreams()
    app = FastAPI()
    app.include_router(create_cli_router(registry, CliCommandExecutorService(registry), prompt_streams=streams),
                       prefix="/api/v1/qcli")

    async def pending() -> Any:
        for _ in range(500):
            for stream in list(streams._streams.values()):
                if stream.pending is not None and not stream.pending.done():
                    return stream
            await asyncio.sleep(0.01)
        raise AssertionError("no prompt")

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as client:
        task = asyncio.ensure_future(client.post(
            "/api/v1/qcli/execute/stream",
            json={"command": "ask", "outputVersion": 2, "interactive": True},
        ))
        stream = await pending()
        assert stream.pending_id == "p1"
        wrong = await client.post("/api/v1/qcli/execute/stream/answer",
                                  json={"streamId": stream.id, "id": "p2", "value": True})
        assert wrong.status_code == 404 and wrong.json() == {"error": "unknown or finished prompt"}
        ok = await client.post("/api/v1/qcli/execute/stream/answer",
                               json={"streamId": stream.id, "id": "p1", "value": True})
        assert ok.status_code == 204
        stream = await pending()
        assert stream.pending_id == "p2"
        ok = await client.post("/api/v1/qcli/execute/stream/answer",
                               json={"streamId": stream.id, "id": "p2", "cancelled": True})
        assert ok.status_code == 204
        events = _events((await task).text)
        stale = await client.post("/api/v1/qcli/execute/stream/answer",
                                  json={"streamId": stream.id, "id": "p2", "value": True})
        assert stale.status_code == 404
    assert [k for k, _ in events] == ["prompt", "prompt", "output", "done"]
    assert events[0][1] == {"streamId": stream.id, "id": "p1", "kind": "confirm", "message": "Delete 14 runs?"}
    assert events[1][1] == {"streamId": stream.id, "id": "p2", "kind": "input", "message": "Name?", "default": "x"}
    assert events[2][1] == {"type": "text", "value": "Deleted (None)", "style": "success"}
    assert len(streams) == 0


def test_interactive_prompt_times_out() -> None:
    events = _events(_client(timeout=0.05).post(
        "/api/v1/qcli/execute/stream",
        json={"command": "ask", "outputVersion": 2, "interactive": True},
    ).text)
    assert [k for k, _ in events] == ["prompt", "output", "done"]
    assert events[1][1] == {"type": "text", "value": "Cancelled", "style": "warning"}
    assert events[2][1] == {"exitCode": 1}


# -- demo output -------------------------------------------------------------


def _expected(name: str) -> list[dict]:
    import os

    path = os.path.join(os.path.dirname(__file__), "fixtures", name)
    with open(path, encoding="utf-8") as f:
        return [json.loads(line) for line in f if line.strip()]


def _demo_client() -> TestClient:
    from .demo_processors import CliDemoCommandProcessor

    result = create_cli_server(CliServerOptions(configure=lambda b: b.add_processor(CliDemoCommandProcessor())))
    return TestClient(result.app)


@pytest.mark.parametrize("version,fixture", [(2, "output-v2.expected.jsonl"), (1, "output-v1.expected.jsonl")])
def test_demo_output_stream_matches_the_node_reference(version: int, fixture: str) -> None:
    events = _events(_demo_client().post("/api/v1/qcli/execute/stream", json={
        "command": "demo", "chainCommands": ["output"], "outputVersion": version,
    }).text)
    assert [d for k, d in events if k == "output"] == _expected(fixture)
    assert events[-1] == ("done", {"exitCode": 0})


def test_demo_output_execute_collects_the_progress_once() -> None:
    body = _demo_client().post("/api/v1/qcli/execute", json={
        "command": "demo", "chainCommands": ["output"], "outputVersion": 2,
    }).json()
    expected = _expected("output-v2.expected.jsonl")
    assert body["outputs"] == expected[:12] + [expected[13], expected[14]]


def test_demo_output_prompt() -> None:
    client = _demo_client()
    body = client.post("/api/v1/qcli/execute", json={
        "command": "demo", "chainCommands": ["output"], "outputVersion": 2, "args": {"prompt": True},
    }).json()
    assert body["outputs"][-2] == {"type": "text", "value": "Answer: yes"}
    body = client.post("/api/v1/qcli/execute", json={
        "command": "demo", "chainCommands": ["output"], "args": {"prompt": True, "yes": True},
    }).json()
    assert body["outputs"][-2] == {"type": "text", "value": "Answer: yes"}


async def test_mcp_text_comes_from_the_downgraded_blocks() -> None:
    from qodalis_cli.mcp import CommandsMcpToolProvider
    from qodalis_cli.mcp.core import McpCallContext
    from qodalis_cli.services import CliCommandExecutorService, CliCommandRegistry

    registry = CliCommandRegistry()
    registry.register(TypedProcessor())
    registry.register(AskProcessor())
    provider = CommandsMcpToolProvider(registry, CliCommandExecutorService(registry))
    tools = {t.name: t for t in provider.get_tools(McpCallContext())}
    result = await tools["typed"].call({}, McpCallContext())
    assert result.text == "Jobs\nName | Size | On\nbackup | 1.5 KB | yes\n1 running"
    asked = await tools["ask"].call({}, McpCallContext())
    assert asked.is_error and "This command needs an answer (Delete 14 runs?)" in asked.text


def test_demo_output_stream_bytes_match_the_node_reference() -> None:
    import os

    for version, name in ((2, "output-v2.expected.jsonl"), (1, "output-v1.expected.jsonl")):
        text = _demo_client().post("/api/v1/qcli/execute/stream", json={
            "command": "demo", "chainCommands": ["output"], "outputVersion": version,
        }).text
        assert text.endswith("\n\n")
        lines = [chunk.split("\ndata: ", 1)[1] for chunk in text.split("\n\n")
                 if chunk.startswith("event: output")]
        with open(os.path.join(os.path.dirname(__file__), "fixtures", name), encoding="utf-8") as f:
            assert lines == [line.rstrip("\n") for line in f if line.strip()]


def _router_app(*processors: Any) -> tuple[Any, CliPromptStreams]:
    from fastapi import FastAPI

    from qodalis_cli.controllers.cli_controller import create_cli_router
    from qodalis_cli.services import CliCommandExecutorService, CliCommandRegistry

    registry = CliCommandRegistry()
    for p in processors:
        registry.register(p)
    streams = CliPromptStreams()
    app = FastAPI()
    app.include_router(create_cli_router(registry, CliCommandExecutorService(registry), prompt_streams=streams),
                       prefix="/api/v1/qcli")
    return app, streams


async def _pending(streams: CliPromptStreams) -> Any:
    for _ in range(500):
        for stream in list(streams._streams.values()):
            if stream.pending is not None and not stream.pending.done():
                return stream
        await asyncio.sleep(0.01)
    raise AssertionError("no prompt")


async def test_answer_of_the_wrong_type_cancels_and_bad_bodies_are_404() -> None:
    import httpx

    app, streams = _router_app(AskProcessor())
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as client:
        for body in ({}, {"streamId": "x"}, {"id": "p1"}, {"streamId": "x", "id": "p1", "value": True}):
            res = await client.post("/api/v1/qcli/execute/stream/answer", json=body)
            assert res.status_code == 404 and "error" in res.json()
        res = await client.post("/api/v1/qcli/execute/stream/answer", content=b"not json")
        assert res.status_code == 404
        task = asyncio.ensure_future(client.post(
            "/api/v1/qcli/execute/stream", json={"command": "ask", "outputVersion": 2, "interactive": True},
        ))
        stream = await _pending(streams)
        ok = await client.post("/api/v1/qcli/execute/stream/answer",
                               json={"streamId": stream.id, "id": "p1", "value": "yes"})
        assert ok.status_code == 204
        events = _events((await task).text)
    assert events[1:] == [("output", {"type": "text", "value": "Cancelled", "style": "warning"}),
                          ("done", {"exitCode": 1})]


async def test_a_client_that_goes_away_cancels_the_waiting_prompt() -> None:
    finished: list[str] = []

    class Waiting(CliCommandProcessor):
        command = "wait"
        description = "Waits on a confirm"

        async def handle_output(self, command: CliProcessCommand, out: CliOutput) -> int | None:
            try:
                finished.append(f"answer: {await out.confirm('Go?')}")
            except asyncio.CancelledError:
                finished.append("cancelled")
                raise
            return None

    app, streams = _router_app(Waiting())
    body = json.dumps({"command": "wait", "outputVersion": 2, "interactive": True}).encode()
    gone = asyncio.Event()
    sent: list[dict] = []
    calls = 0

    async def receive() -> dict:
        nonlocal calls
        calls += 1
        if calls == 1:
            return {"type": "http.request", "body": body, "more_body": False}
        await gone.wait()
        return {"type": "http.disconnect"}

    async def send(message: dict) -> None:
        sent.append(message)

    scope = {
        "type": "http", "asgi": {"version": "3.0", "spec_version": "2.3"}, "http_version": "1.1", "method": "POST",
        "scheme": "http", "path": "/api/v1/qcli/execute/stream", "raw_path": b"/api/v1/qcli/execute/stream",
        "query_string": b"", "root_path": "", "headers": [(b"content-type", b"application/json")],
        "client": ("127.0.0.1", 1), "server": ("t", 80),
    }
    task = asyncio.ensure_future(app(scope, receive, send))
    stream = await _pending(streams)
    # Reading the request body did not end the stream: the prompt still waits
    await asyncio.sleep(0.05)
    assert stream.pending is not None and not stream.pending.done() and finished == []
    gone.set()
    await asyncio.wait_for(task, 5)
    assert len(streams) == 0
    assert finished in (["cancelled"], ["answer: False"])
