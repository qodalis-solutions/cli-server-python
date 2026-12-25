"""The Docker plugin's audit entries (every change; event, target, details, properties; failures with ``properties.error``;
nothing for reads or validation errors; no command output), its settings (types, hosts, endpoints, read on every call,
needs configuration) and its entry point as the plugin loader runs it (the Python port of ``docker-audit-settings.test.ts``)."""

from __future__ import annotations

import asyncio
import logging
from typing import Any, Iterator

import pytest
from fastapi.testclient import TestClient

from qodalis_cli import CliServerOptions, create_cli_server
from qodalis_cli_docker import DockerHostConfig, DockerService, DockerSettings, docker_settings, parse_endpoint, read_docker_settings
from qodalis_cli_docker import plugin as docker_plugin_entry
from qodalis_cli_server_abstractions.config import cli_config_context

from .docker_fake_engine import FakeEngine
from .docker_helpers import DOCKER, start_docker, until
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


# -- audit entries -----------------------------------------------------------------------------------------------------

CASES = [
    ("POST", "/containers/web/restart", None, "docker.container.restart", "docker:local/container/web", "restart container web", {"container": "web"}),
    ("POST", "/containers/web/stop", None, "docker.container.stop", "docker:local/container/web", "stop container web", {"container": "web"}),
    ("POST", "/containers/worker/start", None, "docker.container.start", "docker:local/container/worker", "start container worker", {"container": "worker"}),
    ("POST", "/containers/web/kill", None, "docker.container.kill", "docker:local/container/web", "kill container web", {"container": "web"}),
    ("POST", "/containers/web/pause", None, "docker.container.pause", "docker:local/container/web", "pause container web", {"container": "web"}),
    ("POST", "/containers/cache/unpause", None, "docker.container.unpause", "docker:local/container/cache", "unpause container cache", {"container": "cache"}),
    ("DELETE", "/admin/containers/worker", None, "docker.container.remove", "docker:local/container/worker", "remove container worker", {"container": "worker", "force": False, "volumes": False}),
    ("POST", "/admin/containers/prune", None, "docker.containers.prune", "docker:local/containers/stopped", "prune stopped containers", {"removed": 1, "reclaimedBytes": 3145728}),
    ("DELETE", "/admin/images/busybox:musl", None, "docker.image.remove", "docker:local/image/busybox:musl", "remove image busybox:musl", {"image": "busybox:musl", "force": False}),
    ("POST", "/admin/images/prune", {"all": True}, "docker.images.prune", "docker:local/images/unused", "prune every unused image", {"all": True, "removed": 1, "reclaimedBytes": 310000000}),
    ("POST", "/admin/volumes", {"name": "qd-v", "driver": "local"}, "docker.volume.create", "docker:local/volume/qd-v", "create volume qd-v", {"volume": "qd-v", "driver": "local"}),
    ("DELETE", "/admin/volumes/old_data", None, "docker.volume.remove", "docker:local/volume/old_data", "remove volume old_data", {"volume": "old_data", "force": False}),
    ("POST", "/admin/volumes/prune", None, "docker.volumes.prune", "docker:local/volumes/unused", "prune unused volumes", {"removed": 2, "reclaimedBytes": 5242880}),
    ("POST", "/admin/networks", {"name": "qd-n", "internal": True}, "docker.network.create", "docker:local/network/qd-n", "create network qd-n", {"network": "qd-n", "driver": "bridge", "internal": True}),
    ("DELETE", "/admin/networks/backnet", None, "docker.network.remove", "docker:local/network/backnet", "remove network backnet", {"network": "backnet"}),
    ("POST", "/admin/networks/prune", None, "docker.networks.prune", "docker:local/networks/unused", "prune unused networks", {"removed": 1}),
    ("POST", "/stacks/jobs/restart", None, "docker.stack.restart", "docker:local/stack/jobs", "restart stack jobs", {"stack": "jobs", "containers": 2, "failed": 0}),
    ("POST", "/admin/stacks/jobs/down", None, "docker.stack.down", "docker:local/stack/jobs", "take down stack jobs", {"stack": "jobs", "containers": 2, "removedContainers": 2, "removedNetworks": 1, "errors": 0}),
    ("POST", "/exec/web", {"command": ["echo", "hi"], "user": "root"}, "docker.exec.run", "docker:local/container/web", "run in web: echo hi", {"container": "web", "command": ["echo", "hi"], "user": "root", "exitCode": 0}),
]


