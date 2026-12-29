"""The Docker plugin's rules added by the review: the sign-in rule (routes, commands, MCP tools), bounds on stats, pulls
that fail or are limited, hidden containers in events, TLS files, long log lines, container names, the networks prune,
``stacks down`` with hidden containers, exit codes and the audit of refusals (the Python port of ``docker-review.test.ts``)."""

from __future__ import annotations

from contextlib import contextmanager
from typing import Any, Iterator

import pytest

from qodalis_server_docker import UNPROTECTED_TEXT, container_name

from .command_helpers import add_users, protect, run_command
from .docker_helpers import DOCKER, start_docker, until


class Api:
    def __init__(self, h: Any) -> None:
        self.h = h

    def get(self, path: str) -> Any:
        return self.h.client.get(f"{DOCKER}{path}")

    def post(self, path: str, body: Any = None) -> Any:
        return self.h.client.post(f"{DOCKER}{path}", json=body) if body is not None else self.h.client.post(f"{DOCKER}{path}")

    def delete(self, path: str) -> Any:
        return self.h.client.delete(f"{DOCKER}{path}")


@pytest.fixture()
def docker() -> Iterator[Any]:
    """``docker(**options)`` starts a server on a fake engine; every one is closed after the test."""
    started: list[Any] = []

    def make(**options: Any) -> Api:
        h = start_docker(**options)
        started.append(h)
        return Api(h)

    yield make
    for h in reversed(started):
        h.close()


@contextmanager
def _one(**options: Any) -> Iterator[Api]:
    h = start_docker(**options)
    try:
        yield Api(h)
    finally:
        h.close()


# -- the sign-in rule --------------------------------------------------------------------------------------------------


def test_the_sign_in_text_is_in_the_contract() -> None:
    assert UNPROTECTED_TEXT == "the Docker plugin needs a protected server (sign-in); see its allowUnprotected setting"


def test_an_unprotected_server_refuses_every_route_unless_allow_unprotected_is_on(docker: Any) -> None:
    a = docker(settings={"allow_unprotected": False})
    for res in (
        a.get("/containers"), a.get("/hosts"), a.post("/containers/web/restart"), a.post("/exec/web", {"command": ["ls"]}),
        a.delete("/admin/volumes/old_data"),
    ):
        assert (res.status_code, res.json()) == (403, {"error": UNPROTECTED_TEXT})
    assert a.h.engine.requests == []  # nothing reached the engine
    assert a.h.audit == []
    a.h.settings.allow_unprotected = True  # read per call
    assert a.get("/containers").status_code == 200


def test_a_signed_in_caller_is_served_without_the_setting(docker: Any) -> None:
    a = docker(settings={"allow_unprotected": False}, protect=protect)
    tokens = add_users(a.h.client, {"ops": ["commands:execute", "docker:read", "docker:manage"]})
    auth = {"Authorization": f"Bearer {tokens['ops']}"}
    assert a.h.client.get(f"{DOCKER}/containers", headers=auth).status_code == 200
    assert a.h.client.post(f"{DOCKER}/containers/web/restart", headers=auth).status_code == 200
    assert a.h.audit[0]["username"] == "ops"


@pytest.mark.parametrize("line", ["docker ps", "docker hosts", "docker stop web db", "docker exec web ls", "docker volumes"])
def test_commands_end_with_the_error_and_the_same_text(docker: Any, line: str) -> None:
    a = docker(settings={"allow_unprotected": False})
    r = run_command(a.h.client, a.h.cli, line, output_version=2)
    assert (r.exit_code, r.body["outputs"]) == (1, [{"type": "text", "value": f"Error: {UNPROTECTED_TEXT}", "style": "error"}])
    assert a.h.engine.requests == []


def test_mcp_tools_answer_the_same_error(docker: Any) -> None:
    a = docker(mcp=True, settings={"allow_unprotected": False})
    for name, args in (("docker_list_containers", {}), ("docker_stop", {"container": "web"}), ("docker_exec", {"container": "web", "command": ["ls"]})):
        res = a.h.client.post(
            "/api/qd/mcp", headers={"Accept": "application/json, text/event-stream"},
            json={"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": name, "arguments": args}},
        )
        body = res.json()
        assert UNPROTECTED_TEXT in res.text
        assert (body.get("result") or {}).get("isError", True) is True
    assert a.h.engine.requests == []


# -- stats -------------------------------------------------------------------------------------------------------------


def test_stats_more_than_100_ids_is_400_and_a_container_named_twice_is_sampled_once(docker: Any) -> None:
    a = docker()
    many = ",".join(f"c{i}" for i in range(101))
    assert a.get(f"/stats?ids={many}").json() == {"error": "too many ids (100 at most)"}
    res = a.get("/stats?ids=web,aa11bb2,web")
    assert res.status_code == 200
    assert [s["name"] for s in res.json()["stats"]] == ["web"]
    # one container list for the three references, two samples of the one container
    assert len(a.h.engine.calls("GET", "/containers/json")) == 1
    assert len([r for r in a.h.engine.calls("GET", "/containers/") if r["path"].endswith("/stats")]) == 2


