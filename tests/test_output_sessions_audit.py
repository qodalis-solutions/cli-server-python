"""Core support for plugins that open interactive sessions and record audit entries: the output v2 ``session`` block
(``out.session``, ``out.sessions``, ``CliSessionUnavailableError``, the request field ``sessions`` on ``/execute`` and
``/execute/stream``, the capability, the v1 downgrade) and ``context.audit`` (the server's audit sink, a no-op
without one)."""

from __future__ import annotations

import json
from typing import Any

import pytest
from fastapi.testclient import TestClient

from qodalis_cli.abstractions import CliCommandProcessor, CliProcessCommand
from qodalis_cli.create_cli_server import CliServerOptions, create_cli_server
from qodalis_cli_server_abstractions import (
    AuditEntry,
    CliCollectingOutput,
    CliOutput,
    CliSessionUnavailableError,
    CliStreamingOutput,
    downgrade_output,
)

V1 = "/api/v1/qcli"


class SessionProcessor(CliCommandProcessor):
    command = "sess"
    description = "Opens a session"

    async def handle_output(self, command: CliProcessCommand, out: CliOutput) -> int | None:
        out.text("connecting")
        out.session("/ws/v1/qcli/demo/exec", {"container": "web"}, title="web")
        return 0


class UntitledProcessor(CliCommandProcessor):
    command = "sess-bare"
    description = "Opens a session without a title"

    async def handle_output(self, command: CliProcessCommand, out: CliOutput) -> int | None:
        out.session("/ws/v1/qcli/demo/exec")
        return 0


def _client() -> TestClient:
    def configure(builder: Any) -> None:
        builder.add_processor(SessionProcessor())
        builder.add_processor(UntitledProcessor())

    return TestClient(create_cli_server(CliServerOptions(configure=configure)).app)


def _events(text: str) -> list[tuple[str, Any]]:
    events = []
    for chunk in text.split("\n\n"):
        lines = [line for line in chunk.strip().split("\n") if line]
        if lines:
            events.append((next(x[7:] for x in lines if x.startswith("event: ")),
                           json.loads(next(x[6:] for x in lines if x.startswith("data: ")))))
    return events


def test_the_session_block_and_its_flag() -> None:
    out = CliCollectingOutput(sessions=True)
    assert out.sessions is True
    out.session("/ws/v1/qcli/demo/exec", {"a": "1"}, title="t")
    out.session("/ws/x")
    assert out.blocks == [
        {"type": "session", "path": "/ws/v1/qcli/demo/exec", "params": {"a": "1"}, "title": "t"},
        {"type": "session", "path": "/ws/x"},
    ]
    assert CliCollectingOutput().sessions is False
    assert CliStreamingOutput(lambda b: None, sessions=True).sessions is True


def test_without_sessions_the_call_raises_the_contracts_text() -> None:
    with pytest.raises(CliSessionUnavailableError) as info:
        CliCollectingOutput().session("/ws/x", title="web")
    assert str(info.value) == (
        "This command opens an interactive session (web). Run it in a web CLI terminal, version 2.12 or newer"
    )
    with pytest.raises(CliSessionUnavailableError) as bare:
        CliCollectingOutput().session("/ws/x")
    assert str(bare.value) == "This command opens an interactive session. Run it in a web CLI terminal, version 2.12 or newer"


def test_the_v1_downgrade() -> None:
    assert downgrade_output({"type": "session", "path": "/ws/x", "title": "web"}) == [
        {"type": "text", "value": "Interactive session: web"}]
    assert downgrade_output({"type": "session", "path": "/ws/x"}) == [{"type": "text", "value": "Interactive session"}]
    v1 = CliCollectingOutput(version=1, sessions=True)
    v1.session("/ws/x", title="web")
    assert v1.blocks == [{"type": "text", "value": "Interactive session: web"}]


def test_capabilities_announce_sessions() -> None:
    assert _client().get(f"{V1}/capabilities").json()["sessions"] is True