@pytest.mark.parametrize("method,path,body,event,target,details,properties", CASES, ids=[f"{c[0]} {c[1]}" for c in CASES])
def test_a_change_writes_its_audit_entry(docker: Any, method: str, path: str, body: Any, event: str, target: str, details: str, properties: dict[str, Any]) -> None:
    a = docker()
    res = a.delete(path) if method == "DELETE" else a.post(path, body)
    assert res.status_code < 300
    assert len(a.h.audit) == 1
    entry = a.h.audit[0]
    assert isinstance(entry["timestamp"], int)
    assert (entry["event"], entry["username"], entry["actor"], entry["target"], entry["details"]) == (event, "anonymous", "anonymous", target, details)
    expected = {"host": "local", **properties}
    assert {k: entry["properties"][k] for k in expected} == expected


def test_a_pull_is_recorded_when_it_ends_success_and_failure_with_the_error_and_a_stack_pull(docker: Any) -> None:
    a = docker()
    a.post("/images/pull", {"image": "busybox:musl"})
    until(lambda: len(a.h.audit) == 1)
    first = a.h.audit[0]
    assert (first["event"], first["target"], first["details"]) == ("docker.image.pull", "docker:local/image/busybox:musl", "pull image busybox:musl")
    assert first["properties"] == {"host": "local", "image": "busybox:musl"}
    a.post("/images/pull", {"image": "broken/image"})
    until(lambda: len(a.h.audit) == 2)
    second = a.h.audit[1]
    assert (second["event"], second["target"]) == ("docker.image.pull", "docker:local/image/broken/image:latest")
    assert second["details"] == "pull image broken/image:latest (failed: unexpected EOF)"
    assert second["properties"]["error"] == "unexpected EOF"
    a.post("/stacks/jobs/pull")
    until(lambda: len(a.h.audit) == 3)
    third = a.h.audit[2]
    assert (third["event"], third["target"]) == ("docker.stack.pull", "docker:local/stack/jobs")
    assert third["properties"]["stack"] == "jobs" and third["properties"]["images"] == ["shop/jobs:2.3"]
    assert len(a.get("/operations").json()["operations"]) == 3


def test_a_failure_is_recorded_with_properties_error_and_the_details_say_it(docker: Any) -> None:
    a = docker()
    assert a.post("/containers/worker/pause").status_code == 409
    assert len(a.h.audit) == 1
    entry = a.h.audit[0]
    assert entry["event"] == "docker.container.pause"
    assert (entry["properties"]["host"], entry["properties"]["container"]) == ("local", "worker")
    assert "is not running" in entry["properties"]["error"]
    assert "(failed: " in entry["details"]


def test_reads_hidden_containers_and_validation_write_nothing_refusals_are_recorded_and_no_exec_output(docker: Any) -> None:
    a = docker(settings={"protect": ["postgres*"], "hide": ["internal-*"]})
    a.get("/containers")
    a.get("/containers/web/logs")
    a.post("/containers/internal-agent/stop")
    a.post("/exec/web", {"command": []})
    a.post("/admin/volumes", {"name": ""})
    assert a.h.audit == []
    assert a.post("/containers/postgres-prod/stop").status_code == 409
    assert len(a.h.audit) == 1
    entry = a.h.audit[0]
    assert (entry["event"], entry["target"]) == ("docker.container.stop", "docker:local/container/postgres-prod")
    assert entry["details"] == "stop container postgres-prod (failed: container postgres-prod is protected)"
    assert (entry["properties"]["host"], entry["properties"]["container"], entry["properties"]["error"]) == ("local", "postgres-prod", "container postgres-prod is protected")
    a.h.settings.read_only = True
    assert a.post("/containers/web/stop").status_code == 403
    assert len(a.h.audit) == 2
    second = a.h.audit[1]
    assert (second["event"], second["target"]) == ("docker.container.stop", "docker:local/container/web")
    assert (second["properties"]["container"], second["properties"]["error"]) == ("web", "the Docker plugin is read-only")
    a.h.audit.clear()
    a.h.settings.read_only = False
    a.post("/exec/web", {"command": ["echo", "hi"]})
    assert "hello from the container" not in str(a.h.audit)


def test_no_audit_log_no_entries_and_a_failing_sink_never_fails_the_action(docker: Any) -> None:
    a = docker(with_audit=False)
    assert a.post("/containers/web/restart").status_code == 200
    b = docker()

    async def broken(entry: dict[str, Any]) -> None:
        raise RuntimeError("disk full")

    throwing = DockerService(lambda: b.h.settings, audit=broken)
    assert asyncio.run(throwing.container_action(None, "web", "restart", None))["ok"] is True


# -- settings ----------------------------------------------------------------------------------------------------------


