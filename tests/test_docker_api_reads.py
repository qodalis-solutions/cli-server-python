"""The Docker plugin's REST API (``/api/v1/qcli/docker``) against the fake engine of the fixtures: the reads, the shapes,
the compose file rules, hosts and errors (the Python port of the first half of ``docker-api.test.ts``)."""

from __future__ import annotations

import os
import tempfile
from typing import Any, Iterator

import pytest

from .docker_fake_engine import FakeEngine
from .docker_helpers import DOCKER, start_docker
from .test_docker_review import Api

WEB = "aa11bb2"  # an id prefix of `web`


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


# -- hosts, info, events -----------------------------------------------------------------------------------------------


def test_hosts_probes_every_host_version_counts_and_the_502_text(docker: Any) -> None:
    a = docker()
    a.h.settings.hosts = {"remote": {"endpoint": "tcp://127.0.0.1:1"}}
    res = a.get("/hosts")
    assert res.status_code == 200
    body = res.json()
    assert body["readOnly"] is False
    assert body["hosts"][0] == {"name": "local", "endpoint": a.h.engine.endpoint, "default": True, "reachable": True, "version": "27.4.1", "containers": 8, "running": 6}
    assert body["hosts"][1]["name"] == "remote" and body["hosts"][1]["endpoint"] == "tcp://127.0.0.1:1"
    assert body["hosts"][1]["default"] is False and body["hosts"][1]["reachable"] is False
    assert body["hosts"][1]["error"] == "cannot reach Docker at remote: connection refused"


def test_hosts_leaves_out_invalid_entries_and_shows_no_credentials(docker: Any) -> None:
    a = docker()
    a.h.settings.hosts = {
        "Bad Name": {"endpoint": "tcp://a:2375"}, "local": {"endpoint": "tcp://b:2375"},
        "ok": {"endpoint": "https://user:pw@127.0.0.1:1/", "tlsKey": "/secret/key.pem"}, "noend": {},
    }
    body = a.get("/hosts").json()
    assert [x["name"] for x in body["hosts"]] == ["local", "ok"]
    assert body["hosts"][1]["endpoint"] == "https://127.0.0.1:1"
    assert "key.pem" not in str(body) and "pw" not in str(body).replace("pwd", "")


def test_info_and_df(docker: Any) -> None:
    a = docker()
    assert a.get("/info").json() == {
        "host": "local", "version": "27.4.1", "apiVersion": "1.47", "os": "Ubuntu 24.04.1 LTS", "kernel": "6.8.0-49-generic", "arch": "x86_64", "cpus": 4,
        "memoryBytes": 8348286976, "name": "docker-host", "storageDriver": "overlay2", "rootDir": "/var/lib/docker",
        "containers": {"total": 8, "running": 6, "paused": 1, "stopped": 1}, "images": 8,
    }
    df = a.get("/df").json()
    assert df["host"] == "local"
    assert df["images"] == {"count": 8, "sizeBytes": 1203500000, "reclaimableBytes": 311500000}
    assert df["containers"]["count"] == 8
    assert df["volumes"] == {"count": 5, "sizeBytes": 289406976, "reclaimableBytes": 5242880}
    assert df["buildCache"] == {"count": 3, "sizeBytes": 36700160, "reclaimableBytes": 26214400}


def test_events_newest_first_since_limit_and_the_hidden_containers_events_left_out(docker: Any) -> None:
    a = docker(settings={"hide": ["internal-*"]})
    events = a.get("/events").json()["events"]
    assert [f"{e['type']}:{e['action']}:{e['name']}" for e in events] == [
        "container:health_status: unhealthy:scheduler", "container:die:worker", "container:start:worker", "network:create:jobs_default", "image:pull:nginx",
    ]
    first = events[0]
    assert {k: first[k] for k in ("time", "type", "action", "name")} == {"time": "2026-12-04T10:14:00Z", "type": "container", "action": "health_status: unhealthy", "name": "scheduler"}
    assert isinstance(first["id"], str) and first["attributes"]["image"] == "shop/jobs:2.3"
    import calendar
    import time as _time
    until = calendar.timegm(_time.strptime("2026-12-04T10:15:00Z", "%Y-%m-%dT%H:%M:%SZ"))
    assert a.h.engine.calls("GET", "/events")[0]["query"] == {"since": str(until - 3600), "until": str(until)}
    assert len(a.get("/events?since=86400").json()["events"]) == 6
    assert len(a.get("/events?limit=2").json()["events"]) == 2
    for bad in ("since=0", "since=86401", "since=x", "limit=0", "limit=1001"):
        assert a.get(f"/events?{bad}").status_code == 400


