"""The expected answers of the Docker plugin for the fixtures: the ``/execute`` answers of the commands (output version 2 and
1) and the REST answers.  The scenarios are those of the Node plugin (``cli-server-node/src/__tests__/docker/transcripts.ts``);
``plugins/docker/fixtures/expected`` holds what Node produces and this server must produce the same, byte for byte for the
commands, as parsed JSON for the REST answers."""

from __future__ import annotations

import json
import os
import re
from typing import Any, Callable, Optional

from qodalis_cli_server_abstractions import command_matches, split_shell_words

from .docker_helpers import DOCKER, normalize_endpoint, start_docker, until
from .docker_registry_scenarios import REGISTRY_COMMAND_SCENARIOS, REGISTRY_REST_SCENARIOS

HIDE = {"hide": ["internal-*"]}
PROTECT = {"protect": ["postgres*"]}


def _both(*parts: dict[str, Any]) -> dict[str, Any]:
    merged: dict[str, Any] = {}
    for p in parts:
        merged.update(p)
    return merged


def cmd(line: str, settings: Optional[dict[str, Any]] = None, dead_host: bool = False, sessions: bool = False, setup: Optional[Callable[[Any], None]] = None, engine: Optional[dict[str, Any]] = None) -> dict[str, Any]:
    return {"line": line, "settings": settings, "dead_host": dead_host, "sessions": sessions, "setup": setup, "engine": engine}


def with_stack(name: str, content: str = "services:\n  web:\n    image: busybox:musl\n") -> Callable[[Any], None]:
    """A stack folder with a compose file under the harness's ``/srv`` (the fake compose CLI fails ``up`` of a ``fail-*`` project)."""
    def setup(h: Any) -> None:
        os.makedirs(os.path.join(h.compose_root, name), exist_ok=True)
        with open(os.path.join(h.compose_root, name, "compose.yaml"), "w", encoding="utf-8") as f:
            f.write(content)
    return setup


NEW_STACK = "services:\n  web:\n    image: nginx:1.27\n"


def made(spec: dict[str, Any], privileged: bool = False) -> Callable[[Any], None]:
    """Creates a container through the plugin before the scenario (one operation: ``prior_ops=1``); ``privileged`` lets it have powers."""
    def setup(h: Any) -> None:
        before = h.settings.allow_privileged
        if privileged:
            h.settings.allow_privileged = True
        res = h.client.post(f"{DOCKER}/admin/containers", json={"spec": spec})
        op_id = res.json()["operation"]["id"]
        until(lambda: h.client.get(f"{DOCKER}/operations/{op_id}").json()["operation"]["state"] != "running")
        h.settings.allow_privileged = before
    return setup


def compose_with(config: dict[str, Any]) -> str:
    """A compose file whose ``config --format json`` the fake CLI answers with this object (``@CWD@`` is the stack's folder)."""
    return f"services: {{}}\n# fake-config: {json.dumps(config, separators=(',', ':'), ensure_ascii=False)}\n"


def own_folder(*paths: str) -> Callable[[Any], None]:
    """Files and folders in the folder of the stack ``newapp`` (it exists before the write, as a stack folder with no compose file)."""
    def setup(h: Any) -> None:
        os.makedirs(os.path.join(h.compose_root, "newapp"), exist_ok=True)
        for path in paths:
            if path.endswith("/"):
                os.makedirs(os.path.join(h.compose_root, "newapp", path), exist_ok=True)
            else:
                os.makedirs(os.path.dirname(os.path.join(h.compose_root, "newapp", path)), exist_ok=True)
                with open(os.path.join(h.compose_root, "newapp", path), "w", encoding="utf-8") as f:
                    f.write("x")
    return setup


def _then(*steps: Callable[[Any], None]) -> Callable[[Any], None]:
    def setup(h: Any) -> None:
        for step in steps:
            step(h)
    return setup


