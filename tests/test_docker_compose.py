"""Compose support of the Docker plugin against the fake compose CLI (``plugins/docker/fixtures/compose/fake-compose.sh``):
discovery of stacks under ``compose_roots``, the compose-file rule and the path attacks on it, ``GET /compose``, the write,
``up`` (an operation with a log), compose ``down``, deleting the file, the refusals, the audit, permissions and commands
(the Python port of ``docker-compose.test.ts``)."""

from __future__ import annotations

import json
import os
import re
import shutil
import tempfile
import time
from typing import Any, Callable, Iterator, Optional

import pytest

from qodalis_server_docker import read_docker_settings

from .command_helpers import add_users, protect, run_command
from .docker_helpers import DOCKER, FAKE_COMPOSE, start_docker, until


class Stack:
    """A started Docker server and its REST helpers (paths relative to the plugin's route)."""

    def __init__(self, h: Any) -> None:
        self.h = h

    def request(self, method: str, path: str, body: Any = None, token: Optional[str] = None) -> Any:
        kwargs: dict[str, Any] = {"headers": {"Authorization": f"Bearer {token}"} if token else {}}
        if body is not None:
            kwargs["json"] = body
        return self.h.client.request(method, f"{DOCKER}{path}", **kwargs)

    def get(self, path: str) -> Any:
        return self.request("GET", path)

    def post(self, path: str, body: Any = None) -> Any:
        return self.request("POST", path, body)

    def put(self, path: str, body: Any = None) -> Any:
        return self.request("PUT", path, body)

    def delete(self, path: str) -> Any:
        return self.request("DELETE", path)


class Env:
    def __init__(self) -> None:
        self.harnesses: list[Any] = []
        self.disposables: list[Callable[[], None]] = []

    def start(self, **options: Any) -> Stack:
        h = start_docker(**options)
        self.harnesses.append(h)
        return Stack(h)

    def folder(self) -> str:
        directory = os.path.realpath(tempfile.mkdtemp(prefix="qd-cmp-"))
        self.disposables.append(lambda: shutil.rmtree(directory, ignore_errors=True))
        return directory

    def cleanup(self) -> None:
        while self.disposables:
            self.disposables.pop()()
        while self.harnesses:
            self.harnesses.pop().close()


@pytest.fixture()
def env() -> Iterator[Env]:
    e = Env()
    yield e
    e.cleanup()


def stack_file(root: str, name: str, file: str = "compose.yaml", content: str = "services: {}\n") -> str:
    os.makedirs(os.path.join(root, name), exist_ok=True)
    path = os.path.join(root, name, file)
    with open(path, "w", encoding="utf-8") as handle:
        handle.write(content)
    return path


def write(path: str, content: str) -> None:
    with open(path, "w", encoding="utf-8") as handle:
        handle.write(content)


def read(path: str) -> str:
    with open(path, encoding="utf-8") as handle:
        return handle.read()


def wait_op(s: Stack, op_id: str) -> Any:
    until(lambda: s.get(f"/operations/{op_id}").json()["operation"]["state"] != "running")
    return s.get(f"/operations/{op_id}").json()["operation"]


class _Like:
    """Equal to a string that matches the pattern (the private file of an ``up`` has a random folder)."""

    def __init__(self, pattern: str) -> None:
        self.pattern = pattern

    def __eq__(self, other: object) -> bool:
        return isinstance(other, str) and re.search(self.pattern, other) is not None

    def __repr__(self) -> str:
        return f"<like {self.pattern}>"


def up_args(project: str, file: str) -> list[Any]:
    """``up`` runs the checked configuration from a private temp file, with the stack's folder (the compose file's own folder) as
    project directory and no .env."""
    return [
        f"--project-name={project}", _Like(r"plugin-data/docker/tmp/c-[^/]+/compose\.json$"), f"--project-directory={os.path.dirname(file)}", "--env-file=/dev/null",
        "up", "-d", "--remove-orphans",
    ]


def own(call: Any) -> list[str]:
    """The arguments of a call without the leading ``--host <engine>`` the tests' TCP (or temporary unix) host adds."""
    return call.args[2:] if call.args[:1] == ["--host"] else call.args


def calls_with(h: Any, word: str) -> list[Any]:
    return [c for c in h.compose_calls() if word in c.args]


def contains(actual: Any, expected: Any) -> bool:
    """``toMatchObject``: every key of ``expected`` is in ``actual`` with an equal (or, for dicts, matching) value."""
    if isinstance(expected, dict):
        return isinstance(actual, dict) and all(k in actual and contains(actual[k], v) for k, v in expected.items())
    return actual == expected


def assert_match(actual: Any, expected: Any) -> None:
    assert contains(actual, expected), f"{actual!r} does not match {expected!r}"


def make_cli(env: Env, body: str) -> str:
    """A compose CLI of the tests: answers ``version``, and runs ``body`` for every other call."""
    path = os.path.join(env.folder(), "compose-cli")
    write(path, f'#!/bin/sh\ncase "$*" in *version*) echo v5.7.1; exit 0;; esac\n{body}\n')
    os.chmod(path, 0o755)
    return path


# -- compose settings --------------------------------------------------------------------------------------------------


