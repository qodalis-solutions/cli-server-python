"""Second review of the Docker plugin: an exec session on a server whose users plugin cannot supervise it is refused, a
personalizer that raises never sends the raw event, operations are trimmed without losing running ones, one change per
stack at a time (also two at once), no admin by default, a bounded engine client (chunks, buffered answers, a redirect,
a broken chunk size, one SSL context), TLS paths out of the compose text, compose files only in real folders directly
under a root, and the cap of the socket's ``user``."""

from __future__ import annotations

import asyncio
import os
import shutil
import ssl
import stat
import tempfile
from datetime import datetime, timezone
from typing import Any, Iterator

import pytest

from qodalis_cli_docker import DockerCaller
from qodalis_cli_docker import engine as engine_module
from qodalis_cli_docker.engine import DockerError, DockerHostConfig, EngineClient
from qodalis_cli_server_abstractions.events import CliEvent, CliEventAudience

from .command_helpers import add_users, protect
from .docker_helpers import DOCKER, start_docker, until

EXEC = "/ws/v1/qcli/docker/exec"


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


@pytest.fixture()
def tmp() -> Iterator[Any]:
    folders: list[str] = []

    def make() -> str:
        d = os.path.realpath(tempfile.mkdtemp(prefix="qd-r2-"))
        folders.append(d)
        return d

    yield make
    for d in folders:
        shutil.rmtree(d, ignore_errors=True)


# -- 1: an exec session that cannot be supervised is refused ---------------------------------------------------------------


