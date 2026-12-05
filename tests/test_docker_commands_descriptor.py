"""``GET /api/v1/qcli/commands`` with the Docker plugin mounted, and a guard that every registered processor maps to a descriptor.

The byte-identical transcript tests run commands through ``/execute``; only ``/commands`` maps a processor's metadata
(``examples``, ``parameters``, ...) into a descriptor, so a wrongly shaped attribute surfaced only there."""

from __future__ import annotations

from typing import Any, Iterator

import pytest

from qodalis_cli.controllers.cli_controller import _map_to_descriptor
from qodalis_cli_server_abstractions import CliCommandExample, CliCommandParameterDescriptor

from .docker_helpers import start_docker

#: The sub-command tree of the Node plugin (``plugins/docker/commands.ts``).
EXPECTED_TREE = {
    "hosts": {}, "ps": {}, "inspect": {}, "logs": {}, "stats": {},
    "start": {}, "stop": {}, "restart": {}, "kill": {}, "pause": {}, "unpause": {},
    "rm": {}, "exec": {}, "run": {}, "create": {}, "update": {}, "images": {"prune": {}}, "pull": {}, "rmi": {},
    "stacks": {"show": {}, "up": {}, "start": {}, "stop": {}, "restart": {}, "pull": {}, "down": {}, "rm": {}},
    "volumes": {"inspect": {}, "create": {}, "rm": {}, "prune": {}},
    "networks": {"inspect": {}, "create": {}, "connect": {}, "disconnect": {}, "rm": {}, "prune": {}},
    "registries": {}, "login": {}, "logout": {},
    "system": {"info": {}, "df": {}, "events": {}},
}


def _tree(descriptor: dict[str, Any]) -> dict[str, Any]:
    return {p["command"]: _tree(p) for p in descriptor.get("processors") or []}


@pytest.fixture()
def docker() -> Iterator[Any]:
    h = start_docker()
    yield h
    h.close()


def test_commands_lists_docker_with_the_node_sub_command_tree(docker: Any) -> None:
    response = docker.client.get("/api/v1/qcli/commands")
    assert response.status_code == 200
    root = next(c for c in response.json() if c["command"] == "docker")
    assert _tree(root) == EXPECTED_TREE
    up = next(p for p in next(p for p in root["processors"] if p["command"] == "stacks")["processors"] if p["command"] == "up")
    assert up["examples"] == [{"command": "docker stacks up shop --pull"}]


def _walk(processor: Any) -> Iterator[Any]:
    yield processor
    for sub in processor.processors or []:
        yield from _walk(sub)


def test_every_registered_processor_maps_to_a_descriptor(docker: Any) -> None:
    from qodalis_cli import CliServerOptions, create_cli_server

    plain = create_cli_server(CliServerOptions())
    roots = [*plain.registry.processors, *docker.cli.registry.processors]
    assert any(p.command == "docker" for p in roots)
    for root in roots:
        for p in _walk(root):
            try:
                _map_to_descriptor(p)
            except Exception as error:  # pragma: no cover - the message names the processor
                pytest.fail(f"{p.command!r} ({type(p).__name__}) does not map to a descriptor: {error!r}")
            for example in getattr(p, "examples", None) or []:
                assert isinstance(example, CliCommandExample), f"{p.command!r}: example {example!r}"
            for parameter in p.parameters or []:
                assert isinstance(parameter, CliCommandParameterDescriptor), f"{p.command!r}: parameter {parameter!r}"
            assert all(isinstance(a, str) for a in (getattr(p, "aliases", None) or []))


#: The examples of the Node plugin (``plugins/docker/commands.ts``), by command path: the help is the same on the three servers.
NODE_EXAMPLES = {
    "docker ps": [{"command": "docker ps --all --stack shop", "description": "Every container of the stack shop"}],
    "docker logs": [{"command": "docker logs web --tail 50 --since 10m", "description": "The last 50 lines of the last ten minutes"}],
    **{f"docker {a}": [{"command": f"docker {a} web db"}] for a in ("start", "stop", "restart", "kill", "pause", "unpause")},
    "docker exec": [
        {"command": "docker exec web nginx -t", "description": "Run a command"},
        {"command": "docker exec db ls -la /var/lib", "description": "Everything after the container is the command, flags included"},
        {"command": 'docker exec -u root web sh -c "echo a; exit 3"', "description": "Options go before the container"},
        {"command": "docker exec -it web", "description": "An interactive shell in the container"},
    ],
    "docker run": [
        {"command": "docker run --name web -p 8080:80 nginx:1.27", "description": "Start nginx on port 8080"},
        {"command": "docker run --name db -e POSTGRES_PASSWORD=secret -v pgdata:/var/lib/postgresql/data --restart unless-stopped postgres:17"},
        {"command": "docker run --rm alpine:3.20 echo hello", "description": "Everything after the image is the command"},
    ],
    "docker create": [{"command": "docker create --name web -p 8080:80 nginx:1.27"}],
    "docker update": [{"command": "docker update --memory 512m --cpus 1.5 web"}, {"command": "docker update --restart on-failure:3 worker"}],
    "docker pull": [{"command": "docker pull busybox:musl"}],
    "docker stacks up": [{"command": "docker stacks up shop --pull"}],
}


def _examples(descriptor: dict[str, Any], path: str = "") -> dict[str, Any]:
    here = f"{path} {descriptor['command']}".strip()
    found = {here: descriptor["examples"]} if descriptor.get("examples") else {}
    for sub in descriptor.get("processors") or []:
        found.update(_examples(sub, here))
    return found


def test_commands_carry_the_examples_of_the_node_plugin(docker: Any) -> None:
    root = next(c for c in docker.client.get("/api/v1/qcli/commands").json() if c["command"] == "docker")
    assert _examples(root) == NODE_EXAMPLES