def test_compose_command_default_docker_compose_and_compose_timeout_seconds_10_3600_default_900_are_read_as_such() -> None:
    d = read_docker_settings(lambda k: None)
    assert (d.compose_command, d.compose_timeout_seconds) == ("docker compose", 900)
    v = {"composeCommand": " docker-compose ", "composeTimeoutSeconds": 5}
    s = read_docker_settings(lambda k: v.get(k))
    assert (s.compose_command, s.compose_timeout_seconds) == ("docker-compose", 900)
    assert read_docker_settings(lambda k: {"composeTimeoutSeconds": 99999}.get(k)).compose_timeout_seconds == 3600


# -- GET /compose ------------------------------------------------------------------------------------------------------


def test_says_whether_the_cli_answers_version_short_with_its_version_and_the_roots_cached_for_60_s(env: Env) -> None:
    s = env.start()
    h = s.h
    res = s.get("/compose")
    assert res.status_code == 200
    assert res.json() == {"available": True, "version": "v5.7.1", "roots": [h.compose_root], "bindMounts": [], "allowPrivileged": False}
    assert s.get("/compose").status_code == 200
    versions = calls_with(h, "version")
    assert len(versions) == 1
    assert own(versions[0]) == ["version", "--short"]


def test_a_cli_that_cannot_be_started_and_empty_roots_say_so(env: Env) -> None:
    s = env.start(settings={"compose_command": "/nonexistent/docker compose"})
    h = s.h
    assert s.get("/compose").json() == {"available": False, "roots": [h.compose_root], "error": "the docker compose CLI was not found on this server", "bindMounts": [], "allowPrivileged": False}
    h.settings.compose_command = "/nonexistent/other"
    h.settings.compose_roots = []
    assert s.get("/compose").json() == {"available": False, "roots": [], "error": "no composeRoots are set", "bindMounts": [], "allowPrivileged": False}


def test_needs_docker_read_only(env: Env) -> None:
    s = env.start(settings={"allow_unprotected": False}, protect=protect)
    tokens = add_users(s.h.client, {"reader": ["commands:execute", "docker:read"]})
    assert s.request("GET", "/compose", token=tokens["reader"]).status_code == 200


# -- stacks of the roots -----------------------------------------------------------------------------------------------


def test_a_folder_directly_under_a_root_with_one_of_the_four_files_and_a_valid_name_is_a_down_stack_the_first_file_name_wins(env: Env) -> None:
    root = env.folder()
    stack_file(root, "alpha", "compose.yml", "services:\n  a:\n    image: a\n")
    stack_file(root, "beta", "docker-compose.yaml")
    stack_file(root, "both", "docker-compose.yml", "second: 1\n")
    stack_file(root, "both", "compose.yaml", "first: 1\n")
    stack_file(root, "Bad_Name", "compose.yaml")  # not a valid name
    stack_file(root, "other", "readme.yaml")  # not one of the four
    os.mkdir(os.path.join(root, "empty"))
    os.makedirs(os.path.join(root, "deep", "nested"))
    write(os.path.join(root, "deep", "nested", "compose.yaml"), "x: 1\n")  # only immediate sub-folders count
    s = env.start(settings={"compose_roots": [root]})
    res = s.get("/stacks")
    assert res.status_code == 200
    stacks = [x for x in res.json()["stacks"] if x["state"] == "down"]
    assert [x["name"] for x in stacks] == ["alpha", "beta", "both"]
    assert stacks[0] == {
        "name": "alpha", "state": "down", "containers": 0, "running": 0, "services": [], "workingDir": os.path.join(root, "alpha"),
        "configFiles": [os.path.join(root, "alpha", "compose.yml")], "composeFile": os.path.join(root, "alpha", "compose.yml"),
        "editable": True,
    }
    assert stacks[2]["composeFile"] == os.path.join(root, "both", "compose.yaml")
    one = s.get("/stacks/alpha")
    assert one.status_code == 200
    assert_match(one.json(), {
        "host": "local", "containers": [], "stack": {"name": "alpha", "state": "down"},
        "composeFile": {"path": os.path.join(root, "alpha", "compose.yml"), "content": "services:\n  a:\n    image: a\n"},
    })
    assert s.get("/stacks/nope").status_code == 404


def test_with_several_roots_the_first_wins_at_most_200_sub_folders_per_root_are_looked_at(env: Env) -> None:
    a = env.folder()
    b = env.folder()
    stack_file(a, "dup", "compose.yaml", "from: a\n")
    stack_file(b, "dup", "compose.yaml", "from: b\n")
    stack_file(b, "only-b")
    s = env.start(settings={"compose_roots": [a, b]})
    assert s.get("/stacks/dup").json()["composeFile"]["content"] == "from: a\n"
    assert s.get("/stacks/only-b").json()["stack"]["state"] == "down"
    many = env.folder()
    for i in range(205):
        stack_file(many, f"s{i:03d}")
    t = env.start(settings={"compose_roots": [many]})
    names = [x["name"] for x in t.get("/stacks").json()["stacks"] if x["state"] == "down"]
    assert len(names) == 200
    assert "s204" not in names