# -- containers --------------------------------------------------------------------------------------------------------


def test_containers_sorted_running_only_a_stack_the_shape_hidden_and_protected(docker: Any) -> None:
    a = docker(settings={"hide": ["internal-*"], "protect": ["postgres*"]})
    body = a.get("/containers").json()
    assert body["host"] == "local"
    names = [c["name"] for c in body["containers"]]
    assert names == ["cache", "db", "postgres-prod", "scheduler", "toolbox", "web", "worker"]
    by = {c["name"]: c for c in body["containers"]}
    web = by["web"]
    expected = {
        "shortId": "aa11bb223eda", "image": "nginx:1.27", "state": "running", "status": "Up 2 hours (healthy)", "health": "healthy", "createdAt": "2026-12-04T08:00:00Z",
        "stack": "shop", "service": "web", "protected": False,
        "ports": [{"ip": "0.0.0.0", "private": 80, "public": 8080, "type": "tcp"}, {"ip": "::", "private": 80, "public": 8080, "type": "tcp"}],
    }
    assert {k: web[k] for k in expected} == expected
    assert len(web["id"]) == 64 and web["imageId"].startswith("sha256:")
    assert by["postgres-prod"]["protected"] is True
    assert by["scheduler"]["health"] == "unhealthy"
    assert by["db"]["ports"] == [{"private": 5432, "type": "tcp"}]
    assert by["toolbox"]["stack"] is None
    assert [c["name"] for c in a.get("/containers?all=false").json()["containers"]] == ["cache", "db", "postgres-prod", "scheduler", "toolbox", "web"]
    assert [c["name"] for c in a.get("/containers?stack=jobs").json()["containers"]] == ["scheduler", "worker"]
    assert a.get("/containers?all=maybe").status_code == 400


def test_container_by_name_full_id_prefix_and_the_errors(docker: Any) -> None:
    a = docker()
    by_name = a.get("/containers/web").json()
    assert a.get(f"/containers/{by_name['container']['id']}").json()["container"]["name"] == "web"
    assert a.get(f"/containers/{WEB}").json()["container"]["name"] == "web"
    ambiguous = a.get("/containers/aa11bb")
    assert (ambiguous.status_code, ambiguous.json()) == (400, {"error": "more than one container matches aa11bb"})
    assert a.get("/containers/aa").json() == {"error": "no such container: aa"}
    assert a.get("/containers/nope").status_code == 404
    assert a.get("/containers/a1").status_code == 404


def test_container_detail_command_masked_environment_mounts_networks(docker: Any) -> None:
    a = docker()
    db = a.get("/containers/db").json()["container"]
    expected = {
        "name": "db", "command": ["docker-entrypoint.sh", "postgres"], "restartPolicy": "always", "startedAt": "2026-12-04T08:00:03Z", "finishedAt": None, "exitCode": 0,
        "restartCount": 0, "platform": "linux",
        "mounts": [{"type": "volume", "source": "shop_pgdata", "destination": "/var/lib/postgresql/data", "rw": True}],
        "networks": [{"name": "shop_default", "ip": "172.20.0.3", "gateway": "172.20.0.1", "mac": "02:42:ac:11:00:02"}],
    }
    assert {k: db[k] for k in expected} == expected
    assert db["env"] == ["POSTGRES_USER=shop", "POSTGRES_PASSWORD=••••••", "PGDATA=/var/lib/postgresql/data"]
    web = a.get("/containers/web").json()["container"]
    assert "API_TOKEN=••••••" in web["env"]
    assert web["mounts"][0] == {"type": "bind", "source": "/srv/shop/nginx.conf", "destination": "/etc/nginx/nginx.conf", "rw": False}
    scheduler = a.get("/containers/scheduler").json()["container"]
    assert scheduler["restartPolicy"] == "on-failure:3" and scheduler["restartCount"] == 2
    assert scheduler["env"] == ["JOBS_QUEUE=default", "DB_PASSWORD=••••••", "SECRET_KEY_BASE=••••••"]
    worker = a.get("/containers/worker").json()["container"]
    assert (worker["state"], worker["exitCode"], worker["finishedAt"], worker["restartPolicy"]) == ("exited", 1, "2026-12-04T10:12:00Z", "no")
    assert "prodpass" not in str(a.get("/containers/postgres-prod").json())


