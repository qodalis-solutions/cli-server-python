"""The exec WebSocket (``/ws/v1/qcli/docker/exec``): the shell socket's message protocol over a fake exec stream, both
paths, the parameters, the refusals (the text of the REST error), tickets and ``docker:exec`` on a protected server, and
the audit entry (the Python port of ``docker-exec-socket.test.ts``)."""

from __future__ import annotations

import time
from typing import Any, Iterator, Optional
from urllib.parse import quote

import pytest
from starlette.testclient import WebSocketDisconnect

from qodalis_cli import CliServerOptions, create_cli_server
from qodalis_cli_docker import CliDockerBuilder

from .command_helpers import add_users, protect
from .docker_helpers import DOCKER, start_docker, until

PATH = "/ws/v1/qcli/docker/exec"
SHELL = ["/bin/sh", "-c", "command -v bash >/dev/null 2>&1 && exec bash || exec sh"]


@pytest.fixture()
def start() -> Iterator[Any]:
    started: list[Any] = []

    def make(**options: Any) -> Any:
        h = start_docker(**options)
        started.append(h)
        return h

    yield make
    for h in reversed(started):
        h.close()


def _drain(ws: Any) -> tuple[list[dict[str, Any]], int, str]:
    """Everything the socket says until it closes: the messages and the close code and reason."""
    messages: list[dict[str, Any]] = []
    while True:
        try:
            messages.append(ws.receive_json())
        except WebSocketDisconnect as err:
            return messages, err.code, err.reason or ""


def _refused(h: Any, query: str, path: str = PATH) -> tuple[list[dict[str, Any]], int, str]:
    with h.client.websocket_connect(f"{path}?{query}") as ws:
        return _drain(ws)


def _ticket(h: Any, token: str) -> str:
    res = h.client.post("/api/v1/qcli/sessions/ws-ticket", headers={"Authorization": f"Bearer {token}"})
    assert res.status_code == 201, res.text
    return res.json()["ticket"]


def test_speaks_the_shell_protocol_ready_stdout_stdin_echoed_exit_and_closes_with_1000(start: Any) -> None:
    h = start()
    with h.client.websocket_connect(f"{PATH}?container=web") as ws:
        assert ws.receive_json() == {"type": "ready", "shell": "sh", "os": "linux"}
        assert ws.receive_json() == {"type": "stdout", "data": "welcome to the fake shell\r\n$ "}
        ws.send_json({"type": "stdin", "data": "ls\r"})
        assert ws.receive_json()["data"] == "echo: ls\r"
        ws.send_json({"type": "stdin", "data": "exit\r"})
        messages, code, reason = _drain(ws)
    assert (code, reason) == (1000, "exit")
    assert messages[-2] == {"type": "stdout", "data": "bye\r\n"}
    assert messages[-1] == {"type": "exit", "code": 0}
    # the exec: a TTY with stdin, the default shell command
    body = h.engine.calls("POST", "/containers/")[0]["body"]
    expected = {"AttachStdin": True, "AttachStdout": True, "AttachStderr": True, "Tty": True, "Cmd": SHELL, "Env": ["TERM=xterm-256color"]}
    assert {k: body[k] for k in expected} == expected
    assert "User" not in body
    assert h.engine.stdin == ["ls\r", "exit\r"]


def test_serves_the_unversioned_path_too_cmd_user_cols_rows_and_resize_messages(start: Any) -> None:
    h = start()
    query = "container=web&cmd=" + quote("bash -l") + "&user=app&cols=100&rows=30"
    with h.client.websocket_connect(f"/ws/qcli/docker/exec?{query}") as ws:
        ready = ws.receive_json()
        assert ready["type"] == "ready" and ready["shell"] == "bash"
        ws.receive_json()
        body = h.engine.calls("POST", "/containers/")[0]["body"]
        assert body["Cmd"] == ["bash", "-l"] and body["User"] == "app"
        until(lambda: len(h.engine.resizes) == 1)
        assert (h.engine.resizes[0]["w"], h.engine.resizes[0]["h"]) == ("100", "30")
        ws.send_json({"type": "resize", "cols": 120, "rows": 40})
        until(lambda: len(h.engine.resizes) == 2)
        assert (h.engine.resizes[1]["w"], h.engine.resizes[1]["h"]) == ("120", "40")


