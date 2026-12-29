"""Work handed to the worker (contract section 18): an API process (background off, no pdf exporter) and a worker (a fake pdf
exporter) sharing the reports store and the files directory. Ported from the Node reference ``reports-handoff.test.ts``."""

from __future__ import annotations

import asyncio
import shutil
import sqlite3
import tempfile
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from typing import Any

import pytest

from qodalis_server.mcp import McpCallContext
from qodalis_server.services.qd_event_bus import QdEventBus
from qodalis_server_databases import sqlite_connection
from qodalis_server_reports import MemoryReportsStore, ReportsSettings
from qodalis_server_reports.model import IReportExporter
from qodalis_server_reports.service import schedule_job_id
from qodalis_server_reports.sql_store import SqlReportsStore
from qodalis_server_abstractions import CliCollectingOutput, CliProcessCommand, render_plain_text

from .reports_helpers import client_of, user
from .reports_schedule_helpers import FakeScheduler, schedule_body, start


class FakePdf(IReportExporter):
    format = "pdf"
    title = "PDF"
    content_type = "application/pdf"
    extension = "pdf"

    def export(self, run: Any, definition: Any, options: Any) -> bytes:
        return f"%PDF-1.4 fake {run['reportTitle']}".encode()


def make_store(kind: str) -> Any:
    return SqlReportsStore(sqlite_connection(sqlite3.connect(":memory:", check_same_thread=False))) if kind == "sqlite" else MemoryReportsStore()


class Split:
    def __init__(self, store: Any, api: Any, worker: Any, bus: Any, files: str, extra: list) -> None:
        self.store, self.api, self.worker, self.bus, self.files, self.extra = store, api, worker, bus, files, extra


@pytest.fixture(params=["memory", "sqlite"])
async def make(request):
    made: list[Any] = []
    dirs: list[str] = []

    async def build(*, worker_dir: str | None = None, api_scheduler: bool = True, worker_poll_ms: float = 0, timeout_seconds: int = 60) -> Split:
        store = make_store(request.param)
        bus = QdEventBus()
        files = tempfile.mkdtemp(prefix="qd-reports-shared-")
        dirs.append(files)
        settings = ReportsSettings(max_rows=50_000, timeout_seconds=timeout_seconds, run_retention_days=30)
        worker = await start(create_report=False, configure=lambda b, _h: b.use_store(store).files_dir(worker_dir or files).add_exporter(FakePdf())
                             .use_settings(lambda: settings).work_poll(worker_poll_ms).wait_poll(10).set_event_bus(bus))
        api = await start(scheduler=api_scheduler, configure=lambda b, _h: b.use_store(store).files_dir(files).background(False)
                          .use_settings(lambda: settings).work_poll(0).wait_poll(10).set_event_bus(bus))
        made.extend([api, worker])
        return Split(store, api, worker, bus, files, [])

    yield build
    for h in made:
        await h.dispose()
        shutil.rmtree(h.dir, ignore_errors=True)
    for d in dirs:
        shutil.rmtree(d, ignore_errors=True)


def path_of(url: str) -> str:
    return "/" + url.split("/", 3)[3]


async def terminal(plugin: Any, line: str) -> tuple[int, str]:
    root = plugin.module.processors[0]
    words = line.split()[1:]
    sub = next(p for p in root.processors if p.command == words[0])
    chain = [words[0]]
    i = 1
    if words[0] == "schedules" and len(words) > 1 and words[1] == "run":
        sub = next(p for p in sub.processors if p.command == "run")
        chain.append("run")
        i = 2
    args: dict[str, Any] = {}
    positionals: list[str] = []
    while i < len(words):
        if words[i].startswith("--"):
            args[words[i][2:]] = words[i + 1]
            i += 2
        else:
            positionals.append(words[i])
            i += 1
    out = CliCollectingOutput(version=2, args=args)
    cmd = CliProcessCommand(command="reports", raw_command=line, value=" ".join(positionals) or None, args=args, chain_commands=chain, positionals=positionals)
    code = await sub.handle_output(cmd, out)
    return int(code or 0), render_plain_text(out.blocks)


