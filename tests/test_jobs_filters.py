"""Server-side job filters: ``search``, ``status``, ``tag``, ``group`` on ``/jobs/stats`` and ``/jobs/executions``,
announced as ``jobs.filters`` in ``/capabilities``."""

from __future__ import annotations

import asyncio

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from httpx import ASGITransport, AsyncClient

from qodalis_cli import CliServerOptions, create_cli_server
from qodalis_cli_jobs import CliJobsBuilder, JOB_FILTERS, job_matches_state
from qodalis_cli_server_abstractions.jobs import CliJobOptions, ICliJob


class Quick(ICliJob):
    def __init__(self, fail: bool = False) -> None:
        self.fail = fail

    async def execute_async(self, context, cancellation_event: asyncio.Event) -> None:
        if self.fail:
            raise RuntimeError("boom")


async def _client(jobs):
    plugin = CliJobsBuilder()
    for job, options in jobs:
        plugin.add_job(job, options)
    built = plugin.build()
    app = FastAPI()
    app.include_router(built.router, prefix=built.prefix)
    await built.scheduler.start()
    return built, AsyncClient(transport=ASGITransport(app=app), base_url="http://test")


async def test_search_matches_id_name_description_and_group_ignoring_case():
    built, client = await _client([
        (Quick(), CliJobOptions(name="Alpha sync", description="pulls RATES", group="finance", tags=["a"])),
        (Quick(), CliJobOptions(name="beta", group="Ops")),
    ])
    async with client as c:
        for job_id in list(built.scheduler.registrations):
            await built.scheduler.trigger(job_id)
        await asyncio.sleep(0.2)
        by_name = (await c.get("/api/v1/qcli/jobs/executions", params={"search": "ALPHA"})).json()
        by_desc = (await c.get("/api/v1/qcli/jobs/executions", params={"search": "rates"})).json()
        by_group = (await c.get("/api/v1/qcli/jobs/executions", params={"search": "ops"})).json()
        none = (await c.get("/api/v1/qcli/jobs/executions", params={"search": "zzz"})).json()
    assert by_name["total"] == 1 and by_name["items"][0]["jobName"] == "Alpha sync"
    assert by_desc["total"] == 1
    assert by_group["total"] == 1 and by_group["items"][0]["jobName"] == "beta"
    assert none == {"items": [], "total": 0, "limit": 20, "offset": 0}
    await built.scheduler.stop()


async def test_filters_combine_with_and_and_with_job():
    built, client = await _client([
        (Quick(), CliJobOptions(name="one", group="g", tags=["x", "y"])),
        (Quick(), CliJobOptions(name="two", group="g", tags=["x"])),
        (Quick(), CliJobOptions(name="three", group="h", tags=["x", "y"])),
    ])
    async with client as c:
        for job_id in list(built.scheduler.registrations):
            await built.scheduler.trigger(job_id)
        await asyncio.sleep(0.2)
        both = (await c.get("/api/v1/qcli/jobs/executions", params=[("tag", "x"), ("tag", "y"), ("group", "g")])).json()
        assert [i["jobName"] for i in both["items"]] == ["one"]
        ids = list(built.scheduler.registrations)
        scoped = (await c.get("/api/v1/qcli/jobs/executions", params={"job": ids[0], "search": "tw"})).json()
        assert scoped["total"] == 0
    await built.scheduler.stop()


async def test_status_failing_and_job_state_on_stats_and_executions():
    built, client = await _client([
        (Quick(fail=True), CliJobOptions(name="bad")),
        (Quick(), CliJobOptions(name="good")),
    ])
    async with client as c:
        for job_id in list(built.scheduler.registrations):
            await built.scheduler.trigger(job_id)
        await asyncio.sleep(0.3)
        failing = (await c.get("/api/v1/qcli/jobs/executions", params={"status": "failing"})).json()
        assert {i["jobName"] for i in failing["items"]} == {"bad"}
        # A run status keeps filtering runs, as before
        failed_runs = (await c.get("/api/v1/qcli/jobs/executions", params={"status": "failed"})).json()
        assert {i["jobName"] for i in failed_runs["items"]} == {"bad"}
        stats = (await c.get("/api/v1/qcli/jobs/stats", params={"status": "failing"})).json()
        assert [j["jobName"] for j in stats["jobs"]] == ["bad"]
        await c.post(f"/api/v1/qcli/jobs/{list(built.scheduler.registrations)[1]}/pause")
        paused = (await c.get("/api/v1/qcli/jobs/stats", params={"status": "paused"})).json()
        assert [j["jobName"] for j in paused["jobs"]] == ["good"]
        all_ = (await c.get("/api/v1/qcli/jobs/executions", params={"status": "all"})).json()
        assert all_["total"] == 2
    await built.scheduler.stop()


