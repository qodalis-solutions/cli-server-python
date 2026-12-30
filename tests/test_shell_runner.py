"""One shell command without a terminal (``QdShellRunner``) and the ``shell_*`` tools over it.  Ported from the Node ``shell-runner.test.ts``.

Every test that starts a process checks that nothing it started is left behind: a command is found by a marker in its command line (``sleep 5.01``)."""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import time
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from qodalis_server import QdServerOptions, QdShellOptions, create_qd_server
from qodalis_server.mcp.shell_tools import ShellMcpToolProvider
from qodalis_server.services.qd_shell_runner import QdShellRunError, QdShellRunner, ShellRunRequest
from qodalis_server.services.qd_shell_session_manager import QdShellSessionManager
from qodalis_server.shell_security import ShellRejected
from qodalis_server.tools import QD_TOOLS_SERVICE
from qodalis_server_abstractions import QdCaller, QdToolOrigin, qd_tool_origin
from qodalis_server_abstractions.audit import AuditEntry

pytestmark = pytest.mark.skipif(os.name != "posix", reason="a POSIX shell is needed")


def caller(user_id: str, permissions: list[str] | None = None) -> QdCaller:
    return QdCaller(user_id=user_id, user_name=user_id, permissions=["shell:execute"] if permissions is None else permissions)


ANN = caller("ann")


class Setup:
    def __init__(self, shell: QdShellOptions, users: bool, enabled: bool) -> None:
        self.manager = QdShellSessionManager(shell, enabled=enabled)
        if users:  # a stand-in for the users plugin: the permission list of the caller decides
            self.manager.set_access_provider(SimpleNamespace())  # type: ignore[arg-type]
        self.audits: list[AuditEntry] = []

        async def sink(entry: AuditEntry) -> None:
            self.audits.append(entry)

        self.runner = QdShellRunner(self.manager, lambda: sink)


def setup(shell: QdShellOptions | None = None, *, users: bool = False, enabled: bool = True) -> Setup:
    return Setup(shell if shell is not None else QdShellOptions(allow_anonymous=True), users, enabled)


def processes_with(marker: str) -> list[str]:
    """The command lines of every process on the machine that contain ``marker``."""
    out = subprocess.run(["ps", "-eo", "command"], capture_output=True, text=True).stdout
    return [line for line in out.splitlines() if marker in line and "ps -eo" not in line]


async def gone(marker: str, wait: float = 3.0) -> bool:
    deadline = time.monotonic() + wait
    while time.monotonic() < deadline:
        if not processes_with(marker):
            return True
        await asyncio.sleep(0.05)
    return not processes_with(marker)


def req(command: str, **kw: Any) -> ShellRunRequest:
    return ShellRunRequest(command=command, **kw)


# --------------------------------------------------------------------- run


async def test_runs_a_command_and_returns_its_exit_code_and_output() -> None:
    s = setup()
    ok = await s.runner.run(req("echo hi"), ANN)
    assert (ok.exit_code, ok.truncated, ok.timed_out) == (0, False, False)
    assert ok.output.strip() == "hi"
    failed = await s.runner.run(req("echo oops >&2; exit 3"), ANN)
    assert failed.exit_code == 3
    assert failed.output.strip() == "oops"


async def test_keeps_the_first_and_the_last_128_kib_of_a_1_mib_output() -> None:
    s = setup()
    res = await s.runner.run(req("""awk 'BEGIN{for(i=0;i<100000;i++) printf "line %07d\\n", i}'"""), ANN)
    assert res.truncated is True
    size = len(res.output.encode("utf-8"))
    assert 250 * 1024 < size <= 256 * 1024
    assert "line 0000000" in res.output and "line 0099999" in res.output
    assert "line 0050000" not in res.output


async def test_kills_the_whole_process_tree_on_timeout() -> None:
    s = setup()
    res = await s.runner.run(req("sleep 5.01; echo done", timeout=0.15), ANN)
    assert res.timed_out is True
    assert "done" not in res.output
    assert await gone("sleep 5.01")


