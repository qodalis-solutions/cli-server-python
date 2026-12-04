"""The ``docker`` terminal commands beyond the transcripts: confirmations (interactive answers, ``--yes``, ``-y``),
streaming (``logs --follow``, ``stats --watch``, ``system events --follow``), ``--json`` equal to the routes' answers, the
audit entries a command writes, permissions through ``/execute``, and the root command (the Python port of
``docker-commands.test.ts``)."""

from __future__ import annotations

import asyncio
import json
import re
import time
from typing import Any, Callable, Iterator

import pytest

from qodalis_cli_server_abstractions import CliProcessCommand, CliStreamingOutput, command_matches, split_shell_words

from .command_helpers import add_users, protect, run_command
from .docker_helpers import DOCKER, start_docker
from .interactive_helpers import CANCEL, run_interactive
from .test_docker_review import Api


@pytest.fixture()
def docker() -> Iterator[Any]:
    started: list[Any] = []

    def make(**options: Any) -> Any:
        h = start_docker(**options)
        started.append(h)
        return h

    yield make
    for h in reversed(started):
        h.close()


def _engine_writes(h: Any, prefix: str, methods: tuple[str, ...] = ("POST", "DELETE")) -> list[Any]:
    return [r for r in h.engine.requests if r["method"] in methods and r["path"].startswith(prefix)]


# -- confirmations -----------------------------------------------------------------------------------------------------


def test_an_interactive_terminal_is_asked_and_a_yes_runs_it(docker: Any) -> None:
    h = docker()
    r = run_interactive(h.cli, "docker rm worker", [True])
    assert [(p["kind"], p["message"]) for p in r.prompts] == [("confirm", "Remove container worker?")]
    assert r.plain == "worker: removed"
    assert r.exit_code == 0
    assert len(h.engine.calls("DELETE", "/containers/")) == 1


@pytest.mark.parametrize("line,text,prefix", [
    ("docker rm worker", "Not removed.", "/containers/"),
    ("docker rmi busybox:musl", "Not removed.", "/images/"),
    ("docker images prune", "Nothing removed.", "/images/prune"),
    ("docker images prune --all", "Nothing removed.", "/images/prune"),
    ("docker stacks down jobs", "Not removed.", "/containers/"),
    ("docker volumes rm old_data", "Not removed.", "/volumes/"),
    ("docker volumes prune", "Nothing removed.", "/volumes/prune"),
    ("docker networks rm backnet", "Not removed.", "/networks/"),
    ("docker networks prune", "Nothing removed.", "/networks/"),
])
def test_a_no_or_a_cancel_changes_nothing(docker: Any, line: str, text: str, prefix: str) -> None:
    for answer in (False, CANCEL):
        h = docker()
        r = run_interactive(h.cli, line, [answer])
        assert r.plain == text
        assert r.exit_code == 0
        assert _engine_writes(h, prefix) == []


def test_yes_and_dash_y_answer_without_asking(docker: Any) -> None:
    h = docker()
    a = run_interactive(h.cli, "docker rm worker --yes", [CANCEL])
    assert a.prompts == [] and a.plain == "worker: removed"
    b = run_interactive(h.cli, "docker volumes rm old_data -y", [CANCEL])
    assert b.prompts == [] and b.plain == "old_data: removed"


def test_a_request_that_cannot_answer_ends_with_the_error_and_exit_1_nothing_changed(docker: Any) -> None:
    h = docker()
    r = run_command(h.client, h.cli, "docker volumes prune")
    assert r.exit_code == 1
    assert r.plain == "This command needs an answer (Remove every unused volume?). Run it in an interactive terminal, or pass --yes"
    assert [x for x in h.engine.requests if x["method"] == "POST"] == []


def test_read_only_is_refused_before_asking(docker: Any) -> None:
    h = docker(settings={"read_only": True})
    r = run_interactive(h.cli, "docker rm worker", [True])
    assert r.prompts == []
    assert r.plain == "Error: the Docker plugin is read-only"
    assert r.exit_code == 1


# -- output ------------------------------------------------------------------------------------------------------------


