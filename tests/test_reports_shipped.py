"""The reports the jobs, audit and users plugins ship (contract decision 23): they run on seeded data through a reports service,
need their permission, and the plugins load without the reports package."""

from __future__ import annotations

import datetime
import subprocess
import sys
from types import SimpleNamespace
from typing import Any

import pytest

from qodalis_server_audit.reports_definitions import register_audit_reports
from qodalis_server_audit.in_memory_audit_store import InMemoryAuditStore
from qodalis_server_jobs.in_memory_job_storage_provider import InMemoryJobStorageProvider
from qodalis_server_jobs.reports_definitions import register_jobs_reports
from qodalis_server_reports import QdReportsBuilder, ReportsCaller
from qodalis_server_abstractions import AuditEntry
from qodalis_server_abstractions.jobs import JobExecution
from qodalis_server_users.reports_definitions import register_users_reports
from qodalis_server_users.stores.in_memory_user_store import InMemoryUserStore

UTC = datetime.timezone.utc
NOW = datetime.datetime(2026, 12, 19, 12, 0, tzinfo=UTC)
RANGE = {"range": {"from": "2026-12-01T00:00:00.000Z", "to": "2026-12-20T00:00:00.000Z"}}


def at(day: int, hour: int = 10) -> datetime.datetime:
    return datetime.datetime(2026, 12, day, hour, tzinfo=UTC)


def service(tmp_path: Any, register: Any) -> Any:
    builder = QdReportsBuilder().files_dir(str(tmp_path)).link_secret("k").set_clock(lambda: NOW)
    plugin = builder.build()
    register(plugin.service)
    return plugin.service


class FakeScheduler:
    def __init__(self, storage: InMemoryJobStorageProvider) -> None:
        self.storage = storage

    async def query_executions(self, query: Any) -> Any:
        return await self.storage.query_executions(query)


async def seeded_jobs() -> FakeScheduler:
    storage = InMemoryJobStorageProvider()
    rows = [("a", "Alpha", "completed", at(10)), ("a", "Alpha", "completed", at(10, 15)), ("a", "Alpha", "failed", at(11)),
            ("b", "Beta", "failed", at(12)), ("b", "Beta", "timed_out", at(13)), ("b", "Beta", "failed", at(13, 18)),
            ("a", "Alpha", "completed", datetime.datetime(2026, 11, 1, tzinfo=UTC))]
    for i, (job, name, status, started) in enumerate(rows):
        await storage.save_execution(JobExecution(id=f"e{i}", job_id=job, job_name=name, status=status, started_at=started))
    return FakeScheduler(storage)


@pytest.mark.asyncio
async def test_jobs_runs_by_outcome_and_failed_by_job(tmp_path: Any) -> None:
    scheduler = await seeded_jobs()
    s = service(tmp_path, lambda r: register_jobs_reports(r, scheduler))
    run = await s.run("jobs.runs-by-outcome", RANGE)
    assert run["status"] == "completed"
    assert run["datasets"]["runs"]["rows"] == [
        ["2026-12-10", "completed", 2], ["2026-12-11", "failed", 1], ["2026-12-12", "failed", 1],
        ["2026-12-13", "failed", 1], ["2026-12-13", "timed_out", 1],
    ]
    assert run["stats"]["total"]["value"] == 6
    failed = await s.run("jobs.failed-by-job", RANGE)
    assert failed["datasets"]["failures"]["rows"] == [["b", "Beta", 3, "2026-12-13T18:00:00.000Z"], ["a", "Alpha", 1, "2026-12-11T10:00:00.000Z"]]


@pytest.mark.asyncio
async def test_audit_actions_per_user_and_day(tmp_path: Any) -> None:
    store = InMemoryAuditStore()
    ms = lambda d: int(d.timestamp() * 1000)  # noqa: E731
    for actor, ts in (("ann", at(10)), ("ann", at(10, 20)), ("bob", at(10)), ("ann", at(11)), ("ann", datetime.datetime(2026, 11, 2, tzinfo=UTC))):
        await store.log(AuditEntry(event="x", username="t", actor=actor, timestamp=ms(ts)))
    s = service(tmp_path, lambda r: register_audit_reports(r, lambda: store))
    run = await s.run("audit.actions-per-user", RANGE)
    assert run["datasets"]["actions"]["rows"] == [["2026-12-10", "ann", 2], ["2026-12-10", "bob", 1], ["2026-12-11", "ann", 1]]
    assert run["stats"]["total"]["value"] == 4


