"""Pagination of the ops lists (spec 2026-12-15 "Pagination on every list"): jobs, a run's log lines, audit, the data
explorer schema and database migrations.  Without ``page`` every answer is unchanged."""

from __future__ import annotations

import asyncio
import datetime
import os
import sqlite3
import sys

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from httpx import ASGITransport, AsyncClient

from qodalis_cli import CliServerOptions, create_cli_server
from qodalis_cli.paging import install_paging_error_handler
from qodalis_cli_audit import CliAuditBuilder
from qodalis_cli_databases import CliDatabasesBuilder, CliMigration, CliMigrationDatabaseOptions, sqlite_connection
from qodalis_cli_jobs import CliJobsBuilder
from qodalis_cli_server_abstractions.audit import AuditEntry
from qodalis_cli_server_abstractions.jobs import CliJobOptions, ICliJob, JobExecution, JobLogEntry

_path = os.path.join(os.path.dirname(__file__), "..", "plugins", "data-explorer")
if _path not in sys.path:
    sys.path.insert(0, _path)

from qodalis_cli_data_explorer import DataExplorerExecutor, DataExplorerRegistry, create_data_explorer_router  # noqa: E402
from qodalis_cli_server_abstractions import (  # noqa: E402
    DataExplorerProviderOptions,
    DataExplorerSchemaColumn,
    DataExplorerSchemaResult,
    DataExplorerSchemaTable,
    IDataExplorerProvider,
)

def assert_bounds(get, url: str) -> None:
    sep = "&" if "?" in url else "?"
    for query, field in [("page=1&size=0", "size"), ("page=1&size=101", "size"), ("page=1&size=abc", "size"),
                         ("page=0", "page"), ("page=abc", "page")]:
        res = get(url + sep + query)
        assert res.status_code == 400, query
        assert res.json()["field"] == field, query


def assert_paging(get, url: str, key: str, ids: list[str], extract) -> None:
    """``ids`` are the ordered values of ``extract(item)`` over the whole list (25 rows)."""
    sep = "&" if "?" in url else "?"
    first = get(f"{url}{sep}page=1&size=10").json()
    assert first["total"] == len(ids) and [extract(i) for i in first["items"]] == ids[:10]
    last = get(f"{url}{sep}page=3&size=10").json()
    assert last["total"] == len(ids) and [extract(i) for i in last["items"]] == ids[20:]
    past = get(f"{url}{sep}page=9&size=10").json()
    # the schema answer also names its source
    assert {k: v for k, v in past.items() if k != "source"} == {"items": [], "total": len(ids)}
    assert_bounds(get, url)


# --- jobs -------------------------------------------------------------------------------------------------------------


class Quick(ICliJob):
    async def execute_async(self, context, cancellation_event: asyncio.Event) -> None:
        return None


async def _jobs_app(count: int = 25):
    plugin = CliJobsBuilder()
    for i in range(count):
        plugin.add_job(Quick(), CliJobOptions(
            name=f"job{i:02d}", description="odd one" if i % 2 else "even one",
            group="g1" if i < 15 else "g2", tags=["t"] if i < 5 else [],
        ))
    built = plugin.build()
    app = FastAPI()
    install_paging_error_handler(app)
    app.include_router(built.router, prefix=built.prefix)
    await built.scheduler.start()
    return built, AsyncClient(transport=ASGITransport(app=app), base_url="http://test")


JOBS = "/api/v1/qcli/jobs"