def test_closing_the_socket_ends_the_exec_stream(start: Any) -> None:
    h = start()
    with h.client.websocket_connect(f"{PATH}?container=web") as ws:
        ws.receive_json()
        ws.receive_json()
    until(lambda: h.engine.exec_sockets_closed == 1)
    time.sleep(0.05)  # the engine side is gone: nothing more is echoed and no error is raised
    assert h.engine.stdin == []


def test_a_refusal_is_one_error_message_with_the_rest_error_text_then_a_normal_close(start: Any) -> None:
    h = start(settings={"hide": ["internal-*"], "protect": ["postgres*"]})

    def text(query: str) -> str:
        messages, code, reason = _refused(h, query)
        assert (code, reason) == (1000, "error")
        assert len(messages) == 1 and messages[0]["type"] == "error"
        return messages[0]["message"]

    assert text("") == "container is required"
    assert text("container=nope") == "no such container: nope"
    assert text("container=internal-agent") == "no such container: internal-agent"
    assert text("container=web&host=nope") == "unknown Docker host: nope"
    assert text("container=postgres-prod") == "container postgres-prod is protected"
    assert "is not running" in text("container=worker")
    assert "paused" in text("container=cache")
    assert text("container=aa11bb") == "more than one container matches aa11bb"
    h.settings.hosts = {"dead": {"endpoint": "tcp://127.0.0.1:1"}}
    assert text("container=web&host=dead") == "cannot reach Docker at dead: connection refused"
    h.settings.read_only = True
    assert text("container=web") == "the Docker plugin is read-only"
    # refusals by protection and read-only mode are recorded, the others (not found, not running, unreachable) are not
    assert [[a["event"], a["properties"]["error"]] for a in h.audit] == [
        ["docker.exec.session", "container postgres-prod is protected"],
        ["docker.exec.session", "the Docker plugin is read-only"],
    ]


def test_a_foreign_origin_is_refused_before_the_session_like_the_shell_socket(start: Any) -> None:
    h = start()
    guarded = create_cli_server(CliServerOptions(allowed_origins=["https://console.example"]))
    plugin = CliDockerBuilder().set_settings(lambda: h.settings).set_console_dir(False).build()
    guarded.mount_plugin(plugin)
    from fastapi.testclient import TestClient

    with TestClient(guarded.app) as client, client.websocket_connect(f"{PATH}?container=web", headers={"Origin": "https://evil.example"}) as ws:
        messages, code, reason = _drain(ws)
    assert (messages, code, reason) == ([], 4403, "origin not allowed")


def test_a_protected_server_no_ticket_no_docker_exec_a_session_with_it_and_the_audit_entry_names_the_user(start: Any) -> None:
    h = start(protect=protect)
    tokens = add_users(h.client, {"reader": ["commands:execute", "docker:read", "docker:manage", "docker:admin"], "exec": ["commands:execute", "docker:exec"]})
    assert _refused(h, "container=web") == ([], 4401, "unauthorized")
    assert _refused(h, "container=web&ticket=bogus") == ([], 4401, "unauthorized")
    assert _refused(h, f"container=web&ticket={_ticket(h, tokens['reader'])}") == ([], 4403, "forbidden")
    with h.client.websocket_connect(f"{PATH}?container=web&ticket={_ticket(h, tokens['exec'])}") as ws:
        ws.receive_json()
        ws.receive_json()
        ws.send_json({"type": "stdin", "data": "exit\r"})
        _drain(ws)
    assert len(h.audit) == 1
    entry = h.audit[0]
    assert (entry["event"], entry["username"], entry["actor"], entry["target"]) == ("docker.exec.session", "exec", "exec", "docker:local/container/web")
    assert entry["properties"] == {"host": "local", "container": "web", "command": SHELL}


