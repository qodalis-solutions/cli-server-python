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

HIDE = {"hide": ["internal-*"]}
PROTECT = {"protect": ["postgres*"]}


def _both(*parts: dict[str, Any]) -> dict[str, Any]:
    merged: dict[str, Any] = {}
    for p in parts:
        merged.update(p)
    return merged


def cmd(line: str, settings: Optional[dict[str, Any]] = None, dead_host: bool = False, sessions: bool = False, setup: Optional[Callable[[Any], None]] = None) -> dict[str, Any]:
    return {"line": line, "settings": settings, "dead_host": dead_host, "sessions": sessions, "setup": setup}


def with_stack(name: str, content: str = "services:\n  web:\n    image: busybox:musl\n") -> Callable[[Any], None]:
    """A stack folder with a compose file under the harness's ``/srv`` (the fake compose CLI fails ``up`` of a ``fail-*`` project)."""
    def setup(h: Any) -> None:
        os.makedirs(os.path.join(h.compose_root, name), exist_ok=True)
        with open(os.path.join(h.compose_root, name, "compose.yaml"), "w", encoding="utf-8") as f:
            f.write(content)
    return setup


NEW_STACK = "services:\n  web:\n    image: nginx:1.27\n"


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
]


def rest(name: str, method: str, path: str, body: Any = None, settings: Optional[dict[str, Any]] = None, wait_operation: bool = False, setup: Optional[Callable[[Any], None]] = None) -> dict[str, Any]:
    return {"name": name, "method": method, "path": path, "body": body, "settings": settings, "wait_operation": wait_operation, "setup": setup}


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
]

_SETTING_KEYS = {
    "readOnly": "read_only", "timeoutSeconds": "timeout_seconds", "allowUnprotected": "allow_unprotected", "composeRoots": "compose_roots",
    "composeCommand": "compose_command", "composeHosts": "compose_hosts", "composeEnv": "compose_env", "composeTimeoutSeconds": "compose_timeout_seconds",
}
_NO_VALUE_FLAGS = {"--json", "--all", "--yes", "--force", "--volumes", "--internal", "--timestamps", "--follow", "--pull"}
_FLAG = re.compile(r"^--?([A-Za-z][\w-]*)$")


def settings_kwargs(settings: Optional[dict[str, Any]]) -> dict[str, Any]:
    return {_SETTING_KEYS.get(k, k): v for k, v in (settings or {}).items()}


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
    return label


def command_line(s: dict[str, Any], version: int) -> str:
    """One line of ``commands.v<version>.jsonl`` for a scenario."""
    h = start_docker(unix=True, settings=settings_kwargs(s["settings"]))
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


def rest_answer(s: dict[str, Any]) -> str:
    """The text of ``rest/<name>.json`` for a scenario."""
    h = start_docker(unix=True, settings=settings_kwargs(s["settings"]))
    try:
        if s.get("setup"):
            s["setup"](h)
        res = h.client.request(s["method"], f"{DOCKER}{s['path']}", **({"json": s["body"]} if s["body"] is not None else {}))
        label = f"{s['method']} {s['path']}" + (f" {json.dumps(s['body'], separators=(',', ':'))}" if s["body"] is not None else "")
        entry: dict[str, Any] = {"request": label, "status": res.status_code, "body": res.json()}
        if s["wait_operation"]:
            until(lambda: h.client.get(f"{DOCKER}/operations/op-1").json()["operation"]["state"] != "running")
            entry["operation"] = h.client.get(f"{DOCKER}/operations/op-1").json()["operation"]
        return normalize_endpoint(json.dumps(entry, indent=2, ensure_ascii=False), h.engine.endpoint, h.compose_root) + "\n"
    finally:
        h.close()
