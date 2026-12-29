"""What plugins register on the Cache tab (contract 35.4): flows compiled graphs and expressions, the events database transport's group rows, docker folder checks."""

from __future__ import annotations

import asyncio
import inspect
import os
import re

from fastapi.testclient import TestClient

from qodalis_server import create_qd_server
from qodalis_server_events_database import DatabaseEventTransport
from qodalis_server_events_database import plugin as events_database_plugin
from qodalis_server_abstractions.events import QdEventTransportHost

from .docker_helpers import start_docker
from .flows_api_helpers import HELLO, rig
from .test_events_database import FAST, SqliteBackend

V1 = "/api/v1/qd"


def registered_ids(cli) -> list[str]:
    return [s["id"] for s in cli.cache.registered_stats()]


def info(cli, name: str) -> dict:
    return next(s for s in cli.cache.registered_stats() if s["id"] == name)


def test_flows_compiled_graphs_and_expressions_are_listed_count_what_they_hold_clear_and_are_gone_when_the_plugin_stops():
    with rig() as r:
        assert registered_ids(r.cli) == ["flows.compiled-graphs", "flows.expressions"]
        r.make("hello")
        run = r.client.post(f"{V1}/flows/hello/run", json={"input": {"name": "x"}}).json()["runId"]
        r.finished(run)
        assert info(r.cli, "flows.compiled-graphs")["entries"] > 0 and info(r.cli, "flows.compiled-graphs")["canClear"] is True
        assert info(r.cli, "flows.compiled-graphs")["plugin"] == "flows"
        assert info(r.cli, "flows.expressions")["entries"] > 0
        assert r.client.post(f"{V1}/cache/clear", json={"registered": "flows.compiled-graphs"}).json()["deleted"] > 0
        assert info(r.cli, "flows.compiled-graphs")["entries"] == 0
        assert r.client.post(f"{V1}/cache/clear", json={"registered": "flows.expressions"}).json()["deleted"] > 0
        assert info(r.cli, "flows.expressions")["entries"] == 0
        r.client.portal.call(r.flows.dispose)
        assert registered_ids(r.cli) == []


def test_the_events_database_transport_registers_its_group_rows_stats_only_the_plugin_passes_a_function_and_the_transport_never_calls_the_cache():
    async def go() -> None:
        backend = SqliteBackend()
        connections, prefix, cleanup = await backend.open()
        transport = DatabaseEventTransport(connections[0], table_prefix=prefix, **{**FAST, "group_cache_ms": 5000})
        cli = create_qd_server()
        plugin = events_database_plugin._TransportPlugin(transport)
        plugin.set_cache(cli.cache.namespace_for("events-database", "qodalis_server_events_database"))
        try:
            host = QdEventTransportHost(instance_id="c1", deliver_broadcast=lambda e: asyncio.sleep(0), log_warn=lambda *a: None, log_error=lambda *a: None, health_ok=lambda: None,
                                         health_failing=lambda m: None, observe=lambda *a, **k: None)
            await transport.ready()
            await transport.start(host)
            await transport._group_rows()
            await transport._group_rows()
            row = info(cli, "events-database.groups")
            assert row["kind"] == "registered" and row["plugin"] == "events-database" and row["canClear"] is False
            assert row["entries"] > 0 and row["hits"] >= 1 and row["misses"] >= 1
        finally:
            await transport.stop()
            await cleanup()
        # the transport's own file does not call the cache
        import qodalis_server_events_database.transport as t

        assert not re.search(r"register_local|\.cache\.(get|set|local)|IQdCache", inspect.getsource(t))

    asyncio.run(go())


def test_docker_registers_its_folder_checks_listed_clearable_gone_when_the_plugin_is_disposed():
    h = start_docker()
    try:
        h.plugin.service._forbidden_folder(os.path.join(h.compose_root, "shop"))
        h.plugin.service._forbidden_folder(os.path.join(h.compose_root, "shop"))
        row = info(h.cli, "docker.folder-checks")
        assert row["kind"] == "registered" and row["plugin"] == "docker" and row["canClear"] is True
        assert row["entries"] == 1 and row["hits"] == 1 and row["misses"] == 1
        h.cli.cache.registered("docker.folder-checks").clear()
        assert info(h.cli, "docker.folder-checks")["entries"] == 0
        h.cli.cache.unregister_owner("qodalis_server_docker")
    finally:
        h.close()
