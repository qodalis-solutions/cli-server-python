"""The Docker plugin's REST API, the changes: hide / protect / read-only, container actions, pulls and operations,
stacks, exec and the admin routes (the Python port of the second half of ``docker-api.test.ts``)."""

from __future__ import annotations

import re
from typing import Any, Iterator

import pytest

from .docker_helpers import start_docker, until
from .test_docker_review import Api


@pytest.fixture()
def docker() -> Iterator[Any]:
    started: list[Any] = []

    def make(**options: Any) -> Api:
        h = start_docker(**options)
        started.append(h)
        return Api(h)

    yield make
    for h in reversed(started):
        h.close()


# -- hide, protect, read only ------------------------------------------------------------------------------------------


def test_a_hidden_container_does_not_exist_everywhere(docker: Any) -> None:
    a = docker(settings={"hide": ["label:qodalis.hidden=true"]})
    for path in ("/containers/internal-agent", "/containers/internal-agent/logs"):
        assert a.get(path).status_code == 404
    assert a.post("/containers/internal-agent/stop").status_code == 404
    assert a.post("/exec/internal-agent", {"command": ["ls"]}).status_code == 404
    assert a.delete("/admin/containers/internal-agent").status_code == 404
    assert "internal-agent" not in [c["name"] for c in a.get("/containers").json()["containers"]]
    assert a.get("/info").json()["containers"]["total"] == 7
    host = a.get("/hosts").json()["hosts"][0]
    assert (host["containers"], host["running"]) == (7, 5)
    assert next(n for n in a.get("/networks").json()["networks"] if n["name"] == "bridge")["containers"] == 2
    assert next(i for i in a.get("/images").json()["images"] if i["tags"] and i["tags"][0] == "qodalis/agent:1")["containers"] == 0


def test_hide_and_protect_patterns_are_case_sensitive_anchored_and_label_aware(docker: Any) -> None:
    a = docker(settings={"hide": ["Web", "db*"], "protect": ["label:com.docker.compose.project=jobs", "label:qodalis.hidden", "work"]})
    names = [[c["name"], c["protected"]] for c in a.get("/containers").json()["containers"]]
    assert names == [["cache", False], ["internal-agent", True], ["postgres-prod", False], ["scheduler", True], ["toolbox", False], ["web", False], ["worker", True]]


def test_a_protected_container_can_be_read_but_any_change_is_409(docker: Any) -> None:
    a = docker(settings={"protect": ["postgres*"]})
    assert a.get("/containers/postgres-prod").json()["container"]["protected"] is True
    assert len(a.get("/containers/postgres-prod/logs").json()["lines"]) == 1
    for action in ("start", "stop", "restart", "kill", "pause", "unpause"):
        res = a.post(f"/containers/postgres-prod/{action}")
        assert (res.status_code, res.json()) == (409, {"error": "container postgres-prod is protected"})
    assert a.post("/exec/postgres-prod", {"command": ["ls"]}).status_code == 409
    assert a.delete("/admin/containers/postgres-prod?force=true").status_code == 409
    assert a.h.engine.calls("POST", "/containers/") == []
    assert a.h.engine.calls("DELETE", "/containers/") == []


def test_read_only_every_change_is_403_and_reads_work(docker: Any) -> None:
    a = docker(settings={"read_only": True})
    assert len(a.get("/containers").json()["containers"]) == 8
    assert a.get("/hosts").json()["readOnly"] is True
    changes = [
        lambda: a.post("/containers/web/stop"), lambda: a.post("/images/pull", {"image": "busybox:musl"}), lambda: a.post("/stacks/shop/stop"),
        lambda: a.post("/stacks/shop/pull"), lambda: a.post("/exec/web", {"command": ["ls"]}), lambda: a.delete("/admin/containers/worker"),
        lambda: a.post("/admin/containers/prune"), lambda: a.delete("/admin/images/busybox:musl"), lambda: a.post("/admin/images/prune", {}),
        lambda: a.post("/admin/volumes", {"name": "v"}), lambda: a.delete("/admin/volumes/old_data"), lambda: a.post("/admin/volumes/prune"),
        lambda: a.post("/admin/networks", {"name": "n"}), lambda: a.delete("/admin/networks/backnet"), lambda: a.post("/admin/networks/prune"),
        lambda: a.post("/admin/stacks/jobs/down"),
    ]
    for change in changes:
        res = change()
        assert (res.status_code, res.json()) == (403, {"error": "the Docker plugin is read-only"})
    assert [r for r in a.h.engine.requests if r["method"] != "GET"] == []


