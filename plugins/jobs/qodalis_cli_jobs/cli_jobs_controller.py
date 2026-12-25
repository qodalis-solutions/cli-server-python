"""FastAPI router for the background jobs API."""

from __future__ import annotations

import dataclasses
import datetime
from typing import Any

from fastapi import APIRouter, Query, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from qodalis_cli_server_abstractions.jobs import (
    ICliJobStorageProvider,
    JobExecution,
    JobExecutionQuery,
    JobHistoryLimits,
    JobHistoryRetention,
)

from qodalis_cli_server_abstractions.jobs.job_execution_query import as_utc

from ._paging import parse_page, slice_page

#: Whether the installed abstractions package's ``JobExecutionQuery`` has ``until`` and ``statuses`` (an older one has not).
_QUERY_EXT = {"until", "statuses"} <= {f.name for f in dataclasses.fields(JobExecutionQuery)}

from .cli_job_scheduler import (
    CliJobScheduler,
    ExecutionNotFoundError,
    InvalidInputError,
    InvalidOperationError,
    InvalidTimeZoneError,
    InvalidValueError,
    NotSupportedError,
    EXECUTION_JOB_STATES,
    JOB_STATES,
    job_has_tags,
    job_matches_search,
    job_matches_state,
    RUN_STATUSES,
)
from .interval_parser import parse_interval
from .job_stats import (
    StatsRequestError,
    collect_runs,
    compute_stats,
    parse_buckets,
    resolve_range,
)


class UpdateJobRequest(BaseModel):
    """Request body for updating job options (patch semantics)."""

    description: str | None = None
    group: str | None = None
    #: Replaces the job's tags; ``null`` clears them, leaving it out keeps
    #: them.  Validated by the scheduler (400 ``INVALID_VALUE``).
    tags: Any = None
    schedule: str | None = None
    #: The IANA time zone of the cron ``schedule`` (``null`` goes back to UTC, leaving it out keeps it).
    time_zone: Any = Field(None, alias="timeZone")
    interval: str | None = None
    max_retries: int | None = Field(None, alias="maxRetries")
    retry_delay: str | None = Field(None, alias="retryDelay")
    retry_strategy: str | None = Field(None, alias="retryStrategy")
    timeout: str | None = None
    overlap_policy: str | None = Field(None, alias="overlapPolicy")
    #: Validated by the scheduler (an integer >= 1, else 400 like the other
    #: invalid values), so it is not coerced here.
    max_concurrent_runs: Any = Field(None, alias="maxConcurrentRuns")

    model_config = {"populate_by_name": True}


def _serialize_dt(dt: datetime.datetime | None) -> str | None:
    """Serialize a datetime to ISO 8601 with a trailing ``Z`` suffix."""
    if dt is None:
        return None
    return dt.isoformat().replace("+00:00", "Z") if dt.tzinfo else dt.isoformat() + "Z"


def _job_dto(reg: Any, retention: JobHistoryRetention | None = None) -> dict[str, Any]:
    """Convert a job registration to a JSON-serialisable DTO; ``retention``
    is the scheduler's global history retention."""
    limits = JobHistoryLimits.resolve(retention, reg.options.history)
    running_ids = reg.running_execution_ids
    return {
        "id": reg.id,
        "name": reg.options.name,
        "description": reg.options.description,
        "group": reg.options.group,
        "tags": list(reg.options.tags or []),
        "status": reg.status,
        "schedule": reg.options.schedule,
        "timeZone": reg.options.time_zone if reg.options.schedule else None,
        "interval": reg.options.interval,
        "enabled": reg.status != "stopped",
        "maxRetries": reg.options.max_retries,
        "retryDelay": reg.options.retry_delay,
        "retryStrategy": reg.options.retry_strategy,
        "timeout": reg.options.timeout,
        "overlapPolicy": reg.options.overlap_policy,
        "maxConcurrentRuns": reg.options.max_concurrent_runs,
        "currentExecutionId": reg.current_execution_id,
        "runningExecutionIds": running_ids,
        "activeRuns": max(int(getattr(reg, "active_runs", 0) or 0), len(running_ids)),
        "queued": reg.queued,
        "nextRunAt": _serialize_dt(reg.next_run_at),
        "lastRunAt": _serialize_dt(reg.last_run_at),
        "lastRunStatus": reg.last_run_status,
        "lastRunDuration": reg.last_run_duration,
        "historyRetention": limits.to_dict() if limits is not None else None,
        **({"params": list(reg.job.params)} if getattr(getattr(reg, "job", None), "params", None) else {}),
        "origin": "code",
        **getattr(reg, "extra", {}),
    }