def test_logs_oldest_first_tail_since_timestamps_and_a_tty_container_is_all_stdout(docker: Any) -> None:
    a = docker()
    res = a.get("/containers/web/logs").json()
    assert res["host"] == "local"
    assert res["lines"] == [
        {"stream": "stdout", "time": "2026-12-04T10:00:01.123456789Z", "text": "/docker-entrypoint.sh: Configuration complete; ready for start up"},
        {"stream": "stdout", "time": "2026-12-04T10:05:12.000000001Z", "text": '172.20.0.1 - - "GET / HTTP/1.1" 200 615'},
        {"stream": "stderr", "time": "2026-12-04T10:07:30.500000000Z", "text": "2026/12/04 10:07:30 [warn] 29#29: upstream server temporarily disabled"},
        {"stream": "stdout", "time": "2026-12-04T10:10:45.250000000Z", "text": '172.20.0.1 - - "GET /health HTTP/1.1" 200 2'},
    ]
    assert len(a.get("/containers/web/logs?tail=2").json()["lines"]) == 2
    assert len(a.get("/containers/web/logs?since=2026-12-04T10:06:00Z").json()["lines"]) == 2
    assert a.get("/containers/web/logs?timestamps=false&tail=1").json()["lines"] == [{"stream": "stdout", "text": '172.20.0.1 - - "GET /health HTTP/1.1" 200 2'}]
    assert [line["stream"] for line in a.get("/containers/toolbox/logs").json()["lines"]] == ["stdout", "stdout"]
    for bad in ("tail=0", "tail=2001", "tail=x", "since=yesterday", "timestamps=maybe"):
        assert a.get(f"/containers/web/logs?{bad}").status_code == 400
    assert a.get("/containers/nope/logs").status_code == 404


def test_stats_running_by_default_ids_cpu_over_two_samples_memory_without_the_cache(docker: Any) -> None:
    a = docker(settings={"hide": ["internal-*"]})
    res = a.get("/stats").json()
    assert res["at"] == "2026-12-04T10:15:00Z"
    assert [s["name"] for s in res["stats"]] == ["db", "postgres-prod", "scheduler", "toolbox", "web"]
    web = next(s for s in res["stats"] if s["name"] == "web")
    assert isinstance(web.pop("id"), str)
    assert web == {
        "name": "web", "cpuPercent": 50, "memoryBytes": 50331648, "memoryLimitBytes": 536870912, "memoryPercent": 9.38, "netRxBytes": 1500, "netTxBytes": 2600,
        "blockReadBytes": 4096, "blockWriteBytes": 8192, "pids": 5,
    }
    assert next(s for s in res["stats"] if s["name"] == "scheduler")["cpuPercent"] == 0
    assert [s["name"] for s in a.get("/stats?ids=web,db").json()["stats"]] == ["db", "web"]
    assert a.get("/stats?ids=internal-agent").status_code == 404
    assert a.get("/stats?ids=cache").status_code == 409


def test_images_newest_first_tags_containers_using_them_dangling(docker: Any) -> None:
    a = docker()
    images = a.get("/images").json()["images"]
    assert [(i["tags"][0] if i["tags"] else "<dangling>") for i in images] == [
        "shop/jobs:2.3", "postgres:17", "nginx:1.27", "qodalis/agent:1", "redis:7", "<dangling>", "alpine:3.20", "busybox:musl",
    ]
    first = images[0]
    assert (first["tags"], first["sizeBytes"], first["createdAt"], first["containers"], first["dangling"]) == (["shop/jobs:2.3"], 88000000, "2026-12-03T16:45:00Z", 2, False)
    dangling = next(i for i in images if i["dangling"])
    assert (dangling["tags"], dangling["containers"], dangling["sizeBytes"]) == ([], 0, 310000000)
    assert next(i for i in images if i["tags"] and i["tags"][0] == "postgres:17")["containers"] == 2
    assert len(first["shortId"]) == 12