@pytest.mark.asyncio
async def test_users_signups_per_week(tmp_path: Any) -> None:
    store = InMemoryUserStore()
    for name, when in (("u1", at(7)), ("u2", at(8)), ("u3", at(15)), ("old", datetime.datetime(2026, 5, 1, tzinfo=UTC))):
        u = await store.create_user(name, f"{name}@x.test")
        store._users[u.id].created_at = int(when.timestamp() * 1000)
    s = service(tmp_path, lambda r: register_users_reports(r, lambda: store))
    run = await s.run("users.signups-per-week", RANGE)
    assert run["datasets"]["signups"]["rows"] == [["2026-12-07", 1], ["2026-12-08", 1], ["2026-12-15", 1]]
    assert run["stats"]["total"]["value"] == 3 and "total" in run["stats"]
    # weeks start on Monday: the 7th and 8th are one bucket (the range starts in the week of the 30th)
    assert run["charts"]["by-week"]["series"][0]["values"] == [0, 2, 1]


@pytest.mark.asyncio
async def test_the_shipped_reports_need_their_permission(tmp_path: Any) -> None:
    s = service(tmp_path, lambda r: register_users_reports(r, InMemoryUserStore()))
    listed = await s.list_reports({}, ReportsCaller(signed_in=True, can_fn=lambda p: p == "reports:read"))
    assert listed["total"] == 0
    both = ReportsCaller(signed_in=True, can_fn=lambda p: p in ("reports:read", "reports:run", "users:read"))
    assert (await s.list_reports({}, both))["total"] == 1
    assert (await s.run_report_by_id("users.signups-per-week", {}, both))["status"] == "completed"
    nope = ReportsCaller(signed_in=True, can_fn=lambda p: p in ("reports:read", "reports:run"))
    with pytest.raises(Exception, match="users:read"):
        await s.run_report_by_id("users.signups-per-week", {}, nope)


class Services:
    def __init__(self) -> None:
        self.items: dict[str, Any] = {}

    def get(self, name: str) -> Any:
        return self.items.get(name)

    def set(self, name: str, value: Any) -> None:
        self.items[name] = value

    def has(self, name: str) -> bool:
        return name in self.items


@pytest.mark.asyncio
async def test_the_plugins_share_their_reports_for_reports_that_loads_later(tmp_path: Any) -> None:
    from qodalis_server_audit.plugin import create_plugin

    services = Services()

    async def settings(**_: Any) -> Any:
        return SimpleNamespace(value=lambda *_a: None)

    ctx = SimpleNamespace(services=services, settings=settings)
    await create_plugin(ctx)
    register = services.get("reports.definitions:audit")
    assert callable(register)
    reports = QdReportsBuilder().files_dir(str(tmp_path)).on_start(register).build()
    assert "audit.actions-per-user" in reports.service.code_reports
    # with reports already loaded the plugin adds its reports directly
    services2 = Services()
    services2.set("reports", reports.service.__class__)  # any value: only presence matters when it has add()
    fake = SimpleNamespace(added=[], sources=[])
    fake.add = fake.added.append
    fake.add_data_source = lambda *a, **k: fake.sources.append(a[0])
    services2.set("reports", fake)
    await create_plugin(SimpleNamespace(services=services2, settings=settings))
    assert [d["id"] for d in fake.added] == ["audit.actions-per-user"] and fake.sources == ["audit.actions-per-user"]


def test_the_plugins_load_without_importing_the_reports_package() -> None:
    code = ("import sys, qodalis_server_jobs.plugin, qodalis_server_audit.plugin, qodalis_server_users.plugin; "
            "sys.exit(1 if any(m.startswith('qodalis_server_reports') for m in sys.modules) else 0)")
    assert subprocess.run([sys.executable, "-c", code]).returncode == 0
