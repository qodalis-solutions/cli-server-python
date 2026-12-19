"""The reports the jobs plugin ships ("Runs by outcome per day", "Failed runs by job"), added to the reports plugin when it is
installed. No import of the reports package: ``reports`` is its ``ICliReports`` service (``add``, ``add_data_source``)."""

from __future__ import annotations

import datetime
from typing import Any, Callable

from qodalis_cli_server_abstractions.jobs import JobExecutionQuery

MAX_RUNS = 100_000
PAGE = 1000


def parse_range(value: Any) -> tuple[datetime.datetime, datetime.datetime] | None:
    """``{ from, to }`` (ISO instants) of a dateRange parameter as aware datetimes."""
    if not isinstance(value, dict) or not value.get("from") or not value.get("to"):
        return None
    def one(text: str) -> datetime.datetime:
        d = datetime.datetime.fromisoformat(str(text).replace("Z", "+00:00"))
        return d if d.tzinfo else d.replace(tzinfo=datetime.timezone.utc)
    return one(value["from"]), one(value["to"])


async def _executions_in(scheduler: Any, rng: Any, statuses: list[str] | None = None) -> list[Any]:
    out: list[Any] = []
    parsed = parse_range(rng)
    for offset in range(0, MAX_RUNS, PAGE):
        items, total = await scheduler.query_executions(JobExecutionQuery(
            since=parsed[0] if parsed else None, until=parsed[1] if parsed else None, statuses=statuses, limit=PAGE, offset=offset,
        ))
        out.extend(items)
        if len(items) < PAGE or offset + PAGE >= total:
            break
    return out


def _day(d: datetime.datetime) -> str:
    return (d if d.tzinfo else d.replace(tzinfo=datetime.timezone.utc)).astimezone(datetime.timezone.utc).strftime("%Y-%m-%d")


def _instant(d: datetime.datetime) -> str:
    d = (d if d.tzinfo else d.replace(tzinfo=datetime.timezone.utc)).astimezone(datetime.timezone.utc)
    return d.strftime("%Y-%m-%dT%H:%M:%S.") + f"{d.microsecond // 1000:03d}Z"


def register_jobs_reports(reports: Any, scheduler: Any) -> None:
    """Adds the jobs reports and their data sources. ``scheduler`` is the jobs plugin's scheduler (or a function returning it)."""
    get: Callable[[], Any] = scheduler if callable(scheduler) and not hasattr(scheduler, "query_executions") else (lambda: scheduler)

    async def runs_by_outcome(params: dict[str, Any], _context: Any) -> dict[str, Any]:
        counts: dict[tuple[str, str], int] = {}
        for e in await _executions_in(get(), params.get("range")):
            key = (_day(e.started_at), e.status)
            counts[key] = counts.get(key, 0) + 1
        return {"columns": ["day", "outcome", "runs"], "rows": [[d, o, n] for (d, o), n in sorted(counts.items())]}

    async def failed_by_job(params: dict[str, Any], _context: Any) -> dict[str, Any]:
        by_job: dict[str, dict[str, Any]] = {}
        for e in await _executions_in(get(), params.get("range"), ["failed", "timed_out"]):
            j = by_job.setdefault(e.job_id, {"name": e.job_name, "failures": 0, "last": ""})
            j["failures"] += 1
            started = _instant(e.started_at)
            if started > j["last"]:
                j["last"] = started
        rows = sorted(([i, j["name"], j["failures"], j["last"]] for i, j in by_job.items()), key=lambda r: (-r[2], r[0]))
        return {"columns": ["jobId", "job", "failures", "lastFailure"], "rows": rows}

    reports.add_data_source("jobs.runs-by-outcome", runs_by_outcome, {"title": "Jobs: runs by outcome"})
    reports.add_data_source("jobs.failed-by-job", failed_by_job, {"title": "Jobs: failed runs by job"})
    rng = {"key": "range", "label": "Range", "type": "dateRange", "default": "last-30-days"}
    reports.add({
        "id": "jobs.runs-by-outcome", "title": "Runs by outcome per day", "description": "How many job runs ended each way, per day",
        "category": "Jobs", "icon": "⏱️", "requiredPermission": "jobs:read", "parameters": [rng],
        "datasets": [{"id": "runs", "source": {"provider": "code", "source": "jobs.runs-by-outcome"}, "columns": [
            {"key": "day", "type": "date", "label": "Day"}, {"key": "outcome", "type": "string", "label": "Outcome", "format": "badge"},
            {"key": "runs", "type": "integer", "label": "Runs"}]}],
        "blocks": [
            {"id": "total", "type": "stat", "dataset": "runs", "value": "runs", "aggregate": "sum", "label": "Runs", "width": 4},
            {"id": "by-day", "type": "chart", "dataset": "runs", "title": "Runs per day", "width": 12,
             "chart": {"kind": "bar", "x": "day", "bucket": "day", "stacked": True, "splitBy": "outcome", "series": [{"column": "runs", "aggregate": "sum", "label": "Runs"}]}},
            {"id": "table", "type": "table", "dataset": "runs", "sort": {"column": "day", "desc": True}},
        ],
    })
    reports.add({
        "id": "jobs.failed-by-job", "title": "Failed runs by job", "description": "The jobs whose runs failed or timed out",
        "category": "Jobs", "icon": "⏱️", "requiredPermission": "jobs:read", "parameters": [rng],
        "datasets": [{"id": "failures", "source": {"provider": "code", "source": "jobs.failed-by-job"}, "columns": [
            {"key": "jobId", "type": "string", "label": "Job id"}, {"key": "job", "type": "string", "label": "Job"},
            {"key": "failures", "type": "integer", "label": "Failed runs"}, {"key": "lastFailure", "type": "datetime", "label": "Last failure"}]}],
        "blocks": [
            {"id": "total", "type": "stat", "dataset": "failures", "value": "failures", "aggregate": "sum", "label": "Failed runs", "width": 4},
            {"id": "by-job", "type": "chart", "dataset": "failures", "title": "Failures per job",
             "chart": {"kind": "bar", "x": "job", "horizontal": True, "limit": 10, "series": [{"column": "failures", "aggregate": "sum", "label": "Failed runs"}]}},
            {"id": "table", "type": "table", "dataset": "failures", "columns": ["job", "failures", "lastFailure"]},
        ],
    })
