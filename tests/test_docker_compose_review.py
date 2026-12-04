"""The compose review findings of the Docker plugin: the host as docker's global flags and the minimal environment of the
CLI (H1, H2), ``composeHosts`` (H2), stack folders that are real folders (M1), a project whose containers are all hidden (M2),
the compose log only for docker:admin (M3), usable roots (M4), ``volumes`` without a file (L1), the mode of a replaced file (L2),
the cap of a line that never ends (L3), shared version checks and one ``up`` at a time (L4), the real path given to the CLI (L6),
stopping the CLI processes with the plugin (L7) and ``--host`` before ``exec`` (E1) (the Python port of
``docker-compose-review.test.ts``)."""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import stat
import tempfile
import threading
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Callable, Iterator, Optional

import pytest

from qodalis_cli_docker.compose import run_compose

from .command_helpers import add_users, protect, run_command
from .docker_helpers import DOCKER, FAKE_COMPOSE, start_docker, until


class Api:
    def __init__(self, h: Any) -> None:
        self.h = h

    def get(self, path: str) -> Any:
        return self.h.client.get(f"{DOCKER}{path}")

    def post(self, path: str, body: Any = None) -> Any:
        return self.h.client.post(f"{DOCKER}{path}", json=body)

    def put(self, path: str, body: Any = None) -> Any:
        return self.h.client.put(f"{DOCKER}{path}", json=body)

    def delete(self, path: str) -> Any:
        return self.h.client.delete(f"{DOCKER}{path}")


