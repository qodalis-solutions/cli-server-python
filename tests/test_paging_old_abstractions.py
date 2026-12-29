"""A plugin must work with an older ``qodalis-server-abstractions`` that has no ``paging`` module, no ``q`` on the audit query
options and no ``until``/``statuses`` on the job execution query."""

from __future__ import annotations

import importlib
import sys

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

PLUGIN_MODULES = [
    "qodalis_server_users._paging", "qodalis_server_jobs._paging", "qodalis_server_audit._paging", "qodalis_server_docker._paging",
    "qodalis_server_data_explorer._paging", "qodalis_server_databases._paging", "qodalis_server_admin._paging", "qodalis_server.paging",
]


@pytest.mark.parametrize("name", PLUGIN_MODULES)
def test_every_plugin_has_the_paging_rules_without_the_abstractions_module(name, monkeypatch):
    monkeypatch.setitem(sys.modules, "qodalis_server_abstractions.paging", None)  # importing it raises ImportError
    sys.modules.pop(name, None)
    try:
        module = importlib.import_module(name)
        assert not hasattr(module.parse_page, "__wrapped__")
        assert module.parse_page({}) is None and module.parse_page({"page": "2"}) == (2, 20)
        assert module.parse_page_required({"size": "100"}) == (1, 100)
        for bad in ({"page": "0"}, {"page": "x"}, {"page": "1", "size": "0"}, {"page": "1", "size": "101"}):
            with pytest.raises(module.PagingError) as err:
                module.parse_page(bad)
            assert err.value.status_code == 400 and set(err.value.detail) == {"error", "field"}
        assert module.slice_page(list(range(7)), 3, 3) == {"items": [6], "total": 7}
        assert module.matches("AB", "xaby") and not module.matches("q", "abc")
        # In a route the fallback error answers 400 (with the detail as its body)
        app = FastAPI()

        @app.get("/x")
        def route(page: str = "0"):
            module.parse_page({"page": page})
            return {}

        assert TestClient(app).get("/x?page=0").status_code == 400
        assert TestClient(app).get("/x?page=1").status_code == 200
    finally:
        monkeypatch.undo()  # the abstractions module is importable again
        sys.modules.pop(name, None)
        importlib.import_module(name)  # back to the real one for the other tests


def test_audit_paging_without_q_on_the_options_or_count_on_the_store(monkeypatch):
    import qodalis_server_audit.qd_audit_controller as controller
    from qodalis_server.create_qd_server import QdServerOptions, create_qd_server
    from qodalis_server_audit import QdAuditBuilder
    from qodalis_server_audit.in_memory_audit_store import InMemoryAuditStore
    from qodalis_server_abstractions.audit import AuditEntry

    monkeypatch.setattr(controller, "_OPTION_FIELDS", controller._OPTION_FIELDS - {"q"})

    class Old(InMemoryAuditStore):  # a store built on the older contract: no count, no stats
        count = None  # type: ignore[assignment]
        stats = None  # type: ignore[assignment]

    store = Old()
    result = create_qd_server(QdServerOptions())
    result.mount_plugin(QdAuditBuilder().set_store(store).build())
    with TestClient(result.app) as client:
        for i in range(30):
            client.portal.call(store.log, AuditEntry(event="e", username=f"u{i}", actor="a", details="x" if i % 3 == 0 else "y", timestamp=i))
        body = client.get("/api/v1/qd/audit", params={"page": 2, "size": 4, "q": "x"}).json()
        assert body["total"] == 10 and len(body["items"]) == 4
        stats = client.get("/api/v1/qd/audit/stats", params={"from": 0, "to": 30, "buckets": 3, "q": "x"}).json()
        assert stats["total"] == 10 and [b["count"] for b in stats["buckets"]] == [4, 3, 3] and stats["oldest"] == 0 and stats["newest"] == 27


async def test_job_executions_without_until_and_statuses_on_the_query(monkeypatch):
    import datetime as dt

    import qodalis_server_jobs.qd_jobs_controller as controller

    from .test_paging_ops_lists import JOBS, _executions_app

    monkeypatch.setattr(controller, "_QUERY_EXT", False)
    built, client = await _executions_app()
    async with client as c:
        body = (await c.get(f"{JOBS}/executions", params={"page": 1, "runStatus": ["failed", "timed_out"], "until": "2026-12-01T06:00:00Z"})).json()
        assert body["total"] == 2 and {e["status"] for e in body["items"]} == {"failed"}  # x1, x4 (x6 is after `until`)
        assert body["byStatus"] == {"running": 0, "completed": 3, "failed": 2, "cancelled": 1, "timed_out": 0}
        assert (await c.get(f"{JOBS}/executions", params={"page": 2, "size": 3})).json()["total"] == 8
    await built.scheduler.stop()