def test_json_prints_the_routes_answer_indented_by_2_as_one_text_block(docker: Any) -> None:
    h = docker()
    pairs = [
        ("docker ps --all --json", "/containers"), ("docker images --json", "/images"), ("docker stacks --json", "/stacks"), ("docker volumes --json", "/volumes"),
        ("docker networks --json", "/networks"), ("docker system info --json", "/info"), ("docker system df --json", "/df"), ("docker inspect web --json", "/containers/web"),
        ("docker stats web --json", "/stats?ids=web"), ("docker volumes inspect old_data --json", "/volumes/old_data"),
    ]
    for line, path in pairs:
        cmd = run_command(h.client, h.cli, line, output_version=2)
        rest = h.client.get(f"{DOCKER}{path}")
        assert len(cmd.body["outputs"]) == 1, line
        assert cmd.body["outputs"][0]["type"] == "text"
        assert cmd.body["outputs"][0]["value"] == json.dumps(rest.json(), indent=2, ensure_ascii=False), line


def test_ps_is_a_typed_table_with_status_tones_and_a_row_opens_the_container(docker: Any) -> None:
    h = docker()
    table = run_command(h.client, h.cli, "docker ps", output_version=2).body["outputs"][0]
    assert [[c["title"], c["type"]] for c in table["columns"]] == [
        ["Name", "text"], ["Image", "text"], ["State", "status"], ["Status", "text"], ["Health", "status"], ["Ports", "text"], ["Stack", "text"],
    ]
    assert table["columns"][2]["tones"] == {"running": "success", "paused": "warning", "restarting": "warning", "removing": "warning", "created": "muted", "exited": "muted", "dead": "error"}
    assert table["columns"][4]["tones"] == {"healthy": "success", "unhealthy": "error", "starting": "warning"}
    assert table["rowCommands"][0] == "docker inspect cache"
    assert next(row for row in table["rows"] if row[0] == "web")[5] == "8080->80/tcp"


def test_exec_stdout_then_stderr_warning_toned_and_a_long_output_is_flagged(docker: Any) -> None:
    h = docker()
    r = run_command(h.client, h.cli, "docker exec web echo hi", output_version=2)
    assert r.body["outputs"] == [{"type": "text", "value": "hello from the container"}, {"type": "text", "value": "warning: demo", "style": "warning"}]
    big = run_command(h.client, h.cli, "docker exec web yes", output_version=2)
    assert big.body["outputs"][-1]["value"] == "The output was cut at 1 MB."


def test_the_root_command_lists_the_hosts_the_default_host_and_the_sub_commands(docker: Any) -> None:
    h = docker(settings={"read_only": True})
    r = run_command(h.client, h.cli, "docker", output_version=2)
    assert [o["type"] for o in r.body["outputs"]] == ["heading", "table", "key-value", "heading", "table"]
    assert {"key": "Mode", "value": "read only"} in r.body["outputs"][2]["entries"]
    assert "stacks" in [row[0] for row in r.body["outputs"][4]["rows"]]


def test_without_an_endpoint_the_root_says_no_host_is_configured(docker: Any) -> None:
    h = docker(settings={"endpoint": ""})
    r = run_command(h.client, h.cli, "docker", output_version=2)
    assert r.body["outputs"][1]["type"] == "text" and r.body["outputs"][1]["style"] == "warning"
    assert run_command(h.client, h.cli, "docker ps").plain == "Error: unknown Docker host: local"


# -- streaming ---------------------------------------------------------------------------------------------------------


def _stream(h: Any, line: str, body: Callable[[list[dict[str, Any]]], Any], timeout: float = 8.0) -> None:
    """Runs ``line`` as a streaming terminal does (``interactive``) and lets ``body`` (an async function of the blocks
    written so far) drive it; the command is cancelled afterwards, as a terminal that goes away does, and must end."""
    name, *words = split_shell_words(line)
    chain: list[str] = []
    positionals: list[str] = []
    args: dict[str, Any] = {}
    processor = h.cli.registry.find_processor(name)
    for w in words:
        flag = re.match(r"^--([A-Za-z][\w-]*)$", w)
        if flag:
            args[flag.group(1)] = True
            continue
        sub = next((p for p in (processor.processors or []) if command_matches(p, w)), None) if not positionals else None
        if sub is not None:
            chain.append(w)
            processor = sub
        else:
            positionals.append(w)
    command = CliProcessCommand(command=name, raw_command=line, value=" ".join(positionals) or None, args=args, chain_commands=chain, positionals=positionals)
    blocks: list[dict[str, Any]] = []
    async def no_answer(prompt: dict[str, Any]) -> dict[str, Any]:
        return {"cancelled": True}

    out = CliStreamingOutput(blocks.append, interactive=True, args=args, prompt_handler=no_answer)

    async def run() -> None:
        task = asyncio.ensure_future(processor.handle_output(command, out))
        try:
            await asyncio.wait_for(body(blocks), timeout)
        finally:
            failure = task.exception() if task.done() and not task.cancelled() else None
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        assert failure is None, failure
        assert task.cancelled() or task.done()

    asyncio.run(run())


