"""A server with the Docker plugin on a fake engine, for the Docker tests (the harness of the Node tests, in Python)."""

from __future__ import annotations

import logging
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
#: The fake compose CLI of the fixtures (a shell script that records its calls).
FAKE_COMPOSE = os.path.realpath(os.path.join(FIXTURES_DIR, "compose", "fake-compose.sh"))


@dataclass
class ComposeCall:
    cwd: str = ""
    args: list[str] = field(default_factory=list)
    env: dict[str, str] = field(default_factory=dict)
    #: The other ``<key>=<value>`` lines of the call (``up-file-mode``, ``docker-config-content``, ...).
    records: dict[str, str] = field(default_factory=dict)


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
    _compose_log: str = ""
    _previous_env: dict[str, Optional[str]] = field(default_factory=dict)
    #: How many WebSocket connections the app is still serving (a handler that has not returned).
    sockets: dict[str, int] = field(default_factory=lambda: {"open": 0})
    #: The server's data folder (the plugin's own is ``<data_dir>/plugin-data/docker``, the private compose files are under its ``tmp/``).
    data_dir: str = ""

    def compose_calls(self) -> list[ComposeCall]:
        """The calls the fake compose CLI received (``fixtures/compose/fake-compose.sh``), oldest first."""
        if not os.path.exists(self._compose_log):
            return []
        with open(self._compose_log, encoding="utf-8") as handle:
            text = handle.read()
        calls: list[ComposeCall] = []
        for block in [b for b in text.split("--- call\n") if b]:
            call = ComposeCall()
            for line in [x for x in block.split("\n") if x]:
                if line.startswith("cwd="):
                    call.cwd = line[4:]
                elif line.startswith("arg="):
                    call.args.append(line[4:])
                elif line.startswith("env."):
                    call.env[line[4:line.index("=")]] = line[line.index("=") + 1:]
                elif "=" in line:
                    call.records[line[:line.index("=")]] = line[line.index("=") + 1:]
            calls.append(call)
        return calls

    def leave(self, ws: Any) -> None:
        """Closes a test WebSocket and waits until the app's handler has returned.  The test client cancels the app as
        soon as the ``with`` block ends: a handler still winding down (closing the exec stream, stopping its tasks) would
        be cancelled mid-way and the cancellation surfaces in the test as ``CancelledError`` (slow runners)."""
        ws.close(1000)
        until(lambda: self.sockets["open"] == 0)
        ws.__exit__(None, None, None)

    def close(self) -> None:
        self.client.__exit__(None, None, None)
        self.engine.close()
        if self._dir:
            shutil.rmtree(self._dir, ignore_errors=True)
        shutil.rmtree(self.compose_root, ignore_errors=True)
        if self.data_dir:
            shutil.rmtree(self.data_dir, ignore_errors=True)
        for key, value in self._previous_env.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


def start_docker(
    *, settings: Optional[dict[str, Any]] = None, engine: Optional[dict[str, Any]] = None, unix: bool = False, no_mount: bool = False,
    mcp: bool = False, with_audit: bool = True, no_data_dir: bool = False, protect: Optional[Callable[[Any], Any]] = None, testing: Optional[dict[str, Any]] = None,
    logs: Optional[list[str]] = None,
) -> DockerHarness:
    directory = tempfile.mkdtemp(prefix="qd-") if unix else None
    # The fixtures' /srv is a real folder here, so the compose file can be read (it must be under a composeRoot)
    compose_root = os.path.realpath(tempfile.mkdtemp(prefix="qd-srv-"))
    os.mkdir(os.path.join(compose_root, "shop"))
    shutil.copyfile(os.path.join(FIXTURES_DIR, "compose", "shop.yml"), os.path.join(compose_root, "shop", "docker-compose.yml"))
    # a folder with a compose file and no containers: the stack ``analytics``, listed as down
    os.mkdir(os.path.join(compose_root, "analytics"))
    shutil.copyfile(os.path.join(FIXTURES_DIR, "compose", "analytics.yml"), os.path.join(compose_root, "analytics", "compose.yaml"))
    compose_log = os.path.join(compose_root, ".compose-calls.log")
    compose_marker = os.path.join(compose_root, ".compose-down")
    previous_env = {k: os.environ.get(k) for k in ("FAKE_COMPOSE_LOG", "FAKE_COMPOSE_DOWN_MARKER")}
    os.environ["FAKE_COMPOSE_LOG"] = compose_log
    os.environ["FAKE_COMPOSE_DOWN_MARKER"] = compose_marker
    fake = FakeEngine(socket_path=f"{directory}/e.sock" if directory else None, **{"compose_root": compose_root, "compose_down_marker": compose_marker, **(engine or {})}).start()
    # The tests run as an anonymous caller unless they say otherwise (allow_unprotected=False)
    values = DockerSettings(**{
        "endpoint": fake.endpoint, "compose_roots": [compose_root], "compose_command": FAKE_COMPOSE, "compose_timeout_seconds": 900,
        "compose_hosts": ["local"], "compose_env": ["FAKE_COMPOSE_LOG", "FAKE_COMPOSE_DOWN_MARKER"], "allow_unprotected": True, **(settings or {}),
    })
    audit: list[dict[str, Any]] = []
    events: list[Any] = []
    counter = {"n": 0}

    def new_id() -> str:
        counter["n"] += 1
        return f"op-{counter['n']}"

    # the plugin's own data folder (the private compose files go under tmp/) and the server's (outside the compose root)
    server_data_dir = os.path.realpath(tempfile.mkdtemp(prefix="qd-data-"))
    plugin_data_dir = os.path.join(server_data_dir, "plugin-data", "docker")
    os.makedirs(plugin_data_dir, exist_ok=True)
    suffixes = {"n": 0}

    def suffix() -> str:
        suffixes["n"] += 1
        return f"{suffixes['n']:06x}"

    builder = (
        CliDockerBuilder()
        .set_settings(lambda: values)
        .set_console_dir(False)
        .set_testing(**{"stats_gap_seconds": 0, "now": lambda: FIXTURE_NOW, "new_id": new_id, "suffix": suffix, "progress_tick_seconds": 0, "sampler": False, **(testing or {})})
    )
    if logs is not None:
        class _Collect(logging.Handler):
            def emit(self, record: logging.LogRecord) -> None:
                logs.append(record.getMessage())

        collector = logging.Logger("qd-test-docker")
        collector.addHandler(_Collect())
        builder.set_logger(collector)
    if not no_data_dir:
        builder.set_data_dirs(plugin_data_dir, server_data_dir)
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
    sockets = {"open": 0}

    async def counted(scope: Any, receive: Any, send: Any) -> None:
        if scope["type"] != "websocket":
            return await cli.app(scope, receive, send)
        sockets["open"] += 1
        try:
            await cli.app(scope, receive, send)
        finally:
            sockets["open"] -= 1

    client = TestClient(counted)
    client.__enter__()
    harness = DockerHarness(cli, client, fake, plugin, values, audit, events, compose_root, directory, compose_log, previous_env)
    harness.sockets = sockets
    harness.data_dir = server_data_dir
    return harness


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
    return normalized.replace(f"{compose_root}/", "/srv/").replace(f'{compose_root}"', '/srv"') if compose_root else normalized
