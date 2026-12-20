"""Helpers of the reports schedule and entry tests: a fake job scheduler, a sales report on the code provider, and a harness that
builds the reports plugin on a small FastAPI app with a controllable clock and a recording audit."""

from __future__ import annotations

import asyncio
import contextvars
import tempfile
from dataclasses import dataclass, field
from datetime import datetime, timezone
from types import SimpleNamespace
from typing import Any, Callable, Optional

from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from qodalis_cli_reports import CliReportsBuilder, ReportsSettings

ADMIN = "/api/v1/qcli/reports"
FILES = "/api/qcli/reports/files"

NOW = datetime(2026, 12, 19, 10, 30, tzinfo=timezone.utc)

ROWS = [["2026-12-14T10:00:00Z", 10], ["2026-12-15T10:00:00Z", 5]]


@dataclass
class FakeJob:
    id: str
    options: Any
    job: Any
    paused: bool = False


class FakeScheduler:
    """A job scheduler of the test (the surface of ``CliJobScheduler`` the reports plugin uses): registered jobs are kept and run by hand."""

    def __init__(self) -> None:
        self.jobs: dict[str, FakeJob] = {}
        self.updates: list[tuple[str, dict[str, Any]]] = []
        #: The runs ``trigger`` started, to wait for.
        self.triggered: list[Any] = []
        self.trigger_error: Optional[Exception] = None

    def register(self, job: Any, options: Any) -> str:
        if options.id in self.jobs:
            raise ValueError(f"job {options.id} exists")
        self.jobs[options.id] = FakeJob(options.id, options, job, options.enabled is False)
        return options.id

    async def unregister(self, job_id: str) -> bool:
        return self.jobs.pop(job_id, None) is not None

    async def update_options(self, job_id: str, **changes: Any) -> None:
        self.updates.append((job_id, dict(changes)))
        for key, value in changes.items():
            setattr(self.jobs[job_id].options, key, value)

    async def pause(self, job_id: str) -> None:
        self.jobs[job_id].paused = True

    async def resume(self, job_id: str) -> None:
        self.jobs[job_id].paused = False

    async def trigger(self, job_id: str) -> str:
        """Starts the job in a task (as the scheduler does); ``trigger_error`` makes it fail, an unknown job is a ``KeyError``."""
        if self.trigger_error is not None:
            raise self.trigger_error
        if job_id not in self.jobs:
            raise KeyError(job_id)

        async def go() -> None:
            try:
                await self.run(job_id)
            except Exception:  # noqa: BLE001 - the run records its own failure
                pass

        self.triggered.append(asyncio.ensure_future(go()))
        return "started"

    async def run(self, job_id: str) -> dict[str, Any]:
        """Runs the job as the scheduler does and answers the properties it set; an exception of the job is raised."""
        properties: dict[str, Any] = {}
        context = SimpleNamespace(properties=properties, logger=SimpleNamespace(info=lambda *_a, **_k: None))
        # In a task of its own context, as the scheduler runs it: the origin a request of the test set must not leak into the job
        coro = self.jobs[job_id].job.execute_async(context, asyncio.Event())
        try:
            task = asyncio.get_running_loop().create_task(coro, context=contextvars.Context())
        except TypeError:  # Python 3.10: no context argument
            task = asyncio.ensure_future(coro)
        await task
        return properties


def sales_report(**over: Any) -> dict[str, Any]:
    """The sales report: one dataset from the code source ``sales.daily``, a stat, a chart and a table."""
    d: dict[str, Any] = {
        "id": "sales",
        "title": "Sales",
        "category": "Finance",
        "parameters": [{"key": "range", "label": "Range", "type": "dateRange", "default": "last-30-days"}],
        "datasets": [{
            "id": "daily", "source": {"provider": "code", "source": "sales.daily"},
            "columns": [{"key": "day", "type": "datetime", "label": "Day"}, {"key": "amount", "type": "number", "label": "Amount"}],
        }],
        "blocks": [
            {"id": "total", "type": "stat", "dataset": "daily", "value": "amount", "aggregate": "sum", "title": "Total"},
            {"id": "trend", "type": "chart", "dataset": "daily", "title": "Trend", "chart": {"kind": "bar", "x": "day", "bucket": "day", "series": [{"column": "amount"}]}},
            {"id": "rows", "type": "table", "dataset": "daily"},
        ],
    }
    d.update(over)
    return d


def schedule_body(**over: Any) -> dict[str, Any]:
    body: dict[str, Any] = {"name": "Weekly", "cron": "0 9 * * 1", "timeZone": "Europe/Chisinau", "params": {"range": "last-7-days"},
                            "formats": ["csv", "html"], "delivery": None}
    body.update(over)
    return body


class Clock:
    def __init__(self, now: datetime = NOW) -> None:
        self.now = now

    def __call__(self) -> datetime:
        return self.now


@dataclass
class Harness:
    app: FastAPI
    client: AsyncClient
    plugin: Any
    clock: Clock
    audit: list[dict[str, Any]]
    dir: str
    scheduler: Optional[FakeScheduler]
    calls: list[Any] = field(default_factory=list)
    #: Set to make the ``sales.daily`` handler fail (an exception).
    fail: Optional[str] = None

    @property
    def service(self) -> Any:
        return self.plugin.service

    async def api(self, method: str, path: str, body: Any = None) -> Any:
        return await self.client.request(method.upper(), f"{ADMIN}{path}", **({"json": body} if body is not None else {}))

    async def dispose(self) -> None:
        self.plugin.dispose()
        await self.client.aclose()


def make_app(plugin: Any) -> FastAPI:
    app = FastAPI()
    app.include_router(plugin.router, prefix=plugin.prefix)
    for prefix, router in plugin.extra_routers:
        app.include_router(router, prefix=prefix)
    return app


async def start(
    *, scheduler: bool = True, messaging: Any = None, configure: Optional[Callable[[CliReportsBuilder, "Harness"], None]] = None,
    retention_days: int = 30, definition: Optional[dict[str, Any]] = None, create_report: bool = True,
) -> Harness:
    """The plugin on a FastAPI app (no sign-in: every caller may do everything) with the sales report created."""
    directory = tempfile.mkdtemp(prefix="qcli-reports-")
    clock = Clock()
    audit: list[dict[str, Any]] = []

    async def record(entry: dict[str, Any]) -> None:
        audit.append(entry)

    sched = FakeScheduler() if scheduler else None
    h = Harness(app=None, client=None, plugin=None, clock=clock, audit=audit, dir=directory, scheduler=sched)  # type: ignore[arg-type]

    def daily(params: Any, context: Any) -> Any:
        h.calls.append(params)
        if h.fail:
            raise RuntimeError(h.fail)
        return {"columns": ["day", "amount"], "rows": [list(r) for r in ROWS]}

    builder = (
        CliReportsBuilder().set_clock(clock).set_audit(record).files_dir(f"{directory}/files").link_secret("test-secret").set_console_dir(False)
        .use_settings(lambda: ReportsSettings(max_rows=50_000, timeout_seconds=60, run_retention_days=retention_days))
        .add_data_source("sales.daily", daily)
    )
    if sched is not None:
        builder.use_jobs(sched)
    if messaging is not None:
        builder.use_messaging(messaging)
    if configure is not None:
        configure(builder, h)
    plugin = builder.build()
    await plugin.start()
    h.plugin, h.app = plugin, make_app(plugin)
    h.client = AsyncClient(transport=ASGITransport(app=h.app), base_url="http://test")
    if create_report:
        res = await h.api("post", "/", definition or sales_report())
        assert res.status_code == 201, res.text
    return h
