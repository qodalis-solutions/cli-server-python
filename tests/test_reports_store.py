"""The reports store contract on the memory store and the SQLite store (and Postgres / MySQL / SQL Server when
``REPORTS_TEST_PG`` / ``REPORTS_TEST_MYSQL`` / ``REPORTS_TEST_MSSQL`` give a database), and the service on a SQLite store."""

from __future__ import annotations

import os
import secrets
import sqlite3
from typing import Any

import pytest
import pytest_asyncio

from qodalis_server_databases import sqlite_connection
from qodalis_server_reports import QdReportsBuilder, MemoryReportsStore
from qodalis_server_reports.records import SYSTEM_CALLER, from_stored_run, to_stored_run
from qodalis_server_reports.sql_store import SqlReportsStore
from tests.content_helpers import LazyConnection

REAL = {"postgres": "REPORTS_TEST_PG", "mysql": "REPORTS_TEST_MYSQL", "mssql": "REPORTS_TEST_MSSQL"}
KINDS = ["memory", "sqlite"] + [k for k, v in REAL.items() if os.environ.get(v)]


async def make(kind: str) -> tuple[Any, Any]:
    if kind == "memory":
        return MemoryReportsStore(), None
    if kind == "sqlite":
        return SqlReportsStore(sqlite_connection(sqlite3.connect(":memory:", check_same_thread=False))), None
    prefix = "T" + secrets.token_hex(4)
    connection = LazyConnection(kind, os.environ[REAL[kind]])
    store = SqlReportsStore(connection, table_prefix=prefix)
    tables = [*store.names.values(), f"{prefix}Migrations", f"{prefix}MigrationRuns"]
    return store, (connection, tables)


@pytest_asyncio.fixture(params=KINDS)
async def store(request: Any):
    s, cleanup = await make(request.param)
    await s.ready()
    yield s
    if cleanup:
        connection, tables = cleanup
        if connection.opened is not None:
            async with connection.opened.session() as db:
                for t in tables:
                    quoted = f"`{t}`" if db.dialect == "mysql" else f'"{t}"'
                    await db.exec(f"DROP TABLE IF EXISTS {quoted}")
            result = connection.close()
            if hasattr(result, "__await__"):
                await result


def definition(id_: str = "r1", version: int = 1, **extra: Any) -> dict:
    return {"id": id_, "title": "Ünïcode ✓ " + id_, "category": "c", "origin": "ui", "version": version, "parameters": [],
            "datasets": [{"id": "d", "source": {"provider": "code", "source": "x"}}], "blocks": [],
            "createdAt": "2026-12-19T10:00:00.000Z", "updatedAt": "2026-12-19T10:00:00.000Z", "updatedBy": "ann", **extra}


def stored_run(id_: str, report: str = "r1", at: str = "2026-12-19T10:00:00.000Z", data: Any = None) -> dict:
    return {"id": id_, "reportId": report, "reportVersion": 1, "status": "completed", "trigger": "manual", "user": "ann",
            "params": {"range": {"from": "a", "to": "b"}}, "timeZone": "UTC", "startedAt": at, "duration": 12,
            "summary": {"reportTitle": "T", "datasets": {"d": {"columns": [{"key": "a", "type": "string"}], "rowCount": 1, "truncated": False}},
                        "stats": {}, "charts": {}, "texts": {"t": "héllo \"q\" ✓"}},
            "data": data, "files": []}


def schedule(id_: str = "s1", report: str = "r1", created: str = "2026-12-19T10:00:00.000Z") -> dict:
    return {"id": id_, "reportId": report, "name": "Weekly", "cron": "0 8 * * 1", "timeZone": "Europe/Chisinau", "params": {"range": "last-7-days"},
            "formats": ["csv", "html"], "delivery": {"kind": "messaging", "channel": "email", "to": ["a@b.c"], "attach": True}, "enabled": True,
            "lastRunAt": None, "lastRunId": None, "lastStatus": None, "createdAt": created, "updatedAt": created}


async def test_definitions(store):
    d = definition()
    assert await store.save_definition(d) is True
    assert await store.save_definition(d) is False  # the id exists
    assert await store.get_definition("r1") == d
    assert await store.get_definition("nope") is None
    d2 = definition(version=2, title="Changed")
    assert await store.save_definition(d2, 1) is True
    assert await store.save_definition(definition(version=3), 1) is False  # stale
    assert (await store.get_definition("r1"))["title"] == "Changed"
    await store.save_definition(definition("r2"))
    assert sorted(x["id"] for x in await store.list_definitions()) == ["r1", "r2"]
    assert await store.delete_definition("r1") is True
    assert await store.delete_definition("r1") is False