async def test_kills_it_when_the_signal_aborts() -> None:
    s = setup()
    signal = asyncio.Event()
    pending = asyncio.ensure_future(s.runner.run(req("sleep 5.02; echo done"), ANN, signal))
    await asyncio.sleep(0.15)
    signal.set()
    res = await pending
    assert res.timed_out is False
    assert res.exit_code != 0
    assert await gone("sleep 5.02")


async def test_does_not_start_a_command_whose_signal_is_already_aborted() -> None:
    s = setup()
    signal = asyncio.Event()
    signal.set()
    res = await s.runner.run(req("echo ran > /dev/null; sleep 5.03"), ANN, signal)
    assert res.exit_code is None
    assert processes_with("sleep 5.03") == []


async def test_a_cancelled_run_leaves_no_process_behind() -> None:
    s = setup()
    task = asyncio.ensure_future(s.runner.run(req("sleep 5.15; echo done"), ANN))
    await asyncio.sleep(0.3)
    assert processes_with("sleep 5.15")
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert await gone("sleep 5.15")


async def test_returns_a_string_that_survives_json_for_binary_output() -> None:
    s = setup()
    res = await s.runner.run(req("printf 'a\\000b\\377c\\033[31m\\n'"), ANN)
    assert json.loads(json.dumps(res.output)) == res.output
    assert "\x00" not in res.output and "\x1b" not in res.output
    assert "a" in res.output and "c" in res.output


async def test_never_leaves_a_stray_process_of_a_finished_command() -> None:
    s = setup()
    res = await s.runner.run(req("sleep 5.04 & echo started"), ANN)
    assert res.output.strip() == "started"
    assert await gone("sleep 5.04")


async def test_uses_the_working_directory_it_is_given_and_refuses_one_that_does_not_exist() -> None:
    s = setup(QdShellOptions(allow_anonymous=True, cwd="/tmp"))
    home = await s.runner.run(req("pwd -P"), ANN)
    assert home.output.strip() == os.path.realpath("/tmp")
    given = await s.runner.run(req("pwd -P", cwd="/usr"), ANN)
    assert given.output.strip() == "/usr"
    for bad in ("/definitely/not/here", "/etc/passwd"):
        with pytest.raises(QdShellRunError) as refused:
            await s.runner.run(req("pwd", cwd=bad), ANN)
        assert refused.value.code == "invalid_cwd"