def _execution_item(e: JobExecution) -> dict[str, Any]:
    """An execution as listed by the history and the cross-job listing."""
    return {
        "id": e.id,
        "jobId": e.job_id,
        "jobName": e.job_name,
        "status": e.status,
        "startedAt": _serialize_dt(e.started_at),
        "completedAt": _serialize_dt(e.completed_at),
        "duration": e.duration,
        "error": e.error,
        "retryAttempt": e.retry_attempt,
        "logCount": e.log_entry_count,
        "properties": e.properties,
    }


def _query_tags(tag: list[str] | None) -> list[str]:
    """The ``tag`` query parameter (repeated or comma-separated) as trimmed tags."""
    return [t.strip() for value in (tag or []) for t in value.split(",") if t.strip()]


def create_cli_jobs_router(
    scheduler: CliJobScheduler,
    storage: ICliJobStorageProvider,
    definitions: APIRouter | None = None,
) -> APIRouter:
    """Create a FastAPI router with CRUD and control endpoints for jobs.  ``definitions`` (the API of jobs defined at runtime) is mounted at
    ``/definitions``, ahead of the routes that take a job id."""
    router = APIRouter()
    if definitions is not None:
        router.include_router(definitions, prefix="/definitions")

    def _resolve_job_ids(
        job: list[str] | None, group: str | None, tag: list[str] | None = None,
        search: str | None = None, state: str | None = None,
    ) -> list[str] | None:
        """The jobs named in ``job`` (repeated or comma-separated) that match every filter given: ``group``
        (case-insensitive), every ``tag`` (repeated or comma-separated, case-insensitive), ``search`` (a
        case-insensitive substring of the id, name, description or group) and ``state`` (a job state, see
        :func:`job_matches_state`); ``None`` for every job (no filter), ``[]`` for none."""
        job_ids: list[str] | None = None
        if job is not None:
            job_ids = [j.strip() for value in job for j in value.split(",") if j.strip()]
        tags = _query_tags(tag)
        needle = (search or "").strip().lower()
        has_group = group is not None and bool(group.strip())
        has_state = bool(state) and state.strip().lower() not in ("", "all")
        if has_group or tags or needle or has_state:
            matching = [
                reg.id for reg in scheduler.registrations.values()
                if (not has_group or (reg.options.group or "").lower() == group.strip().lower())
                and job_has_tags(reg.options.tags, tags)
                and (not needle or job_matches_search(reg, needle))
                and (not has_state or job_matches_state(reg, state.strip().lower()))
            ]
            job_ids = [j for j in job_ids if j in matching] if job_ids else matching
        return job_ids if job_ids or group is not None or tags or needle or has_state else None

    @router.get("")
    async def list_jobs(
        request: Request,
        tag: list[str] | None = Query(None),
        q: str | None = Query(None),
        search: str | None = Query(None),
        status: str | None = Query(None),
        group: str | None = Query(None),
    ) -> Any:
        """The jobs; with ``tag`` (repeated or comma-separated) only those
        that have every tag, ignoring case.  With ``page``/``size`` the jobs are filtered by ``q`` (as the job
        filters' ``search``), ``status`` (a job state) and ``group``, ordered by name and answered as
        ``{items, total}``."""
        paging = parse_page(request.query_params)
        tags = _query_tags(tag)
        regs = [reg for reg in scheduler.registrations.values() if job_has_tags(reg.options.tags, tags)]
        if paging is None:
            return [_job_dto(reg, scheduler.history_retention) for reg in regs]
        if status and status.strip().lower() not in JOB_STATES:
            return JSONResponse(status_code=400, content={
                "error": "status must be one of: all, active, running, paused, stopped, failing", "field": "status", "code": "INVALID_QUERY"})
        needle = ((q if q is not None and q.strip() else search) or "").strip().lower()
        state = (status or "").strip().lower()
        wanted_group = (group or "").strip().lower()
        regs = [
            reg for reg in regs
            if (not needle or job_matches_search(reg, needle))
            and (not state or job_matches_state(reg, state))
            and (not wanted_group or (reg.options.group or "").lower() == wanted_group)
        ]
        regs.sort(key=lambda reg: ((reg.options.name or "").lower(), reg.id))
        page = slice_page(regs, *paging)
        page["items"] = [_job_dto(reg, scheduler.history_retention) for reg in page["items"]]
        return page

    @router.get("/facets")
    async def job_facets(
        tag: list[str] | None = Query(None), q: str | None = Query(None), status: str | None = Query(None),
        group: str | None = Query(None),
    ) -> Any:
        """Counts for the jobs page's filters, over the jobs the list would show: ``total``, ``byStatus`` (every job state),
        ``tags`` and ``groups``.  Each count honours every filter except the one it counts (the status counts ignore
        ``status``, the tag counts ignore ``tag``, the group counts ignore ``group``)."""
        tags = _query_tags(tag)
        if status and status.strip().lower() not in JOB_STATES:
            return JSONResponse(status_code=400, content={
                "error": "status must be one of: all, active, running, paused, stopped, failing", "field": "status", "code": "INVALID_QUERY"})
        needle = (q or "").strip().lower()
        state = (status or "").strip().lower()
        wanted_group = (group or "").strip().lower()
        regs = list(scheduler.registrations.values())

        def keep(reg: Any, *, skip_status: bool = False, skip_tag: bool = False, skip_group: bool = False) -> bool:
            return (
                (not needle or job_matches_search(reg, needle))
                and (skip_status or not state or job_matches_state(reg, state))
                and (skip_tag or job_has_tags(reg.options.tags, tags))
                and (skip_group or not wanted_group or (reg.options.group or "").lower() == wanted_group)
            )

        by_status = {s: sum(1 for r in regs if keep(r, skip_status=True) and job_matches_state(r, s))
                     for s in ("active", "running", "paused", "stopped", "failing")}
        tag_counts: dict[str, int] = {}
        for r in regs:
            if keep(r, skip_tag=True):
                for t in dict.fromkeys(r.options.tags or []):
                    tag_counts[t] = tag_counts.get(t, 0) + 1
        group_counts: dict[str, int] = {}
        for r in regs:
            if keep(r, skip_group=True) and r.options.group:
                group_counts[r.options.group] = group_counts.get(r.options.group, 0) + 1
        return {
            "total": sum(1 for r in regs if keep(r)),
            "byStatus": by_status,
            "tags": [{"tag": t, "count": n} for t, n in sorted(tag_counts.items(), key=lambda kv: (kv[0].lower(), kv[0]))],
            "groups": [{"group": g, "count": n} for g, n in sorted(group_counts.items(), key=lambda kv: (kv[0].lower(), kv[0]))],
        }

    async def _paged_executions(
        base: dict[str, Any], status: str | None, until: Any, statuses: list[str] | None, skip: int, take: int,
    ) -> tuple[list[Any], int, dict[str, int]]:
        """One page of executions, its total and ``byStatus`` (counted with every filter but ``statuses`` and ``status``).  Paged in
        the store; with an older abstractions package (no ``until``/``statuses`` on the query) the filtering happens here."""
        if _QUERY_EXT:
            query = JobExecutionQuery(**base, status=status, until=until, statuses=statuses, limit=take, offset=skip)
            items, total = await scheduler.query_executions(query)
            by_status = await scheduler.count_executions_by_status(dataclasses.replace(query, statuses=None, status=None))
            return items, total, by_status
        rows: list[Any] = []
        offset = 0
        while True:
            part, count = await scheduler.query_executions(JobExecutionQuery(**base, limit=100, offset=offset))
            rows.extend(part)
            offset += len(part)
            if len(part) < 100 or offset >= count:
                break
        if until is not None:
            rows = [e for e in rows if as_utc(e.started_at) < as_utc(until)]
        by_status: dict[str, int] = {}
        for e in rows:
            by_status[e.status] = by_status.get(e.status, 0) + 1
        if status:
            rows = [e for e in rows if e.status.lower() == status.lower()]
        if statuses is not None:
            rows = [e for e in rows if e.status.lower() in statuses]
        return rows[skip:skip + take], len(rows), by_status

    @router.get("/executions")
    async def list_executions(
        request: Request,
        job: list[str] | None = Query(None),
        group: str | None = Query(None),
        tag: list[str] | None = Query(None),
        status: str | None = Query(None),
        search: str | None = Query(None),
        since: str | None = Query(None),
        until: str | None = Query(None),
        q: str | None = Query(None),
        runStatus: list[str] | None = Query(None),  # noqa: N803
        jobState: str | None = Query(None),  # noqa: N803
        limit: int = Query(20),
        offset: int = Query(0),
    ) -> Any:
        """Executions across jobs, newest first: every job, the jobs named in
        ``job`` (repeat it or separate ids with commas), or the jobs of a
        ``group`` and/or with every ``tag``; optionally only those started ``since`` a time (ISO 8601)."""
        # With ``jobState`` the job's state is explicit and ``status`` is only a run status.  Without it ``status`` keeps its
        # mixed meaning: a job state (``active``, ``paused``, ``stopped``, ``failing``) filters the jobs, anything else is a
        # run status (``running`` stays a run status).
        paging = parse_page(request.query_params)
        try:
            since_at, until_at = _time_param(since, "since"), _time_param(until, "until")
        except ValueError as exc:
            return JSONResponse(status_code=400, content={"error": exc.args[0], "field": exc.args[1], "code": "INVALID_QUERY"})
        since, until = since_at, until_at
        run_statuses: list[str] | None = None
        if runStatus:
            run_statuses = [s.strip().lower() for v in runStatus for s in v.split(",") if s.strip()]
            unknown = [s for s in run_statuses if s not in RUN_STATUSES]
            if unknown:
                return JSONResponse(status_code=400, content={
                    "error": f"runStatus must be one of: {', '.join(RUN_STATUSES)}", "field": "runStatus", "code": "INVALID_QUERY"})
        if jobState is not None and jobState.strip():
            if jobState.strip().lower() not in JOB_STATES:
                return JSONResponse(status_code=400, content={
                    "error": "jobState must be one of: all, active, running, paused, stopped, failing", "field": "jobState",
                    "code": "INVALID_QUERY"})
            state, run_status = jobState.strip().lower(), status
        else:
            state = status if (status or "").strip().lower() in EXECUTION_JOB_STATES else None
            run_status = None if state else status
        job_ids = _resolve_job_ids(job, group, tag, search or q, state)
        empty = job_ids is not None and not job_ids  # a group (or job list) without jobs lists nothing, not every job
        base = dict(job_ids=job_ids, since=since)
        run_status = None if (run_status or "").strip().lower() in ("", "all") else run_status
        if paging is not None:
            page, size = paging
            if empty:
                items, total, by_status = [], 0, {}
            else:
                items, total, by_status = await _paged_executions(base, run_status, until, run_statuses, (page - 1) * size, size)
            by_status = {**{s: 0 for s in RUN_STATUSES}, **by_status}  # every execution status, zeros included
            return {"items": [_execution_item(e) for e in items], "total": total, "byStatus": by_status}
        query = JobExecutionQuery(**base, status=run_status, until=until, statuses=run_statuses,
                                  limit=min(max(limit, 1), 100), offset=max(offset, 0)) if _QUERY_EXT else JobExecutionQuery(
            **base, status=run_status, limit=min(max(limit, 1), 100), offset=max(offset, 0))
        if empty:
            items, total = [], 0
        else:
            items, total = await scheduler.query_executions(query)
        return {
            "items": [_execution_item(e) for e in items],
            "total": total,
            "limit": query.limit,
            "offset": query.offset,
        }

    @router.get("/stats")
    async def get_stats(
        job: list[str] | None = Query(None),
        group: str | None = Query(None),
        tag: list[str] | None = Query(None),
        search: str | None = Query(None),
        status: str | None = Query(None),
        since: str | None = Query(None),
        until: str | None = Query(None),
        buckets: str | None = Query(None),
    ) -> Any:
        """Run statistics for the Console's charts: runs started in
        ``[since, until)`` (default: the last 24 hours) per time column by
        outcome, totals and per-job figures.  ``job``/``group``/``tag``/``search``/``status`` (a
        job state) filter as in ``GET /executions``.  Declared before ``/{job_id}``."""
        try:
            start, end = resolve_range(since, until)
            count = parse_buckets(buckets)
        except StatsRequestError as exc:
            return JSONResponse(status_code=400, content={"error": str(exc)})
        if status and status.strip().lower() not in JOB_STATES:
            return JSONResponse(status_code=400, content={
                "error": "status must be one of: all, active, running, paused, stopped, failing", "code": "INVALID_QUERY"})
        job_ids = _resolve_job_ids(job, group, tag, search, status)
        # A group (or job list) without jobs gives empty stats, not every job
        runs = [] if job_ids is not None and not job_ids else await collect_runs(
            scheduler.query_executions, job_ids, start, end,
        )
        names = {reg.id: reg.options.name for reg in scheduler.registrations.values()}
        return compute_stats(runs, start, end, count, names)

    @router.get("/{job_id}")
    async def get_job(job_id: str) -> Any:
        reg = scheduler.registrations.get(job_id)
        if reg is None:
            return JSONResponse(
                status_code=404,
                content={"error": "Job not found", "code": "JOB_NOT_FOUND"},
            )
        return _job_dto(reg, scheduler.history_retention)

    @router.post("/{job_id}/trigger")
    async def trigger_job(job_id: str, request: Request) -> Any:
        try:
            try:
                raw = await request.json()
            except ValueError:
                raw = None
            params = raw.get("params") if isinstance(raw, dict) else None
            if isinstance(raw, dict) and "params" in raw and not isinstance(params, dict):
                return JSONResponse(status_code=400, content={"error": "params must be an object", "code": "invalid_input", "field": "params"})
            result = await scheduler.trigger(job_id, params)
            if result == "queued":
                return {"message": "Job queued", "queued": True}
            return {"message": "Job triggered", "queued": False}
        except KeyError:
            return JSONResponse(
                status_code=404,
                content={"error": "Job not found", "code": "JOB_NOT_FOUND"},
            )
        except InvalidInputError as exc:
            return JSONResponse(status_code=400, content={"error": str(exc), "code": "invalid_input", "field": exc.field})
        except InvalidOperationError as exc:
            return JSONResponse(
                status_code=409,
                content={"error": str(exc), "code": "JOB_ALREADY_RUNNING"},
            )

    @router.post("/{job_id}/pause")
    async def pause_job(job_id: str) -> Any:
        try:
            await scheduler.pause(job_id)
            return {"message": "Job paused"}
        except KeyError:
            return JSONResponse(
                status_code=404,
                content={"error": "Job not found", "code": "JOB_NOT_FOUND"},
            )
        except InvalidOperationError as exc:
            return JSONResponse(
                status_code=409,
                content={"error": str(exc), "code": "JOB_ALREADY_PAUSED"},
            )

    @router.post("/{job_id}/resume")
    async def resume_job(job_id: str) -> Any:
        try:
            await scheduler.resume(job_id)
            return {"message": "Job resumed"}
        except KeyError:
            return JSONResponse(
                status_code=404,
                content={"error": "Job not found", "code": "JOB_NOT_FOUND"},
            )
        except InvalidOperationError as exc:
            return JSONResponse(
                status_code=409,
                content={"error": str(exc), "code": "JOB_NOT_PAUSED"},
            )

    @router.post("/{job_id}/stop")
    async def stop_job(job_id: str) -> Any:
        try:
            await scheduler.stop_job(job_id)
            return {"message": "Job stopped"}
        except KeyError:
            return JSONResponse(
                status_code=404,
                content={"error": "Job not found", "code": "JOB_NOT_FOUND"},
            )

    @router.post("/{job_id}/cancel")
    async def cancel_job(job_id: str) -> Any:
        try:
            await scheduler.cancel_current(job_id)
            return {"message": "Execution cancelled"}
        except KeyError:
            return JSONResponse(
                status_code=404,
                content={"error": "Job not found", "code": "JOB_NOT_FOUND"},
            )
        except InvalidOperationError as exc:
            return JSONResponse(
                status_code=409,
                content={"error": str(exc), "code": "JOB_NOT_RUNNING"},
            )

    @router.put("/{job_id}")
    async def update_job(job_id: str, body: UpdateJobRequest) -> Any:
        try:
            await scheduler.update_options(
                job_id,
                description=body.description,
                group=body.group,
                schedule=body.schedule,
                interval=body.interval,
                max_retries=body.max_retries,
                retry_delay=body.retry_delay,
                retry_strategy=body.retry_strategy,
                timeout=body.timeout,
                overlap_policy=body.overlap_policy,
                max_concurrent_runs=body.max_concurrent_runs,
                **({"tags": body.tags} if "tags" in body.model_fields_set else {}),
                **({"time_zone": body.time_zone} if "time_zone" in body.model_fields_set else {}),
            )
            return {"message": "Job updated"}
        except KeyError:
            return JSONResponse(
                status_code=404,
                content={"error": "Job not found", "code": "JOB_NOT_FOUND"},
            )
        except InvalidTimeZoneError as exc:
            return JSONResponse(
                status_code=400,
                content={"error": str(exc), "code": "INVALID_TIME_ZONE"},
            )
        except InvalidValueError as exc:
            return JSONResponse(
                status_code=400,
                content={"error": str(exc), "code": "INVALID_VALUE"},
            )
        except ValueError as exc:
            return JSONResponse(
                status_code=400,
                content={"error": str(exc), "code": "INVALID_SCHEDULE"},
            )

    @router.get("/{job_id}/history")
    async def get_history(
        job_id: str,
        limit: int = Query(20, le=100),
        offset: int = Query(0, ge=0),
        status: str | None = Query(None),
    ) -> Any:
        if job_id not in scheduler.registrations:
            return JSONResponse(
                status_code=404,
                content={"error": "Job not found", "code": "JOB_NOT_FOUND"},
            )
        items, total = await storage.get_executions(
            job_id, limit=limit, offset=offset, status=status
        )
        return {
            "items": [_execution_item(e) for e in items],
            "total": total,
            "limit": limit,
            "offset": offset,
        }

    @router.get("/{job_id}/history/{exec_id}")
    async def get_execution(job_id: str, exec_id: str, request: Request, level: str | None = Query(None)) -> Any:
        paging = parse_page(request.query_params)
        execution = await storage.get_execution(exec_id)
        if execution is None or execution.job_id != job_id:
            return JSONResponse(
                status_code=404,
                content={"error": "Execution not found", "code": "EXECUTION_NOT_FOUND"},
            )
        def line(log: Any) -> dict[str, Any]:
            return {"timestamp": _serialize_dt(log.timestamp), "level": log.level, "message": log.message}

        if paging is not None:  # the paged answer: oldest first, ``level`` filter
            wanted = (level or "").strip().lower()
            lines = [line(log) for log in sorted(execution.logs, key=lambda log: log.timestamp)
                     if not wanted or (log.level or "").lower() == wanted]
            return slice_page(lines, *paging)
        return {
            "id": execution.id,
            "jobId": execution.job_id,
            "jobName": execution.job_name,
            "status": execution.status,
            "startedAt": _serialize_dt(execution.started_at),
            "completedAt": _serialize_dt(execution.completed_at),
            "duration": execution.duration,
            "error": execution.error,
            "retryAttempt": execution.retry_attempt,
            "properties": execution.properties,
            "logs": [line(log) for log in execution.logs],  # as before: stored order, unfiltered
        }

    @router.delete("/{job_id}/history/{exec_id}")
    async def delete_execution(job_id: str, exec_id: str) -> Any:
        """Deletes one finished run of the job and its logs."""
        try:
            await scheduler.delete_execution(job_id, exec_id)
            return {"message": "Run deleted"}
        except KeyError:
            return _job_not_found()
        except ExecutionNotFoundError:
            return JSONResponse(
                status_code=404,
                content={"error": "Execution not found", "code": "EXECUTION_NOT_FOUND"},
            )
        except InvalidOperationError as exc:
            return JSONResponse(
                status_code=409,
                content={"error": str(exc), "code": "EXECUTION_RUNNING"},
            )
        except NotSupportedError as exc:
            return _not_supported(exc)

    @router.delete("/{job_id}/history")
    async def delete_executions(job_id: str, request: Request, status: str | None = Query(None)) -> Any:
        """Deletes every finished run of the job, or only those with ``status`` (one execution status: a repeated or
        comma-separated value is a 400, never "delete every run")."""
        if len(request.query_params.getlist("status")) > 1:
            return JSONResponse(status_code=400, content={"error": "status takes one execution status", "field": "status",
                                                          "code": "INVALID_VALUE"})
        try:
            deleted = await scheduler.delete_executions(job_id, status=status or None)
            return {"deleted": deleted}
        except KeyError:
            return _job_not_found()
        except InvalidValueError as exc:
            return JSONResponse(status_code=400, content={"error": str(exc), "field": "status", "code": "INVALID_VALUE"})
        except NotSupportedError as exc:
            return _not_supported(exc)

    return router


def _time_param(value: str | None, field: str) -> datetime.datetime | None:
    """An ISO 8601 time (``Z`` or an offset; none: UTC) or ``None``; ``ValueError(message, field)`` when it is not one."""
    if value is None or not value.strip():
        return None
    text = value.strip()
    text = text[:-1] + "+00:00" if text.endswith(("Z", "z")) else text
    try:
        parsed = datetime.datetime.fromisoformat(text)
    except ValueError:
        raise ValueError(f"{field} must be an ISO 8601 time", field) from None
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=datetime.timezone.utc)


def _job_not_found() -> JSONResponse:
    return JSONResponse(
        status_code=404,
        content={"error": "Job not found", "code": "JOB_NOT_FOUND"},
    )


def _not_supported(exc: Exception) -> JSONResponse:
    return JSONResponse(
        status_code=501,
        content={"error": str(exc), "code": "NOT_SUPPORTED"},
    )