async def test_jobs_paging_total_pages_and_bounds():
    built, client = await _jobs_app()
    async with client as c:
        names = [f"job{i:02d}" for i in range(25)]
        first = (await c.get(JOBS, params={"page": 1, "size": 10})).json()
        assert first["total"] == 25 and [j["name"] for j in first["items"]] == names[:10]
        last = (await c.get(JOBS, params={"page": 3, "size": 10})).json()
        assert [j["name"] for j in last["items"]] == names[20:]
        assert (await c.get(JOBS, params={"page": 9, "size": 10})).json() == {"items": [], "total": 25}
        for params, field in [({"page": 1, "size": 0}, "size"), ({"page": 1, "size": 101}, "size"),
                              ({"page": 1, "size": "abc"}, "size"), ({"page": 0}, "page"), ({"page": "abc"}, "page")]:
            res = await c.get(JOBS, params=params)
            assert res.status_code == 400 and res.json()["field"] == field
    await built.scheduler.stop()


async def test_jobs_filters_with_paging_and_compatibility():
    built, client = await _jobs_app()
    async with client as c:
        res = (await c.get(JOBS, params={"page": 1, "size": 5, "q": "ODD"})).json()
        assert res["total"] == 12 and len(res["items"]) == 5
        res = (await c.get(JOBS, params={"page": 2, "size": 5, "group": "G1", "q": "even"})).json()
        assert res["total"] == 8 and [j["name"] for j in res["items"]] == ["job10", "job12", "job14"]
        res = (await c.get(JOBS, params={"page": 1, "tag": "t"})).json()
        assert res["total"] == 5
        res = (await c.get(JOBS, params={"page": 1, "status": "paused"})).json()
        assert res == {"items": [], "total": 0}
        res = (await c.get(JOBS, params={"page": 1, "size": 100, "status": "active"})).json()
        assert res["total"] == 25
        # Without page: the plain list, ignoring the new filters
        plain = (await c.get(JOBS)).json()
        assert isinstance(plain, list) and len(plain) == 25
        assert len((await c.get(JOBS, params={"tag": "t"})).json()) == 5
    await built.scheduler.stop()


# --- run log lines ----------------------------------------------------------------------------------------------------


async def test_execution_log_lines_paging():
    built, client = await _jobs_app(1)
    job_id = next(iter(built.scheduler.registrations))
    t0 = datetime.datetime(2026, 1, 1, tzinfo=datetime.UTC)
    logs = [JobLogEntry(timestamp=t0 + datetime.timedelta(seconds=24 - i), level="error" if i % 5 == 0 else "info",
                        message=f"m{i:02d}") for i in range(25)]  # stored newest first on purpose
    execution = JobExecution(id="e1", job_id=job_id, job_name="job00", status="completed", started_at=t0, logs=logs)
    await built.scheduler._storage.save_execution(execution)
    base = f"{JOBS}/{job_id}/history/e1"
    async with client as c:
        plain = (await c.get(base)).json()
        assert plain["id"] == "e1" and len(plain["logs"]) == 25
        assert [l["message"] for l in plain["logs"]][0] == "m00"  # as before: stored order
        first = (await c.get(base, params={"page": 1, "size": 10})).json()
        assert first["total"] == 25 and [l["message"] for l in first["items"]] == [f"m{i:02d}" for i in range(24, 14, -1)]
        last = (await c.get(base, params={"page": 3, "size": 10})).json()
        assert len(last["items"]) == 5
        assert (await c.get(base, params={"page": 9})).json() == {"items": [], "total": 25}
        errors = (await c.get(base, params={"page": 1, "size": 3, "level": "ERROR"})).json()
        assert errors["total"] == 5 and len(errors["items"]) == 3 and all(l["level"] == "error" for l in errors["items"])
        assert len((await c.get(base, params={"level": "error"})).json()["logs"]) == 25  # without page: as before, unfiltered
        assert (await c.get(base, params={"page": 1, "size": 1})).json()["items"][0]["message"] == "m24"  # paged: oldest first
        assert (await c.get(base, params={"page": 0})).json()["field"] == "page"
        assert (await c.get(base, params={"page": 1, "size": 101})).json()["field"] == "size"
    await built.scheduler.stop()


# --- audit ------------------------------------------------------------------------------------------------------------