def test_a_stack_with_containers_has_the_file_of_its_label_unix_socket_host_or_of_the_roots_down_is_not_its_state(env: Env) -> None:
    s = env.start(unix=True)
    h = s.h
    stacks = s.get("/stacks")
    assert stacks.status_code == 200
    shop = next(x for x in stacks.json()["stacks"] if x["name"] == "shop")
    assert_match(shop, {"state": "partial", "composeFile": f"{h.compose_root}/shop/docker-compose.yml"})
    assert next(x for x in s.get("/stacks").json()["stacks"] if x["name"] == "jobs")["composeFile"] is None
    analytics = next(x for x in s.get("/stacks").json()["stacks"] if x["name"] == "analytics")
    assert_match(analytics, {"state": "down", "composeFile": f"{h.compose_root}/analytics/compose.yaml"})


def test_the_path_attacks_of_the_compose_file_rule_apply_to_the_sub_folders_of_the_roots__links_out_of_the_root_files_that_are_too_big_other_extensions_and_empty_roots_are_not_stacks(env: Env) -> None:
    root = env.folder()
    outside = env.folder()
    write(os.path.join(outside, "secret.yaml"), "password: hunter2\n")
    os.mkdir(os.path.join(outside, "dir"))
    write(os.path.join(outside, "dir", "compose.yaml"), "x: 1\n")
    os.mkdir(os.path.join(root, "linkfile"))
    os.symlink(os.path.join(outside, "secret.yaml"), os.path.join(root, "linkfile", "compose.yaml"))
    os.symlink(os.path.join(outside, "dir"), os.path.join(root, "linkdir"))
    stack_file(root, "big", "compose.yaml", "x" * (256 * 1024 + 1))
    os.makedirs(os.path.join(root, "asdir", "compose.yaml"))
    stack_file(root, "good")
    sibling = f"{root}-sibling"
    stack_file(sibling, "inside")
    env.disposables.append(lambda: shutil.rmtree(sibling, ignore_errors=True))
    s = env.start(settings={"compose_roots": [root]})
    names = [x["name"] for x in s.get("/stacks").json()["stacks"] if x["state"] == "down"]
    assert names == ["good"]
    for name in ("linkfile", "linkdir", "big", "asdir", "inside"):
        assert s.get(f"/stacks/{name}").status_code == 404, name
    none = env.start(settings={"compose_roots": []})
    assert [x for x in none.get("/stacks").json()["stacks"] if x["state"] == "down"] == []


# -- PUT /admin/stacks/:name/compose -----------------------------------------------------------------------------------


def test_a_new_stack_the_folder_and_compose_yaml_under_the_first_root_validated_with_config_quiet_on_a_temp_file_in_the_same_folder(env: Env) -> None:
    root = env.folder()
    s = env.start(settings={"compose_roots": [root]})
    h = s.h
    content = "services:\n  web:\n    image: nginx\n"
    res = s.put("/admin/stacks/newapp/compose", {"content": content})
    assert res.status_code == 200
    body = res.json()
    assert body["composeFile"] == {"path": os.path.join(root, "newapp", "compose.yaml"), "content": content}
    assert_match(body["stack"], {"name": "newapp", "state": "down", "composeFile": os.path.join(root, "newapp", "compose.yaml")})
    assert read(os.path.join(root, "newapp", "compose.yaml")) == content
    config = calls_with(h, "config")[0]
    assert config.cwd == os.path.join(root, "newapp")
    assert own(config)[0] == "--project-name=newapp"
    assert re.match(f"^--file={re.escape(os.path.join(root, 'newapp'))}/\\.qd-newapp-", own(config)[1])
    assert own(config)[2:] == ["config", "--quiet"]
    assert sorted(os.listdir(os.path.join(root, "newapp"))) == ["compose.yaml"]  # no temp file left
    assert s.get("/stacks/newapp").json()["composeFile"]["content"] == content


def test_an_existing_file_is_replaced_in_place_the_label_file_under_a_root_else_the_rules_file(env: Env) -> None:
    s = env.start(unix=True)
    h = s.h
    assert s.put("/admin/stacks/shop/compose", {"content": "services:\n  web:\n    image: nginx:1.28\n"}).status_code == 200
    assert "nginx:1.28" in read(os.path.join(h.compose_root, "shop", "docker-compose.yml"))
    assert sorted(os.listdir(os.path.join(h.compose_root, "shop"))) == ["docker-compose.yml"]
    assert s.put("/admin/stacks/analytics/compose", {"content": "services: {}\n"}).status_code == 200
    assert read(os.path.join(h.compose_root, "analytics", "compose.yaml")) == "services: {}\n"


def test_an_invalid_file_is_400_with_composes_message_and_nothing_changes_no_file_no_folder_no_temp_file(env: Env) -> None:
    root = env.folder()
    s = env.start(settings={"compose_roots": [root]})
    bad = s.put("/admin/stacks/broken/compose", {"content": "services:\n  web:\n    image: INVALID\n"})
    assert [bad.status_code, bad.json()] == [400, {"error": "services.web.image must be a string: INVALID"}]
    assert not os.path.exists(os.path.join(root, "broken"))
    stack_file(root, "kept", "compose.yaml", "old: 1\n")
    assert s.put("/admin/stacks/kept/compose", {"content": "INVALID"}).status_code == 400
    assert read(os.path.join(root, "kept", "compose.yaml")) == "old: 1\n"
    assert sorted(os.listdir(os.path.join(root, "kept"))) == ["compose.yaml"]