class TestExports:
    async def test_a_pdf_export_queues_in_the_api_the_worker_writes_the_file_and_the_link_works(self, make):
        s = await make()
        events: list = []
        s.bus.subscribe("reports:export-ready", lambda e: events.append(e))
        queued = await s.api.api("get", "/sales/export?format=pdf")
        assert queued.status_code == 202
        run_id = queued.json()["runId"]
        assert queued.json() == {"runId": run_id, "reportId": "sales", "status": "queued", "format": "pdf"}
        status = (await s.api.api("get", f"/runs/{run_id}")).json()
        assert (status["status"], status["kind"], status["format"], status["reportId"]) == ("queued", "export", "pdf", "sales")
        assert await s.api.service.process_work() == 0 and s.api.calls == []

        assert await s.worker.service.process_work() == 1
        assert len(s.worker.calls) == 1
        done = (await s.api.api("get", f"/runs/{run_id}")).json()
        assert (done["status"], done["kind"], done["file"]["format"]) == ("done", "export", "pdf")
        file = await s.api.client.get(path_of(done["file"]["url"]))
        assert (file.status_code, file.headers["content-type"], file.content) == (200, "application/pdf", b"%PDF-1.4 fake Sales")
        assert [(e.data["runId"], e.data["format"], e.data["name"]) for e in events] == [(run_id, "pdf", done["file"]["name"])]
        run = (await s.api.api("get", f"/sales/runs/{run_id}")).json()
        assert (run["trigger"], run["rowsKept"], run["status"]) == ("export", True, "completed")
        assert [f["format"] for f in run["files"]] == ["pdf"]
        assert (await s.api.api("post", f"/sales/runs/{run_id}/link", {"format": "pdf"})).status_code == 201
        again = await s.api.api("get", f"/sales/runs/{run_id}/export?format=pdf")
        assert (again.status_code, again.headers["content-type"]) == (200, "application/pdf")

    async def test_post_export_takes_the_request_as_a_body_and_validates_params(self, make):
        s = await make()
        queued = await s.api.api("post", "/sales/export", {"format": "pdf", "params": {"range": "last-7-days"}})
        assert (queued.status_code, queued.json()["status"]) == (202, "queued")
        await s.worker.service.process_work()
        assert (await s.api.api("get", f"/runs/{queued.json()['runId']}")).json()["status"] == "done"
        assert (await s.api.api("post", "/sales/export", {"format": "pdf", "params": {"range": "someday"}})).json()["code"] == "invalid_parameter"
        assert (await s.api.api("post", "/sales/export", {"format": "pdf", "params": []})).status_code == 400

    async def test_a_stored_run_exported_in_a_worker_only_format_reuses_its_rows(self, make):
        s = await make()
        await s.api.api("get", "/sales/export?format=csv")
        source = (await s.api.api("get", "/sales/runs")).json()["items"][0]["id"]
        queued = await s.api.api("get", f"/sales/runs/{source}/export?format=pdf")
        assert queued.status_code == 202
        await s.worker.service.process_work()
        assert s.worker.calls == []
        done = (await s.api.api("get", f"/runs/{queued.json()['runId']}")).json()
        assert (done["status"], done["file"]["format"]) == ("done", "pdf")
        await s.api.api("post", "/sales/run", {})
        light = next(r["id"] for r in (await s.api.api("get", "/sales/runs")).json()["items"] if r["trigger"] == "manual")
        assert (await s.api.api("get", f"/sales/runs/{light}/export?format=pdf")).json()["code"] == "not_found"

    async def test_without_a_worker_with_the_format_it_is_400_also_when_the_worker_stopped_or_its_heartbeat_is_old(self, make):
        s = await make()
        dead = await s.api.api("get", "/sales/export?format=xlsx")
        assert (dead.status_code, dead.json()["code"], dead.json()["error"]) == (400, "format_unavailable", 'the format "xlsx" is not available here and no worker that can make it is running')
        s.api.clock.now = s.api.clock.now + timedelta(minutes=4)
        assert "no worker" in (await s.api.api("get", "/sales/export?format=pdf")).json()["error"]
        s.api.clock.now = s.api.clock.now - timedelta(minutes=4)
        assert (await s.api.api("get", "/sales/export?format=pdf")).status_code == 202
        s.worker.plugin.dispose()
        await asyncio.sleep(0.05)
        assert (await s.api.api("get", "/sales/export?format=pdf")).json()["code"] == "format_unavailable"

    async def test_without_the_jobs_plugin_nothing_changes(self, make):
        s = await make(api_scheduler=False)
        res = await s.api.api("get", "/sales/export?format=pdf")
        assert (res.status_code, res.json()["code"], res.json()["error"]) == (400, "format_unavailable", 'the format "pdf" is not available')

    async def test_a_failing_run_ends_failed_with_the_error_and_tells_the_user(self, make):
        s = await make()
        s.worker.fail = "db down"
        failures: list = []
        s.bus.subscribe("reports:export-failed", lambda e: failures.append(e))
        run_id = (await s.api.api("get", "/sales/export?format=pdf")).json()["runId"]
        await s.worker.service.process_work()
        status = (await s.api.api("get", f"/runs/{run_id}")).json()
        assert status["status"] == "failed" and "db down" in status["error"]["message"]
        assert [(f.data["runId"], f.data["format"]) for f in failures] == [(run_id, "pdf")]

    async def test_a_worker_whose_files_directory_is_not_the_apis_fails_the_status_with_file_unavailable(self, make):
        other = tempfile.mkdtemp(prefix="qd-reports-other-")
        try:
            s = await make(worker_dir=other)
            run_id = (await s.api.api("get", "/sales/export?format=pdf")).json()["runId"]
            await s.worker.service.process_work()
            status = (await s.api.api("get", f"/runs/{run_id}")).json()
            assert (status["status"], status["error"]["code"]) == ("failed", "file_unavailable")
        finally:
            shutil.rmtree(other, ignore_errors=True)

    async def test_queued_work_nobody_can_do_fails_after_ten_minutes_and_a_stopped_worker_leaves_running_work_interrupted(self, make):
        s = await make()
        queued = (await s.api.api("get", "/sales/export?format=pdf")).json()["runId"]
        row = await s.store.get_run(queued)
        row["summary"]["work"]["format"] = "xlsx"
        await s.store.replace_run(row)
        assert await s.worker.service.process_work() == 0
        assert (await s.api.api("get", f"/runs/{queued}")).json()["status"] == "queued"
        s.worker.clock.now = s.worker.clock.now + timedelta(minutes=11)
        await s.worker.service.process_work()
        failed = (await s.api.api("get", f"/runs/{queued}")).json()
        assert (failed["status"], failed["error"]["code"]) == ("failed", "no_worker")

        stuck = (await s.api.api("get", "/sales/export?format=pdf")).json()["runId"]
        assert await s.store.claim_run(stuck, "gone")
        assert (await s.api.api("get", f"/runs/{stuck}")).json()["status"] == "running"
        await s.worker.service.process_work()
        assert (await s.api.api("get", f"/runs/{stuck}")).json()["status"] == "running"
        s.worker.clock.now = s.worker.clock.now + timedelta(minutes=12)
        await s.worker.service.process_work()
        interrupted = (await s.api.api("get", f"/runs/{stuck}")).json()
        assert (interrupted["status"], interrupted["error"]["code"]) == ("failed", "interrupted")

    async def test_the_status_route_needs_the_read_right_and_answers_404_for_an_unknown_run(self, make):
        s = await make()
        assert (await s.api.api("get", "/runs/nope")).status_code == 404
        assert (await s.api.api("get", "/runs/00000000-0000-0000-0000-000000000000")).json()["code"] == "not_found"
        run_id = (await s.api.api("get", "/sales/export?format=pdf")).json()["runId"]
        async with client_of(s.api.plugin, headers=user("reports:run")) as c:
            assert (await c.get(f"/api/v1/qd/reports/runs/{run_id}")).status_code == 403
        async with client_of(s.api.plugin, headers=user("reports:read")) as c:
            assert (await c.get(f"/api/v1/qd/reports/runs/{run_id}")).json()["status"] == "queued"