AUDIT = "/api/v1/qcli/audit"


@pytest.fixture()
def audit_client():
    result = create_cli_server(CliServerOptions())
    audit = CliAuditBuilder().build()
    result.mount_plugin(audit)
    with TestClient(result.app) as client:
        for i in range(25):
            client.portal.call(audit.store.log, AuditEntry(
                event="note" if i % 2 else "save", username=f"user{i:02d}", actor="ann" if i < 10 else "bob",
                details=f"detail {i}", timestamp=i))
        yield client


def test_audit_paging(audit_client):
    get = audit_client.get
    users = [f"user{i:02d}" for i in range(24, -1, -1)]  # newest first
    assert_paging(get, AUDIT, "items", users, lambda e: e["username"])
    assert audit_client.get(AUDIT, params={"page": 1}).json()["total"] == 25


def test_audit_filters_with_paging_and_compatibility(audit_client):
    res = audit_client.get(AUDIT, params={"page": 1, "size": 5, "q": "DETAIL 1"}).json()
    assert res["total"] == 11 and len(res["items"]) == 5
    res = audit_client.get(AUDIT, params={"page": 2, "size": 5, "actor": "ann", "event": "save"}).json()
    assert res["total"] == 5 and res["items"] == []
    res = audit_client.get(AUDIT, params={"page": 1, "event": "note", "q": "user1"}).json()
    assert res["total"] == 5 and res["items"][0]["username"] == "user19"
    plain = audit_client.get(AUDIT).json()
    assert isinstance(plain, list) and len(plain) == 25
    assert [e["username"] for e in audit_client.get(AUDIT, params={"limit": 2, "offset": 1}).json()] == ["user23", "user22"]


def test_audit_paging_reads_in_chunks_when_the_store_cannot_count():
    from dataclasses import replace

    from qodalis_cli_audit.in_memory_audit_store import InMemoryAuditStore

    class NoCount(InMemoryAuditStore):
        async def count(self, options=None):
            return None

        async def get_entries(self, options=None):  # also ignores ``q``: the controller filters
            return await super().get_entries(replace(options, q=None) if options else options)

    store = NoCount(max_entries=1000)
    result = create_cli_server(CliServerOptions())
    result.mount_plugin(CliAuditBuilder().set_store(store).build())
    with TestClient(result.app) as client:
        for i in range(600):
            client.portal.call(store.log, AuditEntry(event="e", username=f"u{i}", actor="a", details="x" if i % 2 else "y", timestamp=i))
        body = client.get(AUDIT, params={"page": 2, "size": 5, "q": "x"}).json()
        assert body["total"] == 300 and len(body["items"]) == 5
        assert client.get(AUDIT, params={"page": 61, "size": 5, "q": "x"}).json()["items"] == []


# --- data explorer schema ---------------------------------------------------------------------------------------------


class SchemaProvider(IDataExplorerProvider):
    async def execute_async(self, context):  # pragma: no cover
        raise NotImplementedError

    async def get_schema_async(self, options):
        return DataExplorerSchemaResult(source=options.name, tables=[
            DataExplorerSchemaTable(f"t{i:02d}" if i % 5 else f"Order{i:02d}", "table",
                                    [DataExplorerSchemaColumn("id", "int", False, True), DataExplorerSchemaColumn("v", "text")])
            for i in reversed(range(25))
        ])


@pytest.fixture()
def explorer_client():
    registry = DataExplorerRegistry()
    registry.register(SchemaProvider(), DataExplorerProviderOptions(name="main", description="d"))
    app = FastAPI()
    install_paging_error_handler(app)
    app.include_router(create_data_explorer_router(registry, DataExplorerExecutor(registry)), prefix="/api/qcli/data-explorer")
    return TestClient(app)


SCHEMA = "/api/qcli/data-explorer/schema?source=main"