# -- stacks and the compose file ---------------------------------------------------------------------------------------


def test_stacks_and_stack(docker: Any) -> None:
    a = docker()
    root = a.h.compose_root  # the fixtures' /srv, a real folder
    assert a.get("/stacks").json()["stacks"] == [
        {"name": "analytics", "state": "down", "containers": 0, "running": 0, "services": [], "workingDir": f"{root}/analytics",
         "configFiles": [f"{root}/analytics/compose.yaml"], "composeFile": f"{root}/analytics/compose.yaml", "editable": True},
        {"name": "jobs", "state": "partial", "containers": 2, "running": 1, "services": ["scheduler", "worker"], "workingDir": "/srv/jobs",
         "configFiles": [f"{root}/jobs/compose.yaml", f"{root}/jobs/compose.override.yaml"], "composeFile": None, "editable": False,
         "reason": f"the compose file of stack jobs is outside the compose folders (composeRoots): {root}/jobs/compose.yaml"},
        {"name": "shop", "state": "partial", "containers": 3, "running": 2, "services": ["cache", "db", "web"], "workingDir": "/srv/shop",
         "configFiles": [f"{root}/shop/docker-compose.yml"], "composeFile": f"{root}/shop/docker-compose.yml", "editable": True},
    ]
    shop = a.get("/stacks/shop").json()
    assert shop["stack"]["name"] == "shop"
    assert [c["name"] for c in shop["containers"]] == ["cache", "db", "web"]
    # a TCP host: the label is not read, but the file of the root's sub-folder is found by the rule
    assert shop["composeFile"] == {"path": f"{a.h.compose_root}/shop/docker-compose.yml", "content": shop["composeFile"]["content"]}
    assert "image: nginx:1.27" in shop["composeFile"]["content"]
    assert a.get("/stacks/none").json() == {"error": "no such stack: none"}
    assert a.get("/stacks/none").status_code == 404


def test_the_compose_file_of_a_unix_socket_host_is_read_under_a_compose_root(docker: Any) -> None:
    a = docker(unix=True)
    shop = a.get("/stacks/shop").json()
    assert shop["composeFile"]["path"] == f"{a.h.compose_root}/shop/docker-compose.yml"
    assert "image: nginx:1.27" in shop["composeFile"]["content"]
    assert a.get("/stacks/jobs").json()["composeFile"] is None
    a.h.settings.compose_roots = []  # no composeRoots, no file
    assert a.get("/stacks/shop").json()["composeFile"] is None
    a.h.settings.compose_roots = [os.path.join(a.h.compose_root, "nope")]  # a root that does not exist is no root
    assert a.get("/stacks/shop").json()["composeFile"] is None


class _Outside:
    """Folders outside the harness' compose root, removed after the test."""

    def __init__(self) -> None:
        self.dirs: list[str] = []

    def folder(self) -> str:
        d = os.path.realpath(tempfile.mkdtemp(prefix="qd-out-"))
        self.dirs.append(d)
        return d

    def close(self) -> None:
        import shutil
        for d in self.dirs:
            shutil.rmtree(d, ignore_errors=True)


@pytest.fixture()
def outside() -> Iterator[_Outside]:
    o = _Outside()
    yield o
    o.close()


def _compose_of(docker: Any, label: str, **settings: Any) -> Any:
    a = docker(unix=True, engine={"config_files_label": label}, settings=settings)
    return a.get("/stacks/shop").json()["composeFile"]


def test_the_compose_label_never_reads_proc_files_relative_paths_other_extensions_or_a_missing_file(docker: Any, outside: _Outside) -> None:
    root = outside.folder()
    for label in ("/proc/self/environ", "../.env", "docker-compose.yml", f"{root}/.env", f"{root}/missing.yml", "/etc/passwd"):
        assert _compose_of(docker, label, compose_roots=[root, "/proc", "/etc"]) is None, label


