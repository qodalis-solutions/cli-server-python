"""The scenarios of section 14 (registries, stack containers, the Console's lists) for the expected files: ``docker_transcripts``
adds them to ``COMMAND_SCENARIOS`` and ``REST_SCENARIOS``.  They are those of the Node plugin
(``cli-server-node/src/__tests__/docker/registry-scenarios.ts``).  The fixture logins are the ones of
``plugins/docker/fixtures/engine/registries.json``; a request body's ``password`` is written as ``***`` in the expected files
(see ``docker_transcripts.rest_answer``), and nothing the plugin answers may contain a password: ``test_docker_registries`` greps for them."""

from __future__ import annotations

import json
import os
import tempfile
from typing import Any, Callable, Optional

from .docker_fake_engine import ENGINE_FIXTURES
from .docker_helpers import DOCKER

with open(os.path.join(ENGINE_FIXTURES, "registries.json"), encoding="utf-8") as _file:
    #: The fixture logins by server (``registries.json`` of the engine fixtures).
    FIXTURE_LOGINS: dict[str, dict[str, Any]] = json.load(_file)
FIXTURE_SERVERS = list(FIXTURE_LOGINS)
#: Passwords used by scenarios that must be refused (they are secrets too: nothing may answer them).
WRONG_PASSWORDS = ["not-the-password-1", "p-unknown-2", "stored-wrong-3", "long-password-4"]
#: Every password of the registry scenarios: none may appear in any answer, transcript, log or audit entry.
ALL_PASSWORDS = [*(login["password"] for login in FIXTURE_LOGINS.values()), *WRONG_PASSWORDS]

HIDE = {"hide": ["internal-*"]}
PROTECT = {"protect": ["postgres*"]}


def login(server: str) -> dict[str, str]:
    return {"server": server, "username": FIXTURE_LOGINS[server]["username"], "password": FIXTURE_LOGINS[server]["password"]}


def plugin_data_dir(h: Any) -> str:
    """The plugin's own data folder of a harness."""
    return os.path.join(h.data_dir, "plugin-data", "docker")


def write_store(h: Any, entries: list[dict[str, str]]) -> None:
    """Writes the registries file as it is kept (0600): for entries a login through the engine could not make (a wrong password, 50 of them)."""
    at = "2026-12-04T10:15:00Z"
    os.makedirs(plugin_data_dir(h), exist_ok=True)
    path = os.path.join(plugin_data_dir(h), "registries.json")
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump({"registries": [{**e, "addedBy": "anonymous", "addedAt": at, "updatedAt": at} for e in entries]}, f)


def with_logins(*servers: str) -> Callable[[Any], None]:
    """Adds the fixture logins through the routes (the engine of the fixtures accepts them)."""
    def setup(h: Any) -> None:
        # the scenario may be read-only: the logins were there before
        read_only = h.settings.read_only
        h.settings.read_only = False
        try:
            for server in servers:
                res = h.client.post(f"{DOCKER}/admin/registries", json=login(server))
                assert res.status_code == 201, res.text
        finally:
            h.settings.read_only = read_only
    return setup


def stored_wrong(server: str) -> Callable[[Any], None]:
    return lambda h: write_store(h, [{"server": server, "username": FIXTURE_LOGINS[server]["username"], "password": "stored-wrong-3"}])


def fifty(h: Any) -> None:
    write_store(h, [{"server": f"r{i + 1:02d}.example.com", "username": "u", "password": f"pw-{i}"} for i in range(50)])


def add(server: str, username: str, password: str) -> dict[str, str]:
    """A request body for ``POST /admin/registries``."""
    return {"server": server, "username": username, "password": password}


CI = login("registry.example.com")


def stack_folder(name: str) -> Callable[[Any], None]:
    """A stack folder with a compose file (the fake compose answers ``up`` of ``leak-*`` by echoing the logins it was given)."""
    def setup(h: Any) -> None:
        os.makedirs(os.path.join(h.compose_root, name), exist_ok=True)
        with open(os.path.join(h.compose_root, name, "compose.yaml"), "w", encoding="utf-8") as f:
            f.write("services:\n  web:\n    image: busybox:musl\n")
    return setup


def holder(h: Any) -> None:
    """A stack folder that holds a link to the server's data folder: it is ignored."""
    stack_folder("holder")(h)
    os.symlink(h.data_dir, os.path.join(h.compose_root, "holder", "data"))


def _leak_setup(h: Any) -> None:
    stack_folder("leak-demo")(h)
    with_logins("registry.example.com", "docker.io")(h)