def test_schema_paging(explorer_client):
    names = sorted((f"t{i:02d}" if i % 5 else f"Order{i:02d}" for i in range(25)), key=str.lower)
    assert_paging(explorer_client.get, SCHEMA, "items", names, lambda t: t["name"])
    first = explorer_client.get(SCHEMA + "&page=1&size=1").json()["items"][0]
    assert first["columns"][0] == {"name": "id", "type": "int", "nullable": False, "primaryKey": True}


def test_schema_filter_with_paging_and_compatibility(explorer_client):
    res = explorer_client.get(SCHEMA + "&page=1&size=3&q=ORDER").json()
    assert res["total"] == 5 and [t["name"] for t in res["items"]] == ["Order00", "Order05", "Order10"]
    assert explorer_client.get(SCHEMA + "&page=2&size=3&q=ORDER").json()["total"] == 5
    assert explorer_client.get(SCHEMA + "&page=1&q=zzz").json() == {"source": "main", "items": [], "total": 0}
    plain = explorer_client.get(SCHEMA).json()
    assert plain["source"] == "main" and len(plain["tables"]) == 25 and plain["tables"][0]["name"] == "t24"


# --- migrations -------------------------------------------------------------------------------------------------------

DB = "/api/v1/qcli/databases/main/migrations"


@pytest.fixture()
def migrations_client():
    db = sqlite3.connect(":memory:", check_same_thread=False)
    migrations = [CliMigration(str(i), f"m{i}", f'CREATE TABLE "T{i}" ("Id" INTEGER)', f'DROP TABLE "T{i}"') for i in range(1, 26)]
    result = create_cli_server(CliServerOptions())
    result.mount_plugin(
        CliDatabasesBuilder()
        .add_database("main", CliMigrationDatabaseOptions(sqlite_connection(db)))
        .add_migrations("main", "app", migrations).build()
    )
    with TestClient(result.app) as client:
        yield client


def test_migrations_paging(migrations_client):
    ids = [str(i) for i in range(1, 26)]
    assert_paging(migrations_client.get, DB, "items", ids, lambda m: m["id"])


def test_migrations_filter_with_paging_and_compatibility(migrations_client):
    res = migrations_client.get(DB, params={"page": 1, "size": 5, "status": "pending"}).json()
    assert res["total"] == 25 and len(res["items"]) == 5
    assert migrations_client.get(DB, params={"page": 1, "status": "applied"}).json() == {"items": [], "total": 0}
    assert migrations_client.post(DB + "/up", json={"to": "3"}).status_code == 200
    applied = migrations_client.get(DB, params={"page": 1, "size": 2, "status": "applied"}).json()
    assert applied["total"] == 3 and [m["id"] for m in applied["items"]] == ["1", "2"]
    assert migrations_client.get(DB, params={"page": 1, "status": "pending"}).json()["total"] == 22
    plain = migrations_client.get(DB).json()
    assert plain["name"] == "main" and len(plain["migrations"]) == 25


# --- jobs facets and audit stats --------------------------------------------------------------------------------------