def test_validates_the_name_and_the_content_too_large_is_400(env: Env) -> None:
    root = env.folder()
    s = env.start(settings={"compose_roots": [root]})
    for name in ("Bad", "-x", "a" * 64, "a.b"):
        res = s.put(f"/admin/stacks/{name}/compose", {"content": "services: {}\n"})
        assert [res.status_code, res.json()] == [400, {"error": "invalid stack name"}], name
    assert s.put("/admin/stacks/ok/compose", {}).json()["error"] == "content must be the compose file as text"
    assert s.put("/admin/stacks/ok/compose", {"content": 5}).status_code == 400
    big = s.put("/admin/stacks/ok/compose", {"content": "a: 1\n" * 60_000})
    assert [big.status_code, big.json()] == [400, {"error": "the compose file is too large (256 KB at most)"}]
    assert sorted(os.listdir(root)) == []


def test_never_writes_through_a_link_a_symlinked_target_or_folder_is_refused_nothing_outside_the_root_changes(env: Env) -> None:
    root = env.folder()
    outside = env.folder()
    write(os.path.join(outside, "target.yaml"), "keep: me\n")
    os.mkdir(os.path.join(root, "linked"))
    os.symlink(os.path.join(outside, "target.yaml"), os.path.join(root, "linked", "compose.yaml"))
    os.symlink(outside, os.path.join(root, "folderlink"))
    s = env.start(settings={"compose_roots": [root]})
    # the link points out of the root, so the stack has no file by the rule and the target would be the link
    a = s.put("/admin/stacks/linked/compose", {"content": "services: {}\n"})
    assert [a.status_code, a.json().get("error")] == [400, "the compose file is a symbolic link"]
    b = s.put("/admin/stacks/folderlink/compose", {"content": "services: {}\n"})
    assert b.status_code == 400
    assert read(os.path.join(outside, "target.yaml")) == "keep: me\n"
    assert sorted(os.listdir(outside)) == ["target.yaml"]


def test_a_stack_inside_a_link_free_folder_whose_real_path_is_under_the_root_is_fine_refused_without_roots_without_the_cli_in_read_only_mode(env: Env) -> None:
    s = env.start()
    h = s.h
    h.settings.read_only = True
    assert s.put("/admin/stacks/x/compose", {"content": "services: {}\n"}).json() == {"error": "the Docker plugin is read-only"}
    h.settings.read_only = False
    h.settings.compose_roots = []
    assert s.put("/admin/stacks/x/compose", {"content": "services: {}\n"}).json() == {"error": "no composeRoots are set"}
    h.settings.compose_roots = [h.compose_root]
    h.settings.compose_command = "/nonexistent/docker compose"
    res = s.put("/admin/stacks/x/compose", {"content": "services: {}\n"})
    assert [res.status_code, res.json()] == [409, {"error": "the docker compose CLI was not found on this server"}]


def test_is_audited_docker_stack_compose_write_without_the_content_refusals_too(env: Env) -> None:
    s = env.start()
    h = s.h
    assert s.put("/admin/stacks/audited/compose", {"content": "services:\n  secret: here\n"}).status_code == 200
    assert len(h.audit) == 1
    assert_match(h.audit[0], {
        "event": "docker.stack.compose.write", "target": "docker:local/stack/audited", "details": "write the compose file of stack audited",
        "properties": {"host": "local", "stack": "audited", "file": os.path.join(h.compose_root, "audited", "compose.yaml")},
    })
    assert "secret" not in json.dumps(h.audit)
    h.settings.read_only = True
    s.put("/admin/stacks/audited/compose", {"content": "services: {}\n"})
    assert_match(h.audit[1], {"event": "docker.stack.compose.write", "properties": {"error": "the Docker plugin is read-only"}})


# -- POST /admin/stacks/:name/up ---------------------------------------------------------------------------------------


def test_202_with_a_stack_up_operation_runs_compose_up_d_remove_orphans_in_the_files_folder_with_the_environment_of_the_contract_log_and_message(env: Env) -> None:
    s = env.start()
    h = s.h
    res = s.post("/admin/stacks/analytics/up", {})
    assert res.status_code == 202
    assert_match(res.json()["operation"], {"id": "op-1", "kind": "stack-up", "title": "Deploy stack analytics", "state": "running", "host": "local", "log": [], "progress": None})
    op = wait_op(s, "op-1")
    assert_match(op, {
        "state": "done", "message": " Container analytics-web  Started",
        "log": [" Container analytics-web  Creating", " Container analytics-web  Created", " Container analytics-web  Started"],
    })
    call = calls_with(h, "up")[0]
    assert own(call) == up_args("analytics", os.path.join(h.compose_root, "analytics", "compose.yaml"))
    assert call.cwd == os.path.realpath(os.path.join(h.compose_root, "analytics"))
    assert_match(call.env, {"NO_COLOR": "1", "COMPOSE_INTERACTIVE_NO_CLI": "1", "COMPOSE_MENU": "false"})