async def _until(cond: Callable[[], Any], seconds: float = 5.0) -> None:
    end = time.monotonic() + seconds
    while not cond():
        if time.monotonic() > end:
            raise TimeoutError("timeout")
        await asyncio.sleep(0.01)


def test_logs_follow_prints_the_tail_then_new_lines_until_stopped(docker: Any) -> None:
    h = docker()

    async def body(blocks: list[dict[str, Any]]) -> None:
        await _until(lambda: len(blocks) > 0)
        h.engine.push_log("web", "stdout", "a fresh line")
        h.engine.push_log("web", "stderr", "a fresh problem")
        await _until(lambda: any(b.get("value") == "a fresh problem" for b in blocks))
        fresh = next(b for b in blocks if b.get("value") == "a fresh line")
        assert fresh["type"] == "text"
        assert next(b for b in blocks if b.get("value") == "a fresh problem")["style"] == "warning"

    _stream(h, "docker logs web --follow", body)


def test_stats_watch_replaces_the_same_table_every_2_seconds_until_stopped(docker: Any) -> None:
    h = docker()

    async def body(blocks: list[dict[str, Any]]) -> None:
        await _until(lambda: len([b for b in blocks if b["type"] == "table"]) >= 2, 6)
        assert {t.get("id") for t in blocks if t["type"] == "table"} == {"docker-stats"}

    _stream(h, "docker stats web --watch", body)


def test_system_events_follow_prints_the_recent_events_then_those_that_arrive(docker: Any) -> None:
    h = docker()

    async def body(blocks: list[dict[str, Any]]) -> None:
        await _until(lambda: len(h.engine.calls("GET", "/events")) >= 2)
        h.engine.push_event({"Type": "container", "Action": "start", "Actor": {"ID": "abc123abc123abc123", "Attributes": {"name": "newbie"}}, "time": 1796000000})
        await _until(lambda: any(b["type"] == "table" and any(r[3] == "newbie" for r in b["rows"]) for b in blocks))

    _stream(h, "docker system events --follow", body)


# -- audit, identity, permissions --------------------------------------------------------------------------------------


def test_a_command_that_changes_something_writes_the_same_audit_entry_as_the_route_with_the_user(docker: Any) -> None:
    h = docker(protect=protect)
    tokens = add_users(h.client, {"ops": ["commands:execute", "docker:read", "docker:manage", "docker:exec", "docker:admin"]})
    assert run_command(h.client, h.cli, "docker restart web", tokens["ops"]).plain == "web: restarted"
    assert len(h.audit) == 1
    entry = h.audit[0]
    assert (entry["event"], entry["username"], entry["actor"], entry["target"]) == ("docker.container.restart", "ops", "ops", "docker:local/container/web")
    assert entry["properties"]["host"] == "local" and entry["properties"]["container"] == "web"
    assert run_command(h.client, h.cli, 'docker exec web "id -un"', tokens["ops"]).plain == "root"
    second = h.audit[1]
    assert (second["event"], second["username"]) == ("docker.exec.run", "ops")
    assert second["properties"]["command"] == ["id", "-un"] and second["properties"]["exitCode"] == 0
    assert '"stdout"' not in json.dumps(second)


def test_exec_an_interactive_session_is_a_session_block_and_an_error_otherwise(docker: Any) -> None:
    h = docker()
    assert h.client.get("/api/v1/qcli/capabilities").json()["sessions"] is True

    def send(**body: Any) -> Any:
        return h.client.post("/api/v1/qcli/execute", json={"command": "docker", "chainCommands": ["exec"], "outputVersion": 2, **body}).json()

    without = send(rawCommand="docker exec web", positionals=["web"], args={})
    assert without["exitCode"] == 1
    assert "interactive session" in without["outputs"][0]["value"]
    with_sessions = send(rawCommand="docker exec web", positionals=["web"], args={}, sessions=True)
    assert with_sessions["outputs"] == [{"type": "session", "path": "/ws/v1/qcli/docker/exec", "params": {"host": "local", "container": "web"}, "title": "web"}]
    # -it swallowed the container: the words are read again from the raw command line
    it = send(rawCommand="docker exec -it web sh", positionals=["sh"], args={"it": "web"}, sessions=True)
    assert it["outputs"][0]["type"] == "session"
    assert it["outputs"][0]["params"]["container"] == "web" and it["outputs"][0]["params"]["cmd"] == "sh"
    # a stopped container is refused before any session block
    stopped = send(rawCommand="docker exec worker", positionals=["worker"], args={}, sessions=True)
    assert stopped["exitCode"] == 1
    assert stopped["outputs"][0]["value"] == "Error: container worker is not running"
    # v1 downgrade: text
    v1 = send(rawCommand="docker exec web", positionals=["web"], args={}, sessions=True, outputVersion=1)
    assert "Interactive session" in json.dumps(v1["outputs"])