# -- manage ------------------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("action,name", [
    ("start", "worker"), ("start", "web"), ("stop", "web"), ("stop", "worker"), ("restart", "db"), ("kill", "web"), ("pause", "web"), ("unpause", "cache"),
])
def test_container_actions_answer_ok_with_the_container(docker: Any, action: str, name: str) -> None:
    a = docker()
    res = a.post(f"/containers/{name}/{action}")
    assert res.status_code == 200
    assert res.json()["ok"] is True and res.json()["container"]["name"] == name
    assert [r["path"].split("/")[-1] for r in a.h.engine.calls("POST", "/containers/")] == [action]


def test_an_unknown_action_is_404_and_engine_refusals_keep_their_status(docker: Any) -> None:
    a = docker()
    assert a.post("/containers/web/explode").status_code == 404
    assert a.post("/containers/web/pause").json()["ok"] is True
    assert a.post("/containers/worker/pause").status_code == 409
    assert "is not running" in a.post("/containers/worker/kill").json()["error"]


def test_pull_202_running_operation_progress_in_bytes_and_events_on_the_bus(docker: Any) -> None:
    a = docker()
    a.h.engine.hold_pulls()
    res = a.post("/images/pull", {"image": "busybox:musl"})
    assert res.status_code == 202
    assert res.json()["operation"] == {"id": "op-1", "kind": "pull", "title": "Pull busybox:musl", "state": "running", "startedAt": "2026-12-04T10:15:00Z", "progress": None, "log": [], "host": "local"}
    until(lambda: ((a.get("/operations/op-1").json()["operation"]["progress"] or {}).get("total") or 0) > 0)
    assert a.get("/operations/op-1").json()["operation"]["progress"] == {"current": 500000, "total": 1000000}
    a.h.engine.release_pulls()
    until(lambda: a.get("/operations/op-1").json()["operation"]["state"] == "done")
    done = a.get("/operations/op-1").json()["operation"]
    assert done["state"] == "done" and done["finishedAt"] == "2026-12-04T10:15:00Z"
    assert done["progress"] == {"current": 1500000, "total": 1500000}
    assert done["message"] == "Status: Downloaded newer image for busybox:musl"
    assert [o["id"] for o in a.get("/operations").json()["operations"]] == ["op-1"]
    ops = [e for e in a.h.events if e.type == "docker:operation"]
    assert ops[0].data["state"] == "running" and ops[-1].data["state"] == "done"
    assert ops[0].audience.permission == "docker:read"
    assert a.h.engine.calls("POST", "/images/create")[0]["query"] == {"fromImage": "busybox", "tag": "musl"}


def test_a_pull_without_a_tag_gets_latest_a_failing_pull_fails_the_operation_and_bad_input_is_400(docker: Any) -> None:
    a = docker()
    bare = a.post("/images/pull", {"image": "broken/image"})
    assert bare.status_code == 202 and bare.json()["operation"]["title"] == "Pull broken/image:latest"
    until(lambda: a.get("/operations/op-1").json()["operation"]["state"] != "running")
    op = a.get("/operations/op-1").json()["operation"]
    assert (op["state"], op["error"]) == ("failed", "unexpected EOF")
    assert a.post("/images/pull", {"image": "nothing/here:1"}).status_code == 202
    until(lambda: a.get("/operations/op-2").json()["operation"]["state"] != "running")
    assert "pull access denied" in a.get("/operations/op-2").json()["operation"]["error"]
    for body in ({}, {"image": ""}, {"image": 5}, {"image": "a b"}):
        assert a.post("/images/pull", body).status_code == 400
    assert len(a.h.engine.calls("POST", "/images/create")) == 2


def test_stack_actions_one_result_per_container_a_protected_one_is_reported(docker: Any) -> None:
    a = docker(settings={"protect": ["label:com.docker.compose.service=db"]})
    res = a.post("/stacks/shop/restart")
    assert res.status_code == 200
    assert res.json() == {"ok": False, "results": [
        {"container": "cache", "ok": True}, {"container": "db", "ok": False, "error": "container db is protected"}, {"container": "web", "ok": True},
    ]}
    assert len(a.h.engine.calls("POST", "/containers/")) == 2
    assert a.post("/stacks/jobs/start").json() == {"ok": True, "results": [{"container": "scheduler", "ok": True}, {"container": "worker", "ok": True}]}
    paused = a.post("/stacks/shop/start").json()
    cache = next(r for r in paused["results"] if r["container"] == "cache")
    assert cache["ok"] is False and "is paused" in cache["error"]
    assert a.post("/stacks/none/start").status_code == 404
    assert a.post("/stacks/shop/explode").status_code == 404