#: The commands, in the order of the files.
COMMAND_SCENARIOS: list[dict[str, Any]] = [
    cmd("docker"),
    cmd("docker hosts"),
    cmd("docker hosts --json"),
    cmd("docker hosts", dead_host=True),
    cmd("docker ps"),
    cmd("docker ps --all"),
    cmd("docker ps --all --stack shop"),
    cmd("docker ps --all --stack nothing"),
    cmd("docker ps --all --json"),
    cmd("docker ps --all", _both(HIDE, PROTECT)),
    cmd("docker ps", {"allowUnprotected": False}),
    cmd("docker stop web", {"allowUnprotected": False}),
    cmd("docker ps --host nope"),
    cmd("docker inspect web"),
    cmd("docker inspect worker"),
    cmd("docker inspect scheduler --json"),
    cmd("docker inspect aa11bb"),
    cmd("docker inspect nope"),
    cmd("docker inspect"),
    cmd("docker inspect internal-agent", HIDE),
    cmd("docker logs web"),
    cmd("docker logs web --tail 2 --timestamps"),
    cmd("docker logs web --since 10m --timestamps"),
    cmd("docker logs toolbox --json"),
    cmd("docker logs web --tail 0"),
    cmd("docker logs web --since yesterday"),
    cmd("docker logs web --follow"),
    cmd("docker stats"),
    cmd("docker stats web --json"),
    cmd("docker stats cache"),
    cmd("docker start worker"),
    cmd("docker stop web db"),
    cmd("docker restart db"),
    cmd("docker kill web"),
    cmd("docker pause web"),
    cmd("docker unpause cache"),
    cmd("docker start cache"),
    cmd("docker stop nope worker"),
    cmd("docker stop postgres-prod web", PROTECT),
    cmd("docker stop web", {"readOnly": True}),
    cmd("docker rm worker"),
    cmd("docker rm worker --yes"),
    cmd("docker rm web worker --yes"),
    cmd("docker rm web --yes --force --volumes"),
    cmd("docker rm postgres-prod --yes", PROTECT),
    cmd("docker exec web echo hi"),
    cmd('docker exec web "id -un"'),
    cmd("docker exec web \"sh -c 'exit 3'\""),
    cmd("docker exec worker ls"),
    cmd("docker exec postgres-prod ls", PROTECT),
    cmd("docker exec web ls", {"readOnly": True}),
    cmd('docker exec --timeout 1 web "sleep 60"'),
    cmd("docker exec web"),
    cmd("docker exec web", sessions=True),
    cmd("docker exec web uname -a"),
    cmd('docker exec web sh -c "echo a; exit 3"'),
    cmd("docker exec web ls -la /"),
    cmd("docker exec web echo --host remote"),
    cmd("docker exec -u root web id -un"),
    cmd('docker exec -it web sh -c "echo hi"', sessions=True),
    cmd("docker exec -it -u root web uname -a", sessions=True),
    cmd("docker exec -it web sh", sessions=True),
    cmd('docker exec -it --user root web "bash -l"', sessions=True),
    cmd("docker exec -it web sh"),
    cmd("docker exec worker", sessions=True),
    cmd("docker exec web", {"readOnly": True}, sessions=True),
    cmd("docker images"),
    cmd("docker images --json"),
    cmd("docker pull busybox:musl"),
    cmd("docker pull broken/image"),
    cmd("docker pull nothing/here:1"),
    cmd("docker pull"),
    cmd("docker rmi busybox:musl"),
    cmd("docker rmi busybox:musl --yes"),
    cmd("docker rmi nginx:1.27 nothing:1 --yes"),
    cmd("docker images prune --yes"),
    cmd("docker images prune --all --yes"),
    cmd("docker images prune"),
    cmd("docker stacks"),
    cmd("docker stacks --json"),
    cmd("docker stacks show shop"),
    cmd("docker stacks show jobs"),
    cmd("docker stacks show nope"),
    cmd("docker stacks start jobs"),
    cmd("docker stacks up jobs"),
    cmd("docker stacks stop shop", {"protect": ["db"]}),
    cmd("docker stacks restart shop"),
    cmd("docker stacks pull jobs"),
    cmd("docker stacks down jobs --yes"),
    cmd("docker stacks down jobs"),
    cmd("docker stacks down shop --yes", {"protect": ["db"]}),
    cmd("docker stacks down jobs --yes", {"protect": ["worker"]}),
    cmd("docker stacks down jobs --yes", {"hide": ["worker"]}),
    cmd("docker stacks --json"),
    cmd("docker stacks show analytics"),
    cmd("docker stacks up analytics"),
    cmd("docker stacks up analytics --pull"),
    cmd("docker compose up analytics"),
    cmd("docker stacks up nofile"),
    cmd("docker stacks up fail-demo", setup=with_stack("fail-demo")),
    cmd("docker stacks up shop", {"protect": ["db"]}),
    cmd("docker stacks up analytics", {"readOnly": True}),
    cmd("docker stacks up analytics", {"composeCommand": "/nonexistent/docker compose"}),
    cmd("docker stacks down analytics --yes"),
    cmd("docker stacks down shop --yes"),
    cmd("docker stacks down shop --volumes --yes"),
    cmd("docker stacks down shop --volumes"),
    cmd("docker stacks down shop --yes", {"hide": ["cache"]}),
    cmd("docker stacks rm analytics --yes"),
    cmd("docker stacks rm analytics"),
    cmd("docker stacks rm shop --yes"),
    cmd("docker stacks rm nofile --yes"),
    cmd("docker volumes"),
    cmd("docker volumes inspect shop_pgdata"),
    cmd("docker volumes inspect nope"),
    cmd("docker volumes create qd-vol --driver local"),
    cmd("docker volumes rm old_data --yes"),
    cmd("docker volumes rm shop_pgdata old_data --yes"),
    cmd("docker volumes prune --yes"),
    cmd("docker networks"),
    cmd("docker networks inspect shop_default"),
    cmd("docker networks create qd-net --internal --subnet 10.60.0.0/24"),
    cmd("docker networks rm backnet --yes"),
    cmd("docker networks rm bridge shop_default --yes"),
    cmd("docker networks prune --yes"),
    cmd("docker system"),
    cmd("docker system info"),
    cmd("docker system info --json"),
    cmd("docker system df"),
    cmd("docker system events"),
    cmd("docker system events --since 1d", HIDE),
    cmd("docker system events --since 5m"),
    cmd("docker system events --since 5m", HIDE),
    cmd("docker system events --since soon"),
    cmd("docker system events --follow"),
    cmd("docker run --name demo -p 8081:80 -e MODE=test --restart unless-stopped nginx:1.27"),
    cmd('docker run --name demo2 nginx:1.27 nginx -g "daemon off;"'),
    cmd("docker run -d --rm --name tmp alpine:3.20 echo hi"),
    cmd("docker run --name nets --network shop_default --network-alias app --network backnet nginx:1.27"),
    cmd("docker run --name vols -v data:/data -v /srv/data:/host:ro --tmpfs /scratch:size=64m nginx:1.27", {"bindMounts": ["/srv"]}),
    cmd("docker run --name big -m 512m --memory-swap 1g --cpus 1.5 --cpu-shares 512 --pids-limit 200 --ulimit nofile=1024:2048 --shm-size 128m nginx:1.27"),
    cmd('docker run --name checked --health-cmd "curl -f http://localhost/" --health-interval 30s --health-retries 3 --stop-signal SIGQUIT --stop-timeout 20 nginx:1.27'),
    cmd('docker run --name quoted -e "GREETING=hello world" -l team=web --entrypoint sh alpine:3.20 -c "echo $GREETING"'),
    cmd("docker run --pull never nginx:1.26"),
    cmd("docker run --pull always --name fresh alpine:3.20"),
    cmd("docker run --privileged nginx:1.27"),
    cmd("docker run --name priv --privileged --cap-add NET_ADMIN --network host nginx:1.27", {"allowPrivileged": True}),
    cmd("docker run -v /etc:/host nginx:1.27"),
    cmd("docker run -v /etc:/host nginx:1.27", {"bindMounts": ["/srv"]}),
    cmd("docker run --name web nginx:1.27"),
    cmd("docker run --name internal-x nginx:1.27", HIDE),
    cmd("docker run --name boom nginx:1.27", engine={"failCreatedStart": True}),
    cmd("docker create --name later -p 8082:80 nginx:1.27"),
    cmd("docker create --name later --restart on-failure:3 -m 256m nginx:1.27", {"readOnly": True}),
    cmd("docker run nothing/here:1"),
    cmd("docker run"),
    cmd("docker run --bogus nginx:1.27"),
    cmd("docker run -z nginx:1.27"),
    cmd("docker run --env-file app.env nginx:1.27"),
    cmd("docker run -m 1000 nginx:1.27"),
    cmd("docker run -m lots nginx:1.27"),
    cmd("docker run -p 99999:80 nginx:1.27"),
    cmd("docker run --restart sometimes nginx:1.27"),
    cmd("docker run --network-alias app nginx:1.27"),
    cmd("docker run --network host --network backnet nginx:1.27", {"allowPrivileged": True}),
    cmd("docker run --name Bad_Name! nginx:1.27"),
    cmd("docker run nginx:1.27", {"allowUnprotected": False}),
    cmd("docker --host nope run nginx:1.27"),
    cmd("docker update --memory 512m --restart always toolbox"),
    cmd("docker update toolbox --cpus 2 --pids-limit 50 --restart on-failure:5"),
    cmd("docker update toolbox"),
    cmd("docker update --memory 0 toolbox"),
    cmd("docker update --name other toolbox"),
    cmd("docker update --memory 512m postgres-prod", PROTECT),
    cmd("docker update --memory 512m web"),
    cmd("docker update --memory 512m nope"),
    cmd("docker update --memory 512m internal-agent", HIDE),
    cmd("docker update --memory 1000 toolbox"),
    cmd("docker update --memory 512m toolbox", {"readOnly": True}),
    cmd("docker update --memory 512m"),
    cmd("docker update --memory 512m toolbox web"),
    cmd('docker run -e "API_KEY=••••••" nginx:1.27'),
    cmd("docker run --network container:internal-agent nginx:1.27", HIDE),
    cmd("docker run -v prod_pgdata:/d nginx:1.27", PROTECT),
    cmd("docker run --name reader -v prod_pgdata:/d:ro nginx:1.27", PROTECT),
    cmd("docker update --memory 64m tmp", setup=made({"name": "tmp", "image": "alpine:3.20", "command": ["sleep", "60"], "autoRemove": True})),
    cmd("docker stacks up priv-demo", setup=with_stack("priv-demo", compose_with({"name": "priv-demo", "services": {"web": {"privileged": True}}}))),
    cmd("docker stacks up ok-demo", setup=with_stack("ok-demo", compose_with({"name": "ok-demo", "services": {"web": {}}}))),
    *REGISTRY_COMMAND_SCENARIOS,
]