def _exec(h: Any, line: str) -> dict[str, Any]:
    r = run_command(h.client, h.cli, line, output_version=2)
    return {"exitCode": r.exit_code, "text": "\n".join(o.get("value") if isinstance(o.get("value"), str) else json.dumps(o) for o in r.body["outputs"])}


def _last_cmd(h: Any) -> Any:
    return h.engine.calls("POST", "/containers/")[-1]["body"]["Cmd"]


def test_exec_keeps_the_flags_of_the_command(docker: Any) -> None:
    h = docker()
    assert _exec(h, "docker exec web uname -a")["text"] == "Linux web 6.1.0 #1 SMP x86_64 GNU/Linux"
    assert _last_cmd(h) == ["uname", "-a"]
    assert _exec(h, "docker exec web ls -la /")["text"] == "total 0"
    assert _last_cmd(h) == ["ls", "-la", "/"]
    assert _exec(h, 'docker exec web sh -c "echo a; exit 3"') == {"exitCode": 3, "text": "a"}
    assert _last_cmd(h) == ["sh", "-c", "echo a; exit 3"]


def test_exec_options_after_the_container_belong_to_the_command_before_it_they_are_ours(docker: Any) -> None:
    h = docker()
    assert _exec(h, "docker exec web echo --host remote")["text"] == "--host remote"
    assert _last_cmd(h) == ["echo", "--host", "remote"]
    assert _exec(h, "docker exec --host nope web ls")["text"] == "Error: unknown Docker host: nope"
    assert _exec(h, "docker exec -u root --workdir /tmp web id -un")["text"] == "root"
    create = h.engine.calls("POST", "/containers/")[-1]["body"]
    assert (create["Cmd"], create["User"], create["WorkingDir"]) == (["id", "-un"], "root", "/tmp")
    assert _exec(h, "docker exec --timeout=0 web ls")["text"] == "Error: --timeout must be a whole number from 1 to 300"
    assert _exec(h, 'docker exec --timeout 1 web "sleep 60"')["text"] == "Error: the command did not finish in 1 s"


def test_the_session_block_carries_the_command_verbatim(docker: Any) -> None:
    h = docker()
    res = h.client.post("/api/v1/qcli/execute", json={
        "command": "docker", "chainCommands": ["exec"], "rawCommand": 'docker exec -it web sh -c "echo a; exit 3"', "positionals": [],
        "args": {"it": "web", "c": "echo a; exit 3"}, "outputVersion": 2, "sessions": True,
    }).json()
    block = res["outputs"][0]
    assert block["type"] == "session" and block["params"]["container"] == "web" and block["params"]["cmd"] == 'sh "-c" "echo a; exit 3"'
    # the socket splits it back into exactly the words that were typed
    assert split_shell_words(block["params"]["cmd"]) == ["sh", "-c", "echo a; exit 3"]


def test_permissions_are_enforced_through_execute(docker: Any) -> None:
    h = docker(protect=protect)
    tokens = add_users(h.client, {
        "none": ["commands:execute"],
        "reader": ["commands:execute", "docker:read"],
        "manager": ["commands:execute", "docker:read", "docker:manage"],
        "admin": ["commands:execute", "docker:read", "docker:admin"],
        "exec": ["commands:execute", "docker:read", "docker:exec"],
    })

    def status(line: str, role: str) -> int:
        return run_command(h.client, h.cli, line, tokens[role]).status

    assert status("docker ps", "none") == 403
    assert status("docker ps", "reader") == 200
    assert status("docker stop web", "reader") == 403
    assert status("docker stop web", "manager") == 200
    assert status("docker pull busybox:musl", "manager") == 200
    assert status("docker rm worker --yes", "manager") == 403
    assert status("docker rm worker --yes", "admin") == 200
    assert status("docker exec web ls", "admin") == 403
    assert status("docker exec web ls", "exec") == 200
    assert status("docker stacks down jobs --yes", "manager") == 403
    assert status("docker stacks start jobs", "manager") == 200
    assert status("docker volumes create x", "manager") == 403
    assert status("docker images prune --yes", "reader") == 403