def test_stack_pull_pulls_each_distinct_image_once_and_reports_images_done_over_total(docker: Any) -> None:
    a = docker()
    res = a.post("/stacks/shop/pull")
    assert res.status_code == 202
    op = res.json()["operation"]
    assert (op["kind"], op["title"], op["state"]) == ("stack-pull", "Pull stack shop", "running")
    until(lambda: a.get("/operations/op-1").json()["operation"]["state"] != "running")
    done = a.get("/operations/op-1").json()["operation"]
    assert (done["state"], done["progress"], done["message"]) == ("done", {"current": 3, "total": 3}, "pulled 3 image(s)")
    assert [f"{r['query']['fromImage']}:{r['query']['tag']}" for r in a.h.engine.calls("POST", "/images/create")] == ["nginx:1.27", "postgres:17", "redis:7"]
    assert a.post("/stacks/none/pull").status_code == 404


# -- exec --------------------------------------------------------------------------------------------------------------


def test_exec_runs_a_command_stdout_stderr_exit_code_and_the_options_reach_the_engine(docker: Any) -> None:
    a = docker()
    res = a.post("/exec/web", {"command": ["echo", "hi"], "user": "root", "workdir": "/tmp"})
    assert (res.status_code, res.json()) == (200, {"exitCode": 0, "stdout": "hello from the container\n", "stderr": "warning: demo\n", "truncated": False})
    body = a.h.engine.calls("POST", "/containers/")[0]["body"]
    expected = {"Cmd": ["echo", "hi"], "User": "root", "WorkingDir": "/tmp", "AttachStdout": True, "AttachStderr": True, "Tty": False}
    assert {k: body[k] for k in expected} == expected
    assert a.post("/exec/web", {"command": ["sh", "-c", "exit 3"]}).json() == {"exitCode": 3, "stdout": "", "stderr": "failing on purpose\n", "truncated": False}


def test_exec_caps_each_stream_at_1_mb_and_says_so(docker: Any) -> None:
    res = docker().post("/exec/web", {"command": ["yes"]}).json()
    assert res["truncated"] is True and len(res["stdout"]) == 1024 * 1024 and res["stderr"] == "z\n"


def test_exec_times_out_with_504(docker: Any) -> None:
    res = docker().post("/exec/web", {"command": ["sleep", "60"], "timeoutSeconds": 1})
    assert (res.status_code, res.json()) == (504, {"error": "the command did not finish in 1 s"})


def test_exec_validates_the_body_and_refuses_a_stopped_or_paused_container(docker: Any) -> None:
    a = docker()
    for body in ({}, {"command": []}, {"command": "ls"}, {"command": [1]}, {"command": ["ls"], "timeoutSeconds": 0}, {"command": ["ls"], "timeoutSeconds": 301}, {"command": ["ls"], "user": 5}):
        assert a.post("/exec/web", body).status_code == 400, body
    assert a.post("/exec/worker", {"command": ["ls"]}).status_code == 409
    assert "paused" in a.post("/exec/cache", {"command": ["ls"]}).json()["error"]
    assert a.post("/exec/nope", {"command": ["ls"]}).status_code == 404


# -- admin -------------------------------------------------------------------------------------------------------------


def test_remove_a_container_stopped_running_without_force_force_and_volumes(docker: Any) -> None:
    a = docker()
    assert a.delete("/admin/containers/worker").json() == {"ok": True}
    assert a.delete("/admin/containers/web").status_code == 409
    assert a.delete("/admin/containers/web?force=true&volumes=true").json() == {"ok": True}
    assert [r["query"] for r in a.h.engine.calls("DELETE", "/containers/")] == [{"force": "0", "v": "0"}, {"force": "0", "v": "0"}, {"force": "1", "v": "1"}]
    assert a.delete("/admin/containers/nope").status_code == 404
    assert a.delete("/admin/containers/worker?force=2").status_code == 400


def test_prune_containers_removes_the_stopped_ones_hidden_and_protected_are_never_pruned(docker: Any) -> None:
    a = docker()
    assert a.post("/admin/containers/prune").json() == {"removed": ["worker"], "reclaimedBytes": 3145728}
    assert len(a.h.engine.calls("DELETE", "/containers/")) == 1
    hidden = docker(settings={"hide": ["worker"]})
    assert hidden.post("/admin/containers/prune").json() == {"removed": [], "reclaimedBytes": 0}
    prot = docker(settings={"protect": ["wor*"]})
    assert prot.post("/admin/containers/prune").json() == {"removed": [], "reclaimedBytes": 0}
    assert hidden.h.engine.calls("DELETE", "/containers/") == [] and prot.h.engine.calls("DELETE", "/containers/") == []