def rest(
    name: str, method: str, path: str, body: Any = None, settings: Optional[dict[str, Any]] = None, wait_operation: bool = False, setup: Optional[Callable[[Any], None]] = None,
    engine: Optional[dict[str, Any]] = None, edit: Optional[dict[str, Any]] = None, prior_ops: int = 0,
) -> dict[str, Any]:
    """``edit``: the body is ``{"spec": change(<the spec of this container>), **extra}``, the spec read from ``GET /admin/containers/<container>/spec`` first."""
    return {"name": name, "method": method, "path": path, "body": body, "settings": settings, "wait_operation": wait_operation, "setup": setup, "engine": engine, "edit": edit, "prior_ops": prior_ops}


def _with(spec: dict[str, Any], **changes: Any) -> dict[str, Any]:
    """``{...spec, ...changes}``: keys that exist keep their place, new ones come last; a change of ``None`` drops the key (``undefined``)."""
    out = dict(spec)
    for key, value in changes.items():
        if value is None:
            out.pop(key, None)
        else:
            out[key] = value
    return out


def _edit(container: str, change: Callable[[dict[str, Any]], Any], **extra: Any) -> dict[str, Any]:
    return {"container": container, "change": change, "extra": extra}


#: The REST answers, one file each (``rest/<name>.json``).
REST_SCENARIOS: list[dict[str, Any]] = [
    rest("hosts", "GET", "/hosts"),
    rest("info", "GET", "/info"),
    rest("df", "GET", "/df"),
    rest("events", "GET", "/events", settings=HIDE),
    rest("events-day", "GET", "/events?since=86400&limit=3"),
    rest("containers", "GET", "/containers", settings=_both(HIDE, PROTECT)),
    rest("containers-running", "GET", "/containers?all=false&stack=jobs"),
    rest("container-web", "GET", "/containers/web"),
    rest("container-worker", "GET", "/containers/worker"),
    rest("container-ambiguous", "GET", "/containers/aa11bb"),
    rest("container-hidden", "GET", "/containers/internal-agent", settings=HIDE),
    rest("logs-web", "GET", "/containers/web/logs"),
    rest("logs-web-tail", "GET", "/containers/web/logs?tail=1&timestamps=false"),
    rest("logs-toolbox", "GET", "/containers/toolbox/logs"),
    rest("stats", "GET", "/stats"),
    rest("images", "GET", "/images"),
    rest("stacks", "GET", "/stacks"),
    rest("stack-shop", "GET", "/stacks/shop"),
    rest("stack-none", "GET", "/stacks/none"),
    rest("volumes", "GET", "/volumes"),
    rest("volume-old", "GET", "/volumes/old_data"),
    rest("networks", "GET", "/networks", settings=HIDE),
    rest("network-bridge", "GET", "/networks/bridge", settings=HIDE),
    rest("operations-empty", "GET", "/operations"),
    rest("container-stop", "POST", "/containers/web/stop"),
    rest("container-start-running", "POST", "/containers/web/start"),
    rest("container-protected", "POST", "/containers/postgres-prod/restart", settings=PROTECT),
    rest("container-read-only", "POST", "/containers/web/restart", settings={"readOnly": True}),
    rest("container-unpause-running", "POST", "/containers/web/unpause"),
    rest("pull", "POST", "/images/pull", {"image": "busybox:musl"}, wait_operation=True),
    rest("pull-broken", "POST", "/images/pull", {"image": "broken/image"}, wait_operation=True),
    rest("pull-invalid", "POST", "/images/pull", {}),
    rest("stack-restart", "POST", "/stacks/shop/restart", settings={"protect": ["db"]}),
    rest("stack-pull", "POST", "/stacks/jobs/pull", wait_operation=True),
    rest("exec", "POST", "/exec/web", {"command": ["echo", "hi"]}),
    rest("exec-exit-code", "POST", "/exec/web", {"command": ["sh", "-c", "exit 3"]}),
    rest("exec-timeout", "POST", "/exec/web", {"command": ["sleep", "60"], "timeoutSeconds": 1}),
    rest("exec-invalid", "POST", "/exec/web", {"command": []}),
    rest("container-rm", "DELETE", "/admin/containers/worker"),
    rest("container-rm-running", "DELETE", "/admin/containers/web"),
    rest("containers-prune", "POST", "/admin/containers/prune"),
    rest("image-rm", "DELETE", "/admin/images/busybox:musl"),
    rest("images-prune", "POST", "/admin/images/prune", {"all": True}),
    rest("volume-create", "POST", "/admin/volumes", {"name": "qd-vol", "labels": {"a": "b"}}),
    rest("volume-rm-in-use", "DELETE", "/admin/volumes/shop_pgdata"),
    rest("volumes-prune", "POST", "/admin/volumes/prune"),
    rest("network-create", "POST", "/admin/networks", {"name": "qd-net", "internal": True, "subnet": "10.60.0.0/24"}),
    rest("network-rm-builtin", "DELETE", "/admin/networks/bridge"),
    rest("networks-prune", "POST", "/admin/networks/prune"),
    rest("stack-down", "POST", "/admin/stacks/jobs/down"),
    rest("compose", "GET", "/compose"),
    rest("compose-unavailable", "GET", "/compose", settings={"composeCommand": "/nonexistent/docker compose"}),
    rest("compose-no-roots", "GET", "/compose", settings={"composeRoots": []}),
    rest("stack-analytics", "GET", "/stacks/analytics"),
    rest("stack-compose-write-new", "PUT", "/admin/stacks/newapp/compose", {"content": NEW_STACK}),
    rest("stack-compose-write-existing", "PUT", "/admin/stacks/analytics/compose", {"content": NEW_STACK}),
    rest("stack-compose-write-invalid", "PUT", "/admin/stacks/newapp/compose", {"content": "services:\n  web:\n    image: INVALID\n"}),
    rest("stack-compose-write-name", "PUT", "/admin/stacks/Bad/compose", {"content": NEW_STACK}),
    rest("stack-compose-write-empty", "PUT", "/admin/stacks/newapp/compose", {}),
    rest("stack-compose-write-read-only", "PUT", "/admin/stacks/newapp/compose", {"content": NEW_STACK}, {"readOnly": True}),
    rest("stack-up", "POST", "/admin/stacks/analytics/up", {}, wait_operation=True),
    rest("stack-up-pull", "POST", "/admin/stacks/analytics/up", {"pull": True}, wait_operation=True),
    rest("stack-up-failed", "POST", "/admin/stacks/fail-demo/up", {}, wait_operation=True, setup=with_stack("fail-demo")),
    rest("stack-up-no-file", "POST", "/admin/stacks/nofile/up", {}),
    rest("stack-up-protected", "POST", "/admin/stacks/shop/up", {}, {"protect": ["db"]}),
    rest("stack-up-hidden", "POST", "/admin/stacks/shop/up", {}, {"hide": ["cache"]}),
    rest("stack-down-compose", "POST", "/admin/stacks/shop/down", {"volumes": True}),
    rest("stack-down-compose-hidden", "POST", "/admin/stacks/shop/down", {}, {"hide": ["cache"]}),
    rest("stack-compose-delete", "DELETE", "/admin/stacks/analytics/compose"),
    rest("stack-compose-delete-containers", "DELETE", "/admin/stacks/shop/compose"),
    rest("stack-compose-delete-none", "DELETE", "/admin/stacks/nofile/compose"),
    rest("stack-down-protected-stopped", "POST", "/admin/stacks/jobs/down", settings={"protect": ["worker"]}),
    rest("stack-down-hidden", "POST", "/admin/stacks/jobs/down", settings={"hide": ["worker"]}),
    rest("unprotected-refused", "GET", "/containers", settings={"allowUnprotected": False}),
    rest("unprotected-refused-write", "POST", "/containers/web/restart", settings={"allowUnprotected": False}),
    rest("stats-too-many", "GET", "/stats?ids=" + ",".join(f"c{i}" for i in range(101))),
    rest("stats-duplicates", "GET", "/stats?ids=web,aa11bb2,web"),
    rest("stack-down-protected", "POST", "/admin/stacks/shop/down", settings={"protect": ["db"]}),
    rest("unknown-host", "GET", "/containers?host=nope"),
    # ---- creating and editing containers (section 13) ----
    rest("container-spec-toolbox", "GET", "/admin/containers/toolbox/spec"),
    rest("container-spec-stack", "GET", "/admin/containers/web/spec"),
    rest("container-spec-protected", "GET", "/admin/containers/postgres-prod/spec", settings=PROTECT),
    rest("container-spec-hidden", "GET", "/admin/containers/internal-agent/spec", settings=HIDE),
    rest("container-create", "POST", "/admin/containers", {"spec": {"name": "demo", "image": "nginx:1.27", "ports": [{"private": 80, "public": 8081}], "env": ["MODE=test"], "restartPolicy": "unless-stopped"}}, wait_operation=True),
    rest("container-create-unnamed", "POST", "/admin/containers", {"spec": {"image": "alpine:3.20", "command": ["sleep", "30"]}}, wait_operation=True),
    rest("container-create-no-start", "POST", "/admin/containers", {"spec": {"name": "later", "image": "nginx:1.27"}, "start": False}, wait_operation=True),
    rest("container-create-pull", "POST", "/admin/containers", {"spec": {"name": "older", "image": "nginx:1.26"}}, wait_operation=True),
    rest("container-create-pull-never", "POST", "/admin/containers", {"spec": {"name": "older", "image": "nginx:1.26"}, "pull": "never"}, wait_operation=True),
    rest("container-create-pull-denied", "POST", "/admin/containers", {"spec": {"image": "nothing/here:1"}}, wait_operation=True),
    rest("container-create-start-failed", "POST", "/admin/containers", {"spec": {"name": "boom", "image": "nginx:1.27", "ports": [{"private": 80, "public": 8080}]}}, wait_operation=True, engine={"failCreatedStart": True}),
    rest("container-create-networks", "POST", "/admin/containers", {"spec": {"name": "nets", "image": "nginx:1.27", "networks": [{"name": "shop_default", "aliases": ["app"]}, {"name": "backnet"}]}}, wait_operation=True),
    rest("container-create-bind", "POST", "/admin/containers", {"spec": {"name": "bound", "image": "nginx:1.27", "mounts": [{"type": "bind", "source": "/srv/data/../data", "destination": "/data", "readOnly": True}, {"type": "volume", "source": "bound_data", "destination": "/var/lib/data"}, {"type": "tmpfs", "destination": "/scratch", "tmpfsSizeBytes": 1048576}]}}, settings={"bindMounts": ["/srv/"]}, wait_operation=True),
    rest("container-create-bind-refused", "POST", "/admin/containers", {"spec": {"image": "nginx:1.27", "mounts": [{"type": "bind", "source": "/srv/data", "destination": "/data"}]}}),
    rest("container-create-bind-outside", "POST", "/admin/containers", {"spec": {"image": "nginx:1.27", "mounts": [{"type": "bind", "source": "/srv/../etc", "destination": "/data"}]}}, settings={"bindMounts": ["/srv"]}),
    rest("container-create-privileged-refused", "POST", "/admin/containers", {"spec": {"image": "nginx:1.27", "privileged": True}}),
    rest("container-create-host-network-refused", "POST", "/admin/containers", {"spec": {"image": "nginx:1.27", "networkMode": "host"}}),
    rest("container-create-privileged", "POST", "/admin/containers", {"spec": {"name": "priv", "image": "nginx:1.27", "privileged": True, "capAdd": ["NET_ADMIN"], "networkMode": "host"}}, settings={"allowPrivileged": True}, wait_operation=True),
    rest("container-create-unknown-field", "POST", "/admin/containers", {"spec": {"image": "nginx:1.27", "colour": "red"}}),
    rest("container-create-no-image", "POST", "/admin/containers", {"spec": {"name": "x"}}),
    rest("container-create-memory", "POST", "/admin/containers", {"spec": {"image": "nginx:1.27", "memoryBytes": 1000}}),
    rest("container-create-labels-reserved", "POST", "/admin/containers", {"spec": {"image": "nginx:1.27", "labels": {"com.docker.compose.project": "x"}}}),
    rest("container-create-networks-host", "POST", "/admin/containers", {"spec": {"image": "nginx:1.27", "networkMode": "host", "networks": [{"name": "backnet"}]}}, settings={"allowPrivileged": True}),
    rest("container-create-unknown-network", "POST", "/admin/containers", {"spec": {"image": "nginx:1.27", "networks": [{"name": "nope"}]}}),
    rest("container-create-name-conflict", "POST", "/admin/containers", {"spec": {"name": "web", "image": "nginx:1.27"}}),
    rest("container-create-hidden-name", "POST", "/admin/containers", {"spec": {"name": "internal-x", "image": "nginx:1.27"}}, settings=HIDE),
    rest("container-create-protected-name", "POST", "/admin/containers", {"spec": {"name": "postgres-test", "image": "postgres:17"}}, settings=PROTECT),
    rest("container-create-hidden-label", "POST", "/admin/containers", {"spec": {"name": "sneaky", "image": "nginx:1.27", "labels": {"qodalis.hidden": "true"}}}, settings={"hide": ["label:qodalis.hidden=true"]}),
    rest("container-create-read-only", "POST", "/admin/containers", {"spec": {"image": "nginx:1.27"}}, settings={"readOnly": True}),
    rest("container-create-unprotected-refused", "POST", "/admin/containers", {"spec": {"image": "nginx:1.27"}}, settings={"allowUnprotected": False}),
    rest("container-update-in-place", "PUT", "/admin/containers/toolbox", edit=_edit("toolbox", lambda s: _with(s, restartPolicy="always", maxRetries=None, memoryBytes=536870912, cpus=1, pidsLimit=200)), wait_operation=True),
    rest("container-update-unchanged", "PUT", "/admin/containers/toolbox", edit=_edit("toolbox", lambda s: s), wait_operation=True),
    rest("container-update-recreate", "PUT", "/admin/containers/toolbox", edit=_edit("toolbox", lambda s: _with(s, workdir="/srv", env=[*s["env"], "EXTRA=1"], ports=[{"private": 22, "public": 2223, "ip": "127.0.0.1"}])), settings={"allowPrivileged": True}, wait_operation=True),
    rest("container-update-rename", "PUT", "/admin/containers/toolbox", edit=_edit("toolbox", lambda s: _with(s, name="toolbox2")), settings={"allowPrivileged": True}, wait_operation=True),
    rest("container-update-limit-removed", "PUT", "/admin/containers/toolbox", edit=_edit("toolbox", lambda s: _with(s, memoryBytes=None, memorySwapBytes=None)), settings={"allowPrivileged": True}, wait_operation=True),
    rest("container-update-pull-always", "PUT", "/admin/containers/toolbox", edit=_edit("toolbox", lambda s: s, pull="always"), settings={"allowPrivileged": True}, wait_operation=True),
    rest("container-update-restore", "PUT", "/admin/containers/toolbox", edit=_edit("toolbox", lambda s: _with(s, workdir="/srv")), settings={"allowPrivileged": True}, wait_operation=True, engine={"failCreatedStart": True}),
    rest("container-update-privileged-kept", "PUT", "/admin/containers/toolbox", edit=_edit("toolbox", lambda s: _with(s, memoryBytes=67108864)), wait_operation=True),
    rest("container-update-privileged-recreate", "PUT", "/admin/containers/toolbox", edit=_edit("toolbox", lambda s: _with(s, env=[*s["env"], "EXTRA=1"]))),
    rest("container-update-privileged-added", "PUT", "/admin/containers/toolbox", edit=_edit("toolbox", lambda s: _with(s, capAdd=[*s["capAdd"], "SYS_ADMIN"]))),
    rest("container-update-bind-added", "PUT", "/admin/containers/toolbox", edit=_edit("toolbox", lambda s: _with(s, mounts=[*s["mounts"], {"type": "bind", "source": "/etc", "destination": "/host-etc"}]))),
    rest("container-update-masked-missing", "PUT", "/admin/containers/toolbox", edit=_edit("toolbox", lambda s: _with(s, env=[*s["env"], "NOPE_TOKEN=••••••"]))),
    rest("container-update-name-conflict", "PUT", "/admin/containers/toolbox", edit=_edit("toolbox", lambda s: _with(s, name="web"))),
    rest("container-update-protected", "PUT", "/admin/containers/postgres-prod", {"spec": {"image": "postgres:17"}}, settings=PROTECT),
    rest("container-update-stack", "PUT", "/admin/containers/web", {"spec": {"image": "nginx:1.27"}}),
    rest("container-update-hidden", "PUT", "/admin/containers/internal-agent", {"spec": {"image": "qodalis/agent:1"}}, settings=HIDE),
    rest("container-update-unknown", "PUT", "/admin/containers/nope", {"spec": {"image": "nginx:1.27"}}),
    rest("container-update-invalid", "PUT", "/admin/containers/toolbox", {"spec": {"image": "alpine:3.20", "cpus": 5000}}),
    rest("container-update-read-only", "PUT", "/admin/containers/toolbox", {"spec": {"image": "alpine:3.20"}}, settings={"readOnly": True}),
    # ---- rules found in review ----
    rest("container-create-masked", "POST", "/admin/containers", {"spec": {"image": "nginx:1.27", "env": ["API_KEY=••••••"]}}),
    rest("container-create-container-mode", "POST", "/admin/containers", {"spec": {"name": "sidecar", "image": "nginx:1.27", "networkMode": "container:web", "pidMode": "container:web"}}, wait_operation=True),
    rest("container-create-container-mode-hidden", "POST", "/admin/containers", {"spec": {"image": "nginx:1.27", "networkMode": "container:internal-agent"}}, settings=HIDE),
    rest("container-create-container-mode-unknown", "POST", "/admin/containers", {"spec": {"image": "nginx:1.27", "ipcMode": "container:nope"}}),
    rest("container-create-container-mode-protected", "POST", "/admin/containers", {"spec": {"image": "nginx:1.27", "networkMode": "container:postgres-prod"}}, settings=PROTECT),
    rest("container-create-container-mode-privileged", "POST", "/admin/containers", {"spec": {"image": "nginx:1.27", "pidMode": "container:priv"}}, setup=made({"name": "priv", "image": "nginx:1.27", "privileged": True}, True)),
    rest("container-create-container-mode-host-network", "POST", "/admin/containers", {"spec": {"image": "nginx:1.27", "networkMode": "container:hostnet"}}, setup=made({"name": "hostnet", "image": "nginx:1.27", "networkMode": "host"}, True)),
    rest("container-create-volume-hidden", "POST", "/admin/containers", {"spec": {"image": "nginx:1.27", "mounts": [{"type": "volume", "source": "agent_data", "destination": "/d"}]}}, settings=HIDE),
    rest("container-create-volume-protected", "POST", "/admin/containers", {"spec": {"image": "nginx:1.27", "mounts": [{"type": "volume", "source": "prod_pgdata", "destination": "/d"}]}}, settings=PROTECT),
    rest("container-create-volume-protected-read-only", "POST", "/admin/containers", {"spec": {"name": "reader", "image": "nginx:1.27", "mounts": [{"type": "volume", "source": "prod_pgdata", "destination": "/d", "readOnly": True}]}}, settings=PROTECT, wait_operation=True),
    rest("container-update-auto-remove", "PUT", "/admin/containers/tmp", edit=_edit("tmp", lambda s: _with(s, workdir="/srv")), setup=made({"name": "tmp", "image": "alpine:3.20", "command": ["sleep", "60"], "autoRemove": True})),
    rest("container-update-auto-remove-in-place", "PUT", "/admin/containers/tmp", edit=_edit("tmp", lambda s: _with(s, memoryBytes=67108864)), setup=made({"name": "tmp", "image": "alpine:3.20", "command": ["sleep", "60"], "autoRemove": True}), wait_operation=True, prior_ops=1),
    rest("container-update-privileged-image", "PUT", "/admin/containers/toolbox", edit=_edit("toolbox", lambda s: _with(s, image="alpine:3.19"))),
    rest("container-update-privileged-user", "PUT", "/admin/containers/toolbox", edit=_edit("toolbox", lambda s: _with(s, user="root"))),
    rest("container-update-privileged-image-allowed", "PUT", "/admin/containers/toolbox", edit=_edit("toolbox", lambda s: _with(s, image="alpine:3.20", command=["infinity", "1"])), settings={"allowPrivileged": True}, wait_operation=True),
    rest("stack-compose-write-privileged", "PUT", "/admin/stacks/newapp/compose", {"content": compose_with({"name": "newapp", "services": {"web": {"privileged": True}}})}),
    rest("stack-compose-write-cap-add", "PUT", "/admin/stacks/newapp/compose", {"content": compose_with({"name": "newapp", "services": {"web": {}, "db": {"cap_add": ["NET_ADMIN"]}}})}),
    rest("stack-compose-write-host-network", "PUT", "/admin/stacks/newapp/compose", {"content": compose_with({"name": "newapp", "services": {"web": {"network_mode": "host"}}})}),
    rest("stack-compose-write-privileged-allowed", "PUT", "/admin/stacks/newapp/compose", {"content": compose_with({"name": "newapp", "services": {"web": {"privileged": True, "network_mode": "host"}}})}, settings={"allowPrivileged": True}),
    rest("stack-compose-write-bind-outside", "PUT", "/admin/stacks/newapp/compose", {"content": compose_with({"name": "newapp", "services": {"web": {"volumes": [{"type": "bind", "source": "/etc", "target": "/host"}]}}})}),
    rest("stack-compose-write-bind-own-folder", "PUT", "/admin/stacks/newapp/compose", {"content": compose_with({"name": "newapp", "services": {"web": {"volumes": [{"type": "bind", "source": "@CWD@/data", "target": "/d"}]}}})}, setup=own_folder("data")),
    rest("stack-compose-write-bind-own-folder-missing", "PUT", "/admin/stacks/newapp/compose", {"content": compose_with({"name": "newapp", "services": {"web": {"volumes": [{"type": "bind", "source": "@CWD@/data", "target": "/d"}]}}})}),
    rest("stack-compose-write-bind-allowed-folder", "PUT", "/admin/stacks/newapp/compose", {"content": compose_with({"name": "newapp", "services": {"web": {"volumes": [{"type": "bind", "source": "/data/shared/x", "target": "/d"}]}}})}, settings={"bindMounts": ["/data/shared"]}),
    rest("stack-compose-write-volume-protected", "PUT", "/admin/stacks/newapp/compose", {"content": compose_with({"name": "newapp", "services": {"web": {"volumes": [{"type": "volume", "source": "data", "target": "/d"}]}}, "volumes": {"data": {"name": "prod_pgdata", "external": True}}})}, settings=PROTECT),
    rest("stack-compose-write-volume-hidden", "PUT", "/admin/stacks/newapp/compose", {"content": compose_with({"name": "newapp", "services": {"web": {"volumes": [{"type": "volume", "source": "data", "target": "/d", "read_only": True}]}}, "volumes": {"data": {"name": "agent_data", "external": True}}})}, settings=HIDE),
    rest("stack-compose-write-volume-protected-read-only", "PUT", "/admin/stacks/newapp/compose", {"content": compose_with({"name": "newapp", "services": {"web": {"volumes": [{"type": "volume", "source": "data", "target": "/d", "read_only": True}]}}, "volumes": {"data": {"name": "prod_pgdata", "external": True}}})}, settings=PROTECT),
    rest("stack-compose-write-name-protected", "PUT", "/admin/stacks/newapp/compose", {"content": compose_with({"name": "newapp", "services": {"web": {"container_name": "postgres-new"}}})}, settings=PROTECT),
    rest("stack-compose-write-label-hidden", "PUT", "/admin/stacks/newapp/compose", {"content": compose_with({"name": "newapp", "services": {"web": {"labels": {"qodalis.hidden": "true"}}}})}, settings={"hide": ["label:qodalis.hidden"]}),
    rest("stack-compose-write-mode-hidden", "PUT", "/admin/stacks/newapp/compose", {"content": compose_with({"name": "newapp", "services": {"web": {"network_mode": "container:internal-agent"}}})}, settings=HIDE),
    rest("stack-compose-write-mode-service", "PUT", "/admin/stacks/newapp/compose", {"content": compose_with({"name": "newapp", "services": {"web": {}, "side": {"network_mode": "service:web"}}})}),
    rest("stack-compose-write-volumes-from-protected", "PUT", "/admin/stacks/newapp/compose", {"content": compose_with({"name": "newapp", "services": {"web": {"volumes_from": ["container:postgres-prod:ro"]}}})}, settings=PROTECT),
    rest("container-create-network-host-named", "POST", "/admin/containers", {"spec": {"image": "nginx:1.27", "networks": [{"name": "host"}]}}),
    rest("container-create-mode-chain", "POST", "/admin/containers", {"spec": {"image": "nginx:1.27", "networkMode": "container:hop"}}, setup=_then(made({"name": "hostbox", "image": "nginx:1.27", "networkMode": "host"}, True), made({"name": "hop", "image": "nginx:1.27", "networkMode": "container:hostbox"}, True))),
    rest("stack-compose-write-secret-outside", "PUT", "/admin/stacks/newapp/compose", {"content": compose_with({"name": "newapp", "services": {"web": {}}, "secrets": {"token": {"file": "/etc/shadow"}}})}),
    rest("stack-compose-write-secret-own-folder", "PUT", "/admin/stacks/newapp/compose", {"content": compose_with({"name": "newapp", "services": {"web": {}}, "secrets": {"token": {"file": "@CWD@/token.txt"}}})}, setup=own_folder("token.txt")),
    rest("stack-compose-write-config-outside", "PUT", "/admin/stacks/newapp/compose", {"content": compose_with({"name": "newapp", "services": {"web": {}}, "configs": {"app": {"file": "/etc/passwd"}}})}),
    rest("stack-compose-write-volume-driver-opts", "PUT", "/admin/stacks/newapp/compose", {"content": compose_with({"name": "newapp", "services": {"web": {}}, "volumes": {"data": {"driver_opts": {"type": "nfs", "device": ":/export"}}}})}),
    rest("stack-compose-write-network-host-named", "PUT", "/admin/stacks/newapp/compose", {"content": compose_with({"name": "newapp", "services": {"web": {"networks": ["front"]}}, "networks": {"front": {"name": "host", "external": True}}})}),
    rest("stack-compose-write-runtime", "PUT", "/admin/stacks/newapp/compose", {"content": compose_with({"name": "newapp", "services": {"web": {"runtime": "nvidia"}}})}),
    rest("stack-compose-write-gpus", "PUT", "/admin/stacks/newapp/compose", {"content": compose_with({"name": "newapp", "services": {"web": {"gpus": [{"driver": "nvidia", "count": 1}]}}})}),
    rest("stack-compose-write-build-outside", "PUT", "/admin/stacks/newapp/compose", {"content": compose_with({"name": "newapp", "services": {"web": {"build": {"context": "/srv/other"}}}})}),
    rest("stack-compose-write-build-ssh", "PUT", "/admin/stacks/newapp/compose", {"content": compose_with({"name": "newapp", "services": {"web": {"build": {"context": "@CWD@", "ssh": ["default"]}}}})}, setup=own_folder("Dockerfile")),
    rest("stack-compose-write-build-ok", "PUT", "/admin/stacks/newapp/compose", {"content": compose_with({"name": "newapp", "services": {"web": {"build": {"context": "@CWD@", "additional_contexts": {"base": "docker-image://alpine"}}}}})}, setup=own_folder("Dockerfile")),
    rest("stack-compose-write-volumes-from-privileged", "PUT", "/admin/stacks/newapp/compose", {"content": compose_with({"name": "newapp", "services": {"web": {"volumes_from": ["container:toolbox"]}}})}),
    rest("stack-compose-write-replica-protected", "PUT", "/admin/stacks/newapp/compose", {"content": compose_with({"name": "newapp", "services": {"web": {"scale": 3}}})}, settings={"protect": ["newapp-web-3"]}),
    rest("stack-compose-write-top-level-key", "PUT", "/admin/stacks/newapp/compose", {"content": compose_with({"name": "newapp", "services": {"web": {}}, "include": [{"path": "other.yml"}]})}),
    rest("stack-compose-write-service-key", "PUT", "/admin/stacks/newapp/compose", {"content": compose_with({"name": "newapp", "services": {"web": {"use_api_socket": True}}})}),
    rest("stack-compose-write-hook-privileged", "PUT", "/admin/stacks/newapp/compose", {"content": compose_with({"name": "newapp", "services": {"web": {"post_start": [{"command": "chown 1:1 /d", "privileged": True}]}}})}),
    rest("stack-compose-write-build-cache-local", "PUT", "/admin/stacks/newapp/compose", {"content": compose_with({"name": "newapp", "services": {"web": {"build": {"context": "@CWD@", "cache_to": ["type=local,dest=/cache"]}}}})}, setup=own_folder("Dockerfile")),
    rest("stack-compose-write-network-driver-opts", "PUT", "/admin/stacks/newapp/compose", {"content": compose_with({"name": "newapp", "services": {"web": {}}, "networks": {"front": {"driver": "macvlan", "driver_opts": {"parent": "eth0"}}}})}),
    rest("stack-compose-write-env-file-outside", "PUT", "/admin/stacks/newapp/compose", {"content": compose_with({"name": "newapp", "services": {"web": {"env_file": [{"path": "/etc/shadow"}]}}})}),
    rest("stack-compose-write-env-file-own-folder", "PUT", "/admin/stacks/newapp/compose", {"content": compose_with({"name": "newapp", "services": {"web": {"env_file": [{"path": "@CWD@/app.env"}]}}})}, setup=own_folder("app.env")),
    rest("stack-compose-write-dockerfile-outside", "PUT", "/admin/stacks/newapp/compose", {"content": compose_with({"name": "newapp", "services": {"web": {"build": {"context": "@CWD@", "dockerfile": "/etc/passwd"}}}})}),
    rest("stack-compose-write-bind-stack-folder", "PUT", "/admin/stacks/newapp/compose", {"content": compose_with({"name": "newapp", "services": {"web": {"volumes": [{"type": "bind", "source": "@CWD@", "target": "/d"}]}}})}),
    rest("stack-compose-write-bind-nested", "PUT", "/admin/stacks/newapp/compose", {"content": compose_with({"name": "newapp", "services": {"web": {"volumes": [{"type": "bind", "source": "@CWD@/data", "target": "/d"}]}, "db": {"volumes": [{"type": "bind", "source": "@CWD@/data/sub", "target": "/s"}]}}})}, setup=own_folder("data/sub/")),
    rest("container-create-bind-nested", "POST", "/admin/containers", {"spec": {"image": "nginx:1.27", "mounts": [{"type": "bind", "source": "/data/shared/a", "destination": "/a"}, {"type": "bind", "source": "/data/shared/a/b", "destination": "/b"}]}}, settings={"bindMounts": ["/data/shared"]}),
    rest("stack-compose-write-logging-driver", "PUT", "/admin/stacks/newapp/compose", {"content": compose_with({"name": "newapp", "services": {"web": {"logging": {"driver": "gelf", "options": {"gelf-address": "udp://logs:12201"}}}}})}),
    rest("stack-compose-write-logging-driver-allowed", "PUT", "/admin/stacks/newapp/compose", {"content": compose_with({"name": "newapp", "services": {"web": {"logging": {"driver": "json-file", "options": {"max-size": "10m"}}}}})}),
    rest("stack-compose-write-annotation", "PUT", "/admin/stacks/newapp/compose", {"content": compose_with({"name": "newapp", "services": {"web": {"annotations": {"run.oci.keep_original_groups": "1"}}}})}),
    rest("stack-compose-write-external-network-macvlan", "PUT", "/admin/stacks/newapp/compose", {"content": compose_with({"name": "newapp", "services": {"web": {"networks": ["front"]}}, "networks": {"front": {"name": "lan", "external": True}}})}),
    rest("stack-compose-write-build-context-nested", "PUT", "/admin/stacks/newapp/compose", {"content": compose_with({"name": "newapp", "services": {"web": {"volumes": [{"type": "bind", "source": "@CWD@/data", "target": "/d"}], "build": {"context": "@CWD@/data/sub"}}}})}, setup=own_folder("data/sub/", "data/sub/Dockerfile")),
    rest("stack-compose-write-secret-nested", "PUT", "/admin/stacks/newapp/compose", {"content": compose_with({"name": "newapp", "services": {"web": {"volumes": [{"type": "bind", "source": "@CWD@/data", "target": "/d"}]}}, "secrets": {"token": {"file": "@CWD@/data/token.txt"}}})}, setup=own_folder("data/token.txt")),
    rest("container-create-log-driver", "POST", "/admin/containers", {"spec": {"image": "nginx:1.27", "logDriver": "gelf", "logOptions": {"gelf-address": "udp://logs:12201"}}}),
    rest("container-create-network-macvlan", "POST", "/admin/containers", {"spec": {"image": "nginx:1.27", "networks": [{"name": "lan"}]}}),
    rest("stack-up-privileged", "POST", "/admin/stacks/priv-demo/up", {}, setup=with_stack("priv-demo", compose_with({"name": "priv-demo", "services": {"web": {"privileged": True}}}))),
    rest("stack-up-bind-outside", "POST", "/admin/stacks/bind-demo/up", {}, setup=with_stack("bind-demo", compose_with({"name": "bind-demo", "services": {"web": {"volumes": [{"type": "bind", "source": "/etc", "target": "/host"}]}}}))),
    rest("stack-up-rules-ok", "POST", "/admin/stacks/ok-demo/up", {}, setup=_then(with_stack("ok-demo", compose_with({"name": "ok-demo", "services": {"web": {"volumes": [{"type": "bind", "source": "@CWD@/html", "target": "/h"}]}}})), lambda h: os.mkdir(os.path.join(h.compose_root, "ok-demo", "html"))), wait_operation=True),
    *REGISTRY_REST_SCENARIOS,
]