def test_execute_with_sessions_returns_the_block_last() -> None:
    body = _client().post(f"{V1}/execute", json={"command": "sess", "outputVersion": 2, "sessions": True}).json()
    assert body["exitCode"] == 0
    assert body["outputs"] == [
        {"type": "text", "value": "connecting"},
        {"type": "session", "path": "/ws/v1/qcli/demo/exec", "params": {"container": "web"}, "title": "web"},
    ]
    v1 = _client().post(f"{V1}/execute", json={"command": "sess", "sessions": True}).json()
    assert v1["outputs"] == [
        {"type": "text", "value": "connecting"}, {"type": "text", "value": "Interactive session: web"}]


@pytest.mark.parametrize("command,text", [
    ("sess", "This command opens an interactive session (web). Run it in a web CLI terminal, version 2.12 or newer"),
    ("sess-bare", "This command opens an interactive session. Run it in a web CLI terminal, version 2.12 or newer"),
])
def test_execute_without_sessions_is_the_error_like_an_unavailable_prompt(command: str, text: str) -> None:
    body = _client().post(f"{V1}/execute", json={"command": command, "outputVersion": 2}).json()
    assert body["exitCode"] == 1
    assert body["outputs"][-1] == {"type": "text", "value": text, "style": "error"}


def test_stream_with_and_without_sessions() -> None:
    client = _client()
    ok = _events(client.post(f"{V1}/execute/stream", json={
        "command": "sess", "outputVersion": 2, "sessions": True}).text)
    assert ok[1] == ("output", {"type": "session", "path": "/ws/v1/qcli/demo/exec",
                                "params": {"container": "web"}, "title": "web"})
    assert ok[-1] == ("done", {"exitCode": 0})
    refused = _events(client.post(f"{V1}/execute/stream", json={"command": "sess", "outputVersion": 2}).text)
    assert refused[-2] == ("output", {
        "type": "text", "value":
        "This command opens an interactive session (web). Run it in a web CLI terminal, version 2.12 or newer",
        "style": "error",
    })
    assert refused[-1] == ("done", {"exitCode": 1})


# -- context.audit -----------------------------------------------------------


class MemoryAuditStore:
    def __init__(self) -> None:
        self.entries: list[AuditEntry] = []

    async def log(self, entry: AuditEntry) -> None:
        self.entries.insert(0, entry)


def _plugin_server(tmp_path: Any, store: Any, captured: list[Any]) -> Any:
    import types

    module = types.ModuleType("acme_demo_plugin")
    module.create_plugin = lambda ctx: captured.append(ctx)  # type: ignore[attr-defined]
    module.plugin = {"id": "demo", "package": "acme-cli-server-plugin-demo"}  # type: ignore[attr-defined]

    def configure(builder: Any) -> None:
        if store is not None:
            builder.set_config_audit_store(store)
        builder.add_plugin(module)

    return create_cli_server(CliServerOptions(data_dir=str(tmp_path / "data"), configure=configure))


def test_context_audit_reaches_the_servers_audit_sink(tmp_path: Any) -> None:
    store, captured = MemoryAuditStore(), []
    result = _plugin_server(tmp_path, store, captured)
    with TestClient(result.app) as client:
        client.get(f"{V1}/version")
        context = captured[0]
        import asyncio

        async def go() -> None:
            await context.audit({"event": "demo.thing.done", "username": "ana", "target": "demo:x", "properties": {"a": 1}})
            await context.audit(AuditEntry(event="demo.other", username="bo"))

        asyncio.run(go())
    assert [e.event for e in store.entries] == ["demo.other", "demo.thing.done"]
    entry = store.entries[1]
    assert (entry.username, entry.target, entry.properties) == ("ana", "demo:x", {"a": 1})
    assert isinstance(entry.timestamp, int) and entry.timestamp > 0


def test_context_audit_is_a_no_op_without_a_log_and_never_raises(tmp_path: Any) -> None:
    captured: list[Any] = []
    result = _plugin_server(tmp_path, None, captured)
    import asyncio

    with TestClient(result.app):
        assert asyncio.run(captured[0].audit({"event": "x.y", "username": "u"})) is None

    class Broken:
        async def log(self, entry: AuditEntry) -> None:
            raise RuntimeError("disk full")

    captured2: list[Any] = []
    result2 = _plugin_server(tmp_path, Broken(), captured2)
    with TestClient(result2.app):
        assert asyncio.run(captured2[0].audit({"event": "x.y", "username": "u"})) is None