def test_audit_stats_count_the_whole_range_in_buckets(audit_client):
    body = audit_client.get(f"{AUDIT}/stats", params={"from": 0, "to": 25, "buckets": 5}).json()
    assert body["total"] == 25 and [b["count"] for b in body["buckets"]] == [5, 5, 5, 5, 5]
    assert {k: body["buckets"][0][k] for k in ("start", "end", "count")} == {"start": "1970-01-01T00:00:00.000Z", "end": "1970-01-01T00:00:00.005Z", "count": 5} and body["buckets"][-1]["end"] == "1970-01-01T00:00:00.025Z"
    assert {e["event"]: e["count"] for e in body["byEvent"]} == {"save": 13, "note": 12}
    assert body["oldest"] == 0 and body["newest"] == 24
    assert body["buckets"][0]["byEvent"] == [{"event": "save", "count": 3}, {"event": "note", "count": 2}]  # i = 0..4: save at 0, 2, 4
    assert audit_client.get(f"{AUDIT}/stats", params={"from": 100, "to": 200}).json()["oldest"] is None
    assert body["actors"] == 2 and body["byActor"] == [{"actor": "bob", "count": 15}, {"actor": "ann", "count": 10}]
    narrowed = audit_client.get(f"{AUDIT}/stats", params={"from": 0, "to": 25, "buckets": 5, "event": "note", "q": "detail 1"}).json()
    assert narrowed["total"] == 6 and sum(b["count"] for b in narrowed["buckets"]) == 6 and narrowed["byEvent"] == [{"event": "note", "count": 6}]
    assert audit_client.get(f"{AUDIT}/stats", params={"from": 5, "to": 10, "buckets": 1}).json()["total"] == 5
    for bad in ({"buckets": 0}, {"buckets": 201}, {"buckets": "x"}, {"from": 10, "to": 5}, {"from": "nope"}):
        assert audit_client.get(f"{AUDIT}/stats", params=bad).status_code == 400, bad


def test_audit_stats_in_chunks_when_the_store_cannot_count():
    from qodalis_cli_audit.in_memory_audit_store import InMemoryAuditStore

    class Plain(InMemoryAuditStore):
        async def stats(self, options, edges):
            return None

        async def count(self, options=None):
            return None

    store = Plain()
    result = create_cli_server(CliServerOptions())
    result.mount_plugin(CliAuditBuilder().set_store(store).build())
    with TestClient(result.app) as client:
        for i in range(700):
            client.portal.call(store.log, AuditEntry(event="a" if i % 2 else "b", username="u", actor="x", details="d", timestamp=i))
        body = client.get(f"{AUDIT}/stats", params={"from": 0, "to": 700, "buckets": 7}).json()
        assert body["total"] == 700 and [b["count"] for b in body["buckets"]] == [100] * 7
        assert {e["event"]: e["count"] for e in body["byEvent"]} == {"a": 350, "b": 350}
        assert body["byActor"] == [{"actor": "x", "count": 700}] and body["actors"] == 1
        assert body["oldest"] == 0 and body["newest"] == 699 and body["buckets"][0]["byEvent"] == [{"event": "a", "count": 50}, {"event": "b", "count": 50}]


async def test_jobs_facets_count_by_status_tag_and_group_honouring_the_other_filters():
    built, client = await _jobs_app()
    async with client as c:
        base = (await c.get(f"{JOBS}/facets")).json()
        assert base["total"] == 25 and set(base["byStatus"]) == {"active", "running", "paused", "stopped", "failing"}
        assert base["tags"] == [{"tag": "t", "count": 5}]
        assert base["groups"] == [{"group": "g1", "count": 15}, {"group": "g2", "count": 10}]
        scoped = (await c.get(f"{JOBS}/facets", params={"group": "g1", "q": "odd"})).json()
        assert scoped["total"] == 7  # odd one, g1: job01..job13 odd -> 7
        assert scoped["groups"] == [{"group": "g1", "count": 7}, {"group": "g2", "count": 5}]  # the group counts ignore `group`
        assert scoped["tags"] == [{"tag": "t", "count": 2}]  # (odd and g1) with tag t: job01, job03
        tagged = (await c.get(f"{JOBS}/facets", params={"tag": "t"})).json()
        assert tagged["total"] == 5 and tagged["tags"] == [{"tag": "t", "count": 5}]  # tag counts ignore `tag`
        stopped = (await c.get(f"{JOBS}/facets", params={"status": "paused"})).json()
        assert stopped["total"] == 0 and sum(stopped["byStatus"].values()) > 0  # status counts ignore `status`
    await built.scheduler.stop()


# --- jobs executions: paged, filters, byStatus -------------------------------------------------------------------------


