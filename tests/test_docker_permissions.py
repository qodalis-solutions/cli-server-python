"""The Docker plugin on a protected server: the permission catalog, the permission each route needs (the longest declared
path decides: the root ``docker:read`` / ``docker:manage``, ``/exec`` ``docker:exec``, ``/admin`` ``docker:admin``), and the
same rules for the terminal commands (the Python port of ``docker-permissions.test.ts``)."""

from __future__ import annotations

import re
from typing import Any, Iterator, Optional

import pytest

from .command_helpers import add_users, protect
from .docker_helpers import DOCKER, start_docker


@pytest.fixture()
def server() -> Iterator[Any]:
    """``server(protected=True)``: a Docker server (the users plugin signing in the roles of the tests)."""
    started: list[Any] = []

    def make(protected: bool = True) -> Any:
        h = start_docker(protect=protect if protected else None)
        started.append(h)
        h.tokens = add_users(h.client, {
            "none": ["commands:execute"],
            "reader": ["commands:execute", "docker:read"],
            "manager": ["commands:execute", "docker:read", "docker:manage"],
            "manageOnly": ["commands:execute", "docker:manage"],
            "exec": ["commands:execute", "docker:exec"],
            "admin": ["commands:execute", "docker:admin"],
        }) if protected else {}
        return h

    yield make
    for h in reversed(started):
        h.close()


def _call(h: Any, method: str, path: str, token: Optional[str] = None, body: Any = None) -> Any:
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    kwargs: dict[str, Any] = {"headers": headers}
    if body is not None:
        kwargs["json"] = body
    return h.client.request(method.upper(), f"{DOCKER}{path}", **kwargs)


def test_the_four_permissions_are_in_the_catalog_group_docker_with_their_texts(server: Any) -> None:
    h = server(protected=False)
    entries = [p for p in h.cli.builder.permissions.all() if p.group == "Docker"]
    assert [(p.name, p.description, p.surface) for p in entries] == [
        ("docker:read", "See Docker containers, images, stacks, volumes, networks, logs and stats", "cli"),
        ("docker:manage", "Start, stop and restart containers and stacks, pull images", "cli"),
        ("docker:exec", "Run commands inside containers", "cli"),
        ("docker:admin", "Remove containers and images, prune, create and remove volumes and networks", "cli"),
    ]


def test_reads_need_docker_read_401_without_a_session_403_without_the_permission(server: Any) -> None:
    h = server()
    reads = ["/hosts", "/info", "/df", "/events", "/containers", "/containers/web", "/containers/web/logs", "/stats", "/stats/history", "/events/summary", "/images", "/stacks", "/stacks/shop", "/volumes", "/networks", "/operations"]
    for path in reads:
        assert (path, _call(h, "get", path).status_code) == (path, 401)
        for role in ("none", "exec", "admin"):
            assert (path, role, _call(h, "get", path, h.tokens[role]).status_code) == (path, role, 403)
        assert _call(h, "get", path, h.tokens["reader"]).status_code in (200, 409), path


def test_changes_at_the_root_need_docker_manage(server: Any) -> None:
    h = server()
    changes = [("/containers/web/restart", None), ("/images/pull", {"image": "busybox:musl"}), ("/stacks/jobs/start", None), ("/stacks/jobs/pull", None)]
    for path, body in changes:
        for role in ("reader", "exec", "admin"):
            assert (path, role, _call(h, "post", path, h.tokens[role], body).status_code) == (path, role, 403)
        assert _call(h, "post", path, h.tokens["manager"], body).status_code in (200, 202), path
    # the permission of a method is the only one it needs
    assert _call(h, "post", "/containers/web/restart", h.tokens["manageOnly"]).status_code == 200


def test_exec_needs_docker_exec(server: Any) -> None:
    h = server()
    body = {"command": ["id", "-un"]}
    for role in ("none", "reader", "manager", "admin"):
        assert (role, _call(h, "post", "/exec/web", h.tokens[role], body).status_code) == (role, 403)
    assert _call(h, "post", "/exec/web", None, body).status_code == 401
    ok = _call(h, "post", "/exec/web", h.tokens["exec"], body)
    assert (ok.status_code, ok.json()["stdout"]) == (200, "root\n")


def test_removals_prunes_volumes_networks_and_stack_down_need_docker_admin(server: Any) -> None:
    h = server()
    routes = [
        ("delete", "/admin/containers/worker", None), ("post", "/admin/containers/prune", None), ("delete", "/admin/images/busybox:musl", None), ("post", "/admin/images/prune", {}),
        ("post", "/admin/volumes", {"name": "qd-perm"}), ("delete", "/admin/volumes/old_data", None), ("post", "/admin/volumes/prune", None),
        ("post", "/admin/networks", {"name": "qd-perm"}), ("delete", "/admin/networks/backnet", None), ("post", "/admin/networks/prune", None), ("post", "/admin/stacks/jobs/down", None),
    ]
    for method, path, body in routes:
        for role in ("none", "reader", "manager", "exec"):
            assert (method, path, role, _call(h, method, path, h.tokens[role], body).status_code) == (method, path, role, 403)
        assert _call(h, method, path, h.tokens["admin"], body).status_code in (200, 201), (method, path)


def test_the_commands_docker_needs_docker_read_each_sub_command_adds_its_own(server: Any) -> None:
    h = server(protected=False)
    root = h.cli.registry.find_processor("docker")
    assert root.required_permissions == ["docker:read"]
    perms: dict[str, Any] = {}

    def walk(p: Any, prefix: str) -> None:
        for sub in p.processors or []:
            perms[f"{prefix}{sub.command}"] = sub.required_permissions
            walk(sub, f"{prefix}{sub.command} ")

    walk(root, "")
    expected: dict[str, Any] = {name: None for name in ("hosts", "ps", "inspect", "logs", "stats", "images", "stacks", "volumes", "networks", "system")}
    expected.update({name: ["docker:manage"] for name in ("start", "stop", "restart", "kill", "pause", "unpause", "pull")})
    expected.update({"rm": ["docker:admin"], "rmi": ["docker:admin"], "exec": ["docker:exec"], "images prune": ["docker:admin"]})
    expected.update({f"stacks {name}": ["docker:manage"] for name in ("start", "stop", "restart", "pull")})
    expected.update({"stacks down": ["docker:admin"]})
    expected.update({f"{group} {name}": ["docker:admin"] for group in ("volumes", "networks") for name in ("create", "rm", "prune")})
    for name, wanted in expected.items():
        got = perms.get(name)
        assert (got or None) == wanted, name


def test_the_docker_routes_are_not_reachable_without_the_plugin_permissions_in_the_path_rules(server: Any) -> None:
    """The route rules are the plugin's own: the longest declared path wins (``/exec`` and ``/admin`` over the root)."""
    h = server(protected=False)
    rules = {r.path: (r.read, r.write) for r in h.plugin.route_permissions}
    assert rules[f"{DOCKER}"] == ("docker:read", "docker:manage")
    assert rules[f"{DOCKER}/exec"] == ("docker:exec", "docker:exec")
    assert rules[f"{DOCKER}/admin"] == ("docker:admin", "docker:admin")
    assert re.match(r"^/api/v1/qcli/docker", DOCKER)