def test_pull_adds_pull_always_a_failed_run_is_failed_with_compose_exited_with_code_n_and_its_output_ansi_codes_are_stripped_and_long_lines_cut_at_most_200_lines(env: Env) -> None:
    s = env.start()
    h = s.h
    stack_file(h.compose_root, "fail-one")
    stack_file(h.compose_root, "ansi-one")
    stack_file(h.compose_root, "many-one")
    assert s.post("/admin/stacks/analytics/up", {"pull": True}).status_code == 202
    wait_op(s, "op-1")
    assert own(calls_with(h, "up")[0]) == [*up_args("analytics", os.path.join(h.compose_root, "analytics", "compose.yaml")), "--pull", "always"]
    assert s.post("/admin/stacks/fail-one/up", {}).status_code == 202
    failed = wait_op(s, "op-2")
    assert_match(failed, {"state": "failed", "error": "compose exited with code 1", "log": [" Container fail-one-web  Creating", "Error: boom"], "message": "Error: boom"})
    assert s.post("/admin/stacks/ansi-one/up", {}).status_code == 202
    ansi = wait_op(s, "op-3")
    assert ansi["log"][0] == " Container ansi-one-web  Created"
    assert ansi["log"][1] == "x" * 2000 + "…"
    assert s.post("/admin/stacks/many-one/up", {}).status_code == 202
    many = wait_op(s, "op-4")
    assert len(many["log"]) == 200
    assert [many["log"][0], many["log"][-1], many["message"]] == ["line 51", "line 250", "line 250"]


def test_the_time_limit_kills_the_process_failed_compose_did_not_finish_in_n_s(env: Env) -> None:
    s = env.start(testing={"compose_timeout_seconds": 0.4})
    stack_file(s.h.compose_root, "slow-one")
    started = time.monotonic()
    assert s.post("/admin/stacks/slow-one/up", {}).status_code == 202
    op = wait_op(s, "op-1")
    assert_match(op, {"state": "failed", "error": "compose did not finish in 0.4 s"})
    assert time.monotonic() - started < 5  # not the 30 s the fake sleeps


def test_a_stack_has_at_most_one_running_up_409_the_others_are_free_it_counts_towards_the_5_running_operations(env: Env) -> None:
    s = env.start(testing={"compose_timeout_seconds": 2.5})
    for n in ("slow-a", "slow-b", "slow-c", "slow-d", "slow-e", "slow-f"):
        stack_file(s.h.compose_root, n)
    assert s.post("/admin/stacks/slow-a/up", {}).status_code == 202
    again = s.post("/admin/stacks/slow-a/up", {})
    assert [again.status_code, again.json()] == [409, {"error": "stack slow-a is already being updated"}]
    for n in ("slow-b", "slow-c", "slow-d", "slow-e"):
        assert s.post(f"/admin/stacks/{n}/up", {}).status_code == 202
    sixth = s.post("/admin/stacks/slow-f/up", {})
    assert [sixth.status_code, sixth.json()] == [409, {"error": "too many operations are running (5 at most)"}]
    until(lambda: all(o["state"] != "running" for o in s.get("/operations").json()["operations"]), 5)
    assert s.post("/admin/stacks/slow-a/up", {}).status_code == 202  # free again


def test_a_stack_without_a_file_is_400_file_serves_a_stack_without_one_by_the_rule_and_must_pass_the_checks_a_stack_with_one_ignores_it(env: Env) -> None:
    s = env.start()
    h = s.h
    assert s.post("/admin/stacks/nofile/up", {}).json() == {"error": "stack nofile has no compose file under composeRoots"}
    custom = os.path.join(h.compose_root, "custom", "my.yml")
    os.mkdir(os.path.join(h.compose_root, "custom"))
    write(custom, "services: {}\n")
    assert s.post("/admin/stacks/nofile/up", {"file": custom}).status_code == 202
    wait_op(s, "op-1")
    assert own(calls_with(h, "up")[0]) == up_args("nofile", custom)
    outside = env.folder()
    write(os.path.join(outside, "x.yaml"), "services: {}\n")
    for file in (os.path.join(outside, "x.yaml"), "relative.yaml", "/etc/passwd", os.path.join(h.compose_root, "..", "x.yaml"), f"{h.compose_root}/custom/missing.yml"):
        res = s.post("/admin/stacks/nofile/up", {"file": file})
        assert [res.status_code, res.json()] == [400, {"error": "file must be a compose file under composeRoots"}], file
    assert s.post("/admin/stacks/nofile/up", {"file": 5}).status_code == 400
    assert s.post("/admin/stacks/nofile/up", {"pull": "yes"}).json() == {"error": "pull must be true or false"}
    assert s.post("/admin/stacks/Bad/up", {}).json() == {"error": "invalid stack name"}
    assert s.post("/admin/stacks/analytics/up", {"file": custom}).status_code == 202
    wait_op(s, "op-2")
    assert own(calls_with(h, "up")[-1])[2] == f"--project-directory={os.path.join(h.compose_root, 'analytics')}"


def test_a_stack_with_a_protected_container_running_or_not_or_a_hidden_one_is_409_nothing_runs_audited(env: Env) -> None:
    protected_db = env.start(settings={"protect": ["db"]})
    a = protected_db.post("/admin/stacks/shop/up", {})
    assert [a.status_code, a.json()] == [409, {"error": "container db is protected"}]
    assert calls_with(protected_db.h, "up") == []
    assert_match(protected_db.h.audit[0], {"event": "docker.stack.up", "properties": {"error": "container db is protected"}})
    stopped = env.start(settings={"protect": ["worker"]})
    stack_file(stopped.h.compose_root, "jobs")
    assert stopped.post("/admin/stacks/jobs/up", {}).json() == {"error": "container worker is protected"}
    hidden = env.start(settings={"hide": ["cache"]})
    c = hidden.post("/admin/stacks/shop/up", {})
    assert [c.status_code, c.json()] == [409, {"error": "stack shop has containers this plugin may not change"}]