def test_exec_on_a_protected_server_whose_users_plugin_cannot_supervise_it_is_refused_with_one_error_and_a_normal_close(start: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    from qodalis_cli_users.cli_users_builder import CliUsersPlugin

    monkeypatch.setattr(CliUsersPlugin, "socket_access_state", None)  # an older users plugin has no such method
    h = start(protect=protect)
    tokens = add_users(h.client, {"exec": ["commands:execute", "docker:exec"]})
    res = h.client.post("/api/v1/qcli/sessions/ws-ticket", headers={"Authorization": f"Bearer {tokens['exec']}"})
    ticket = res.json()["ticket"]
    with h.client.websocket_connect(f"{EXEC}?container=web&ticket={ticket}") as ws:
        assert ws.receive_json() == {"type": "error", "message": "the exec session cannot be supervised on this server (update the users plugin)"}
        from starlette.testclient import WebSocketDisconnect

        with pytest.raises(WebSocketDisconnect) as closed:
            ws.receive_json()
    assert (closed.value.code, closed.value.reason) == (1000, "error")
    assert h.engine.calls("POST", "/containers/") == []  # nothing was created


def test_a_server_without_sign_in_keeps_working_without_a_monitor(start: Any) -> None:
    h = start()
    with h.client.websocket_connect(f"{EXEC}?container=web") as ws:
        assert ws.receive_json()["type"] == "ready"


def test_the_sockets_user_is_capped_at_256_characters_like_rest(start: Any) -> None:
    h = start()
    with h.client.websocket_connect(f"{EXEC}?container=web&user=" + "a" * 257) as ws:
        assert ws.receive_json() == {"type": "error", "message": "user must be a string"}
    assert h.engine.calls("POST", "/containers/") == []


def test_many_stdin_frames_in_a_row_all_reach_the_exec_in_order(start: Any) -> None:
    h = start()
    with h.client.websocket_connect(f"{EXEC}?container=web") as ws:
        ws.receive_json()
        ws.receive_json()
        for i in range(600):
            ws.send_json({"type": "stdin", "data": f"{i}\r"})
        expected = "".join(f"{i}\r" for i in range(600))
        until(lambda: "".join(h.engine.stdin) == expected)  # the engine may get several frames in one read
    assert "".join(h.engine.stdin) == expected


# -- 2: a personalizer that raises never sends the raw event ----------------------------------------------------------------


def _manager_with_socket() -> tuple[Any, Any, "asyncio.Queue[str]"]:
    from qodalis_cli.services.cli_event_socket_manager import CliEventSocketManager, _Client

    manager = CliEventSocketManager()
    # a client without a send loop: what the bus writes for it waits in its outbox as (frame, size)
    client = _Client(id="evt-1", websocket=object(), connected_at="", remote_address="test", identity=None, v2=False)  # type: ignore[arg-type]
    manager._clients.add(client)
    return manager, client, _Frames(client.outbox)


class _Frames:
    """The frames of a client's outbox as text."""

    def __init__(self, outbox: "asyncio.Queue") -> None:
        self.outbox = outbox

    def empty(self) -> bool:
        return self.outbox.empty()

    def get_nowait(self) -> str:
        return self.outbox.get_nowait()[0]


def _event() -> CliEvent:
    return CliEvent(type="x:changed", timestamp=datetime.now(timezone.utc).isoformat(), data={"secret": "the log"}, audience=CliEventAudience())


async def test_a_personalizer_that_raises_sends_nothing_to_that_socket() -> None:
    manager, _socket, outbox = _manager_with_socket()

    def boom(message: dict[str, Any], principal: Any) -> dict[str, Any]:
        raise RuntimeError("bug")

    manager.set_personalizer("x:changed", boom)
    await manager.deliver_event(_event())
    assert outbox.empty()


async def test_the_first_personalizer_of_a_type_wins_a_second_owner_is_ignored(caplog: pytest.LogCaptureFixture) -> None:
    manager, _socket, outbox = _manager_with_socket()
    manager.set_personalizer("x:changed", lambda m, p: {**m, "secret": "first"}, "plugin-a")
    manager.set_personalizer("x:changed", lambda m, p: {**m, "secret": "second"}, "plugin-b")
    await manager.deliver_event(_event())
    assert '"secret": "first"' in outbox.get_nowait()
    assert any("already has a personalizer" in r.getMessage() for r in caplog.records)


# -- 5: nobody is admin by default ------------------------------------------------------------------------------------------


def test_a_caller_is_not_admin_unless_it_says_so_and_a_stack_up_log_is_only_for_admins(start: Any) -> None:
    h = start()
    service = h.plugin.service
    assert DockerCaller().admin is False
    op = h.client.post(f"{DOCKER}/admin/stacks/analytics/up", json={})
    assert op.status_code == 202
    op_id = op.json()["operation"]["id"]
    until(lambda: h.client.get(f"{DOCKER}/operations/{op_id}").json()["operation"]["state"] != "running")
    h.settings.allow_unprotected = False
    assert service.operation(op_id)["operation"]["log"] == []  # no caller and no allowUnprotected: no log
    assert service.operation(op_id, "someone")["operation"]["log"] == []
    assert service.operation(op_id, DockerCaller(name="x"))["operation"]["log"] == []
    assert len(service.operation(op_id, DockerCaller(name="x", admin=True))["operation"]["log"]) > 0
    # on a server that allows unprotected callers the identity-less caller sees it
    h.settings.allow_unprotected = True
    assert len(h.client.get(f"{DOCKER}/operations/{op_id}").json()["operation"]["log"]) > 0


# -- 3: trimming operations never drops a running one ------------------------------------------------------------------------


async def test_trimming_the_operations_keeps_the_running_ones(start: Any) -> None:
    h = start()
    service = h.plugin.service
    gate = asyncio.Event()

    async def hold(update: Any) -> None:
        await gate.wait()

    async def quick(update: Any) -> None:
        return None

    first = await service._start_operation("pull", "held", "local", None, hold)
    for i in range(130):
        op = await service._start_operation("pull", f"quick {i}", "local", None, quick)
        await service.wait_operation(op["id"])
    ids = [r.op["id"] for r in service._operations]
    assert first["id"] in ids  # still there, still counted
    assert len([r for r in service._operations if r.op["state"] == "running"]) == 1
    assert len(service._operations) <= 101
    gate.set()
    await service.wait_operation(first["id"])


# -- 4: one change per stack at a time, also two at once --------------------------------------------------------------------


async def test_two_changes_of_one_stack_at_once_one_wins_the_other_is_409(start: Any, tmp: Any) -> None:
    h = start()
    service = h.plugin.service
    content = {"content": "services:\n  web:\n    image: nginx:1.27\n"}
    results = await asyncio.gather(
        service.write_stack_compose(None, "twice", content, DockerCaller(admin=True)),
        service.write_stack_compose(None, "twice", content, DockerCaller(admin=True)),
        return_exceptions=True,
    )
    errors = [r for r in results if isinstance(r, DockerError)]
    assert len(errors) == 1 and (errors[0].status, errors[0].message) == (409, "stack twice is already being updated")
    # an up and a delete of the same stack
    results = await asyncio.gather(
        service.up_stack(None, "twice", {}, DockerCaller(admin=True)),
        service.delete_stack_compose(None, "twice", DockerCaller(admin=True)),
        return_exceptions=True,
    )
    assert [isinstance(r, DockerError) and r.status == 409 for r in results].count(True) == 1
    for r in results:
        if isinstance(r, dict) and "id" in r:
            await service.wait_operation(r["id"])
    # released: the stack can be changed again
    again = await service.write_stack_compose(None, "twice", content, DockerCaller(admin=True))
    assert again["stack"]["name"] == "twice"


# -- 8: a bounded, strict engine client -------------------------------------------------------------------------------------


async def _serve(handler: Any) -> tuple[Any, str]:
    server = await asyncio.start_server(handler, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    return server, f"tcp://127.0.0.1:{port}"


async def _read_request(reader: asyncio.StreamReader) -> None:
    await reader.readuntil(b"\r\n\r\n")


async def test_a_redirect_is_an_error_not_a_success() -> None:
    async def handler(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        await _read_request(reader)
        writer.write(b"HTTP/1.1 301 Moved Permanently\r\nLocation: http://elsewhere/\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
        await writer.drain()
        writer.close()

    server, endpoint = await _serve(handler)
    try:
        client = EngineClient("local", DockerHostConfig(endpoint=endpoint))
        with pytest.raises(DockerError) as err:
            await client.json("GET", "/containers/json")
        assert err.value.status == 301
        with pytest.raises(DockerError):
            await client.stream("GET", "/events")
    finally:
        server.close()
        await server.wait_closed()


async def test_a_chunk_over_the_cap_is_a_502_engine_error() -> None:
    async def handler(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        await _read_request(reader)
        writer.write(b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\nConnection: close\r\n\r\nFFFFFFFF\r\nxx")
        await writer.drain()
        writer.close()

    server, endpoint = await _serve(handler)
    try:
        client = EngineClient("local", DockerHostConfig(endpoint=endpoint))
        with pytest.raises(DockerError) as err:
            await client.request("GET", "/info")
        assert err.value.status == 502
    finally:
        server.close()
        await server.wait_closed()


async def test_a_bad_chunk_size_line_is_an_incomplete_stream() -> None:
    async def handler(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        await _read_request(reader)
        writer.write(b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\nConnection: close\r\n\r\n3\r\nabc\r\nnot-hex\r\n")
        await writer.drain()
        writer.close()

    server, endpoint = await _serve(handler)
    try:
        client = EngineClient("local", DockerHostConfig(endpoint=endpoint))
        stream = await client.stream("GET", "/events")
        got = [chunk async for chunk in stream]
        assert got == [b"abc"] and stream.incomplete is True
        with pytest.raises(DockerError) as err:  # buffered: the same break is the engine being unreachable
            await client.request("GET", "/info")
        assert err.value.status == 502
    finally:
        server.close()
        await server.wait_closed()


async def test_a_buffered_answer_over_the_cap_is_a_502(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(engine_module, "MAX_BUFFERED", 1000)

    async def handler(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        await _read_request(reader)
        body = b"x" * 5000
        writer.write(b"HTTP/1.1 200 OK\r\nContent-Length: 5000\r\nConnection: close\r\n\r\n" + body)
        await writer.drain()
        writer.close()

    server, endpoint = await _serve(handler)
    try:
        client = EngineClient("local", DockerHostConfig(endpoint=endpoint))
        with pytest.raises(DockerError) as err:
            await client.request("GET", "/info")
        assert err.value.status == 502
    finally:
        server.close()
        await server.wait_closed()


def test_one_ssl_context_per_client_until_a_tls_file_changes(monkeypatch: pytest.MonkeyPatch, tmp: Any) -> None:
    built: list[int] = []
    real = ssl.create_default_context

    def counting(*args: Any, **kwargs: Any) -> ssl.SSLContext:
        built.append(1)
        return real(*args, **kwargs)

    monkeypatch.setattr(ssl, "create_default_context", counting)
    client = EngineClient("local", DockerHostConfig(endpoint="https://127.0.0.1:2376", tls_verify=False))
    first = client._ssl_context()
    assert client._ssl_context() is first and len(built) == 1


# -- 9: TLS file paths never show in compose text ---------------------------------------------------------------------------


def _script(folder: str, body: str) -> str:
    path = os.path.join(folder, "fake-docker.sh")
    with open(path, "w") as f:
        f.write("#!/bin/sh\n" + body)
    os.chmod(path, os.stat(path).st_mode | stat.S_IEXEC)
    return path


def test_tls_file_paths_are_replaced_in_the_compose_error_the_write_400_and_the_operation_log(start: Any, tmp: Any) -> None:
    folder = tmp()
    ca = "/secret/path/ca.pem"
    script = _script(folder, f'''
case " $* " in
  *" version "*) echo "5.0.0" ;;
  *" json "*) echo '{{"services":{{}}}}' ;;
  *" config "*) echo "error: open {ca}: no such file" >&2; exit 1 ;;
  *" up "*) echo "tls: {ca} is bad"; exit 1 ;;
esac
''')
    h = start(unix=True, settings={"compose_command": script, "tls_ca": ca})
    stacks = os.path.join(h.compose_root, "tlsy")
    os.mkdir(stacks)
    with open(os.path.join(stacks, "compose.yaml"), "w") as f:
        f.write("services: {}\n")
    put = h.client.put(f"{DOCKER}/admin/stacks/tlsy/compose", json={"content": "services:\n  a:\n    image: b\n"})
    assert put.status_code == 400 and ca not in put.text and "<tls file>" in put.json()["error"]
    op = h.client.post(f"{DOCKER}/admin/stacks/tlsy/up", json={}).json()["operation"]["id"]
    until(lambda: h.client.get(f"{DOCKER}/operations/{op}").json()["operation"]["state"] != "running")
    done = h.client.get(f"{DOCKER}/operations/{op}").json()["operation"]
    assert ca not in str(done) and "tls: <tls file> is bad" in done["log"]


def test_tls_file_paths_are_replaced_in_the_get_compose_error(start: Any, tmp: Any) -> None:
    folder = tmp()
    ca = "/secret/path/ca.pem"
    script = _script(folder, f'echo "cannot read {ca}" >&2\nexit 1\n')
    h = start(unix=True, settings={"compose_command": script, "tls_ca": ca})
    res = h.client.get(f"{DOCKER}/compose")
    assert res.json()["available"] is False and ca not in res.text and "<tls file>" in res.json()["error"]


# -- 10: a compose file is only used in a real folder directly under a root --------------------------------------------------


def test_the_up_file_parameter_needs_a_real_folder_directly_under_a_root(start: Any, tmp: Any) -> None:
    h = start()
    other = tmp()
    os.makedirs(os.path.join(other, "real"))
    with open(os.path.join(other, "real", "c.yml"), "w") as f:
        f.write("services: {}\n")
    deep = os.path.join(h.compose_root, "grp", "deeper")
    os.makedirs(deep)
    with open(os.path.join(deep, "c.yml"), "w") as f:
        f.write("services: {}\n")
    with open(os.path.join(h.compose_root, "top.yml"), "w") as f:
        f.write("services: {}\n")
    os.symlink(os.path.join(other, "real"), os.path.join(h.compose_root, "linked"))
    text = {"error": "file must be a compose file under composeRoots"}
    for file in (os.path.join(deep, "c.yml"), os.path.join(h.compose_root, "top.yml"), os.path.join(h.compose_root, "linked", "c.yml")):
        res = h.client.post(f"{DOCKER}/admin/stacks/nofile/up", json={"file": file})
        assert (res.status_code, res.json()) == (400, text), file
    os.makedirs(os.path.join(h.compose_root, "okdir"))
    good = os.path.join(h.compose_root, "okdir", "c.yml")
    with open(good, "w") as f:
        f.write("services: {}\n")
    res = h.client.post(f"{DOCKER}/admin/stacks/nofile/up", json={"file": good})
    assert res.status_code == 202
    until(lambda: h.client.get(f"{DOCKER}/operations/{res.json()['operation']['id']}").json()["operation"]["state"] != "running")