_SETTING_KEYS = {
    "readOnly": "read_only", "timeoutSeconds": "timeout_seconds", "allowUnprotected": "allow_unprotected", "composeRoots": "compose_roots",
    "composeCommand": "compose_command", "composeHosts": "compose_hosts", "composeEnv": "compose_env", "composeTimeoutSeconds": "compose_timeout_seconds",
}
_NO_VALUE_FLAGS = {
    "--json", "--all", "--yes", "--force", "--volumes", "--internal", "--timestamps", "--follow", "--pull", "--rm", "--privileged", "--init", "--no-healthcheck",
    "-d", "-P", "-t", "-i", "-it", "--read-only",
}
_FLAG = re.compile(r"^--?([A-Za-z][\w-]*)$")


def settings_kwargs(settings: Optional[dict[str, Any]]) -> dict[str, Any]:
    return {_SETTING_KEYS.get(k, re.sub(r"[A-Z]", lambda m: "_" + m.group(0).lower(), k)): v for k, v in (settings or {}).items()}


def engine_kwargs(engine: Optional[dict[str, Any]]) -> dict[str, Any]:
    """The options of a scenario's fake engine (named as in the Node fake: ``failCreatedStart``) as keyword arguments."""
    return {re.sub(r"[A-Z]", lambda m: "_" + m.group(0).lower(), k): v for k, v in (engine or {}).items()}