async def _executions_app():
    import datetime as dt

    from qodalis_cli_server_abstractions.jobs import JobExecution

    built, client = await _jobs_app(6)
    t0 = dt.datetime(2026, 12, 1, tzinfo=dt.UTC)
    statuses = ["completed", "failed", "completed", "cancelled", "failed", "completed", "timed_out", "completed"]
    for i, st in enumerate(statuses):
        job = f"job{(i % 6):02d}"
        reg = next(r for r in built.scheduler.registrations.values() if r.options.name == job)
        await built.scheduler._storage.save_execution(JobExecution(
            id=f"x{i}", job_id=reg.id, job_name=job, status=st, started_at=t0 + dt.timedelta(hours=i)))
    return built, client


async def test_job_executions_paging_filters_and_by_status():
    built, client = await _executions_app()
    EX = f"{JOBS}/executions"
    async with client as c:
        full = (await c.get(EX, params={"page": 1, "size": 100})).json()
        assert full["total"] == 8 and [e["id"] for e in full["items"]] == [f"x{i}" for i in range(7, -1, -1)]  # newest first
        assert full["byStatus"] == {"running": 0, "completed": 4, "failed": 2, "cancelled": 1, "timed_out": 1}  # all five statuses, zeros included
        assert {"jobId", "jobName"} <= set(full["items"][0])
        last = (await c.get(EX, params={"page": 3, "size": 3})).json()
        assert [e["id"] for e in last["items"]] == ["x1", "x0"] and last["total"] == 8
        assert (await c.get(EX, params={"page": 9, "size": 3})).json()["items"] == []
        failed = (await c.get(EX, params={"page": 1, "runStatus": ["failed", "timed_out"]})).json()
        assert failed["total"] == 3 and failed["byStatus"]["completed"] == 4  # byStatus ignores runStatus
        window = (await c.get(EX, params={"page": 1, "since": "2026-12-01T02:00:00Z", "until": "2026-12-01T05:00:00Z"})).json()
        assert [e["id"] for e in window["items"]] == ["x4", "x3", "x2"]
        by_job = (await c.get(EX, params={"page": 1, "q": "job01"})).json()
        assert {e["jobName"] for e in by_job["items"]} == {"job01"} and by_job["total"] == 2
        by_state = (await c.get(EX, params={"page": 1, "jobState": "active", "status": "failed"})).json()
        assert by_state["total"] == 2 and all(e["status"] == "failed" for e in by_state["items"])
        # `status` keeps its mixed meaning without jobState: `running` is a run status, `failed` too
        assert (await c.get(EX, params={"page": 1, "status": "failed"})).json()["total"] == 2
        for bad in ({"runStatus": "nope"}, {"jobState": "nope"}, {"page": 1, "runStatus": "nope"}, {"page": 0}, {"page": 1, "size": 101}):
            assert (await c.get(EX, params=bad)).status_code == 400, bad
        old = (await c.get(EX, params={"limit": 3})).json()  # without page: the earlier answer
        assert set(old) == {"items", "total", "limit", "offset"} and len(old["items"]) == 3
    await built.scheduler.stop()


async def test_capabilities_list_the_new_job_filters():
    from qodalis_cli_jobs import JOB_FILTERS

    assert "runStatus" in JOB_FILTERS and "jobState" in JOB_FILTERS


async def test_deleting_runs_with_an_unknown_status_is_a_400_never_delete_all():
    built, client = await _executions_app()
    async with client as c:
        bad = await c.delete(f"{JOBS}/{next(iter(built.scheduler.registrations))}/history", params={"status": "bogus"})
        assert bad.status_code == 400 and bad.json()["field"] == "status"
        job_id = next(iter(built.scheduler.registrations))
        for params in ({"status": ["failed", "completed"]}, {"status": "failed,completed"}):  # repeated, comma-separated
            res = await c.delete(f"{JOBS}/{job_id}/history", params=params)
            assert res.status_code == 400 and res.json()["field"] == "status", params
        assert (await c.get(f"{JOBS}/executions", params={"page": 1})).json()["total"] == 8  # nothing was deleted
        job = next(r for r in built.scheduler.registrations.values() if r.options.name == "job01")
        ok = await c.delete(f"{JOBS}/{job.id}/history", params={"status": "FAILED"})
        assert ok.status_code == 200 and ok.json()["deleted"] == 1
    await built.scheduler.stop()