def test_the_compose_label_cannot_leave_the_root_through_dotdot_or_a_symlink(docker: Any, outside: _Outside) -> None:
    root, other = outside.folder(), outside.folder()
    with open(os.path.join(other, "secret.yml"), "w") as f:
        f.write("password: hunter2\n")
    os.symlink(os.path.join(other, "secret.yml"), os.path.join(root, "link.yml"))
    os.symlink(other, os.path.join(root, "dir"))
    for label in (os.path.join(other, "secret.yml"), f"{root}/../{os.path.basename(other)}/secret.yml", os.path.join(root, "link.yml"), os.path.join(root, "dir", "secret.yml")):
        assert _compose_of(docker, label, compose_roots=[root]) is None, label


def test_the_compose_label_reads_a_regular_file_under_a_root_but_not_a_big_one_or_a_folder(docker: Any, outside: _Outside) -> None:
    root = outside.folder()
    os.mkdir(os.path.join(root, "app"))
    with open(os.path.join(root, "app", "ok.yml"), "w") as f:
        f.write("services: {}\n")
    with open(os.path.join(root, "app", "big.yaml"), "w") as f:
        f.write("x" * (256 * 1024 + 1))
    os.mkdir(os.path.join(root, "app", "dir.yml"))
    ok = os.path.join(root, "app", "ok.yml")
    assert _compose_of(docker, ok, compose_roots=[root]) == {"path": ok, "content": "services: {}\n"}
    assert _compose_of(docker, os.path.join(root, "app", "big.yaml"), compose_roots=[root]) is None
    assert _compose_of(docker, os.path.join(root, "app", "dir.yml"), compose_roots=[root]) is None
    # the sibling folder with the same prefix is not inside the root
    sibling = f"{root}-x"
    os.makedirs(os.path.join(sibling, "app"))
    outside.dirs.append(sibling)
    with open(os.path.join(sibling, "app", "a.yml"), "w") as f:
        f.write("a: 1\n")
    assert _compose_of(docker, os.path.join(sibling, "app", "a.yml"), compose_roots=[root]) is None


def test_the_compose_label_needs_the_files_folder_to_be_a_real_folder_directly_under_a_root(docker: Any, outside: _Outside) -> None:
    root, other = outside.folder(), outside.folder()
    os.makedirs(os.path.join(root, "app", "deeper"))
    for name in (os.path.join(root, "top.yml"), os.path.join(root, "app", "deeper", "deep.yml")):
        with open(name, "w") as f:
            f.write("services: {}\n")
    os.makedirs(os.path.join(other, "real"))
    with open(os.path.join(other, "real", "linked.yml"), "w") as f:
        f.write("services: {}\n")
    os.symlink(os.path.join(other, "real"), os.path.join(root, "linkdir"))  # a link to a folder: not a stack folder
    os.symlink(os.path.join(root, "app"), os.path.join(root, "alias"))
    with open(os.path.join(root, "app", "ok.yml"), "w") as f:
        f.write("services: {}\n")
    for label in (os.path.join(root, "top.yml"), os.path.join(root, "app", "deeper", "deep.yml"), os.path.join(root, "linkdir", "linked.yml"), os.path.join(root, "alias", "ok.yml")):
        assert _compose_of(docker, label, compose_roots=[root]) is None, label
    assert _compose_of(docker, os.path.join(root, "app", "ok.yml"), compose_roots=[root]) is not None


# -- volumes, networks, operations -------------------------------------------------------------------------------------


def test_volumes_in_use_stack_and_404(docker: Any) -> None:
    a = docker()
    volumes = a.get("/volumes").json()["volumes"]
    assert [[v["name"], v["inUse"]] for v in volumes] == [["jobs_state", False], ["old_data", False], ["prod_pgdata", True], ["shop_cache", True], ["shop_pgdata", True]]
    assert volumes[4] == {
        "name": "shop_pgdata", "driver": "local", "mountpoint": "/var/lib/docker/volumes/shop_pgdata/_data", "createdAt": "2026-12-04T08:00:00Z",
        "labels": {"com.docker.compose.project": "shop", "com.docker.compose.volume": "pgdata"}, "stack": "shop", "inUse": True,
    }
    old = a.get("/volumes/old_data").json()["volume"]
    assert (old["name"], old["stack"], old["inUse"]) == ("old_data", None, False)
    assert a.get("/volumes/none").status_code == 404
    assert a.get("/volumes/none").json() == {"error": "get none: no such volume"}