def execute(h: Any, line: str, output_version: int, sessions: bool = False) -> dict[str, Any]:
    """``/execute`` as the web terminal sends it: the sub-commands the registry knows become ``chainCommands``."""
    command, *words = split_shell_words(line)
    chain: list[str] = []
    positionals: list[str] = []
    args: dict[str, Any] = {}
    processor = h.cli.registry.find_processor(command)
    i = 0
    while i < len(words):
        w = words[i]
        flag = _FLAG.match(w)
        if flag:
            nxt = words[i + 1] if i + 1 < len(words) else None
            if nxt is not None and not re.match(r"^--?[A-Za-z]", nxt) and w not in _NO_VALUE_FLAGS:
                args[flag.group(1)] = nxt
                i += 1
            else:
                args[flag.group(1)] = True
            i += 1
            continue
        sub = next((p for p in (processor.processors or []) if command_matches(p, w)), None) if not positionals and processor is not None else None
        if sub is not None:
            chain.append(w)
            processor = sub
        else:
            positionals.append(w)
        i += 1
    body: dict[str, Any] = {"command": command, "chainCommands": chain, "rawCommand": line, "positionals": positionals, "args": args, "outputVersion": output_version}
    if positionals:
        body["value"] = " ".join(positionals)
    if sessions:
        body["sessions"] = True
    res = h.client.post("/api/v1/qcli/execute", json=body)
    data = res.json()
    return {"exitCode": data.get("exitCode", 0) if isinstance(data, dict) else 0, "outputs": data.get("outputs", data) if isinstance(data, dict) else data}


