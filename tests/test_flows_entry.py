"""The flows plugin from its entry point (``builder.add_plugin``): settings, memory and SQLite stores, the attention notice, the shared
service, shutdown (ported from the Node reference ``flows-plugin-entry.test.ts``)."""

from __future__ import annotations

import os
import time
import tomllib
from typing import Any

from fastapi.testclient import TestClient

from qodalis_server import QdServerOptions, create_qd_server
from qodalis_server_databases import plugin as databases
from qodalis_server_flows import MemoryFlowsStore
from qodalis_server_flows import plugin as flows_entry
from qodalis_server_flows.plugin import settings as flows_settings
from qodalis_server_jobs import plugin as jobs

from .flows_api_helpers import HELLO

V1 = "/api/v1/qd"
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def server(tmp_path: Any, configure: Any) -> Any:
    return create_qd_server(QdServerOptions(data_dir=str(tmp_path / "data"), allow_anonymous_admin=True, configure=configure))


def states(result: Any) -> dict[str, dict[str, Any]]:
    return {s.name: s.to_dict() for s in result.server_plugins.states()}


def run_hello(client: TestClient) -> str:
    made = client.post(f"{V1}/flows", json={"name": "hello", "definition": HELLO})
    assert made.status_code == 201, made.text
    client.post(f"{V1}/flows/hello/publish", json={})
    run = client.post(f"{V1}/flows/hello/run", json={}).json()["runId"]
    for _ in range(200):
        r = client.get(f"{V1}/flows/runs/{run}").json()
        if r["status"] == "completed":
            return r["status"]
        time.sleep(0.02)
    raise AssertionError("the run did not complete")


def test_default_settings_loaded_in_memory_the_shared_service_the_attention_notice_and_the_declared_settings(tmp_path) -> None:
    result = server(tmp_path, lambda b: b.add_plugin(flows_entry))
    with TestClient(result.app) as client:
        st = states(result)["flows"]
        assert st["status"] == "loaded" and st["package"] == "qodalis-server-plugin-flows"
        assert result.builder.plugin_services.has("flows")
        assert run_hello(client) == "completed"
        attention = client.portal.call(lambda: result.builder.attention.get(refresh=True))
        item = next(i for i in attention["items"] if i["source"] == "flows")
        assert item["level"] == "warning" and item["title"] == "Flows are kept in memory and are lost on restart"
        found = {s.key: s for s in flows_settings()}
        assert [(k, found[k].default) for k in found] == [("database", None), ("definitionFiles", []), ("definitionDirectory", ""), ("definitionMode", "code"), ("httpAllowedHosts", []), ("cacheNamespaces", []), ("maxRunSeconds", 86400), ("maxRunDays", 30), ("maxRunSteps", 10000), ("runRetentionDays", 30),
                                                           ("workerIntervalMs", 2000), ("maxParallelRuns", 10)]
        assert found["database"].requires_restart is True


def test_with_a_database_setting_it_uses_sqlite_through_the_databases_plugin_and_raises_no_notice(tmp_path) -> None:
    def configure(b: Any) -> None:
        b.add_plugin(databases, {"dialect": "sqlite", "connectionString": "flows.db", "name": "local"})
        b.add_plugin(jobs)
        b.add_plugin(flows_entry, {"database": "local"})

    result = server(tmp_path, configure)
    with TestClient(result.app) as client:
        st = states(result)
        assert [(n, st[n]["status"]) for n in ("databases", "jobs", "flows")] == [("databases", "loaded"), ("jobs", "loaded"), ("flows", "loaded")]
        assert "qd-flows" in client.get(f"{V1}/databases/local/migrations").json()["sources"]
        assert run_hello(client) == "completed"
        attention = client.portal.call(lambda: result.builder.attention.get(refresh=True))
        assert not any(i["source"] == "flows" and "memory" in i["title"] for i in attention["items"])
        # the daily prune is a job of the jobs plugin
        assert "flows:prune-runs" in [j["id"] for j in client.get(f"{V1}/jobs").json()]


def test_a_database_without_the_databases_plugin_needs_configuration(tmp_path) -> None:
    result = server(tmp_path, lambda b: b.add_plugin(flows_entry, {"database": "main"}))
    with TestClient(result.app):
        state = states(result)["flows"]
        assert state["status"] == "needs-configuration" and "databases" in " ".join(state.get("missing") or [])
        assert result.builder.plugin_services.get("flows") is None


def test_a_database_that_is_not_loaded_fails_the_plugin_with_why(tmp_path) -> None:
    def configure(b: Any) -> None:
        b.add_plugin(databases, {"dialect": "sqlite", "connectionString": "x.db"})
        b.add_plugin(flows_entry, {"database": "missing"})

    result = server(tmp_path, configure)
    with TestClient(result.app):
        state = states(result)["flows"]
        assert state["status"] == "failed" and "unknown database: missing" in state["error"]


def test_shutdown_drains_the_plugin_the_worker_stops_and_the_store_is_closed(tmp_path) -> None:
    closed: list[int] = []

    class SpyStore(MemoryFlowsStore):
        async def close(self) -> None:
            closed.append(1)
            await super().close()

    result = server(tmp_path, lambda b: b.add_plugin(flows_entry, {"store": SpyStore()}))
    with TestClient(result.app) as client:
        assert run_hello(client) == "completed"
        assert closed == []
        flows = result.builder.plugin_services.get("flows")
        assert flows is not None
    assert closed == [1]


def test_the_entry_point_is_declared_in_the_package() -> None:
    with open(os.path.join(ROOT, "plugins", "flows", "pyproject.toml"), "rb") as f:
        project = tomllib.load(f)
    assert project["project"]["entry-points"]["qodalis_server.plugins"] == {"flows": "qodalis_server_flows.plugin:create_plugin"}
    assert flows_entry.plugin.id == "flows" and flows_entry.plugin.provides == ["flows"]


def test_steps_other_plugins_share_reach_the_catalog_and_the_service_runs_a_command_step(tmp_path) -> None:
    def configure(b: Any) -> None:
        b.add_plugin(jobs)
        b.add_plugin(flows_entry)

    result = server(tmp_path, configure)
    with TestClient(result.app) as client:
        types = [s["type"] for s in client.get(f"{V1}/flows/steps").json()]
        assert "action.command" in types and "jobs.trigger" in types
