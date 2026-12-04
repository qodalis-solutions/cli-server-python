"""A server with the Docker plugin on a fake engine, for the Docker tests (the harness of the Node tests, in Python)."""

from __future__ import annotations

import os
import shutil
import tempfile
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Optional

from fastapi.testclient import TestClient

from qodalis_cli import CliServerOptions, create_cli_server
from qodalis_cli_docker import CliDockerBuilder, CliDockerPlugin, DockerSettings

from .docker_fake_engine import FIXTURE_NOW, FakeEngine

DOCKER = "/api/v1/qcli/docker"
FIXTURES_DIR = os.path.join(os.path.dirname(__file__), "..", "plugins", "docker", "fixtures")


@dataclass
class DockerHarness:
    cli: Any
    client: TestClient
    engine: FakeEngine
    plugin: CliDockerPlugin
    settings: DockerSettings
    audit: list[dict[str, Any]] = field(default_factory=list)
    events: list[Any] = field(default_factory=list)
    #: The folder that stands for the fixtures' ``/srv`` (the compose file of ``shop`` is under it; the default ``composeRoots``).
    compose_root: str = ""
    _dir: Optional[str] = None

    def close(self) -> None:
        self.client.__exit__(None, None, None)
        self.engine.close()
        if self._dir:
            shutil.rmtree(self._dir, ignore_errors=True)
        shutil.rmtree(self.compose_root, ignore_errors=True)


def start_docker(
    *, settings: Optional[dict[str, Any]] = None, engine: Optional[dict[str, Any]] = None, unix: bool = False, no_mount: bool = False,
    mcp: bool = False, with_audit: bool = True, protect: Optional[Callable[[Any], Any]] = None, testing: Optional[dict[str, Any]] = None,
) -> DockerHarness:
    directory = tempfile.mkdtemp(prefix="qd-") if unix else None
    # The fixtures' /srv is a real folder here, so the compose file can be read (it must be under a composeRoot)
    compose_root = os.path.realpath(tempfile.mkdtemp(prefix="qd-srv-"))
    os.mkdir(os.path.join(compose_root, "shop"))
    shutil.copyfile(os.path.join(FIXTURES_DIR, "compose", "shop.yml"), os.path.join(compose_root, "shop", "docker-compose.yml"))
    fake = FakeEngine(socket_path=f"{directory}/e.sock" if directory else None, **{"compose_root": compose_root, **(engine or {})}).start()
    # The tests run as an anonymous caller unless they say otherwise (allow_unprotected=False)
    values = DockerSettings(**{"endpoint": fake.endpoint, "compose_roots": [compose_root], "allow_unprotected": True, **(settings or {})})
    audit: list[dict[str, Any]] = []
    events: list[Any] = []
    counter = {"n": 0}

    def new_id() -> str:
        counter["n"] += 1
        return f"op-{counter['n']}"

    builder = (
        CliDockerBuilder()
        .set_settings(lambda: values)
        .set_console_dir(False)
        .set_testing(stats_gap_seconds=0, now=lambda: FIXTURE_NOW, new_id=new_id, **(testing or {}))
    )
    if with_audit:
        async def record(entry: dict[str, Any]) -> None:
            audit.append({"timestamp": int(FIXTURE_NOW.timestamp() * 1000), **entry})

        builder.set_audit(record)
    plugin = builder.build()
    cli = create_cli_server(CliServerOptions(mcp=True if mcp else None))

    async def collect(event: Any) -> None:
        events.append(event)

    cli.event_bus.subscribe("*", collect)
    if not no_mount:
        cli.mount_plugin(plugin)
    if protect:
        protect(cli)
    client = TestClient(cli.app)
    client.__enter__()
    return DockerHarness(cli, client, fake, plugin, values, audit, events, compose_root, directory)


def until(cond: Callable[[], Any], seconds: float = 5.0) -> None:
    """Waits until ``cond`` holds (polling), or fails after ``seconds``."""
    end = time.monotonic() + seconds
    while not cond():
        if time.monotonic() > end:
            raise TimeoutError("timeout")
        time.sleep(0.01)


def normalize_endpoint(text: str, endpoint: str, compose_root: Optional[str] = None) -> str:
    """The address of a unix-socket fake, and the temporary compose folder, as the expected files show them."""
    normalized = text.replace(endpoint.replace("unix://", "", 1), "/var/run/docker.sock")
    return normalized.replace(f"{compose_root}/", "/srv/") if compose_root else normalized