def command_label(s: dict[str, Any]) -> str:
    label = s["line"]
    if s["settings"]:
        label += " " + json.dumps(s["settings"], separators=(",", ":"))
    if s["dead_host"]:
        label += " [+ host remote: tcp://127.0.0.1:1]"
    if s["sessions"]:
        label += " [sessions]"
    if s.get("engine"):
        label += f" [engine {json.dumps(s['engine'], separators=(',', ':'))}]"
    return label


def command_line(s: dict[str, Any], version: int) -> str:
    """One line of ``commands.v<version>.jsonl`` for a scenario."""
    h = start_docker(unix=True, settings=settings_kwargs(s["settings"]), engine=engine_kwargs(s.get("engine")))
    try:
        if s.get("setup"):
            s["setup"](h)
        if s["dead_host"]:
            h.settings.hosts = {"remote": {"endpoint": "tcp://127.0.0.1:1"}}
        result = execute(h, s["line"], version, s["sessions"])
        text = json.dumps({"command": command_label(s), "exitCode": result["exitCode"], "outputs": result["outputs"]}, separators=(",", ":"), ensure_ascii=False)
        return normalize_endpoint(text, h.engine.endpoint, h.compose_root)
    finally:
        h.close()


def _hide_passwords(value: Any) -> Any:
    """A password in a request body is never written down, not even in the expected files."""
    if isinstance(value, dict):
        return {k: "***" if k == "password" else _hide_passwords(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_hide_passwords(v) for v in value]
    return value


def rest_answer(s: dict[str, Any]) -> str:
    """The text of ``rest/<name>.json`` for a scenario."""
    h = start_docker(unix=True, settings=settings_kwargs(s["settings"]), engine=engine_kwargs(s.get("engine")))
    try:
        if s.get("setup"):
            s["setup"](h)
        body = s["body"]
        if s.get("edit"):
            edit = s["edit"]
            read = h.client.get(f"{DOCKER}/admin/containers/{edit['container']}/spec").json()
            body = {"spec": edit["change"](read["spec"]), **edit["extra"]}
        res = h.client.request(s["method"], f"{DOCKER}{s['path']}", **({"json": body} if body is not None else {}))
        label = f"{s['method']} {s['path']}" + (f" {json.dumps(_hide_passwords(body), separators=(',', ':'), ensure_ascii=False)}" if body is not None else "")
        entry: dict[str, Any] = {"request": label, "status": res.status_code, "body": res.json()}
        if s["wait_operation"]:
            op_path = f"{DOCKER}/operations/op-{s.get('prior_ops', 0) + 1}"
            until(lambda: h.client.get(op_path).json()["operation"]["state"] != "running")
            entry["operation"] = h.client.get(op_path).json()["operation"]
        return normalize_endpoint(json.dumps(entry, indent=2, ensure_ascii=False), h.engine.endpoint, h.compose_root) + "\n"
    finally:
        h.close()