def test_at_most_10_containers_are_sampled_at_a_time(docker: Any) -> None:
    a = docker(engine={"clone_running": 24, "stats_delay": 0.015})
    everything = a.get("/stats").json()["stats"]
    assert len(everything) == 6 + 24  # the running containers of the fixtures (6 with the hidden one) and the clones
    assert 1 < a.h.engine.stats_peak <= 10
    a.h.engine.stats_peak = 0
    ids = ",".join(f"clone-{i + 1}" for i in range(24))
    assert len(a.get(f"/stats?ids={ids}").json()["stats"]) == 24
    assert a.h.engine.stats_peak <= 10


# -- pulls -------------------------------------------------------------------------------------------------------------


def _wait_failed(a: Api, op_id: str) -> dict[str, Any]:
    until(lambda: a.get(f"/operations/{op_id}").json()["operation"]["state"] == "failed")
    return a.get(f"/operations/{op_id}").json()["operation"]


def test_a_connection_that_drops_before_the_end_of_the_stream_fails_the_pull(docker: Any) -> None:
    a = docker(engine={"pull_drops": True})
    op = a.post("/images/pull", {"image": "busybox:musl"}).json()["operation"]
    failed = _wait_failed(a, op["id"])
    assert failed["error"] == "the engine closed the connection before the pull ended"
    last = a.h.audit[-1]
    assert last["event"] == "docker.image.pull"
    assert last["properties"]["error"] == "the engine closed the connection before the pull ended"


def test_an_engine_that_goes_silent_fails_the_pull(docker: Any) -> None:
    a = docker(engine={"pull_silent": True}, testing={"pull_silence_seconds": 0.15})
    op = a.post("/images/pull", {"image": "busybox:musl"}).json()["operation"]
    assert _wait_failed(a, op["id"])["error"].startswith("the engine sent nothing for ")


def test_at_most_5_operations_run_at_once_the_sixth_is_409(docker: Any) -> None:
    a = docker()
    a.h.engine.hold_pulls()
    for _ in range(5):
        assert a.post("/images/pull", {"image": "busybox:musl"}).status_code == 202
    sixth = a.post("/images/pull", {"image": "busybox:musl"})
    assert (sixth.status_code, sixth.json()) == (409, {"error": "too many operations are running (5 at most)"})
    assert a.post("/stacks/jobs/pull").status_code == 409
    a.h.engine.release_pulls()
    until(lambda: all(o["state"] != "running" for o in a.get("/operations").json()["operations"]))
    assert a.post("/images/pull", {"image": "busybox:musl"}).status_code == 202


# -- events ------------------------------------------------------------------------------------------------------------


def test_events_of_other_types_that_name_a_hidden_container_are_dropped(docker: Any) -> None:
    a = docker(settings={"hide": ["internal-*"]})
    day = a.get("/events?since=86400").json()["events"]
    assert "network:connect" not in [f"{e['type']}:{e['action']}" for e in day]
    a.h.settings.hide = []
    assert "network:connect" in [f"{e['type']}:{e['action']}" for e in a.get("/events?since=86400").json()["events"]]


# -- TLS files ---------------------------------------------------------------------------------------------------------


def test_an_unreadable_tls_file_is_a_message_without_a_path(docker: Any) -> None:
    a = docker()
    a.h.settings.hosts = {"remote": {"endpoint": "tcp://127.0.0.1:2376", "tlsCa": "/nope/ca.pem", "tlsCert": "/nope/cert.pem", "tlsKey": "/nope/key.pem"}}
    hosts = a.get("/hosts").json()["hosts"]
    assert hosts[1]["name"] == "remote" and hosts[1]["reachable"] is False
    assert hosts[1]["error"] == "cannot read the TLS files of remote"
    res = a.get("/containers?host=remote")
    assert (res.status_code, res.json()) == (502, {"error": "cannot read the TLS files of remote"})
    assert "/nope" not in str([hosts, res.json()])
    assert len(a.get("/containers").json()["containers"]) == 8


# -- logs and names ----------------------------------------------------------------------------------------------------


def test_a_log_line_longer_than_16_kb_is_cut_and_ends_with_an_ellipsis(docker: Any) -> None:
    a = docker(engine={"long_log_line": 20_000})
    lines = a.get("/containers/web/logs?tail=2000").json()["lines"]
    long = next(line for line in lines if line["text"].startswith("xxxx"))
    assert long["text"] == "x" * (16 * 1024) + "…"
    assert all(len(line["text"]) <= 16 * 1024 + 1 for line in lines)


def test_the_container_name_is_the_entry_of_names_with_a_single_slash() -> None:
    assert container_name({"Names": ["/other/alias", "/web"]}) == "web"
    assert container_name({"Names": ["/web", "/db/web"]}) == "web"
    assert container_name({"Names": ["/only"]}) == "only"
    assert container_name({"Names": ["/a/b"]}) == "a/b"  # nothing better to show
    assert container_name({"Name": "/inspected"}) == "inspected"