def test_declares_the_twenty_settings_of_the_contract_with_their_types_and_defaults() -> None:
    settings = docker_settings()
    assert [(s.key, s.type, s.default, s.required is True) for s in settings] == [
        ("endpoint", "string", None, True), ("tlsCa", "string", None, False), ("tlsCert", "string", None, False), ("tlsKey", "string", None, False), ("tlsVerify", "boolean", True, False),
        ("hosts", "json", {}, False), ("readOnly", "boolean", False, False), ("hide", "string[]", [], False), ("protect", "string[]", [], False),
        ("composeRoots", "string[]", [], False), ("allowUnprotected", "boolean", False, False),
        ("bindMounts", "string[]", [], False), ("allowPrivileged", "boolean", False, False),
        ("composeCommand", "string", "docker compose", False), ("composeHosts", "string[]", ["local"], False), ("composeEnv", "string[]", [], False),
        ("composeTimeoutSeconds", "number", 900, False), ("statsIntervalSeconds", "number", 30, False), ("statsHistoryHours", "number", 24, False),
        ("timeoutSeconds", "number", 15, False),
    ]
    timeout = next(s for s in settings if s.key == "timeoutSeconds")
    assert (timeout.validation.min, timeout.validation.max) == (1, 120)
    for key, low, high in (("statsIntervalSeconds", 0, 3600), ("statsHistoryHours", 1, 168)):
        setting = next(s for s in settings if s.key == key)
        assert (setting.validation.min, setting.validation.max) == (low, high)


def test_reads_the_values_trimmed_strings_a_hosts_object_or_its_json_text_lists_a_clamped_timeout() -> None:
    values: dict[str, Any] = {
        "endpoint": " unix:///var/run/docker.sock ", "tlsVerify": False, "hosts": '{"a":{"endpoint":"tcp://a:2375"}}', "readOnly": True, "hide": [" x* ", ""],
        "protect": ["label:a"], "timeoutSeconds": 500,
    }
    s = read_docker_settings(lambda k: values.get(k))
    assert (s.endpoint, s.tls_ca, s.tls_cert, s.tls_key, s.tls_verify) == ("unix:///var/run/docker.sock", None, None, None, False)
    assert (s.hosts, s.read_only, s.hide, s.protect, s.compose_roots, s.allow_unprotected, s.bind_mounts, s.allow_privileged, s.timeout_seconds) == (
        {"a": {"endpoint": "tcp://a:2375"}}, True, ["x*"], ["label:a"], [], False, [], False, 120,
    )
    d = read_docker_settings(lambda k: None)
    assert (d.endpoint, d.tls_verify, d.hosts, d.read_only, d.hide, d.protect, d.timeout_seconds) == ("", True, {}, False, [], [], 15)
    assert read_docker_settings(lambda k: "{nope" if k == "hosts" else None).hosts == {}
    assert (s.stats_interval_seconds, s.stats_history_hours) == (30, 24)
    # the stats settings: 0 is a value (off), clamped to their ranges, an empty or invalid value is the default
    def stats(values: dict[str, Any]) -> tuple[Any, Any]:
        read = read_docker_settings(lambda k: values.get(k))
        return read.stats_interval_seconds, read.stats_history_hours

    assert stats({"statsIntervalSeconds": 0, "statsHistoryHours": 500}) == (0, 168)
    assert stats({"statsIntervalSeconds": 9999, "statsHistoryHours": 0}) == (3600, 1)
    assert stats({"statsIntervalSeconds": "", "statsHistoryHours": "x"}) == (30, 24)


def test_parses_endpoints_unix_tcp_tls_on_2376_or_with_a_certificate_https_a_bare_path_and_no_credentials_in_the_display() -> None:
    def parse(endpoint: str, **kw: Any) -> Any:
        return parse_endpoint(DockerHostConfig(endpoint=endpoint, **kw))

    unix = parse("unix:///var/run/docker.sock")
    assert (unix.socket_path, unix.protocol, unix.display) == ("/var/run/docker.sock", "http", "unix:///var/run/docker.sock")
    assert parse("/var/run/docker.sock").socket_path == "/var/run/docker.sock"
    tcp = parse("tcp://docker.internal:2375")
    assert (tcp.host, tcp.port, tcp.protocol, tcp.display) == ("docker.internal", 2375, "http", "tcp://docker.internal:2375")
    assert parse("tcp://docker.internal:2376").protocol == "https"
    assert parse("tcp://docker.internal:2375", tls_cert="/c.pem").protocol == "https"
    https = parse("https://u:p@docker.internal")
    assert (https.port, https.protocol, https.display) == (2376, "https", "https://docker.internal:2376")
    assert parse("tcp://[::1]:2375").display == "tcp://[::1]:2375"
    for bad in ("", "unix://relative", "ftp://x", "nope", "tcp://"):
        with pytest.raises(ValueError):
            parse(bad)