def test_is_refused_in_read_only_mode_without_the_cli_and_without_roots_the_sign_in_rule_holds(env: Env) -> None:
    s = env.start()
    h = s.h
    h.settings.read_only = True
    assert s.post("/admin/stacks/analytics/up", {}).json() == {"error": "the Docker plugin is read-only"}
    h.settings.read_only = False
    h.settings.compose_command = "/nonexistent/docker compose"
    assert s.post("/admin/stacks/analytics/up", {}).json() == {"error": "the docker compose CLI was not found on this server"}
    h.settings.allow_unprotected = False
    assert s.post("/admin/stacks/analytics/up", {}).status_code == 403


def test_is_audited_when_it_ends_docker_stack_up_with_the_file_not_the_log_a_failure_carries_the_error_the_bus_gets_the_operation_with_its_log(env: Env) -> None:
    s = env.start()
    h = s.h
    stack_file(h.compose_root, "fail-audit")
    assert s.post("/admin/stacks/analytics/up", {}).status_code == 202
    wait_op(s, "op-1")
    assert s.post("/admin/stacks/fail-audit/up", {}).status_code == 202
    wait_op(s, "op-2")
    until(lambda: len(h.audit) == 2)
    assert_match(h.audit[0], {
        "event": "docker.stack.up", "target": "docker:local/stack/analytics", "details": "deploy stack analytics",
        "properties": {"host": "local", "stack": "analytics", "pull": False, "file": os.path.join(h.compose_root, "analytics", "compose.yaml")},
    })
    assert_match(h.audit[1], {"event": "docker.stack.up", "properties": {"error": "compose exited with code 1"}})
    published = [_event_data(e) for e in h.events if _event_type(e) == "docker:operation"]
    assert any(o["kind"] == "stack-up" and o["state"] == "done" and len(o["log"]) == 3 for o in published)


def _event_type(event: Any) -> Any:
    return event.get("type") if isinstance(event, dict) else getattr(event, "type", None)


def _event_data(event: Any) -> Any:
    return event.get("data") if isinstance(event, dict) else getattr(event, "data", None)


# -- compose down and deleting the file --------------------------------------------------------------------------------


def test_a_stack_with_a_file_goes_down_through_the_cli_down_volumes_with_volumes_the_answer_lists_what_the_engine_no_longer_has(env: Env) -> None:
    s = env.start()
    h = s.h
    res = s.post("/admin/stacks/shop/down", {"volumes": True})
    assert res.status_code == 200
    assert res.json() == {"ok": True, "removedContainers": ["cache", "db", "web"], "removedNetworks": ["shop_default"], "errors": []}
    call = calls_with(h, "down")[0]
    assert own(call) == ["--project-name=shop", f"--file={os.path.join(h.compose_root, 'shop', 'docker-compose.yml')}", "down", "--volumes"]
    assert call.cwd == os.path.realpath(os.path.join(h.compose_root, "shop"))
    assert len(h.engine.calls("DELETE", "/containers/")) == 0  # not the Engine API way
    assert_match(h.audit[0], {"event": "docker.stack.down", "properties": {"stack": "shop", "compose": True, "volumes": True, "removedContainers": 3, "removedNetworks": 1}})
    assert s.post("/admin/stacks/shop/down", {"volumes": "yes"}).status_code == 400


def test_without_volumes_the_call_has_no_volumes_a_stack_without_a_file_uses_the_engine_api_way(env: Env) -> None:
    s = env.start()
    h = s.h
    assert s.post("/admin/stacks/shop/down", {}).status_code == 200
    assert own(calls_with(h, "down")[0]) == ["--project-name=shop", f"--file={os.path.join(h.compose_root, 'shop', 'docker-compose.yml')}", "down"]
    jobs = env.start()
    assert jobs.post("/admin/stacks/jobs/down", {}).status_code == 200
    assert len(calls_with(jobs.h, "down")) == 0
    assert len(jobs.h.engine.calls("DELETE", "/containers/")) > 0


def test_a_cli_that_fails_leaves_ok_false_and_the_exit_code_in_errors_one_over_its_limit_is_504_killed_with_its_children(env: Env) -> None:
    failing = env.start(settings={"compose_command": make_cli(env, "exit 3")})
    res = failing.post("/admin/stacks/shop/down", {})
    assert res.status_code == 200
    assert res.json() == {"ok": False, "removedContainers": [], "removedNetworks": [], "errors": ["compose exited with code 3"]}
    slow = env.start(settings={"compose_command": make_cli(env, "sleep 30; exit 0")}, testing={"compose_down_timeout_seconds": 0.3})
    started = time.monotonic()
    t = slow.post("/admin/stacks/shop/down", {})
    assert [t.status_code, t.json()] == [504, {"error": "compose down did not finish in 0.3 s"}]
    assert time.monotonic() - started < 5