def test_the_exit_message_carries_the_execs_real_exit_code(start: Any) -> None:
    h = start(engine={"exec_running_polls": 2})
    with h.client.websocket_connect(f"{PATH}?container=web&cmd=" + quote("sh -c 'exit 3'")) as ws:
        ws.receive_json()
        ws.receive_json()
        ws.send_json({"type": "stdin", "data": "exit\r"})
        messages, code, reason = _drain(ws)
    assert (code, reason) == (1000, "exit")
    assert messages[-1] == {"type": "exit", "code": 3}


def test_a_client_that_leaves_while_the_session_starts_does_not_leave_the_exec_attached(start: Any) -> None:
    h = start(engine={"exec_start_delay": 0.3})
    messages: list[Any] = []
    with h.client.websocket_connect(f"{PATH}?container=web"):
        until(lambda: any(r["path"].endswith("/start") for r in h.engine.calls("POST", "/exec/")))  # the exec is being started (slowly)
    until(lambda: h.engine.exec_sockets_closed == 1)
    assert not any(m.get("type") == "ready" for m in messages)


def test_runs_exactly_the_words_of_the_session_blocks_cmd(start: Any) -> None:
    h = start()
    with h.client.websocket_connect(f"{PATH}?container=web&cmd=" + quote('sh "-c" "echo a; exit 3"')) as ws:
        ready = ws.receive_json()
        assert ready["type"] == "ready" and ready["shell"] == "sh"
        ws.receive_json()
        assert h.engine.calls("POST", "/containers/")[0]["body"]["Cmd"] == ["sh", "-c", "echo a; exit 3"]


def test_the_sign_in_rule_an_unprotected_server_without_allow_unprotected_closes_with_4401(start: Any) -> None:
    h = start(settings={"allow_unprotected": False})
    assert _refused(h, "container=web") == ([], 4401, "login required")
    assert h.engine.requests == []


def test_a_ticket_without_docker_exec_is_refused_on_the_unversioned_path_too(start: Any) -> None:
    h = start(settings={"allow_unprotected": False}, protect=protect)
    tokens = add_users(h.client, {"reader": ["commands:execute", "docker:read"], "exec": ["commands:execute", "docker:exec"]})
    path = "/ws/qcli/docker/exec"
    assert _refused(h, f"container=web&ticket={_ticket(h, tokens['reader'])}", path) == ([], 4403, "forbidden")
    assert _refused(h, "container=web", path) == ([], 4401, "unauthorized")
    ws = h.client.websocket_connect(f"{path}?container=web&ticket={_ticket(h, tokens['exec'])}")
    ws.__enter__()
    try:
        assert ws.receive_json()["type"] == "ready"
    finally:
        h.leave(ws)


def test_the_socket_works_for_a_plugin_mounted_late(start: Any) -> None:
    h = start(no_mount=True)
    h.cli.mount_plugin(h.plugin)  # mounted by the same code path as a plugin from the store
    with h.client.websocket_connect(f"{PATH}?container=toolbox") as ws:
        assert ws.receive_json()["type"] == "ready"
        ws.receive_json()
    assert DOCKER  # the REST routes came with it
    assert h.client.get(f"{DOCKER}/containers").status_code == 200


# -- an open session ends when the user loses docker:exec or the session ends (4401) -------------------------------------


def _open_exec(h: Any, tokens: dict[str, str], who: str) -> Any:
    ws = h.client.websocket_connect(f"{PATH}?container=web&ticket={_ticket(h, tokens[who])}")
    ws.__enter__()
    assert ws.receive_json()["type"] == "ready"
    ws.receive_json()
    return ws


def test_an_open_session_ends_with_4401_permission_removed_when_the_user_loses_docker_exec(start: Any) -> None:
    h = start(protect=protect, testing={"exec_check_interval_seconds": 0.1})
    tokens = add_users(h.client, {"exec": ["commands:execute", "docker:exec"]})
    root = {"Authorization": f"Bearer {tokens['root']}"}
    ws = _open_exec(h, tokens, "exec")
    try:
        res = h.client.put("/api/v1/qcli/groups/execs", headers=root, json={"permissions": ["commands:execute"]})
        assert res.status_code == 200, res.text
        messages, code, reason = _drain(ws)
    finally:
        h.leave(ws)
    assert (code, reason) == (4401, "permission removed")
    assert not any(m.get("type") == "exit" for m in messages)
    until(lambda: h.engine.exec_sockets_closed == 1)  # the exec stream is gone