NEW_FILE = "services:\n  web:\n    image: nginx:1.27\n"
PRIVATE_LABEL = os.path.join(tempfile.gettempdir(), "qcli-docker-fixture", "compose.json")


def cmd(line: str, settings: Optional[dict[str, Any]] = None, setup: Optional[Callable[[Any], None]] = None) -> dict[str, Any]:
    return {"line": line, "settings": settings, "dead_host": False, "sessions": False, "setup": setup, "engine": None}


def rest(
    name: str, method: str, path: str, body: Any = None, settings: Optional[dict[str, Any]] = None, wait_operation: bool = False,
    setup: Optional[Callable[[Any], None]] = None, engine: Optional[dict[str, Any]] = None, edit: Optional[dict[str, Any]] = None,
) -> dict[str, Any]:
    return {"name": name, "method": method, "path": path, "body": body, "settings": settings, "wait_operation": wait_operation, "setup": setup, "engine": engine, "edit": edit, "prior_ops": 0}


def _edit(container: str, change: Callable[[dict[str, Any]], Any]) -> dict[str, Any]:
    return {"container": container, "change": change, "extra": {}}


def connect(name: str, network: str, body: Any, settings: Optional[dict[str, Any]] = None, path: Optional[str] = None) -> dict[str, Any]:
    return rest(name, "POST", path or f"/admin/networks/{network}/connect", body, settings)


def disconnect(name: str, network: str, body: Any, settings: Optional[dict[str, Any]] = None) -> dict[str, Any]:
    return rest(name, "POST", f"/admin/networks/{network}/disconnect", body, settings)


REGISTRY_COMMAND_SCENARIOS: list[dict[str, Any]] = [
    cmd("docker registries"),
    cmd("docker registries", setup=with_logins("registry.example.com", "ghcr.io")),
    cmd("docker registries --json", setup=with_logins("registry.example.com", "ghcr.io")),
    cmd("docker login registry.example.com"),
    cmd("docker login registry.example.com --username ci"),
    cmd("docker login"),
    cmd("docker login registry.example.com --password secret-on-the-line"),
    cmd("docker login bad!host"),
    cmd("docker login registry.example.com", {"readOnly": True}),
    cmd("docker logout registry.example.com --yes", setup=with_logins("registry.example.com")),
    cmd("docker logout registry.example.com", setup=with_logins("registry.example.com")),
    cmd("docker logout https://registry.example.com/v2/ -y", setup=with_logins("registry.example.com")),
    cmd("docker logout nope.example.com --yes"),
    cmd("docker logout"),
    cmd("docker logout registry.example.com --yes", {"readOnly": True}, with_logins("registry.example.com")),
    cmd("docker networks connect backnet toolbox"),
    cmd("docker networks connect backnet toolbox --alias tb"),
    cmd("docker networks connect bridge toolbox"),
    cmd("docker networks connect host toolbox"),
    cmd("docker networks connect backnet"),
    cmd("docker networks connect backnet internal-agent", HIDE),
    cmd("docker networks connect backnet postgres-prod", PROTECT),
    cmd("docker networks connect nope toolbox"),
    cmd("docker networks connect lan toolbox", {"allowPrivileged": False}),
    cmd("docker networks connect lan toolbox", {"allowPrivileged": True}),
    cmd("docker networks connect backnet toolbox", {"readOnly": True}),
    cmd("docker networks disconnect shop_default web"),
    cmd("docker networks disconnect shop_default web --force"),
    cmd("docker networks disconnect shop_default"),
    cmd("docker networks disconnect none web"),
    cmd("docker networks disconnect shop_default web", {"readOnly": True}),
    cmd("docker stacks", {"protect": ["db"]}),
    cmd("docker volumes inspect prod_pgdata", PROTECT),
    cmd("docker volumes inspect shop_pgdata", {"hide": ["db"]}),
]