def test_a_protected_running_or_not_or_hidden_container_refuses_the_whole_down_with_409_a_down_stack_is_taken_down_too(env: Env) -> None:
    p = env.start(settings={"protect": ["db"]})
    assert p.post("/admin/stacks/shop/down", {}).json() == {"error": "container db is protected"}
    assert calls_with(p.h, "down") == []
    hidden = env.start(settings={"hide": ["cache"]})
    assert hidden.post("/admin/stacks/shop/down", {}).json() == {"error": "stack shop has containers this plugin may not change"}
    s = env.start()
    h = s.h
    assert s.post("/admin/stacks/analytics/down", {}).json() == {"ok": True, "removedContainers": [], "removedNetworks": [], "errors": []}
    assert own(calls_with(h, "down")[0])[:1] == ["--project-name=analytics"]


def test_delete_compose_removes_the_file_not_the_folder_of_a_down_stack_a_stack_with_containers_is_409_none_is_404_read_only_and_unavailable_are_refused_audited(env: Env) -> None:
    s = env.start()
    h = s.h
    res = s.delete("/admin/stacks/analytics/compose")
    assert res.status_code == 200
    assert res.json() == {"ok": True}
    assert not os.path.exists(os.path.join(h.compose_root, "analytics", "compose.yaml"))
    assert os.path.exists(os.path.join(h.compose_root, "analytics"))
    assert_match(h.audit[0], {
        "event": "docker.stack.compose.remove", "target": "docker:local/stack/analytics",
        "properties": {"stack": "analytics", "file": os.path.join(h.compose_root, "analytics", "compose.yaml")},
    })
    again = s.delete("/admin/stacks/analytics/compose")
    assert [again.status_code, again.json()] == [404, {"error": "stack analytics has no compose file under composeRoots"}]
    busy = s.delete("/admin/stacks/shop/compose")
    assert [busy.status_code, busy.json()] == [409, {"error": "stack shop still has containers"}]
    assert os.path.exists(os.path.join(h.compose_root, "shop", "docker-compose.yml"))
    h.settings.read_only = True
    assert s.delete("/admin/stacks/analytics/compose").json() == {"error": "the Docker plugin is read-only"}
    h.settings.read_only = False
    h.settings.compose_roots = []
    assert s.delete("/admin/stacks/analytics/compose").json() == {"error": "no composeRoots are set"}


def test_a_stack_whose_only_containers_are_hidden_still_has_containers_for_the_delete(env: Env) -> None:
    s = env.start(settings={"hide": ["cache", "db", "web"]})
    assert s.delete("/admin/stacks/shop/compose").status_code == 409
    assert os.path.exists(os.path.join(s.h.compose_root, "shop", "docker-compose.yml"))


# -- the CLI is started safely -----------------------------------------------------------------------------------------


def test_without_a_shell_a_path_with_spaces_and_shell_characters_stays_one_argument_and_nothing_is_executed(env: Env) -> None:
    root = env.folder()
    marker = os.path.join(root, "pwned")
    directory = os.path.join(root, "sp ace;touch pwned")
    os.mkdir(directory)
    write(os.path.join(directory, "f $(touch pwned).yaml"), "services: {}\n")
    s = env.start(settings={"compose_roots": [root]})
    assert s.post("/admin/stacks/safe/up", {"file": os.path.join(directory, "f $(touch pwned).yaml")}).status_code == 202
    wait_op(s, "op-1")
    up = calls_with(s.h, "up")[0]
    assert own(up) == up_args("safe", os.path.join(directory, "f $(touch pwned).yaml"))
    assert up.cwd == directory
    assert not os.path.exists(marker)


def test_a_tcp_host_is_passed_as_host_before_the_compose_words_docker_compose_gets_docker_host_and_refuses_a_tls_host(env: Env) -> None:
    root = env.folder()
    script = os.path.join(root, "docker-compose")
    # a wrapper named docker-compose: it records through the fake
    write(script, f'#!/bin/sh\nexec {FAKE_COMPOSE} "$@"\n')
    os.chmod(script, 0o755)
    tcp = env.start(settings={"compose_roots": [root]})
    stack_file(root, "one")
    tcp.h.settings.compose_command = f"{FAKE_COMPOSE} compose"
    assert tcp.post("/admin/stacks/one/up", {}).status_code == 202
    until(lambda: len(calls_with(tcp.h, "up")) > 0)
    call = calls_with(tcp.h, "up")[0]
    assert call.args[:3] == ["--host", tcp.h.engine.endpoint, "compose"]
    # docker-compose: no flags, DOCKER_HOST
    tcp.h.settings.compose_command = script
    until(lambda: all(o["state"] != "running" for o in tcp.get("/operations").json()["operations"]))
    assert tcp.post("/admin/stacks/one/up", {}).status_code == 202
    until(lambda: len(calls_with(tcp.h, "up")) == 2)
    legacy = calls_with(tcp.h, "up")[-1]
    assert legacy.args[0] == "--project-name=one"
    assert legacy.env["DOCKER_HOST"] == tcp.h.engine.endpoint
    # a TLS host with docker-compose
    tcp.h.settings.hosts = {"secure": {"endpoint": "tcp://127.0.0.1:2376"}}
    tcp.h.settings.compose_hosts = ["local", "secure"]
    refused = tcp.post("/admin/stacks/one/up?host=secure", {})
    assert [refused.status_code, refused.json()] == [400, {"error": 'compose on a TLS host needs "docker compose"'}]