class TestRunNow:
    async def test_the_api_queues_it_the_worker_triggers_the_job_which_takes_the_run_id(self, make):
        s = await make()
        sched = (await s.api.api("post", "/sales/schedules", schedule_body(formats=["csv", "pdf"]))).json()
        assert s.api.scheduler.jobs == {}
        await s.worker.service.sync_jobs()
        assert schedule_job_id(sched["id"]) in s.worker.scheduler.jobs
        res = await s.api.api("post", f"/sales/schedules/{sched['id']}/run-now")
        assert (res.status_code, res.json()["queued"], res.json()["job"]) == (202, True, f"reports:schedule:{sched['id']}")
        run_id = res.json()["runId"]
        status = (await s.api.api("get", f"/runs/{run_id}")).json()
        assert (status["status"], status["kind"]) == ("queued", "schedule")
        assert "reports.schedule.run" in [a["event"] for a in s.api.audit]
        assert await s.worker.service.process_work() == 1
        await asyncio.gather(*s.worker.scheduler.triggered)
        assert (await s.api.api("get", f"/runs/{run_id}")).json()["status"] == "done"
        run = (await s.api.api("get", f"/sales/runs/{run_id}")).json()
        assert (run["trigger"], run["rowsKept"], run["status"]) == ("schedule", True, "completed")
        assert sorted(f["format"] for f in run["files"]) == ["csv", "pdf"]
        listed = (await s.api.api("get", "/sales/schedules")).json()[0]
        assert (listed["lastRunId"], listed["lastStatus"]) == (run_id, "completed")
        assert s.api.calls == []

    async def test_a_running_job_ends_the_handed_run_failed_and_an_unknown_job_runs_inline(self, make):
        s = await make()
        sched = (await s.api.api("post", "/sales/schedules", schedule_body(formats=["csv"]))).json()
        await s.worker.service.sync_jobs()

        class InvalidOperationError(Exception):
            pass

        s.worker.scheduler.trigger_error = InvalidOperationError("Job is already running")
        first = (await s.api.api("post", f"/sales/schedules/{sched['id']}/run-now")).json()["runId"]
        await s.worker.service.process_work()
        failed = (await s.api.api("get", f"/runs/{first}")).json()
        assert (failed["status"], failed["error"]["code"]) == ("failed", "schedule_running")
        s.worker.scheduler.trigger_error = None
        s.worker.scheduler.jobs.pop(schedule_job_id(sched["id"]))
        second = (await s.api.api("post", f"/sales/schedules/{sched['id']}/run-now")).json()["runId"]
        await s.worker.service.process_work()
        assert (await s.api.api("get", f"/runs/{second}")).json()["status"] == "done"

    async def test_a_background_process_with_every_format_answers_inline_else_it_hands_over_or_says_no_worker(self, make):
        s = await make()
        plain = await start(create_report=False, configure=lambda b, _h: b.use_store(s.store).files_dir(s.files).work_poll(0))
        try:
            inline = (await plain.api("post", "/sales/schedules", schedule_body(formats=["csv"]))).json()
            assert (await plain.api("post", f"/sales/schedules/{inline['id']}/run-now")).status_code == 200
            with_pdf = (await plain.api("post", "/sales/schedules", schedule_body(formats=["pdf"]))).json()
            handed = await plain.api("post", f"/sales/schedules/{with_pdf['id']}/run-now")
            assert (handed.status_code, handed.json()["queued"]) == (202, True)
            assert await plain.service.process_work() == 0
            s.worker.plugin.dispose()
            await asyncio.sleep(0.05)
            assert (await plain.api("post", f"/sales/schedules/{with_pdf['id']}/run-now")).json()["code"] == "format_unavailable"
        finally:
            await plain.dispose()