REGISTRY_REST_SCENARIOS: list[dict[str, Any]] = [
    # ---- 14.1 registries
    rest("registries-empty", "GET", "/admin/registries"),
    rest("registries-list", "GET", "/admin/registries", setup=with_logins("registry.example.com", "ghcr.io", "docker.io")),
    rest("registry-add", "POST", "/admin/registries", add("registry.example.com", CI["username"], CI["password"])),
    rest("registry-add-normalized", "POST", "/admin/registries", add("HTTPS://Registry.Example.com/v2/path/", CI["username"], CI["password"])),
    rest("registry-add-hub", "POST", "/admin/registries", add("https://index.docker.io/v1/", FIXTURE_LOGINS["docker.io"]["username"], FIXTURE_LOGINS["docker.io"]["password"])),
    rest("registry-add-wrong-password", "POST", "/admin/registries", add("registry.example.com", CI["username"], "not-the-password-1")),
    rest("registry-add-unknown-registry", "POST", "/admin/registries", add("other.example.org", "u", "p-unknown-2")),
    rest("registry-add-duplicate", "POST", "/admin/registries", add("registry.example.com", CI["username"], CI["password"]), setup=with_logins("registry.example.com")),
    rest("registry-add-duplicate-hub-alias", "POST", "/admin/registries", add("registry-1.docker.io", FIXTURE_LOGINS["docker.io"]["username"], FIXTURE_LOGINS["docker.io"]["password"]), setup=with_logins("docker.io")),
    rest("registry-add-too-many", "POST", "/admin/registries", add("ghcr.io", FIXTURE_LOGINS["ghcr.io"]["username"], FIXTURE_LOGINS["ghcr.io"]["password"]), setup=fifty),
    rest("registry-add-no-body", "POST", "/admin/registries", {}),
    rest("registry-add-server-bad", "POST", "/admin/registries", add("bad host!", "u", "p")),
    rest("registry-add-server-long", "POST", "/admin/registries", add("a" * 254, "u", "p")),
    rest("registry-add-server-control", "POST", "/admin/registries", add("reg\u0007istry.example.com", "u", "p")),
    rest("registry-add-username-empty", "POST", "/admin/registries", add("registry.example.com", "", "p")),
    rest("registry-add-username-colon", "POST", "/admin/registries", add("registry.example.com", "a:b", "p")),
    rest("registry-add-username-long", "POST", "/admin/registries", add("registry.example.com", "u" * 256, "p")),
    rest("registry-add-username-control", "POST", "/admin/registries", add("registry.example.com", "u\nx", "p")),
    rest("registry-add-password-empty", "POST", "/admin/registries", add("registry.example.com", "ci", "")),
    rest("registry-add-password-long", "POST", "/admin/registries", add("registry.example.com", "ci", "long-password-4" + "x" * 4082)),
    rest("registry-add-password-control", "POST", "/admin/registries", add("registry.example.com", "ci", "pw\u0000x")),
    rest("registry-add-unknown-host", "POST", "/admin/registries?host=nope", add("registry.example.com", CI["username"], CI["password"])),
    rest("registry-add-read-only", "POST", "/admin/registries", add("registry.example.com", CI["username"], CI["password"]), {"readOnly": True}),
    rest("registry-add-unprotected-refused", "POST", "/admin/registries", add("registry.example.com", CI["username"], CI["password"]), {"allowUnprotected": False}),
    rest("registry-update-password", "PUT", "/admin/registries/registry.example.com", {"password": CI["password"]}, setup=with_logins("registry.example.com")),
    rest("registry-update-wrong-password", "PUT", "/admin/registries/registry.example.com", {"password": "not-the-password-1"}, setup=with_logins("registry.example.com")),
    rest("registry-update-username-refused", "PUT", "/admin/registries/registry.example.com", {"username": "someone-else"}, setup=with_logins("registry.example.com")),
    rest("registry-update-encoded-server", "PUT", "/admin/registries/https%3A%2F%2FRegistry.Example.com%2Fv2%2F", {"username": "ci"}, setup=with_logins("registry.example.com")),
    rest("registry-update-unknown", "PUT", "/admin/registries/nope.example.com", {"password": "p-unknown-2"}),
    rest("registry-update-empty", "PUT", "/admin/registries/registry.example.com", {}, setup=with_logins("registry.example.com")),
    rest("registry-update-invalid", "PUT", "/admin/registries/registry.example.com", {"username": ""}, setup=with_logins("registry.example.com")),
    rest("registry-update-read-only", "PUT", "/admin/registries/registry.example.com", {"password": CI["password"]}, {"readOnly": True}, setup=with_logins("registry.example.com")),
    rest("registry-delete", "DELETE", "/admin/registries/registry.example.com", setup=with_logins("registry.example.com", "ghcr.io")),
    rest("registry-delete-hub-alias", "DELETE", "/admin/registries/https%3A%2F%2Findex.docker.io%2Fv1%2F", setup=with_logins("docker.io")),
    rest("registry-delete-unknown", "DELETE", "/admin/registries/nope.example.com"),
    rest("registry-delete-read-only", "DELETE", "/admin/registries/registry.example.com", settings={"readOnly": True}, setup=with_logins("registry.example.com")),
    rest("registry-test-ok", "POST", "/admin/registries/registry.example.com/test", setup=with_logins("registry.example.com")),
    rest("registry-test-refused", "POST", "/admin/registries/registry.example.com/test", setup=stored_wrong("registry.example.com")),
    rest("registry-test-unknown", "POST", "/admin/registries/nope.example.com/test"),
    rest("registry-test-unknown-host", "POST", "/admin/registries/registry.example.com/test?host=nope", setup=with_logins("registry.example.com")),
    rest("registry-test-unreachable", "POST", "/admin/registries/registry.example.com/test?host=remote", settings={"hosts": {"remote": {"endpoint": "tcp://127.0.0.1:1"}}}, setup=with_logins("registry.example.com")),
    # every pull sends the login of the image's registry
    rest("pull-private", "POST", "/images/pull", {"image": "registry.example.com/team/app:1.0"}, setup=with_logins("registry.example.com"), wait_operation=True),
    rest("pull-private-no-login", "POST", "/images/pull", {"image": "registry.example.com/team/app:1.0"}, wait_operation=True),
    rest("pull-private-wrong-login", "POST", "/images/pull", {"image": "registry.example.com/team/app:1.0"}, setup=stored_wrong("registry.example.com"), wait_operation=True),
    rest("pull-private-hub", "POST", "/images/pull", {"image": "acme/private:2"}, setup=with_logins("docker.io"), wait_operation=True),
    rest("pull-private-hub-no-login", "POST", "/images/pull", {"image": "acme/private:2"}, wait_operation=True),
    # ---- 14.2 containers of stacks
    rest("container-spec-stack-unmanaged", "GET", "/admin/containers/scheduler/spec"),
    rest("container-spec-stack-no-roots", "GET", "/admin/containers/web/spec", settings={"composeRoots": []}),
    rest("container-spec-stack-protected-member", "GET", "/admin/containers/web/spec", settings={"protect": ["db"]}),
    rest("container-spec-stack-protected", "GET", "/admin/containers/db/spec", settings={"protect": ["db"]}),
    rest("container-spec-stack-no-compose", "GET", "/admin/containers/web/spec", settings={"composeCommand": "/nonexistent/docker compose"}),
    rest("container-update-stack-unmanaged-in-place", "PUT", "/admin/containers/scheduler", edit=_edit("scheduler", lambda s: {**s, "memoryBytes": 67108864}), wait_operation=True),
    rest("container-update-stack-unmanaged-recreate", "PUT", "/admin/containers/scheduler", edit=_edit("scheduler", lambda s: {**s, "env": [*(s.get("env") or []), "EXTRA=1"]}), settings={"allowPrivileged": True}, wait_operation=True),
    rest("container-update-stack-no-roots", "PUT", "/admin/containers/web", edit=_edit("web", lambda s: {**s, "workdir": "/srv"}), settings={"composeRoots": [], "allowPrivileged": True}, wait_operation=True),
    rest("container-update-stack-managed-protected-member", "PUT", "/admin/containers/web", {"spec": {"image": "nginx:1.27"}}, {"protect": ["db"]}),
    # ---- 14.3 stacks
    rest("stacks-protected-member", "GET", "/stacks", settings={"protect": ["db"]}),
    rest("stacks-hidden-member", "GET", "/stacks", settings={"hide": ["cache"]}),
    rest("stacks-no-compose-cli", "GET", "/stacks", settings={"composeCommand": "/nonexistent/docker compose"}),
    rest("stacks-no-roots", "GET", "/stacks", settings={"composeRoots": []}),
    rest("stacks-compose-host-off", "GET", "/stacks", settings={"composeHosts": []}),
    rest("stack-shop-no-roots", "GET", "/stacks/shop", settings={"composeRoots": []}),
    rest("stack-logs-shop", "GET", "/stacks/shop/logs"),
    rest("stack-logs-shop-tail", "GET", "/stacks/shop/logs?tail=1"),
    rest("stack-logs-shop-since", "GET", "/stacks/shop/logs?since=2026-12-04T08:00:06Z"),
    rest("stack-logs-jobs", "GET", "/stacks/jobs/logs"),
    rest("stack-logs-down", "GET", "/stacks/analytics/logs"),
    rest("stack-logs-unknown", "GET", "/stacks/nope/logs"),
    rest("stack-logs-bad-tail", "GET", "/stacks/shop/logs?tail=0"),
    rest("stack-logs-bad-since", "GET", "/stacks/shop/logs?since=yesterday"),
    rest("stack-logs-hidden-member", "GET", "/stacks/shop/logs", settings={"hide": ["cache"]}),
    rest("stack-logs-unknown-host", "GET", "/stacks/shop/logs?host=nope"),
    # a label that points into the plugin's private folder (here ``<system tmp>/qcli-docker-fixture/compose.json``, where an ``up`` without a data folder ran)
    rest("stack-shop-private-label", "GET", "/stacks/shop", engine={"configFilesLabel": PRIVATE_LABEL}),
    rest("stack-jobs-private-label", "GET", "/stacks/jobs", engine={"configFilesLabel": PRIVATE_LABEL}),
    rest("container-web-private-label", "GET", "/containers/web", engine={"configFilesLabel": PRIVATE_LABEL}),
    rest("containers-jobs-private-label", "GET", "/containers?stack=jobs", engine={"configFilesLabel": PRIVATE_LABEL}),
    # ---- 14.7 rules found in review
    rest("stack-compose-write-protected-member", "PUT", "/admin/stacks/shop/compose", {"content": NEW_FILE}, {"protect": ["db"]}),
    rest("stack-compose-write-hidden-member", "PUT", "/admin/stacks/shop/compose", {"content": NEW_FILE}, {"hide": ["cache"]}),
    rest("stack-compose-delete-protected-member", "DELETE", "/admin/stacks/shop/compose", settings={"protect": ["db"]}),
    rest("stack-compose-delete-hidden-member", "DELETE", "/admin/stacks/shop/compose", settings={"hide": ["cache"]}),
    rest("stack-compose-delete-with-containers", "DELETE", "/admin/stacks/shop/compose"),
    rest("stacks-data-folder-ignored", "GET", "/stacks", setup=holder),
    rest("stack-data-folder-ignored", "GET", "/stacks/holder", setup=holder),
    rest("stack-data-folder-up", "POST", "/admin/stacks/holder/up", {}, setup=holder),
    rest("stack-data-folder-write", "PUT", "/admin/stacks/holder/compose", {"content": NEW_FILE}, setup=holder),
    rest("stack-data-folder-delete", "DELETE", "/admin/stacks/holder/compose", setup=holder),
    rest("stack-up-login-redacted", "POST", "/admin/stacks/leak-demo/up", {}, setup=_leak_setup, wait_operation=True),
    # ---- 14.4 volumes and networks
    rest("volume-pgdata", "GET", "/volumes/shop_pgdata"),
    rest("volume-pgdata-hidden-user", "GET", "/volumes/shop_pgdata", settings={"hide": ["db"]}),
    rest("volume-prod-protected", "GET", "/volumes/prod_pgdata", settings=PROTECT),
    connect("network-connect", "backnet", {"container": "toolbox"}),
    connect("network-connect-aliases", "backnet", {"container": "toolbox", "aliases": ["tb", "box.internal"]}),
    connect("network-connect-bridge", "bridge", {"container": "toolbox"}),
    connect("network-connect-host", "host", {"container": "toolbox"}),
    connect("network-connect-none", "none", {"container": "toolbox"}),
    connect("network-connect-protected", "backnet", {"container": "postgres-prod"}, PROTECT),
    connect("network-connect-hidden", "backnet", {"container": "internal-agent"}, HIDE),
    connect("network-connect-unknown-network", "nope", {"container": "toolbox"}),
    connect("network-connect-unknown-container", "backnet", {"container": "nope"}),
    connect("network-connect-ambiguous", "backnet", {"container": "aa11bb"}),
    connect("network-connect-no-container", "backnet", {}),
    connect("network-connect-bad-aliases", "backnet", {"container": "toolbox", "aliases": ["bad alias"]}),
    connect("network-connect-too-many-aliases", "backnet", {"container": "toolbox", "aliases": [f"a{i}" for i in range(21)]}),
    connect("network-connect-driver", "lan", {"container": "toolbox"}, {"allowPrivileged": False}),
    connect("network-connect-driver-allowed", "lan", {"container": "toolbox"}, {"allowPrivileged": True}),
    connect("network-connect-read-only", "backnet", {"container": "toolbox"}, {"readOnly": True}),
    connect("network-connect-unprotected-refused", "backnet", {"container": "toolbox"}, {"allowUnprotected": False}),
    connect("network-connect-unknown-host", "backnet", {"container": "toolbox"}, path="/admin/networks/backnet/connect?host=nope"),
    disconnect("network-disconnect", "shop_default", {"container": "web"}),
    disconnect("network-disconnect-force", "shop_default", {"container": "web", "force": True}),
    disconnect("network-disconnect-host", "host", {"container": "web"}),
    disconnect("network-disconnect-protected", "shop_default", {"container": "postgres-prod"}, PROTECT),
    disconnect("network-disconnect-bad-force", "shop_default", {"container": "web", "force": "yes"}),
    disconnect("network-disconnect-no-container", "shop_default", {}),
    disconnect("network-disconnect-read-only", "shop_default", {"container": "web"}, {"readOnly": True}),
]
