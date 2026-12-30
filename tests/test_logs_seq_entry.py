"""The logs-seq plugin installed from its entry point (``builder.add_plugin``): without a Seq URL it is needs-configuration and installs no logging handler; with one the
capture is installed, the store is published as the plugin service ``logs.store`` (unless ``readHistory`` is off) and the Console's Logs routes read from it, and a graceful
shutdown takes the capture off and sends what is queued.  The qodalis.json block follows the entry.  Port of the Node server's ``logs-seq-entry.test.ts``."""

from __future__ import annotations

import asyncio
import json
import logging
import shutil
import tempfile
import time
from typing import Any, Optional

import httpx
import pytest
from httpx import ASGITransport, AsyncClient

from qodalis_server import QdServerOptions, create_qd_server
from qodalis_server_abstractions import LOGS_STORE_SERVICE
from qodalis_server_admin import AdminBuildDeps, QdAdminBuilder
from qodalis_server_logs_seq import plugin as logs_seq_entry

SEQ = "http://seq.test:5341"
V1 = "/api/v1/qd"
LOGGER = "qd.test.logs-seq-entry"


class FakeSeq:
    """A transport standing in for Seq: ingests are recorded, ``/api/events`` answers one event."""

    def __init__(self) -> None:
        self.ingested: list[str] = []
        self.transport = httpx.MockTransport(self._handle)

    def _handle(self, request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url.endswith("/ingest/clef"):
            self.ingested.append(request.content.decode())
            return httpx.Response(201)
        if "/api/events" in url:
            return httpx.Response(200, json=[{
                "Timestamp": "2026-11-05T20:07:13.0000000Z", "Level": "Warning", "RenderedMessage": "from seq",
                "Properties": [{"Name": "Service", "Value": "ratebell-jobs"}],
            }])
        return httpx.Response(200, json={"Rows": [["ratebell-jobs"]]})

    def events(self) -> list[dict[str, Any]]:
        return [json.loads(line) for body in self.ingested for line in body.split("\n")]


@pytest.fixture()
def servers():
    started: list[Any] = []
    folders: list[str] = []
    root = logging.getLogger()
    before = list(root.handlers)
    yield started, folders
    for handler in list(root.handlers):
        if handler not in before:
            root.removeHandler(handler)
    for folder in folders:
        shutil.rmtree(folder, ignore_errors=True)


async def start(servers, options: Optional[dict[str, Any]], admin: bool = False):
    started, folders = servers
    folder = tempfile.mkdtemp(prefix="qd-logs-seq-entry-")
    folders.append(folder)
    cli = create_qd_server(QdServerOptions(data_dir=folder, allow_anonymous_admin=True, configure=lambda b: b.add_plugin(logs_seq_entry, options)))
    started.append(cli)
    if admin:
        plugin = QdAdminBuilder().set_credentials("admin", "pass").set_jwt_secret("secret-for-the-logs-seq-entry-tests").build(
            AdminBuildDeps(registry=cli.registry, event_socket_manager=cli.event_socket_manager, builder=cli.builder),
        )
        plugin.log_buffer.uninstall_handler()
        cli.mount_plugin(plugin)
    await cli.server_plugins.ready()
    return cli


def state(cli: Any) -> dict[str, Any]:
    return next(s.to_dict() for s in cli.server_plugins.states() if s.name == "logs-seq")


async def settle(condition, seconds: float = 3.0) -> None:
    end = time.monotonic() + seconds
    while not condition() and time.monotonic() < end:
        await asyncio.sleep(0.01)


def capture_handlers() -> list[logging.Handler]:
    return [h for h in logging.getLogger().handlers if type(h).__module__ == "qodalis_server_logs_seq.capture"]


async def test_without_a_seq_url_it_is_needs_configuration_installs_no_handler_and_publishes_no_store(servers) -> None:
    cli = await start(servers, None)

    assert state(cli)["status"] == "needs-configuration"
    assert state(cli)["missing"] == ["settings.serverUrl"]
    assert capture_handlers() == []
    assert not cli.builder.plugin_services.has(LOGS_STORE_SERVICE)


async def test_with_a_url_it_ships_the_logging_output_publishes_the_store_and_the_logs_routes_read_from_it(servers) -> None:
    seq = FakeSeq()
    cli = await start(servers, {"serverUrl": SEQ, "serviceName": "ratebell-api", "flush_interval_seconds": 0, "transport": seq.transport}, admin=True)

    assert state(cli)["status"] == "loaded"
    assert state(cli)["package"] == "qodalis-server-plugin-logs-seq"
    store = cli.builder.plugin_services.get(LOGS_STORE_SERVICE)
    assert (store.name, store.persistent) == ("seq", True)
    assert len(capture_handlers()) == 1

    logging.getLogger(LOGGER).warning("shipped line")
    await settle(lambda: any(e.get("@m") == "shipped line" for e in seq.events()))
    shipped = [e for e in seq.events() if e.get("@m") == "shipped line"]
    assert shipped and shipped[0]["@l"] == "Warning" and shipped[0]["Service"] == "ratebell-api" and shipped[0]["SourceContext"] == LOGGER

    async with AsyncClient(transport=ASGITransport(app=cli.app), base_url="http://test") as client:
        login = await client.post(f"{V1}/auth/login", json={"username": "admin", "password": "pass"})
        res = await client.get(f"{V1}/logs", params={"limit": 5}, headers={"Authorization": f"Bearer {login.json()['token']}"})
    assert res.status_code == 200
    body = res.json()
    assert body["entries"] == [{"timestamp": "2026-11-05T20:07:13.000Z", "level": "WARN", "message": "from seq", "source": "", "service": "ratebell-jobs", "exception": None}]
    assert (body["total"], body["hasMore"], body["store"], body["persistent"], body["services"]) == (None, False, "seq", True, ["ratebell-api", "ratebell-jobs"])
    await cli.restart.shutdown()


async def test_with_read_history_off_it_only_writes_no_store_is_published(servers) -> None:
    seq = FakeSeq()
    cli = await start(servers, {"serverUrl": SEQ, "readHistory": False, "flush_interval_seconds": 0, "transport": seq.transport})

    assert not cli.builder.plugin_services.has(LOGS_STORE_SERVICE)
    logging.getLogger(LOGGER).warning("still shipped")
    await settle(lambda: any("still shipped" in body for body in seq.ingested))
    assert any("still shipped" in body for body in seq.ingested)
    await cli.restart.shutdown()


async def test_a_graceful_shutdown_takes_the_capture_off_and_sends_what_was_queued(servers) -> None:
    seq = FakeSeq()
    cli = await start(servers, {"serverUrl": SEQ, "flush_interval_seconds": 300, "transport": seq.transport})
    assert len(capture_handlers()) == 1

    logging.getLogger(LOGGER).warning("last words")
    assert seq.ingested == []
    await cli.restart.shutdown()

    assert capture_handlers() == []
    assert any("last words" in body for body in seq.ingested)


async def test_uses_the_hosts_project_name_as_the_service_when_none_is_set(servers) -> None:
    seq = FakeSeq()
    cli = await start(servers, {"serverUrl": SEQ, "flush_interval_seconds": 0, "transport": seq.transport})

    logging.getLogger(LOGGER).warning("named")
    await settle(lambda: any(e.get("@m") == "named" for e in seq.events()))
    named = [e for e in seq.events() if e.get("@m") == "named"]
    assert named and isinstance(named[0]["Service"], str) and named[0]["Service"] != ""
    await cli.restart.shutdown()


def test_the_manifest_block_follows_the_entry() -> None:
    import importlib.util
    import os

    script = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "scripts", "sync_plugin_config.py")
    spec = importlib.util.spec_from_file_location("sync_plugin_config_logs_seq", script)
    sync = importlib.util.module_from_spec(spec)  # type: ignore[arg-type]
    spec.loader.exec_module(sync)  # type: ignore[union-attr]
    directory = next(d for name, _, d in sync.plugin_packages() if name == "logs-seq")

    manifest = sync.read_current(directory)

    assert manifest == sync.expected_manifest(manifest, logs_seq_entry)
    assert manifest["order"] == 50 and manifest["config"]["needsConfiguration"] is True
    assert [e["key"] for e in manifest["config"]["entries"]] == ["serverUrl", "apiKey", "serviceName", "minimumLevel", "readHistory"]
    assert logs_seq_entry.plugin.id == "logs-seq" and logs_seq_entry.plugin.title == "Logs on Seq"