def test_an_open_session_ends_with_4401_session_ended_after_the_logout(start: Any) -> None:
    h = start(protect=protect, testing={"exec_check_interval_seconds": 0.1})
    tokens = add_users(h.client, {"exec": ["commands:execute", "docker:exec"]})
    ws = _open_exec(h, tokens, "exec")
    try:
        res = h.client.delete("/api/v1/qcli/sessions/current", headers={"Authorization": f"Bearer {tokens['exec']}"})
        assert res.status_code in (200, 204), res.text
        _, code, reason = _drain(ws)
    finally:
        h.leave(ws)
    assert (code, reason) == (4401, "session ended")
    until(lambda: h.engine.exec_sockets_closed == 1)


def test_the_periodic_check_alone_ends_the_session_too(start: Any) -> None:
    h = start(protect=protect, testing={"exec_check_interval_seconds": 0.1})
    tokens = add_users(h.client, {"exec": ["commands:execute", "docker:exec"]})
    ws = _open_exec(h, tokens, "exec")
    try:
        # no change event reaches the socket: the user's stored permissions are changed behind the plugin's back
        h.cli.builder.plugin_services.get("users").auth_service._change_listeners.clear()
        root = {"Authorization": f"Bearer {tokens['root']}"}
        assert h.client.put("/api/v1/qcli/groups/execs", headers=root, json={"permissions": ["commands:execute"]}).status_code == 200
        _, code, reason = _drain(ws)
    finally:
        h.leave(ws)
    assert (code, reason) == (4401, "permission removed")


def test_a_user_who_keeps_docker_exec_keeps_the_session(start: Any) -> None:
    h = start(protect=protect, testing={"exec_check_interval_seconds": 0.05})
    tokens = add_users(h.client, {"exec": ["commands:execute", "docker:exec"]})
    ws = _open_exec(h, tokens, "exec")
    try:
        time.sleep(0.4)  # several checks pass
        ws.send_json({"type": "stdin", "data": "ls\r"})
        assert ws.receive_json()["data"] == "echo: ls\r"
    finally:
        h.leave(ws)


# -- the fake Engine API and the plugin's client keep the exec start request's body out of the hijacked stream -------------


def test_the_fake_engine_reads_a_delayed_and_split_start_body_before_the_stream_begins(start: Any) -> None:
    """The body of ``POST /exec/<id>/start`` may arrive after the headers (it does on Linux): it is the request, never the
    stdin of the hijacked stream."""
    import json
    import socket

    h = start()
    port = int(h.engine.endpoint.rsplit(":", 1)[1])
    with socket.create_connection(("127.0.0.1", port), timeout=5) as raw:
        payload = json.dumps({"Cmd": ["sh"], "Tty": True, "AttachStdin": True, "AttachStdout": True}).encode()
        raw.sendall(b"POST /containers/web/exec HTTP/1.1\r\nHost: x\r\nContent-Type: application/json\r\nContent-Length: %d\r\nConnection: close\r\n\r\n" % len(payload) + payload)
        answer = b""
        while chunk := raw.recv(65536):
            answer += chunk
    exec_id = json.loads(answer.split(b"\r\n\r\n", 1)[1])["Id"]
    body = json.dumps({"Detach": False, "Tty": True}).encode()
    with socket.create_connection(("127.0.0.1", port), timeout=5) as raw:
        raw.sendall(b"POST /exec/%s/start HTTP/1.1\r\nHost: x\r\nContent-Type: application/json\r\nConnection: Upgrade\r\nUpgrade: tcp\r\nContent-Length: %d\r\n\r\n" % (exec_id.encode(), len(body)))
        time.sleep(0.15)  # the body is in a later segment than the headers
        raw.sendall(body[:5])
        time.sleep(0.15)
        raw.sendall(body[5:])
        head = b""
        while b"\r\n\r\n" not in head:
            head += raw.recv(1)
        assert head.startswith(b"HTTP/1.1 101")
        greeting = raw.recv(65536)
        assert greeting
        raw.sendall(b"ls\r")
        until(lambda: h.engine.stdin == ["ls\r"])  # exactly the input, no JSON