async def test_500_jobs_a_one_letter_search_needs_no_id_list():
    built, client = await _client([(Quick(), CliJobOptions(name=f"job-{i:03d}", group="bulk" if i % 2 else "x")) for i in range(500)])
    assert len(built.scheduler.registrations) >= 500
    async with client as c:
        for job_id in list(built.scheduler.registrations)[:10]:
            await built.scheduler.trigger(job_id)
        await asyncio.sleep(0.3)
        stats = await c.get("/api/v1/qcli/jobs/stats", params={"search": "j"})
        assert stats.status_code == 200
        assert stats.json()["totals"]["total"] == 10
        runs = (await c.get("/api/v1/qcli/jobs/executions", params={"search": "b", "limit": 100})).json()
        assert runs["total"] >= 1
    await built.scheduler.stop()


def test_capabilities_announce_filters_when_jobs_plugin_is_mounted():
    result = create_cli_server(CliServerOptions())
    with TestClient(result.app) as client:
        assert "jobs" not in client.get("/api/qcli/capabilities").json()
    result.mount_plugin(CliJobsBuilder().build())
    with TestClient(result.app) as client:
        for path in ("/api/qcli/capabilities", "/api/v1/qcli/capabilities"):
            assert client.get(path).json()["jobs"] == {"filters": ["search", "status", "tag", "group", "runStatus", "jobState"]}
    assert JOB_FILTERS == ["search", "status", "tag", "group", "runStatus", "jobState"]


def test_job_matches_state_unit():
    class Reg:
        status = "paused"
        current_execution_id = None
        last_run_status = "timed_out"

    assert job_matches_state(Reg, "paused") and job_matches_state(Reg, "failing")
    assert not job_matches_state(Reg, "active") and not job_matches_state(Reg, "running")


async def test_search_matches_tags_and_group_is_case_insensitive():
    built, client = await _client([
        (Quick(), CliJobOptions(name="alpha", group="Finance", tags=["Country:RO"])),
        (Quick(), CliJobOptions(name="beta", group="ops", tags=["x"])),
    ])
    async with client as c:
        for job_id in list(built.scheduler.registrations):
            await built.scheduler.trigger(job_id)
        await asyncio.sleep(0.2)
        by_tag = (await c.get("/api/v1/qcli/jobs/executions", params={"search": "country:ro"})).json()
        assert [i["jobName"] for i in by_tag["items"]] == ["alpha"]
        by_group = (await c.get("/api/v1/qcli/jobs/executions", params={"group": "FINANCE"})).json()
        assert [i["jobName"] for i in by_group["items"]] == ["alpha"]
    await built.scheduler.stop()


async def test_status_contract_on_stats_and_executions():
    built, client = await _client([(Quick(fail=True), CliJobOptions(name="bad")), (Quick(), CliJobOptions(name="good"))])
    async with client as c:
        for job_id in list(built.scheduler.registrations):
            await built.scheduler.trigger(job_id)
        await asyncio.sleep(0.3)
        # /stats: a job state, anything else is 400 INVALID_QUERY
        for state in ("all", "active", "running", "paused", "stopped", "failing", "FAILING"):
            assert (await c.get("/api/v1/qcli/jobs/stats", params={"status": state})).status_code == 200, state
        bad = await c.get("/api/v1/qcli/jobs/stats", params={"status": "completed"})
        assert bad.status_code == 400 and bad.json() == {
            "error": "status must be one of: all, active, running, paused, stopped, failing", "code": "INVALID_QUERY"}
        # /executions: all, active, paused, stopped, failing pick jobs; running and every other value is a run status
        assert (await c.get("/api/v1/qcli/jobs/executions", params={"status": "all"})).json()["total"] == 2
        assert (await c.get("/api/v1/qcli/jobs/executions", params={"status": "active"})).json()["total"] == 2
        assert {i["jobName"] for i in (await c.get("/api/v1/qcli/jobs/executions", params={"status": "failing"})).json()["items"]} == {"bad"}
        assert (await c.get("/api/v1/qcli/jobs/executions", params={"status": "running"})).json()["total"] == 0  # no run is running
        assert {i["jobName"] for i in (await c.get("/api/v1/qcli/jobs/executions", params={"status": "failed"})).json()["items"]} == {"bad"}
        assert (await c.get("/api/v1/qcli/jobs/executions", params={"status": "completed"})).json()["total"] == 1
    await built.scheduler.stop()


class _CapabilitiesPlugin:
    """A plugin that adds a block to ``/capabilities`` (read per request)."""

    prefix = "/api/qcli/capdemo"
    router = None

    def __init__(self) -> None:
        self.formats = ["csv"]

    def capabilities(self):
        return {"reports": {"formats": list(self.formats)}}


def test_a_mounted_plugin_adds_fields_to_capabilities_read_per_request():
    result = create_cli_server(CliServerOptions())
    plugin = _CapabilitiesPlugin()
    with TestClient(result.app) as client:
        assert "reports" not in client.get("/api/qcli/capabilities").json()
        result.mount_plugin(plugin)
        for path in ("/api/qcli/capabilities", "/api/v1/qcli/capabilities"):
            body = client.get(path).json()
            assert body["reports"] == {"formats": ["csv"]}
            assert "os" in body or "shell" in body  # the core's own fields stay
        plugin.formats.append("xlsx")
        assert client.get("/api/v1/qcli/capabilities").json()["reports"] == {"formats": ["csv", "xlsx"]}