class Env:
    """The fixture: ``env.start(**options)`` starts a server, ``env.folder()`` makes a temp folder, ``env.with_env`` sets
    environment variables; everything is undone after the test."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.harnesses: list[Any] = []
        self.folders: list[str] = []
        self.disposables: list[Callable[[], Any]] = []
        self.monkeypatch = monkeypatch

    def start(self, **options: Any) -> Api:
        h = start_docker(**options)
        self.harnesses.append(h)
        return Api(h)

    def folder(self) -> str:
        directory = os.path.realpath(tempfile.mkdtemp(prefix="qd-rev-"))
        self.folders.append(directory)
        return directory

    def with_env(self, **values: str) -> None:
        for key, value in values.items():
            self.monkeypatch.setenv(key, value)

    def cleanup(self) -> None:
        while self.disposables:
            try:
                self.disposables.pop()()
            except Exception:  # noqa: BLE001 - cleanup goes on
                pass
        while self.harnesses:
            self.harnesses.pop().close()
        for directory in self.folders:
            shutil.rmtree(directory, ignore_errors=True)


@pytest.fixture()
def env(monkeypatch: pytest.MonkeyPatch) -> Iterator[Env]:
    e = Env(monkeypatch)
    yield e
    e.cleanup()


def stack_file(root: str, name: str, file: str = "compose.yaml", content: str = "services: {}\n") -> str:
    os.makedirs(os.path.join(root, name), exist_ok=True)
    path = os.path.join(root, name, file)
    with open(path, "w", encoding="utf-8") as handle:
        handle.write(content)
    return path


def own(call: Any) -> list[str]:
    """The arguments of a call without the leading ``--host <engine>`` and the TLS flags the plugin adds."""
    return call.args[2:] if call.args and call.args[0] == "--host" else call.args


def write_script(path: str, content: str) -> str:
    with open(path, "w", encoding="utf-8") as handle:
        handle.write(content)
    os.chmod(path, 0o755)
    return path


def wait_op(a: Api, op_id: str) -> dict[str, Any]:
    until(lambda: a.get(f"/operations/{op_id}").json()["operation"]["state"] != "running")
    return a.get(f"/operations/{op_id}").json()["operation"]


def up_calls(h: Any) -> list[Any]:
    return [c for c in h.compose_calls() if "up" in c.args]


def not_version(h: Any) -> list[Any]:
    return [c for c in h.compose_calls() if "version" not in c.args]


# -- H1 ----------------------------------------------------------------------------------------------------------------


def test_h1_the_default_unix_socket_is_a_host_flag_too_docker_host_docker_context_and_compose_file_of_the_server_never_reach_the_cli(env: Env) -> None:
    env.with_env(DOCKER_HOST="tcp://evil.example:2375", DOCKER_CONTEXT="evil", COMPOSE_FILE="/etc/evil.yml", TEST_SECRET="leak")
    a = env.start(unix=True)
    h = a.h
    assert a.post("/admin/stacks/analytics/up", {}).status_code == 202
    wait_op(a, "op-1")
    call = up_calls(h)[0]
    assert call.args[:2] == ["--host", h.engine.endpoint]
    assert h.engine.endpoint.startswith("unix://")
    assert [call.env.get("DOCKER_HOST"), call.env.get("DOCKER_CONTEXT"), call.env.get("COMPOSE_FILE"), call.env.get("TEST_SECRET")] == ["", "", "", ""]
    # the version check goes to the same engine
    version = next(c for c in h.compose_calls() if "version" in c.args)
    assert version.args[:2] == ["--host", h.engine.endpoint]


def test_h1_docker_compose_no_global_flags_gets_docker_host_of_the_host_never_the_servers(env: Env) -> None:
    env.with_env(DOCKER_HOST="tcp://evil.example:2375")
    root = env.folder()
    script = write_script(os.path.join(root, "docker-compose"), f'#!/bin/sh\nexec {FAKE_COMPOSE} "$@"\n')
    a = env.start(unix=True, settings={"compose_roots": [root], "compose_command": script})
    h = a.h
    stack_file(root, "one")
    assert a.post("/admin/stacks/one/up", {}).status_code == 202
    wait_op(a, "op-1")
    call = up_calls(h)[0]
    assert call.args[0] == "--project-name=one"
    assert call.env["DOCKER_HOST"] == h.engine.endpoint


# -- H2 ----------------------------------------------------------------------------------------------------------------


def test_h2_only_path_home_user_lang_tmpdir_the_names_of_compose_env_and_the_three_fixed_variables_docker_and_compose_names_in_compose_env_are_ignored(env: Env) -> None:
    env.with_env(TEST_LISTED="yes", TEST_SECRET="no", COMPOSE_FILE="/x.yml", DOCKER_CONTEXT="x")
    a = env.start()
    h = a.h
    h.settings.compose_env = ["FAKE_COMPOSE_LOG", "TEST_LISTED", "COMPOSE_FILE", "DOCKER_CONTEXT", "docker_host", "not a name"]
    assert a.post("/admin/stacks/analytics/up", {}).status_code == 202
    wait_op(a, "op-1")
    e = up_calls(h)[0].env
    expected = {"TEST_LISTED": "yes", "TEST_SECRET": "", "COMPOSE_FILE": "", "DOCKER_CONTEXT": "", "NO_COLOR": "1", "COMPOSE_INTERACTIVE_NO_CLI": "1", "COMPOSE_MENU": "false"}
    assert {k: e.get(k) for k in expected} == expected
    assert e["PATH"] == os.environ.get("PATH")
    assert e["HOME"] == os.environ.get("HOME", "")


def test_h2_compose_hosts_default_local_write_up_compose_down_and_delete_are_409_for_another_host_and_get_compose_says_so_the_engine_api_way_of_down_still_works(env: Env) -> None:
    a = env.start()
    h = a.h
    h.settings.hosts = {"other": {"endpoint": h.engine.endpoint}}
    error = {"error": "compose is not enabled for host other"}
    assert a.get("/compose?host=other").json() == {"available": False, "roots": [h.compose_root], "error": "compose is not enabled for host other", "bindMounts": [], "allowPrivileged": False}
    for res in [
        a.put("/admin/stacks/newone/compose?host=other", {"content": "services: {}\n"}),
        a.post("/admin/stacks/analytics/up?host=other", {}),
        a.delete("/admin/stacks/analytics/compose?host=other"),
    ]:
        assert [res.status_code, res.json()] == [409, error]
    assert not os.path.exists(os.path.join(h.compose_root, "newone"))
    assert not_version(h) == []
    # jobs has no compose file: down through the Engine API, on any host
    down = a.post("/admin/stacks/jobs/down?host=other", {})
    assert down.status_code == 200
    assert down.json()["removedContainers"] == ["scheduler", "worker"]
    # listed: served
    h.settings.compose_hosts = ["local", "other"]
    assert a.get("/compose?host=other").json()["available"] is True
    assert a.post("/admin/stacks/analytics/up?host=other", {}).status_code == 202


# -- M1 ----------------------------------------------------------------------------------------------------------------


def test_m1_a_link_is_no_stack_not_discovered_no_up_no_delete_no_write(env: Env) -> None:
    root = env.folder()
    elsewhere = env.folder()
    stack_file(elsewhere, "real")
    stack_file(root, "plain")
    os.symlink(os.path.join(elsewhere, "real"), os.path.join(root, "linked"))  # a link to a folder outside the root
    os.symlink(os.path.join(root, "plain"), os.path.join(root, "alias"))  # a link to a folder inside the root
    a = env.start(settings={"compose_roots": [root, elsewhere]})
    h = a.h
    res = a.get("/stacks")
    assert res.status_code == 200
    names = [s["name"] for s in res.json()["stacks"] if s["state"] == "down"]
    assert "plain" in names
    assert "real" in names  # directly under the second root
    assert "linked" not in names
    assert "alias" not in names
    assert a.get("/stacks/linked").status_code == 404
    assert a.get("/stacks/alias").status_code == 404
    for name in ["linked", "alias"]:
        up = a.post(f"/admin/stacks/{name}/up", {})
        assert [up.status_code, up.json()] == [400, {"error": f"stack {name} has no compose file under composeRoots"}], name
        assert a.delete(f"/admin/stacks/{name}/compose").status_code == 404, name
        assert a.put(f"/admin/stacks/{name}/compose", {"content": "services: {}\n"}).status_code == 400, name
    assert os.path.exists(os.path.join(root, "plain", "compose.yaml"))
    with open(os.path.join(elsewhere, "real", "compose.yaml"), encoding="utf-8") as handle:
        assert handle.read() == "services: {}\n"
    assert not_version(h) == []


# -- M2 ----------------------------------------------------------------------------------------------------------------


def test_m2_a_folder_whose_project_has_only_hidden_containers_is_not_listed_and_get_stacks_name_is_404(env: Env) -> None:
    root = env.folder()
    stack_file(root, "jobs")  # the fixtures' project `jobs`: scheduler and worker
    stack_file(root, "fresh")
    a = env.start(settings={"compose_roots": [root], "hide": ["scheduler", "worker"]})
    res = a.get("/stacks")
    assert res.status_code == 200
    stacks = res.json()["stacks"]
    assert "fresh" in [s["name"] for s in stacks]
    assert "jobs" not in [s["name"] for s in stacks]
    assert a.get("/stacks/jobs").status_code == 404
    assert a.get("/stacks/fresh").json()["stack"]["state"] == "down"
    # visible again: it is the running stack, not a down one
    visible = env.start(settings={"compose_roots": [root]})
    res = visible.get("/stacks")
    assert res.status_code == 200
    assert next(s for s in res.json()["stacks"] if s["name"] == "jobs")["state"] != "down"


# -- M3 ----------------------------------------------------------------------------------------------------------------

READERS = {"admin": ["commands:execute", "docker:read", "docker:admin"], "reader": ["commands:execute", "docker:read"]}


def test_m3_get_operations_and_operations_id_blank_log_and_message_for_a_reader_the_admin_sees_them_the_audit_has_the_fixed_text(env: Env) -> None:
    a = env.start(settings={"allow_unprotected": False}, protect=protect)
    h = a.h
    tokens = add_users(h.client, READERS)

    def as_(token: str) -> dict[str, str]:
        return {"Authorization": f"Bearer {token}"}

    up = h.client.post(f"{DOCKER}/admin/stacks/analytics/up", headers=as_(tokens["admin"]), json={})
    assert up.status_code == 202
    op_id = up.json()["operation"]["id"]
    until(lambda: h.client.get(f"{DOCKER}/operations/{op_id}", headers=as_(tokens["admin"])).json()["operation"]["state"] != "running")
    admin = h.client.get(f"{DOCKER}/operations/{op_id}", headers=as_(tokens["admin"])).json()["operation"]
    assert len(admin["log"]) > 0
    assert admin.get("message")
    reader = h.client.get(f"{DOCKER}/operations/{op_id}", headers=as_(tokens["reader"])).json()["operation"]
    assert [reader["state"], reader["log"], reader.get("message")] == ["done", [], None]
    listing = h.client.get(f"{DOCKER}/operations", headers=as_(tokens["reader"])).json()["operations"]
    mine = next(o for o in listing if o["id"] == op_id)
    assert mine["log"] == []
    assert mine.get("message") is None
    list_admin = h.client.get(f"{DOCKER}/operations", headers=as_(tokens["admin"])).json()["operations"]
    assert len(next(o for o in list_admin if o["id"] == op_id)["log"]) > 0


def test_m3_the_docker_operation_event_the_plugin_blanks_it_for_sockets_without_docker_admin_one_message_per_socket_never_two_for_an_admin(env: Env) -> None:
    a = env.start(settings={"allow_unprotected": False}, protect=protect)
    h = a.h
    tokens = add_users(h.client, READERS)

    def ticket(token: str) -> str:
        res = h.client.post("/api/v1/qcli/sessions/ws-ticket", headers={"Authorization": f"Bearer {token}"})
        assert res.status_code == 201, res.text
        return res.json()["ticket"]

    sockets: list[Any] = []

    def connect(token: str) -> list[Any]:
        messages: list[Any] = []
        ws_cm = h.client.websocket_connect(f"/ws/v1/qcli/events?ticket={ticket(token)}")
        ws = ws_cm.__enter__()
        sockets.append(ws_cm)

        def reader() -> None:
            try:
                while True:
                    m = json.loads(ws.receive_text())
                    if m.get("type") == "docker:operation":
                        messages.append(m)
            except Exception:  # noqa: BLE001 - the socket was closed
                return

        threading.Thread(target=reader, daemon=True).start()
        return messages

    def close_sockets() -> None:
        for cm in sockets:
            try:
                cm.__exit__(None, None, None)
            except Exception:  # noqa: BLE001
                pass

    env.disposables.append(close_sockets)
    admin = connect(tokens["admin"])
    reader_msgs = connect(tokens["reader"])
    up = h.client.post(f"{DOCKER}/admin/stacks/analytics/up", headers={"Authorization": f"Bearer {tokens['admin']}"}, json={})
    assert up.status_code == 202
    until(lambda: any(m.get("state") == "done" for m in admin) and any(m.get("state") == "done" for m in reader_msgs), 10)
    final_admin = [m for m in admin if m.get("state") == "done"]
    assert len(final_admin) == 1
    assert len(final_admin[0]["log"]) > 0
    assert any(m.get("message") for m in admin) is True
    for m in reader_msgs:
        assert [m["log"], m.get("message")] == [[], None]
    assert len([m for m in reader_msgs if m.get("state") == "done"]) == 1
    # the bus gets one event per publish (audience docker:read) with the full log
    bus_done = [e for e in h.events if getattr(e, "type", None) == "docker:operation" and (getattr(e, "data", None) or {}).get("state") == "done"]
    assert len(bus_done) == 1
    assert len(bus_done[0].data["log"]) > 0


def test_m3_docker_stacks_up_keeps_showing_the_log_to_an_admin_a_failed_write_or_up_is_audited_with_the_fixed_text_never_composes_message(env: Env) -> None:
    a = env.start()
    h = a.h
    failed = run_command(h.client, h.cli, "docker stacks up fail-x --file " + stack_file(h.compose_root, "fail-x"), output_version=2)
    assert failed.exit_code == 1
    assert "Compose output" in json.dumps(failed.body["outputs"])
    assert a.put("/admin/stacks/broken/compose", {"content": "services:\n  web:\n    image: INVALID\n"}).status_code == 400
    write = next(e for e in h.audit if e["event"] == "docker.stack.compose.write")
    assert write["properties"]["error"] == "compose exited with code 1"
    assert "INVALID" not in json.dumps(h.audit)


# -- M4 ----------------------------------------------------------------------------------------------------------------


def test_m4_a_relative_root_is_ignored_a_new_stack_goes_under_the_first_root_that_exists_and_no_folder_is_made_outside_a_root(env: Env) -> None:
    root = env.folder()
    missing = os.path.join(env.folder(), "missing")
    a = env.start(settings={"compose_roots": ["relative/dir", missing, root]})
    assert a.get("/compose").json()["roots"] == [missing, root]
    res = a.put("/admin/stacks/newone/compose", {"content": "services: {}\n"})
    assert res.status_code == 200
    assert os.path.exists(os.path.join(root, "newone", "compose.yaml"))
    assert not os.path.exists(missing)
    assert not os.path.exists("relative")


def test_m4_only_relative_roots_no_compose_roots_are_set(env: Env) -> None:
    a = env.start(settings={"compose_roots": ["relative/dir"]})
    assert a.get("/compose").json() == {"available": False, "roots": [], "error": "no composeRoots are set", "bindMounts": [], "allowPrivileged": False}
    res = a.put("/admin/stacks/newone/compose", {"content": "services: {}\n"})
    assert [res.status_code, res.json()] == [409, {"error": "no composeRoots are set"}]


def test_m4_roots_that_do_not_exist_a_new_stack_is_refused_and_nothing_is_created(env: Env) -> None:
    missing = os.path.join(env.folder(), "nope")
    a = env.start(settings={"compose_roots": [missing]})
    res = a.put("/admin/stacks/newone/compose", {"content": "services: {}\n"})
    assert res.status_code == 409
    assert not os.path.exists(missing)


# -- L1 ----------------------------------------------------------------------------------------------------------------


def test_l1_rest_and_the_command_refuse_volumes_without_a_file_the_command_before_the_confirm(env: Env) -> None:
    a = env.start()
    h = a.h
    res = a.post("/admin/stacks/jobs/down", {"volumes": True})
    assert [res.status_code, res.json()] == [400, {"error": "volumes needs a compose file"}]
    cmd = run_command(h.client, h.cli, "docker stacks down jobs --volumes", output_version=2)
    assert [cmd.exit_code, cmd.body["outputs"][0]["value"]] == [1, "Error: volumes needs a compose file"]
    assert "Remove the containers" not in json.dumps(cmd.body["outputs"])
    assert not_version(h) == []


# -- L2 ----------------------------------------------------------------------------------------------------------------


def test_l2_keeps_the_mode_of_the_file_it_replaces_a_new_file_is_0644(env: Env) -> None:
    root = env.folder()
    file = stack_file(root, "kept", "compose.yaml", "old: 1\n")
    os.chmod(file, 0o600)
    a = env.start(settings={"compose_roots": [root]})
    assert a.put("/admin/stacks/kept/compose", {"content": "services: {}\n"}).status_code == 200
    assert stat.S_IMODE(os.stat(file).st_mode) == 0o600
    assert a.put("/admin/stacks/brandnew/compose", {"content": "services: {}\n"}).status_code == 200
    assert stat.S_IMODE(os.stat(os.path.join(root, "brandnew", "compose.yaml")).st_mode) == 0o644


# -- L3 ----------------------------------------------------------------------------------------------------------------


def test_l3_a_line_that_never_ends_is_cut_at_2000_characters_and_the_rest_is_dropped_memory_stays_bounded() -> None:
    res = asyncio.run(run_compose(
        ["sh", "-c", 'head -c 3000000 /dev/zero | tr "\\0" x; echo; echo done'], tempfile.gettempdir(), {"PATH": os.environ.get("PATH", "")}, 20,
    ))
    assert res.exit_code == 0
    assert len(res.lines) == 2
    assert len(res.lines[0]) <= 2001
    assert res.lines[1] == "done"
    assert len(res.text) < 5000


# -- L4 ----------------------------------------------------------------------------------------------------------------


def test_l4_concurrent_get_compose_share_one_version_check(env: Env) -> None:
    a = env.start()
    with ThreadPoolExecutor(max_workers=5) as pool:
        results = list(pool.map(lambda _: a.get("/compose"), range(5)))
    assert [r.json()["available"] for r in results] == [True, True, True, True, True]
    assert len([c for c in a.h.compose_calls() if "version" in c.args]) == 1


def test_l4_while_an_up_runs_down_write_delete_and_another_up_of_the_stack_are_409_stack_name_is_already_being_updated(env: Env) -> None:
    root = env.folder()
    stack_file(root, "slow-a")
    a = env.start(settings={"compose_roots": [root]})
    h = a.h
    env.disposables.append(h.plugin.dispose)
    assert a.post("/admin/stacks/slow-a/up", {}).status_code == 202
    until(lambda: len(up_calls(h)) == 1)
    busy = {"error": "stack slow-a is already being updated"}
    for res in [
        a.post("/admin/stacks/slow-a/down", {}), a.put("/admin/stacks/slow-a/compose", {"content": "services: {}\n"}),
        a.delete("/admin/stacks/slow-a/compose"), a.post("/admin/stacks/slow-a/up", {}),
    ]:
        assert [res.status_code, res.json()] == [409, busy]
    h.plugin.dispose()


def test_l4_at_most_5_compose_processes_run_outside_operations_the_others_wait(env: Env) -> None:
    root = env.folder()
    log = os.path.join(root, "concurrency.log")
    script = write_script(
        os.path.join(root, "cli"),
        f"#!/bin/sh\ncase \"$*\" in *version*) echo v5.7.1; exit 0;; esac\ncase \"$*\" in *json*) echo '{{\"services\":{{}}}}'; exit 0;; esac\necho s >> {log}\nsleep 0.5\necho e >> {log}\nexit 0\n",
    )
    a = env.start(settings={"compose_roots": [root], "compose_command": script})
    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(lambda i: a.put(f"/admin/stacks/n{i}/compose", {"content": "services: {}\n"}), range(8)))
    assert [r.status_code for r in results] == [200] * 8
    running = 0
    peak = 0
    with open(log, encoding="utf-8") as handle:
        for line in [x for x in handle.read().split("\n") if x]:
            running += 1 if line == "s" else -1
            peak = max(peak, running)
    assert peak > 1
    assert peak <= 5


# -- L6 ----------------------------------------------------------------------------------------------------------------


def test_l6_a_root_that_is_a_link_file_and_the_working_folder_are_real_paths(env: Env) -> None:
    real = env.folder()
    link = os.path.join(env.folder(), "link")
    os.symlink(real, link)
    stack_file(real, "app")
    a = env.start(settings={"compose_roots": [link]})
    assert a.post("/admin/stacks/app/up", {}).status_code == 202
    wait_op(a, "op-1")
    call = up_calls(a.h)[0]
    assert own(call)[2] == f"--project-directory={os.path.join(real, 'app')}"
    assert call.cwd == os.path.join(real, "app")


# -- L7 ----------------------------------------------------------------------------------------------------------------


def test_l7_dispose_kills_a_running_up_the_operation_fails_nothing_keeps_running(env: Env) -> None:
    import time

    root = env.folder()
    stack_file(root, "slow-b")
    a = env.start(settings={"compose_roots": [root]})
    h = a.h
    env.disposables.append(h.plugin.dispose)
    up = a.post("/admin/stacks/slow-b/up", {})
    assert up.status_code == 202
    until(lambda: len(up_calls(h)) == 1)
    started = time.monotonic()
    h.plugin.dispose()
    op = wait_op(a, up.json()["operation"]["id"])
    assert op["state"] == "failed"
    assert time.monotonic() - started < 10


# -- E1 ----------------------------------------------------------------------------------------------------------------


def test_e1_docker_host_name_exec_container_takes_the_host_from_before_exec_when_none_follows_the_container(env: Env) -> None:
    a = env.start()
    h = a.h
    h.settings.hosts = {"prod": {"endpoint": h.engine.endpoint}}
    missing = run_command(h.client, h.cli, "docker --host nohost exec web", output_version=2)
    assert "nohost" in json.dumps(missing.body["outputs"])
    known = run_command(h.client, h.cli, "docker --host prod exec web", output_version=2)
    assert "This command opens an interactive session (web)" in json.dumps(known.body["outputs"])
    # a --host after exec still wins
    after = run_command(h.client, h.cli, "docker --host nohost exec --host prod web", output_version=2)
    assert "This command opens an interactive session (web)" in json.dumps(after.body["outputs"])


# -- the temp file of config --quiet is not shown ----------------------------------------------------------------------


def test_the_temp_file_of_config_quiet_is_not_shown_composes_message_names_compose_yaml_not_the_servers_temp_path_as_given_and_real(env: Env) -> None:
    real = env.folder()
    link = os.path.join(env.folder(), "link")
    os.symlink(real, link)
    script = write_script(
        os.path.join(real, "cli"),
        "#!/bin/sh\ncase \"$*\" in *version*) echo v5.7.1; exit 0;; esac\n"
        'f="${@#--file=}"\n'
        'for a in "$@"; do case "$a" in --file=*) f="${a#--file=}";; esac; done\n'
        'echo "failed to parse $f: yaml: line 4: bad" >&2\n'
        'echo "again $f" >&2\n'
        "exit 1\n",
    )
    a = env.start(settings={"compose_roots": [link], "compose_command": script})
    res = a.put("/admin/stacks/bad/compose", {"content": "x: 1\n"})
    assert res.status_code == 400
    # the 400 carries only compose's first line
    assert res.json()["error"] == "failed to parse compose.yaml: yaml: line 4: bad"
    assert ".qcli-" not in res.json()["error"]