def test_settings_are_read_on_every_call_and_an_invalid_host_is_dropped_and_logged_once(docker: Any) -> None:
    a = docker()
    logs: list[str] = []

    class Capture(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            logs.append(record.getMessage())

    logger = logging.getLogger("qcli.test.docker.settings")
    logger.addHandler(Capture())
    logger.propagate = False
    service = DockerService(lambda: a.h.settings, log=logger)

    async def run() -> None:
        assert len((await service.list_containers())["containers"]) == 8
        a.h.settings.hide = ["web"]
        assert len((await service.list_containers())["containers"]) == 7
        a.h.settings.protect = ["db"]
        with pytest.raises(Exception) as stop:
            await service.container_action(None, "db", "stop")
        assert stop.value.status == 409  # type: ignore[attr-defined]
        a.h.settings.read_only = True
        with pytest.raises(Exception) as unpause:
            await service.container_action(None, "cache", "unpause")
        assert unpause.value.status == 403  # type: ignore[attr-defined]
        a.h.settings.hosts = {"Bad Name": {"endpoint": "tcp://a:1"}, "local": {"endpoint": "tcp://b:1"}, "nourl": {"endpoint": "ftp://x"}}
        await service.hosts()
        await service.hosts()

    asyncio.run(run())
    assert logs == [
        'docker: ignoring the host "Bad Name": invalid or reserved name',
        'docker: ignoring the host "local": invalid or reserved name',
        'docker: ignoring the host "nourl": unsupported endpoint scheme: ftp',
    ]


# -- the plugin entry --------------------------------------------------------------------------------------------------


def _states(result: Any) -> dict[str, dict[str, Any]]:
    return {s.name: s.to_dict() for s in result.server_plugins.states()}


def test_without_an_endpoint_it_needs_configuration_nothing_is_registered_its_settings_are_there(tmp_path: Any) -> None:
    result = create_cli_server(CliServerOptions(data_dir=str(tmp_path / "data"), configure=lambda b: b.add_plugin(docker_plugin_entry, {})))
    with TestClient(result.app) as client:
        state = _states(result)["docker"]
        assert (state["status"], state["missing"], state["settings"]) == ("needs-configuration", ["settings.endpoint"], "docker")
        assert result.registry.find_processor("docker") is None
        assert client.get(f"{DOCKER}/containers").status_code == 404
        view = client.portal.call(result.builder.config.get, "docker", cli_config_context(None))
        assert [e["key"] for e in view["sections"][0]["entries"]] == [s.key for s in docker_settings()]


def test_with_an_endpoint_a_code_option_it_serves_routes_commands_permissions_and_settings_apply_live(tmp_path: Any) -> None:
    engine = FakeEngine().start()
    try:
        result = create_cli_server(CliServerOptions(
            data_dir=str(tmp_path / "data"), configure=lambda b: b.add_plugin(docker_plugin_entry, {"endpoint": engine.endpoint, "allowUnprotected": True}),
        ))
        with TestClient(result.app) as client:
            state = _states(result)["docker"]
            assert (state["status"], state["source"], state["order"], state["settings"]) == ("loaded", "code", 50, "docker")
            res = client.get(f"{DOCKER}/containers")
            assert res.status_code == 200 and len(res.json()["containers"]) == 8
            assert result.registry.find_processor("docker") is not None
            assert result.builder.permissions.find("docker:exec") is not None
            changed = client.portal.call(result.builder.config.update, "docker", "settings", {"changes": {"readOnly": True, "hide": ["internal-*"]}}, cli_config_context(None))
            assert changed is not None
            assert client.post(f"{DOCKER}/containers/web/stop").json() == {"error": "the Docker plugin is read-only"}
            assert len(client.get(f"{DOCKER}/containers").json()["containers"]) == 7
    finally:
        engine.close()


def test_the_entry_records_audit_entries_through_the_servers_audit_sink(tmp_path: Any) -> None:
    engine = FakeEngine().start()
    entries: list[Any] = []

    class Store:
        async def log(self, entry: Any) -> None:
            entries.append(entry)

    def configure(b: Any) -> None:
        b.set_config_audit_store(Store())
        b.add_plugin(docker_plugin_entry, {"endpoint": engine.endpoint, "allowUnprotected": True})

    try:
        result = create_cli_server(CliServerOptions(data_dir=str(tmp_path / "data"), configure=configure))
        with TestClient(result.app) as client:
            res = client.post(f"{DOCKER}/containers/web/restart")
            assert res.status_code == 200
        docker_entries = [e for e in entries if e.event.startswith("docker.")]
        assert len(docker_entries) == 1
        assert (docker_entries[0].event, docker_entries[0].username, docker_entries[0].target) == ("docker.container.restart", "anonymous", "docker:local/container/web")
        assert isinstance(docker_entries[0].timestamp, int)
    finally:
        engine.close()