class TestCapabilitiesAndEntryPoints:
    async def test_capabilities_list_the_local_formats_the_formats_only_a_live_worker_has_and_the_timeout(self, make):
        s = await make(timeout_seconds=45)
        await s.api.service.live_worker_formats()
        caps = s.api.plugin.capabilities()["reports"]
        assert "pdf" not in [f["format"] for f in caps["formats"]] and caps["queuedFormats"] == ["pdf"] and caps["timeoutSeconds"] == 45
        own = s.worker.plugin.capabilities()["reports"]
        assert "pdf" in [f["format"] for f in own["formats"]] and own["queuedFormats"] == []
        s.api.clock.now = s.api.clock.now + timedelta(minutes=4)
        await s.api.service.live_worker_formats()
        assert s.api.plugin.capabilities()["reports"]["queuedFormats"] == []

    async def test_the_terminal_waits_for_the_worker_and_prints_the_link_a_failure_and_a_timeout_say_so(self, make, monkeypatch):
        s = await make(worker_poll_ms=20)
        code, plain = await terminal(s.api.plugin, "reports export sales --format pdf")
        assert code == 0, plain
        assert "Exported sales-" in plain and "/api/qd/reports/files/" in plain
        run_id = (await s.api.api("get", "/sales/runs")).json()["items"][0]["id"]
        code, plain = await terminal(s.api.plugin, f"reports run-status {run_id}")
        assert code == 0 and "done" in plain
        s.worker.fail = "db down"
        code, plain = await terminal(s.api.plugin, "reports export sales --format pdf")
        assert code == 1 and "db down" in plain

        s2 = await make()
        monkeypatch.setattr(type(s2.api.service), "handoff_wait_ms", property(lambda _s: 50))
        code, plain = await terminal(s2.api.plugin, "reports export sales --format pdf")
        assert code == 1 and "reports run-status" in plain
        sched = (await s2.api.api("post", "/sales/schedules", schedule_body(formats=["csv"]))).json()
        code, plain = await terminal(s2.api.plugin, f"reports schedules run {sched['id']}")
        assert code == 0 and "Queued: runs in the worker (run " in plain

    async def test_mcp_export_answers_queued_with_the_run_id_and_run_status_follows_it(self, make):
        s = await make()
        provider = s.api.plugin.mcp_providers[0]
        ctx = McpCallContext()

        async def call(name: str, args: dict) -> Any:
            return await next(t for t in provider.get_tools(ctx) if t.name == name).call(args, ctx)

        queued = await call("reports_export", {"id": "sales", "format": "pdf"})
        assert not queued.is_error and queued.structured == {"status": "queued", "runId": queued.structured["runId"]}
        run_id = queued.structured["runId"]
        assert (await call("reports_run_status", {"runId": run_id})).structured["status"] == "queued"
        await s.worker.service.process_work()
        done = (await call("reports_run_status", {"runId": run_id})).structured
        assert done["status"] == "done" and done["file"]["format"] == "pdf"
        assert (await call("reports_run_status", {"runId": "nope"})).is_error