async def test_job_executions_invalid_since_and_until_are_400_with_the_field():
    built, client = await _executions_app()
    async with client as c:
        for field in ("since", "until"):
            res = await c.get(f"{JOBS}/executions", params={field: "yesterday"})
            assert res.status_code == 400 and res.json()["field"] == field, field
            assert (await c.get(f"{JOBS}/executions", params={"page": 1, field: "nope"})).status_code == 400
        assert (await c.get(f"{JOBS}/executions", params={"page": 1, "since": "2026-12-01T00:00:00+02:00"})).status_code == 200
    await built.scheduler.stop()


async def test_job_facets_order_tags_and_groups_by_name_ignoring_case():
    from qodalis_cli_server_abstractions.jobs import CliJobOptions as Options

    plugin = CliJobsBuilder()
    for i, (group, tags) in enumerate([("beta", ["zeta", "Alpha"]), ("Alpha", ["beta"]), ("gamma", ["alpha"]), ("Beta2", [])]):
        plugin.add_job(Quick(), Options(name=f"f{i}", group=group, tags=tags))
    built = plugin.build()
    app = FastAPI()
    install_paging_error_handler(app)
    app.include_router(built.router, prefix=built.prefix)
    await built.scheduler.start()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
        facets = (await c.get(f"{JOBS}/facets")).json()
        assert [g["group"] for g in facets["groups"]] == ["Alpha", "beta", "Beta2", "gamma"]
        assert [t["tag"] for t in facets["tags"]] == ["Alpha", "alpha", "beta", "zeta"]
    await built.scheduler.stop()


def test_audit_stats_takes_actor(audit_client):
    body = audit_client.get(f"{AUDIT}/stats", params={"from": 0, "to": 25, "buckets": 1, "actor": "ann"}).json()
    assert body["total"] == 10 and body["actors"] == 1 and body["byActor"] == [{"actor": "ann", "count": 10}]


async def test_job_executions_cap_the_page():
    built, client = await _executions_app()
    async with client as c:
        assert (await c.get(f"{JOBS}/executions", params={"page": 1_000_000})).status_code == 200
        assert (await c.get(f"{JOBS}/executions", params={"page": 1_000_001})).status_code == 400
        assert (await c.get(f"{JOBS}/executions", params={"page": ""})).json().keys() >= {"items", "total", "limit", "offset"}  # absent: old answer
    await built.scheduler.stop()


async def test_job_executions_time_errors_carry_the_message_and_paged_jobs_validate_status_and_read_search():
    built, client = await _executions_app()
    async with client as c:
        res = await c.get(f"{JOBS}/executions", params={"since": "yesterday"})
        assert res.json()["error"] == "since must be an ISO 8601 time" and res.json()["field"] == "since"
        for path in (JOBS, f"{JOBS}/facets"):
            bad = await c.get(path, params={"page": 1, "status": "bogus"})
            assert bad.status_code == 400 and bad.json()["field"] == "status", path
        assert (await c.get(f"{JOBS}/facets", params={"status": "bogus"})).status_code == 400
        by_search = (await c.get(JOBS, params={"page": 1, "search": "job03"})).json()
        assert [j["name"] for j in by_search["items"]] == ["job03"]
        # `q` wins over `search` when both are given
        both = (await c.get(JOBS, params={"page": 1, "q": "job04", "search": "job03"})).json()
        assert [j["name"] for j in both["items"]] == ["job04"]
    await built.scheduler.stop()