def test_networks_builtin_subnets_containers_stack_and_the_detail_without_hidden_ones(docker: Any) -> None:
    a = docker(settings={"hide": ["internal-*"]})
    networks = a.get("/networks").json()["networks"]
    assert [[n["name"], n["builtin"], n["containers"], n["internal"]] for n in networks] == [
        ["backnet", False, 0, True], ["bridge", True, 2, False], ["host", True, 0, False], ["jobs_default", False, 2, False], ["lan", False, 1, False], ["none", True, 0, False], ["shop_default", False, 3, False],
    ]
    shop = next(n for n in networks if n["name"] == "shop_default")
    assert (shop["driver"], shop["scope"], shop["subnets"], shop["stack"], shop["createdAt"]) == ("bridge", "local", ["172.20.0.0/16"], "shop", "2026-12-04T08:00:00Z")
    bridge = a.get("/networks/bridge").json()
    assert [c["name"] for c in bridge["containers"]] == ["postgres-prod", "toolbox"]
    assert {k: v for k, v in bridge["containers"][0].items() if k != "id"} == {"name": "postgres-prod", "ip": "172.17.0.4"}
    assert a.get("/networks/none-such").status_code == 404


def test_operations_list_and_get(docker: Any) -> None:
    a = docker()
    assert a.get("/operations").json() == {"operations": []}
    assert a.get("/operations/op-9").json() == {"error": "no such operation: op-9"}
    assert a.get("/operations/op-9").status_code == 404


# -- hosts and errors --------------------------------------------------------------------------------------------------


def test_an_unknown_host_is_404_on_every_route_family(docker: Any) -> None:
    a = docker()
    for path in ("/info", "/containers", "/images", "/volumes", "/networks", "/stacks", "/stats", "/stats/history", "/events/summary", "/df"):
        assert a.get(f"{path}?host=nope").json() == {"error": "unknown Docker host: nope"}
    assert a.post("/containers/web/stop?host=nope").status_code == 404
    assert a.delete("/admin/volumes/x?host=nope").status_code == 404


def test_a_second_host_is_reached_with_the_host_query(docker: Any) -> None:
    a = docker()
    other = FakeEngine().start()
    try:
        a.h.settings.hosts = {"other": {"endpoint": other.endpoint}}
        assert a.get("/containers?host=other").json()["host"] == "other"
        assert len(other.calls("GET", "/containers/json")) == 1
    finally:
        other.close()


def test_an_unreachable_host_is_502_and_a_hanging_engine_times_out(docker: Any) -> None:
    a = docker()
    a.h.settings.hosts = {"dead": {"endpoint": "tcp://127.0.0.1:1"}}
    res = a.get("/containers?host=dead")
    assert (res.status_code, res.json()) == (502, {"error": "cannot reach Docker at dead: connection refused"})
    import re as _re
    slow = docker(engine={"hang": _re.compile(r"^/images/json$")}, settings={"timeout_seconds": 1})
    timed = slow.get("/images")
    assert (timed.status_code, timed.json()) == (502, {"error": "cannot reach Docker at local: timed out"})


def test_a_missing_socket_is_502_and_the_engines_own_errors_pass_through(docker: Any) -> None:
    a = docker()
    a.h.settings.hosts = {"gone": {"endpoint": "unix:///nonexistent/docker.sock"}}
    assert a.get("/containers?host=gone").json() == {"error": "cannot reach Docker at gone: the socket does not exist"}
    res = a.post("/containers/web/unpause")  # unpause of a running container: the engine says 409
    assert res.status_code == 409
    assert "is not paused" in res.json()["error"]


def test_invalid_json_bodies_are_400(docker: Any) -> None:
    a = docker()
    res = a.h.client.post(f"{DOCKER}/images/pull", content="{nope", headers={"Content-Type": "application/json"})
    assert res.status_code == 400
    assert isinstance(res.json()["error"], str)