@pytest.fixture(params=["memory", "sqlite"])
async def store(request):
    st = make_store(request.param)
    await st.ready()
    return st


class TestWorkQueueInTheStore:
    async def test_claims_a_queued_run_once_lists_work_oldest_first_replaces_a_run_and_keeps_the_workers(self, store):
        base = {"reportId": "sales", "reportVersion": 1, "trigger": "export", "user": None, "params": {}, "timeZone": "UTC", "duration": 0, "data": None, "files": [],
                "summary": {"reportTitle": "Sales", "datasets": {}, "stats": {}, "charts": {}, "texts": {}, "work": {"kind": "export", "format": "pdf", "params": {}, "timeZone": "UTC", "queuedAt": "2026-12-19T10:00:00.000Z"}}}
        await store.save_run({**base, "id": "r2", "status": "queued", "startedAt": "2026-12-19T10:02:00.000Z"})
        await store.save_run({**base, "id": "r1", "status": "queued", "startedAt": "2026-12-19T10:01:00.000Z"})
        await store.save_run({**base, "id": "r0", "status": "completed", "startedAt": "2026-12-19T10:00:00.000Z"})
        assert [r["id"] for r in await store.list_work(["queued", "running"], 10)] == ["r1", "r2"]
        assert [r["id"] for r in await store.list_work(["queued"], 1)] == ["r1"]
        claims = await asyncio.gather(store.claim_run("r1", "a"), store.claim_run("r1", "b"), store.claim_run("r1", "c"))
        assert sum(claims) == 1
        assert not await store.claim_run("r0", "a") and not await store.claim_run("missing", "a")
        assert (await store.get_run("r1"))["status"] == "running"
        assert [r["id"] for r in await store.list_work(["queued"], 10)] == ["r2"]
        await store.replace_run({**(await store.get_run("r1")), "status": "completed", "data": {"daily": [[1]]}, "files": [{"format": "pdf", "name": "a.pdf", "size": 3, "createdAt": "x"}]})
        got = await store.get_run("r1")
        assert (got["status"], got["data"], got["files"][0]["name"], got["summary"]["work"]["format"]) == ("completed", {"daily": [[1]]}, "a.pdf", "pdf")
        await store.replace_run({**base, "id": "ghost", "status": "completed", "startedAt": "x"})
        assert await store.get_run("ghost") is None

        await store.save_worker({"id": "w1", "formats": ["pdf", "png"], "at": "2026-12-19T10:00:00.000Z"})
        await store.save_worker({"id": "w1", "formats": ["pdf"], "at": "2026-12-19T10:01:00.000Z"})
        await store.save_worker({"id": "w2", "formats": ["xlsx"], "at": "2026-12-19T10:02:00.000Z"})
        assert sorted(await store.list_workers(), key=lambda w: w["id"]) == [{"id": "w1", "formats": ["pdf"], "at": "2026-12-19T10:01:00.000Z"}, {"id": "w2", "formats": ["xlsx"], "at": "2026-12-19T10:02:00.000Z"}]
        await store.delete_worker("w1")
        assert [w["id"] for w in await store.list_workers()] == ["w2"]