async def test_runs(store):
    rows = {"d": [["x", 1], ["ü", None]]}
    await store.save_run(stored_run("a", at="2026-12-19T10:00:00.000Z"))
    await store.save_run(stored_run("b", at="2026-12-19T11:00:00.000Z", data=rows))
    await store.save_run(stored_run("c", at="2026-12-19T12:00:00.000Z"))
    await store.save_run(stored_run("o", report="other", at="2026-12-18T12:00:00.000Z"))
    got = await store.get_run("b")
    assert got == stored_run("b", at="2026-12-19T11:00:00.000Z", data=rows)
    assert (await store.get_run("a"))["data"] is None
    assert await store.get_run("zz") is None
    items, total = await store.list_runs("r1", 0, 2)
    assert [r["id"] for r in items] == ["c", "b"] and total == 3
    items, _ = await store.list_runs("r1", 2, 2)
    assert [r["id"] for r in items] == ["a"]
    files = [{"format": "csv", "name": "r1.csv", "size": 3, "createdAt": "2026-12-19T12:00:01.000Z"}]
    await store.update_run("a", files=files)
    assert (await store.get_run("a"))["files"] == files
    await store.update_run("a", data={"d": [[1]]})
    assert (await store.get_run("a"))["data"] == {"d": [[1]]} and (await store.get_run("a"))["files"] == files
    await store.update_run("a", data=None)
    assert (await store.get_run("a"))["data"] is None
    assert sorted(await store.delete_runs(before="2026-12-19T10:30:00.000Z")) == ["a", "o"]
    assert sorted(await store.delete_runs(report_id="r1")) == ["b", "c"]
    assert (await store.list_runs("r1", 0, 9))[1] == 0


async def test_schedules(store):
    await store.save_schedule(schedule("s1", created="2026-12-19T10:00:00.000Z"))
    await store.save_schedule(schedule("s2", created="2026-12-19T09:00:00.000Z"))
    await store.save_schedule(schedule("s3", report="other"))
    assert [s["id"] for s in await store.list_schedules("r1")] == ["s2", "s1"]
    assert len(await store.list_schedules()) == 3
    assert await store.get_schedule("s1") == schedule("s1")
    changed = {**schedule("s1"), "enabled": False, "delivery": None, "lastStatus": "completed", "lastRunAt": "2026-12-20T08:00:00.000Z", "lastRunId": "x"}
    await store.save_schedule(changed)
    assert await store.get_schedule("s1") == changed
    assert await store.delete_schedule("s1") is True
    assert await store.delete_schedule("s1") is False


async def test_favorites(store):
    await store.set_favorite("u", "r1", True)
    await store.set_favorite("u", "r1", True)
    await store.set_favorite("u", "r2", True)
    await store.set_favorite("v", "r1", True)
    assert sorted(await store.list_favorites("u")) == ["r1", "r2"]
    await store.set_favorite("u", "r2", False)
    assert await store.list_favorites("u") == ["r1"]
    await store.delete_favorites("r1")
    assert await store.list_favorites("u") == [] and await store.list_favorites("v") == []


async def test_nested_json_round_trip(store):
    d = definition(description="日本語 \"quotes\" \\ back\nline", parameters=[{"key": "k", "label": "L", "type": "enum", "options": [{"value": "a", "label": "Å"}]}])
    await store.save_definition(d)
    assert await store.get_definition("r1") == d


async def test_service_on_sqlite():
    async def handler(params, ctx):
        return {"columns": ["day", "n"], "rows": [["2026-12-01", 3], ["2026-12-02", 5]]}

    plugin = (QdReportsBuilder().use_connection(sqlite_connection(sqlite3.connect(":memory:", check_same_thread=False)))
              .add_data_source("src", handler).build())
    svc = plugin.service
    await plugin.start()
    body = {"id": "daily", "title": "Daily", "parameters": [], "datasets": [{"id": "d", "source": {"provider": "code", "source": "src"}}],
            "blocks": [{"id": "t", "type": "table", "dataset": "d"}]}
    created = await svc.create_report(body, SYSTEM_CALLER)
    assert created["version"] == 1
    run = await svc.run_report_by_id("daily", {}, SYSTEM_CALLER)
    assert run["status"] == "completed" and run["datasets"]["d"]["rowCount"] == 2
    items = (await svc.list_runs("daily", {}, SYSTEM_CALLER))["items"]
    assert [r["id"] for r in items] == [run["id"]]
    assert (await svc.get_run("daily", run["id"], SYSTEM_CALLER))["rowsKept"] is False
    exported = await svc.export_report("daily", {"format": "csv"}, SYSTEM_CALLER)
    assert b"2026-12-01" in exported.bytes
    stored = await svc.store.get_run(exported.run["id"])
    assert stored["data"] is not None and stored["files"] and from_stored_run(stored)["rowsKept"] is True
    again = await svc.export_stored_run("daily", exported.run["id"], {"format": "csv"}, SYSTEM_CALLER)
    assert again.bytes == exported.bytes
    updated = await svc.update_report("daily", {**created, "title": "Daily 2"}, SYSTEM_CALLER)
    assert updated["version"] == 2
    assert (await svc.store.get_definition("daily"))["title"] == "Daily 2"
    await svc.store.save_schedule(schedule("s1", "daily"))
    assert (await svc.store.get_schedule("s1"))["formats"] == ["csv", "html"]
    await svc.delete_report("daily", SYSTEM_CALLER)
    assert await svc.store.get_definition("daily") is None and await svc.store.list_schedules("daily") == []
    plugin.dispose()