# -- permissions -------------------------------------------------------------------------------------------------------


def test_the_compose_routes_need_docker_admin_docker_manage_is_refused_docker_admin_is_served(env: Env) -> None:
    s = env.start(settings={"allow_unprotected": False}, protect=protect)
    h = s.h
    tokens = add_users(h.client, {
        "manager": ["commands:execute", "docker:read", "docker:manage"],
        "admin": ["commands:execute", "docker:read", "docker:manage", "docker:admin"],
    })
    for method, path, body in (
        ("PUT", "/admin/stacks/pp/compose", {"content": "services: {}\n"}), ("POST", "/admin/stacks/analytics/up", {}),
        ("POST", "/admin/stacks/analytics/down", {}), ("DELETE", "/admin/stacks/analytics/compose", None),
    ):
        denied = s.request(method, path, body, tokens["manager"])
        assert denied.status_code == 403, path
    assert s.request("PUT", "/admin/stacks/pp/compose", {"content": "services: {}\n"}, tokens["admin"]).status_code == 200
    assert_match(h.audit[0], {"event": "docker.stack.compose.write", "username": "admin"})


# -- commands ----------------------------------------------------------------------------------------------------------


def _text(result: Any) -> str:
    return json.dumps(result.body["outputs"])


def test_docker_stacks_lists_the_down_stacks_stacks_show_works_for_one_and_prints_its_file(env: Env) -> None:
    h = env.start().h
    listing = run_command(h.client, h.cli, "docker stacks", output_version=2)
    rows = listing.body["outputs"][0]["rows"]
    assert [[r[0], r[1]] for r in rows] == [["analytics", "down"], ["jobs", "partial"], ["shop", "partial"]]
    show = run_command(h.client, h.cli, "docker stacks show analytics", output_version=2)
    assert_match(show.body["outputs"][0], {"type": "heading", "text": "Stack analytics (down)"})
    assert_match(show.body["outputs"][-1], {"type": "code", "title": os.path.join(h.compose_root, "analytics", "compose.yaml")})


def test_docker_stacks_up_name_pull_a_progress_block_done_on_failure_the_error_and_the_log_as_a_code_block_docker_compose_is_an_alias(env: Env) -> None:
    h = env.start().h
    stack_file(h.compose_root, "fail-cmd")
    ok = run_command(h.client, h.cli, "docker stacks up analytics --pull", output_version=2)
    assert ok.exit_code == 0
    assert "Deployed stack analytics" in _text(ok)
    assert calls_with(h, "up")[0].args[-2:] == ["--pull", "always"]
    alias = run_command(h.client, h.cli, "docker compose up analytics", output_version=2)
    assert alias.exit_code == 0
    failed = run_command(h.client, h.cli, "docker stacks up fail-cmd", output_version=2)
    assert failed.exit_code == 1
    assert [o["type"] for o in failed.body["outputs"]] == ["progress", "text", "code"]
    assert_match(failed.body["outputs"][1], {"value": "Error: compose exited with code 1", "style": "error"})
    assert_match(failed.body["outputs"][2], {"type": "code", "title": "Compose output"})
    assert "Error: boom" in failed.body["outputs"][2]["value"]
    nofile = run_command(h.client, h.cli, "docker stacks up nofile", output_version=2)
    assert [nofile.exit_code, nofile.body["outputs"][0]["value"]] == [1, "Error: stack nofile has no compose file under composeRoots"]
    file = run_command(h.client, h.cli, f"docker stacks up nofile --file {os.path.join(h.compose_root, 'analytics', 'compose.yaml')}", output_version=2)
    assert file.exit_code == 0


def test_docker_stacks_down_name_volumes_yes_confirms_docker_stacks_rm_name_yes_deletes_the_file_of_a_down_stack_up_is_no_longer_an_alias_of_start(env: Env) -> None:
    h = env.start().h
    no_answer = run_command(h.client, h.cli, "docker stacks down shop --volumes", output_version=2)
    assert no_answer.exit_code == 1
    assert "Remove the containers, networks and volumes of stack shop?" in _text(no_answer)
    down = run_command(h.client, h.cli, "docker stacks down shop --volumes --yes", output_version=2)
    assert [o.get("value") for o in down.body["outputs"]] == ["Removed containers: cache, db, web", "Removed networks: shop_default"]
    assert calls_with(h, "down")[0].args[-1] == "--volumes"
    rm = run_command(h.client, h.cli, "docker stacks rm analytics --yes", output_version=2)
    assert_match(rm.body["outputs"][0], {"value": "Deleted the compose file of stack analytics", "style": "success"})
    busy = run_command(h.client, h.cli, "docker stacks rm jobs --yes", output_version=2)
    assert [busy.exit_code, busy.body["outputs"][0]["value"]] == [1, "Error: stack jobs still has containers"]
    docker = h.cli.registry.find_processor("docker")
    stacks = next(p for p in docker.processors if p.command == "stacks")
    start_cmd = next(p for p in stacks.processors if p.command == "start")
    assert "up" not in (getattr(start_cmd, "aliases", None) or [])