def test_images_remove_404_409_while_in_use_and_prune(docker: Any) -> None:
    a = docker()
    removed = a.delete("/admin/images/busybox:musl").json()
    assert removed["ok"] is True and removed["untagged"] == ["busybox:musl"]
    assert len(removed["deleted"]) == 1 and removed["deleted"][0].startswith("sha256:")
    assert a.delete("/admin/images/nothing:1").status_code == 404
    assert a.delete("/admin/images/nginx:1.27").status_code == 409
    assert a.delete("/admin/images/nginx:1.27?force=true").status_code == 200
    pruned = a.post("/admin/images/prune", {}).json()
    assert pruned["reclaimedBytes"] == 310000000 and len(pruned["removed"]) == 1 and pruned["removed"][0].startswith("sha256:")
    assert a.post("/admin/images/prune", {"all": True}).status_code == 200
    assert [r["query"]["filters"] for r in a.h.engine.calls("POST", "/images/prune")] == ['{"dangling":["true"]}', '{"dangling":["false"]}']
    assert a.post("/admin/images/prune", {"all": "yes"}).status_code == 400


def test_volumes_create_validation_remove_and_prune(docker: Any) -> None:
    a = docker()
    created = a.post("/admin/volumes", {"name": "qd-test", "driver": "local", "labels": {"a": "b"}})
    assert created.status_code == 201
    volume = created.json()["volume"]
    assert (volume["name"], volume["driver"], volume["labels"], volume["stack"], volume["inUse"]) == ("qd-test", "local", {"a": "b"}, None, False)
    assert a.get("/volumes/qd-test").json()["volume"]["name"] == "qd-test"
    for body in ({}, {"name": ""}, {"name": "-x"}, {"name": "a b"}, {"name": "ok", "driver": ""}, {"name": "ok", "labels": {"a": 1}}, {"name": "ok", "labels": []}):
        assert a.post("/admin/volumes", body).status_code == 400, body
    assert a.delete("/admin/volumes/shop_pgdata").status_code == 409
    assert a.delete("/admin/volumes/none").status_code == 404
    assert a.delete("/admin/volumes/qd-test").json() == {"ok": True}
    assert a.get("/volumes/qd-test").status_code == 404
    assert a.post("/admin/volumes/prune").json() == {"removed": ["jobs_state", "old_data"], "reclaimedBytes": 5242880}
    assert a.h.engine.calls("POST", "/volumes/prune")[0]["query"]["filters"] == '{"all":["true"]}'


def test_volume_prune_on_an_engine_that_does_not_know_the_all_filter_retries_without_it(docker: Any) -> None:
    a = docker(engine={"old_volume_prune": True})
    assert a.post("/admin/volumes/prune").json()["removed"] == ["jobs_state", "old_data"]
    assert [r["query"].get("filters") for r in a.h.engine.calls("POST", "/volumes/prune")] == ['{"all":["true"]}', None]


def test_networks_create_validation_remove_and_prune(docker: Any) -> None:
    a = docker()
    created = a.post("/admin/networks", {"name": "qd-net", "driver": "bridge", "internal": True, "subnet": "10.60.0.0/24"})
    assert created.status_code == 201
    n = created.json()["network"]
    assert (n["name"], n["driver"], n["internal"], n["subnets"], n["builtin"], n["containers"]) == ("qd-net", "bridge", True, ["10.60.0.0/24"], False, 0)
    for body in ({}, {"name": "x y"}, {"name": "ok", "driver": ""}, {"name": "ok", "internal": "yes"}, {"name": "ok", "subnet": "10.0.0.0"}):
        assert a.post("/admin/networks", body).status_code == 400, body
    assert a.post("/admin/networks", {"name": "qd-net"}).status_code == 409
    assert a.delete("/admin/networks/bridge").json() == {"error": "bridge is a built-in network"}
    assert a.delete("/admin/networks/bridge").status_code == 409
    assert a.delete("/admin/networks/shop_default").status_code == 403
    assert a.delete("/admin/networks/nope").status_code == 404
    assert a.delete("/admin/networks/qd-net").json() == {"ok": True}
    assert a.get("/networks/qd-net").status_code == 404
    assert a.post("/admin/networks/prune").json() == {"removed": ["backnet"]}


def test_stacks_down_stops_removes_containers_then_networks_and_a_protected_one_is_refused_whole(docker: Any) -> None:
    a = docker()
    res = a.post("/admin/stacks/jobs/down")
    assert res.status_code == 200
    assert res.json() == {"ok": True, "removedContainers": ["scheduler", "worker"], "removedNetworks": ["jobs_default"], "errors": []}
    calls = [f"{r['method']} {re.sub('[0-9a-f]{64}', '<id>', r['path'])}" for r in a.h.engine.requests if r["method"] != "GET"]
    assert calls == ["POST /containers/<id>/stop", "DELETE /containers/<id>", "DELETE /containers/<id>", "DELETE /networks/<id>"]
    prot = docker(settings={"protect": ["label:com.docker.compose.service=db"]})
    refused = prot.post("/admin/stacks/shop/down")
    assert (refused.status_code, refused.json()) == (409, {"error": "container db is protected"})
    assert [r for r in prot.h.engine.requests if r["method"] != "GET"] == []
    assert a.post("/admin/stacks/none/down").status_code == 404