# -- networks prune and stacks down ------------------------------------------------------------------------------------


def test_networks_prune_removes_the_unused_networks_itself(docker: Any) -> None:
    a = docker(engine={"container_overrides": {"scheduler": {"State": "exited"}}})
    # jobs_default: scheduler stopped, worker stopped: no running container; backnet: nobody; lan (macvlan): only the stopped scheduler
    res = a.post("/admin/networks/prune")
    assert (res.status_code, res.json()) == (200, {"removed": ["backnet", "jobs_default", "lan"]})
    assert a.h.engine.calls("POST", "/networks/prune") == []
    assert len(a.h.engine.calls("DELETE", "/networks/")) == 3


@pytest.mark.parametrize("settings", [{"protect": ["worker"]}, {"hide": ["worker"]}])
def test_networks_prune_leaves_the_networks_of_a_protected_or_hidden_container(docker: Any, settings: dict[str, Any]) -> None:
    a = docker(engine={"container_overrides": {"scheduler": {"State": "exited"}}}, settings=settings)
    assert a.post("/admin/networks/prune").json() == {"removed": ["backnet", "lan"]}


def test_a_network_with_a_running_container_stays(docker: Any) -> None:
    assert docker().post("/admin/networks/prune").json() == {"removed": ["backnet"]}


def test_stacks_down_a_protected_container_refuses_the_whole_down(docker: Any) -> None:
    a = docker(settings={"protect": ["worker"]})
    assert a.post("/admin/stacks/jobs/down").status_code == 409
    assert a.h.engine.calls("DELETE", "/containers/") == []
    assert a.h.audit[0]["event"] == "docker.stack.down"
    assert a.h.audit[0]["properties"]["error"] == "container worker is protected"


def test_stacks_down_with_hidden_containers_leaves_them_and_the_stacks_networks(docker: Any) -> None:
    # jobs has no compose file: the Engine API way
    a = docker(settings={"hide": ["worker"]})
    res = a.post("/admin/stacks/jobs/down")
    assert (res.status_code, res.json()) == (200, {"ok": True, "removedContainers": ["scheduler"], "removedNetworks": [], "errors": []})
    assert a.h.engine.calls("DELETE", "/networks/") == []
    with _one() as b:  # without hidden containers the networks go
        assert b.post("/admin/stacks/jobs/down").json()["removedNetworks"] == ["jobs_default"]


# -- exit codes, sessions, refusals ------------------------------------------------------------------------------------


def test_the_one_off_exec_reads_the_exit_code_once_the_engine_says_the_exec_stopped(docker: Any) -> None:
    a = docker(engine={"exec_running_polls": 3})
    res = a.post("/exec/web", {"command": ["sh", "-c", "exit 3"]})
    assert res.status_code == 200 and res.json()["exitCode"] == 3
    assert len(a.h.engine.calls("GET", "/exec/")) == 4


def test_a_command_that_cannot_open_a_session_ends_with_the_text_and_no_error_prefix(docker: Any) -> None:
    a = docker()
    r = run_command(a.h.client, a.h.cli, "docker exec web", output_version=2)
    assert r.body["outputs"] == [
        {"type": "text", "value": "This command opens an interactive session (web). Run it in a web CLI terminal, version 2.12 or newer", "style": "error"},
    ]


def test_refusals_of_every_kind_of_change_are_audited_with_the_error(docker: Any) -> None:
    a = docker(settings={"protect": ["postgres*"]})
    a.post("/containers/postgres-prod/restart")
    a.delete("/admin/containers/postgres-prod")
    a.post("/exec/postgres-prod", {"command": ["ls"]})
    assert [[e["event"], e["target"], e["properties"]["error"]] for e in a.h.audit] == [
        ["docker.container.restart", "docker:local/container/postgres-prod", "container postgres-prod is protected"],
        ["docker.container.remove", "docker:local/container/postgres-prod", "container postgres-prod is protected"],
        ["docker.exec.run", "docker:local/container/postgres-prod", "container postgres-prod is protected"],
    ]
    a.h.audit.clear()
    a.h.settings.read_only = True
    a.post("/images/pull", {"image": "busybox:musl"})
    a.post("/admin/volumes", {"name": "qd-v"})
    a.post("/admin/networks/prune")
    a.post("/admin/stacks/jobs/down")
    a.post("/stacks/jobs/pull")
    assert [[e["event"], e["properties"]["error"]] for e in a.h.audit] == [
        ["docker.image.pull", "the Docker plugin is read-only"],
        ["docker.volume.create", "the Docker plugin is read-only"],
        ["docker.networks.prune", "the Docker plugin is read-only"],
        ["docker.stack.down", "the Docker plugin is read-only"],
        ["docker.stack.pull", "the Docker plugin is read-only"],
    ]