async def test_passes_the_minimal_environment_of_the_shell_options_nothing_else(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("QD_TEST_LEAK", "leak")
    s = setup(QdShellOptions(allow_anonymous=True, shell="/bin/sh", env_set={"QD_TEST_SET": "yes"}))
    res = await s.runner.run(req("env"), ANN)
    keys = [line.split("=")[0] for line in res.output.splitlines() if line]
    assert "QD_TEST_LEAK" not in keys
    assert "QD_TEST_SET=yes" in res.output
    expected = set(s.manager.build_env("/bin/sh", 80, 24, shell_id="x"))
    # what the shell adds itself (bash/sh)
    allowed = expected | {"PWD", "OLDPWD", "SHLVL", "_", "LC_CTYPE", "LANG", "BASH_EXECUTION_STRING"}
    assert [k for k in keys if k not in allowed] == []


async def test_refuses_a_caller_without_shell_execute_in_users_mode_with_permission_denied() -> None:
    s = setup(QdShellOptions(), users=True)
    with pytest.raises(QdShellRunError) as refused:
        await s.runner.run(req("echo hi"), caller("bob", ["commands:execute"]))
    assert refused.value.code == "permission_denied"
    assert (await s.runner.run(req("echo hi"), caller("carl", ["shell:execute"]))).output.strip() == "hi"


def test_exists_only_in_users_and_anonymous_mode() -> None:
    assert setup(QdShellOptions(allow_anonymous=True)).runner.available() is True
    assert setup(QdShellOptions(), users=True).runner.available() is True
    assert setup(QdShellOptions(token="secret")).runner.available() is False
    assert setup(QdShellOptions(authorize=lambda ws: True)).runner.available() is False
    assert setup(QdShellOptions()).runner.available() is False
    assert setup(QdShellOptions(allow_anonymous=True), enabled=False).runner.available() is False
    # a users-mode shell that also needs a token or a host check decides from a request: the runner has none
    assert setup(QdShellOptions(token="secret"), users=True).runner.available() is False
    assert setup(QdShellOptions(authorize=lambda ws: True), users=True).runner.available() is False


async def test_refuses_to_run_where_it_is_not_available() -> None:
    s = setup(QdShellOptions(token="secret"))
    with pytest.raises(QdShellRunError) as refused:
        await s.runner.run(req("echo hi"), ANN)
    assert refused.value.code == "unavailable"


async def test_counts_a_running_command_against_max_sessions_per_user() -> None:
    s = setup(QdShellOptions(allow_anonymous=True, max_sessions_per_user=1), users=True)
    started = await s.runner.start(req("sleep 5.05"), ANN)
    for attempt in (s.runner.run(req("echo hi"), ANN), s.runner.start(req("echo hi"), ANN)):
        with pytest.raises(QdShellRunError) as refused:
            await attempt
        assert refused.value.code == "too_many_sessions"
    # another person has their own budget
    assert (await s.runner.run(req("echo hi"), caller("bob"))).output.strip() == "hi"
    await s.runner.stop(started["id"], ANN)
    assert (await s.runner.run(req("echo hi"), ANN)).output.strip() == "hi"
    assert await gone("sleep 5.05")


async def test_counts_against_max_sessions_in_total() -> None:
    s = setup(QdShellOptions(allow_anonymous=True, max_sessions=1), users=True)
    started = await s.runner.start(req("sleep 5.06"), ANN)
    with pytest.raises(QdShellRunError) as refused:
        await s.runner.run(req("echo hi"), caller("bob"))
    assert refused.value.code == "too_many_sessions"
    await s.runner.stop(started["id"], ANN)


async def test_writes_one_shell_run_audit_entry_per_command_who_command_cwd_exit_code_duration() -> None:
    s = setup(QdShellOptions(allow_anonymous=True, cwd="/tmp"))
    await s.runner.run(req("exit 4"), ANN)
    assert len(s.audits) == 1
    entry = s.audits[0]
    assert (entry.event, entry.username, entry.user_id) == ("shell.run", "ann", "ann")
    assert entry.metadata is not None
    assert (entry.metadata["command"], entry.metadata["exitCode"], entry.metadata["timedOut"], entry.metadata["background"]) == ("exit 4", 4, False, False)
    assert "tmp" in str(entry.metadata["cwd"])
    assert isinstance(entry.metadata["durationMs"], int)


# ------------------------------------------------------ background commands


async def test_start_read_from_an_offset_until_it_ends_then_read_again() -> None:
    s = setup()
    started = await s.runner.start(req("echo one; sleep 0.4; echo two"), ANN)
    seen, offset = "", 0
    state = s.runner.read(started["id"], ANN, offset)
    deadline = time.monotonic() + 5
    while state["running"] and time.monotonic() < deadline:
        seen += state["output"]
        offset = state["next"]
        await asyncio.sleep(0.05)
        state = s.runner.read(started["id"], ANN, offset)
    seen += state["output"]
    assert state["running"] is False and state["exit_code"] == 0
    assert " ".join(seen.split()) == "one two"
    # finished commands stay readable for a while, from any offset
    assert " ".join(s.runner.read(started["id"], ANN, 0)["output"].split()) == "one two"
    assert s.runner.read(started["id"], ANN, state["next"])["output"] == ""
    assert [a.metadata["background"] for a in s.audits if a.event == "shell.run"] == [True]


async def test_stop_kills_the_tree() -> None:
    s = setup()
    started = await s.runner.start(req("sleep 5.07; echo x"), ANN)
    assert s.runner.read(started["id"], ANN)["running"] is True
    await s.runner.stop(started["id"], ANN)
    assert s.runner.read(started["id"], ANN)["running"] is False
    assert await gone("sleep 5.07")


async def test_stop_started_by_kills_the_background_commands_started_under_one_origin_and_leaves_the_others() -> None:
    s = setup(QdShellOptions(allow_anonymous=True, max_sessions_per_user=10))

    async def start_as(conversation: str | None, command: str) -> str:
        if conversation is None:
            return (await s.runner.start(req(command), ANN))["id"]
        with qd_tool_origin(QdToolOrigin("ai", conversation)):
            return (await s.runner.start(req(command), ANN))["id"]

    a1 = await start_as("conv-1", "sleep 5.31")
    a2 = await start_as("conv-1", "sleep 5.32")
    other = await start_as("conv-2", "sleep 5.33")
    plain = await start_as(None, "sleep 5.34")
    assert await s.runner.stop_started_by(QdToolOrigin("ai", "conv-1")) == 2
    assert [s.runner.read(j, ANN)["running"] for j in (a1, a2)] == [False, False]
    assert [s.runner.read(j, ANN)["running"] for j in (other, plain)] == [True, True]
    assert await s.runner.stop_started_by(QdToolOrigin("ai", "conv-1")) == 0
    await s.runner.stop(other, ANN)
    await s.runner.stop(plain, ANN)
    assert await gone("sleep 5.3")


async def test_refuses_to_read_or_stop_the_command_of_another_person_as_it_does_an_unknown_id() -> None:
    s = setup(QdShellOptions(allow_anonymous=True), users=True)
    started = await s.runner.start(req("sleep 5.08"), ANN)
    bob = caller("bob")
    with pytest.raises(QdShellRunError) as read:
        s.runner.read(started["id"], bob)
    assert read.value.code == "not_found"
    with pytest.raises(QdShellRunError) as stop:
        await s.runner.stop(started["id"], bob)
    assert stop.value.code == "not_found"
    with pytest.raises(QdShellRunError) as unknown:
        s.runner.read("sh-nope", ANN)
    assert unknown.value.code == "not_found"
    assert s.runner.read(started["id"], ANN)["running"] is True
    await s.runner.stop(started["id"], ANN)


async def test_is_killed_when_the_session_manager_shuts_down() -> None:
    s = setup()
    await s.runner.start(req("sleep 5.09"), ANN)
    pending = asyncio.ensure_future(s.runner.run(req("sleep 5.10"), ANN))
    await asyncio.sleep(0.3)
    assert processes_with("sleep 5.09")
    await s.manager.close_all()
    assert (await pending).exit_code != 0
    assert await gone("sleep 5.09")
    assert await gone("sleep 5.10")


async def test_ends_a_background_command_at_max_duration() -> None:
    s = setup(QdShellOptions(allow_anonymous=True, max_duration=0.3))
    started = await s.runner.start(req("sleep 5.11"), ANN)
    await asyncio.sleep(1.2)
    assert s.runner.read(started["id"], ANN)["running"] is False
    assert await gone("sleep 5.11")


async def test_does_not_keep_an_unbounded_number_of_finished_commands() -> None:
    s = setup(QdShellOptions(allow_anonymous=True, max_sessions=1000, max_sessions_per_user=1000))
    ids: list[str] = []
    for i in range(60):
        started = await s.runner.start(req(f"echo {i}"), ANN)
        ids.append(started["id"])
        while s.runner.read(started["id"], ANN)["running"]:
            await asyncio.sleep(0.005)
    assert s.runner.finished_count() <= 50
    with pytest.raises(QdShellRunError) as old:
        s.runner.read(ids[0], ANN)
    assert old.value.code == "not_found"
    assert s.runner.read(ids[59], ANN)["output"].strip() == "59"


# --------------------------------------------------------------- the tools


def tools_of(s: Setup) -> dict[str, Any]:
    return {t.name: t for t in ShellMcpToolProvider(s.runner).get_tools()}


def test_the_provider_is_named_shell_and_has_no_tools_where_the_runner_is_not_available() -> None:
    assert ShellMcpToolProvider(setup().runner).name == "shell"
    for shell in (QdShellOptions(token="t"), QdShellOptions(authorize=lambda ws: True), QdShellOptions()):
        assert tools_of(setup(shell)) == {}
    assert tools_of(setup(enabled=False)) == {}


def test_declares_the_four_tools_with_the_permission_and_the_hints() -> None:
    tools = tools_of(setup())
    assert list(tools) == ["shell_run", "shell_start", "shell_read", "shell_stop"]
    assert all(t.required_permissions == ["shell:execute"] for t in tools.values())
    assert tools["shell_read"].annotations == {"readOnlyHint": True}
    for name in ("shell_run", "shell_start", "shell_stop"):
        assert tools[name].annotations == {"destructiveHint": True}
    assert list(tools["shell_run"].input_schema["properties"]) == ["command", "cwd", "timeoutSeconds"]


async def test_run_start_read_and_stop_through_the_tool_calls_an_error_is_an_error_result() -> None:
    from qodalis_server.mcp import McpCallContext

    tools = tools_of(setup())
    ctx = McpCallContext(signal=asyncio.Event())
    run = await tools["shell_run"].call({"command": "echo hi"}, ctx)
    assert run.is_error is False
    assert (run.structured["exitCode"], run.structured["truncated"], run.structured["timedOut"]) == (0, False, False)
    assert run.structured["output"].strip() == "hi"
    started = await tools["shell_start"].call({"command": "echo bg; sleep 0.2"}, ctx)
    job_id = str(started.structured["id"])
    await asyncio.sleep(0.8)
    read = await tools["shell_read"].call({"id": job_id}, ctx)
    assert (read.structured["running"], read.structured["exitCode"]) == (False, 0)
    assert read.structured["output"].strip() == "bg"
    assert (await tools["shell_stop"].call({"id": job_id}, ctx)).is_error is False
    bad = await tools["shell_read"].call({"id": "sh-none"}, ctx)
    assert bad.is_error is True and "not_found" in bad.text
    assert (await tools["shell_run"].call({"command": "pwd", "cwd": "/not/there"}, ctx)).is_error is True


# ---------------------------------------------------- tools in a server

MCP = "/api/qd/mcp"


def server(**options: Any) -> Any:
    values: dict[str, Any] = {"allow_anonymous_admin": True, "enable_shell": True, "shell": QdShellOptions(allow_anonymous=True)}
    values.update(options)
    return create_qd_server(QdServerOptions(**values))


def rpc(client: TestClient, method: str, params: Any = None) -> Any:
    body: dict[str, Any] = {"jsonrpc": "2.0", "id": 1, "method": method}
    if params:
        body["params"] = params
    return client.post(MCP, headers={"Accept": "application/json, text/event-stream"}, json=body).json()


async def test_the_tools_are_in_the_tool_service_whether_or_not_the_mcp_endpoint_is_on_and_hidden_on_the_endpoint_unless_mcp_shell() -> None:
    off = server(mcp=True)
    with TestClient(off.app) as client:
        service = off.builder.plugin_services.get(QD_TOOLS_SERVICE)
        names = [t.name for t in await service.list(ANN)]
        assert {"shell_run", "shell_start", "shell_read", "shell_stop"} <= set(names)
        listed = [t["name"] for t in rpc(client, "tools/list")["result"]["tools"]]
        assert [n for n in listed if n.startswith("shell_")] == []
        # exactly the answer of a tool that does not exist
        shell = rpc(client, "tools/call", {"name": "shell_run", "arguments": {"command": "echo hi"}})
        unknown = rpc(client, "tools/call", {"name": "shell_nothing", "arguments": {"command": "echo hi"}})
        assert shell["error"]["code"] == unknown["error"]["code"]
        assert shell["error"]["message"] == unknown["error"]["message"].replace("shell_nothing", "shell_run")

    no_endpoint = server()
    with TestClient(no_endpoint.app):
        assert "shell_run" in [t.name for t in await no_endpoint.builder.plugin_services.get(QD_TOOLS_SERVICE).list(ANN)]

    on = server(mcp={"shell": True})
    with TestClient(on.app) as client:
        listed_on = [t["name"] for t in rpc(client, "tools/list")["result"]["tools"]]
        assert {"shell_run", "shell_start", "shell_read", "shell_stop"} <= set(listed_on)
        ran = rpc(client, "tools/call", {"name": "shell_run", "arguments": {"command": "echo hi"}})
        assert ran["result"]["isError"] is False
        assert "hi" in ran["result"]["content"][0]["text"]


async def test_read_only_endpoint_does_not_reveal_a_hidden_shell_tool() -> None:
    result = server(mcp={"read_only": True})
    with TestClient(result.app) as client:
        shell = rpc(client, "tools/call", {"name": "shell_run", "arguments": {"command": "echo hi"}})
        unknown = rpc(client, "tools/call", {"name": "shell_nothing", "arguments": {"command": "echo hi"}})
        assert shell["error"]["message"] == unknown["error"]["message"].replace("shell_nothing", "shell_run")


async def test_have_no_tools_when_the_shell_is_off_or_locked() -> None:
    for options in ({"enable_shell": False}, {"shell": QdShellOptions()}, {"shell": QdShellOptions(token="secret")}):
        result = server(**options)
        with TestClient(result.app):
            names = [t.name for t in await result.builder.plugin_services.get(QD_TOOLS_SERVICE).list(ANN)]
            assert [n for n in names if n.startswith("shell_")] == []


async def test_marks_the_audit_entry_of_an_assistant_call_with_its_origin() -> None:
    entries: list[AuditEntry] = []

    class Store:
        async def log(self, entry: AuditEntry) -> None:
            entries.append(entry)

    result = server()
    with TestClient(result.app):
        result.builder.set_config_audit_store(Store())
        tools = result.builder.plugin_services.get(QD_TOOLS_SERVICE)
        assert (await tools.call(ANN, "shell_run", {"command": "echo hi"}, origin=QdToolOrigin("ai", "c1"))).is_error is False
        assert (await tools.call(ANN, "shell_run", {"command": "echo again"})).is_error is False
    runs = [e for e in entries if e.event == "shell.run"]
    assert len(runs) == 2
    assert (runs[0].metadata["via"], runs[0].metadata["viaId"], runs[0].metadata["command"]) == ("ai", "c1", "echo hi")
    assert "via" not in runs[1].metadata


async def test_a_refusal_is_an_error_result_with_the_code() -> None:
    from qodalis_server.mcp import McpCallContext
    from qodalis_server.services.cli_plugin_command_executor import auth_of

    s = setup(QdShellOptions(), users=True)
    tools = tools_of(s)
    # the provider reads the ambient caller (the tool service sets it), so the ambient one is set here the same way
    from qodalis_server.services.cli_command_executor_service import executing_as

    with executing_as(auth_of(caller("bob", ["commands:execute"]))):
        res = await tools["shell_run"].call({"command": "echo hi"}, McpCallContext(signal=asyncio.Event()))
    assert res.is_error is True and "permission_denied" in res.text


# ------------------------------------------- the limits of the terminal


@pytest.mark.filterwarnings("ignore:This process .* is multi-threaded:DeprecationWarning")
def test_a_running_command_blocks_a_terminal_over_max_sessions_with_the_usual_refusal() -> None:
    result = server(shell=QdShellOptions(allow_anonymous=True, max_sessions=1, max_sessions_per_user=5))
    with TestClient(result.app) as client:
        manager = result.shell_session_manager
        runner = result.builder.plugin_services.get("shell.runner")
        loop = asyncio.new_event_loop()
        try:
            started = loop.run_until_complete(runner.start(req("sleep 5.12"), ANN))
            with client.websocket_connect("/ws/qd/shell") as refused_ws:
                with pytest.raises(WebSocketDisconnect) as refused:
                    refused_ws.receive_text()
            assert (refused.value.code, refused.value.reason) == (4429, "too many shell sessions")
            assert manager.active_sessions == 0
            loop.run_until_complete(runner.stop(started["id"], ANN))
        finally:
            loop.close()
        with client.websocket_connect("/ws/qd/shell") as ws:
            assert json.loads(ws.receive_text())["type"] == "ready"


async def test_running_commands_of_a_person_count_against_their_max_sessions_per_user_for_a_terminal_in_users_mode() -> None:
    s = setup(QdShellOptions(max_sessions_per_user=1), users=True)
    started = await s.runner.start(req("sleep 5.13"), ANN)
    principal = SimpleNamespace(user_id="ann", user_name="ann", session_id=None, context=None)
    try:
        with pytest.raises(ShellRejected) as refused:
            s.manager._register(SimpleNamespace(), "users", principal, "127.0.0.1", None)  # type: ignore[arg-type]
        assert (refused.value.code, refused.value.reason) == (4429, "too many shell sessions")
        # another person's terminal opens
        other = SimpleNamespace(user_id="bob", user_name="bob", session_id=None, context=None)
        s.manager._register(SimpleNamespace(), "users", other, "127.0.0.1", None)  # type: ignore[arg-type]
    finally:
        await s.runner.stop(started["id"], ANN)
    assert await gone("sleep 5.13")


# ---------------------------------------------------------------- shutdown


async def test_kills_a_command_that_ignores_term_and_hup_right_away() -> None:
    s = setup()
    await s.runner.start(req("trap '' TERM HUP; sleep 30.14; echo after"), ANN)
    await asyncio.sleep(0.4)
    assert processes_with("sleep 30.14")
    await s.manager.close_all()
    # no grace period: gone at once (the escalation of a timeout would take a second)
    assert await gone("sleep 30.14", 0.5)


# ------------------------------------------------- the server access permission


async def test_a_caller_without_the_server_access_permission_is_refused_by_the_runner_and_the_tools() -> None:
    from qodalis_server_users import QdUsersBuilder

    result = create_qd_server(QdServerOptions(allow_anonymous_admin=True, enable_shell=True, shell=QdShellOptions(allow_anonymous=True)))
    result.mount_plugin(QdUsersBuilder().set_default_admin_password("rootpass1").set_rate_limit(10_000).set_protect_server(True).set_server_access_permission("server:use").build())
    with TestClient(result.app):
        tools = result.builder.plugin_services.get(QD_TOOLS_SERVICE)
        runner = result.builder.plugin_services.get("shell.runner")
        without = caller("bob", ["shell:execute", "commands:execute"])
        with_access = caller("ann", ["shell:execute", "commands:execute", "server:use"])
        with pytest.raises(QdShellRunError) as refused:
            await runner.run(req("echo hi"), without)
        assert refused.value.code == "permission_denied"
        denied = await tools.call(without, "shell_run", {"command": "echo hi"})
        assert denied.is_error is True and "permission_denied" in denied.text
        ok = await tools.call(with_access, "shell_run", {"command": "echo hi"})
        assert ok.is_error is False and "hi" in ok.text
        # the same holds for the other tools of the shell
        assert "permission_denied" in (await tools.call(without, "shell_start", {"command": "echo hi"})).text
    # with the option unset nothing changes
    plain = create_qd_server(QdServerOptions(allow_anonymous_admin=True, enable_shell=True, shell=QdShellOptions(allow_anonymous=True)))
    plain.mount_plugin(QdUsersBuilder().set_default_admin_password("rootpass1").set_rate_limit(10_000).set_protect_server(True).build())
    with TestClient(plain.app):
        assert (await plain.builder.plugin_services.get(QD_TOOLS_SERVICE).call(without, "shell_run", {"command": "echo hi"})).is_error is False
