"""MCP tools of the jobs plugin (``jobs_*``), registered on the CLI server's
MCP tool registry when the plugin is mounted.

The tools call the same :class:`QdJobScheduler` and job storage as the
``/api/v1/qd/jobs`` routes.  Imported lazily (requires ``qodalis_server``)."""

from __future__ import annotations

import json
from typing import Any

from qodalis_server_abstractions.jobs import JobExecutionQuery
from qodalis_server.mcp import McpCallContext, McpTool, McpToolResult, object_schema
from qodalis_server.mcp.core import TIER_BUILTIN

from .qd_job_scheduler import (
    QdJobScheduler,
    ExecutionNotFoundError,
    InvalidInputError,
    InvalidOperationError,
    InvalidValueError,
    NotSupportedError,
    job_has_tags,
)
from .qd_jobs_controller import _job_dto, _serialize_dt

JOBS_READ = "jobs:read"
JOBS_MANAGE = "jobs:manage"
READ_ONLY = {"readOnlyHint": True}
DESTRUCTIVE = {"destructiveHint": True}
JOB_NOT_FOUND = "Job not found"
#: The statuses of a job run.
JOB_RUN_STATUSES = ("running", "completed", "failed", "cancelled", "timed_out")

_ID = {"type": "string", "description": "Job id (or name)"}


def _json(value: Any) -> str:
    return json.dumps(value, indent=2, ensure_ascii=False, default=str)


class JobsMcpToolProvider:
    """``jobs_list``, ``jobs_get``, ``jobs_history`` (``jobs:read``) and
    ``jobs_trigger/pause/resume/stop/cancel/delete_runs`` (``jobs:manage``)."""

    mcp_tier = TIER_BUILTIN
    name = "jobs"

    def __init__(self, scheduler: QdJobScheduler) -> None:
        self.scheduler = scheduler

    def _resolve(self, job_id: str) -> str | None:
        regs = self.scheduler.registrations
        if job_id in regs:
            return job_id
        matches = [r.id for r in regs.values() if r.options.name == job_id]
        return matches[0] if len(matches) == 1 else None

    def get_tools(self, context: McpCallContext) -> list[McpTool]:
        scheduler = self.scheduler

        async def jobs_list(args: dict[str, Any], _: McpCallContext) -> McpToolResult:
            tags = [t.strip() for t in args.get("tags") or [] if t.strip()]
            jobs = [
                _job_dto(r, scheduler.history_retention) for r in scheduler.registrations.values()
                if job_has_tags(r.options.tags, tags)
            ]
            lines = ["NAME | ID | STATUS | NEXT RUN | LAST STATUS | TAGS"]
            lines += [
                f"{j['name']} | {j['id']} | {j['status']} | {j['nextRunAt'] or '-'} | {j['lastRunStatus'] or '-'}"
                f" | {', '.join(j['tags']) or '-'}"
                for j in jobs
            ]
            return McpToolResult(text="\n".join(lines), structured={"jobs": jobs})

        async def jobs_get(args: dict[str, Any], _: McpCallContext) -> McpToolResult:
            job_id = self._resolve(args["id"])
            if job_id is None:
                return McpToolResult.error(JOB_NOT_FOUND)
            dto = _job_dto(scheduler.registrations[job_id], scheduler.history_retention)
            return McpToolResult(text=_json(dto), structured=dto)

        async def jobs_history(args: dict[str, Any], _: McpCallContext) -> McpToolResult:
            raw_status = args.get("status")
            status = raw_status.lower() if isinstance(raw_status, str) and raw_status else None
            if status and status not in JOB_RUN_STATUSES:
                return McpToolResult.error(f'Invalid status "{raw_status}"; statuses: {", ".join(JOB_RUN_STATUSES)}')
            limit = args.get("limit")
            limit = 20 if limit is None else int(limit)
            if limit < 1:
                return McpToolResult.error("limit must be at least 1")
            limit = min(limit, 100)
            named = isinstance(args.get("id"), str) and args["id"] != ""
            job_id = self._resolve(args["id"]) if named else None
            if named and job_id is None:
                return McpToolResult.error(JOB_NOT_FOUND)
            if job_id is not None:
                items, total = await scheduler.storage.get_executions(job_id, limit=limit, offset=0, status=status)
            else:
                items, total = await scheduler.query_executions(JobExecutionQuery(job_ids=list(scheduler.registrations), status=status, limit=limit, offset=0))
            names = {r.id: r.options.name for r in scheduler.registrations.values()}
            executions = [
                {
                    "id": e.id,
                    **({} if job_id is not None else {"jobId": e.job_id, "jobName": names.get(e.job_id)}),
                    "status": e.status,
                    "startedAt": _serialize_dt(e.started_at),
                    "completedAt": _serialize_dt(e.completed_at),
                    "duration": e.duration,
                    "error": e.error,
                    "retryAttempt": e.retry_attempt,
                    "properties": e.properties,
                }
                for e in items
            ]
            lines = ["STARTED | STATUS | DURATION (ms) | ERROR" if job_id is not None else "STARTED | JOB | STATUS | DURATION (ms) | ERROR"]
            lines += [
                f"{e['startedAt']} | " + ("" if job_id is not None else f"{e['jobName'] or e['jobId']} | ")
                + f"{e['status']} | {e['duration'] if e['duration'] is not None else '-'} | {e['error'] or ''}"
                for e in executions
            ]
            return McpToolResult(
                text="\n".join(lines),
                structured={**({"jobId": job_id} if job_id is not None else {}), "items": executions, "total": total},
            )

        def action(method: str, done: str):
            async def call(args: dict[str, Any], _: McpCallContext) -> McpToolResult:
                job_id = self._resolve(args["id"])
                if job_id is None:
                    return McpToolResult.error(JOB_NOT_FOUND)
                try:
                    if method == "trigger":
                        given = args.get("params")
                        if given is not None and not isinstance(given, dict):
                            return McpToolResult.error("params must be an object")
                        result = await scheduler.trigger(job_id, given)
                    else:
                        result = await getattr(scheduler, method)(job_id)
                except KeyError:
                    return McpToolResult.error(JOB_NOT_FOUND)
                except InvalidInputError as exc:
                    return McpToolResult.error(f"{exc.field}: {exc}" if exc.field else str(exc))
                except InvalidOperationError as exc:
                    return McpToolResult.error(str(exc))
                # A trigger while every slot is taken (queue policy) waits.
                return McpToolResult(text="Job queued" if result == "queued" else done)

            return call

        async def jobs_delete_runs(args: dict[str, Any], _: McpCallContext) -> McpToolResult:
            job_id = self._resolve(args["id"])
            if job_id is None:
                return McpToolResult.error(JOB_NOT_FOUND)
            execution_id = args.get("execution")
            try:
                if execution_id:
                    await scheduler.delete_execution(job_id, execution_id)
                    return McpToolResult(
                        text="Run deleted",
                        structured={"jobId": job_id, "deleted": 1},
                    )
                deleted = await scheduler.delete_executions(job_id, status=args.get("status") or None)
            except KeyError:
                return McpToolResult.error(JOB_NOT_FOUND)
            except ExecutionNotFoundError:
                return McpToolResult.error("Execution not found")
            except (InvalidOperationError, InvalidValueError, NotSupportedError) as exc:
                return McpToolResult.error(str(exc))
            return McpToolResult(
                text=f"Deleted {deleted} run(s)",
                structured={"jobId": job_id, "deleted": deleted},
            )

        id_only = object_schema({"id": _ID}, ["id"])
        return [
            McpTool(
                "jobs_list",
                "List background jobs, optionally only those with every given tag",
                object_schema({
                    "tags": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "Only jobs that have every one of these tags (ignoring case)",
                    },
                }),
                jobs_list, [JOBS_READ], dict(READ_ONLY)),
            McpTool("jobs_get", "Details of a background job", id_only, jobs_get, [JOBS_READ], dict(READ_ONLY)),
            McpTool(
                "jobs_history",
                "Recent runs, newest first: of one job, or of every job when none is given; status filters them (for example failed)",
                object_schema({
                    "id": {"type": "string", "description": "Job id or unique job name; leave it out for the runs of every job"},
                    "status": {"type": "string", "enum": list(JOB_RUN_STATUSES), "description": "Only runs with this status (for example failed)"},
                    "limit": {"type": "integer", "default": 20, "description": "Maximum executions (1-100)"},
                }),
                jobs_history, [JOBS_READ], dict(READ_ONLY),
            ),
            McpTool("jobs_trigger", "Run a job now; params gives the values of its parameters (defaults fill the rest)",
                    object_schema({"id": _ID, "params": {"type": "object", "description": "The values of the job's parameters"}}, ["id"]),
                    action("trigger", "Job triggered"), [JOBS_MANAGE]),
            McpTool("jobs_pause", "Pause a job", id_only, action("pause", "Job paused"), [JOBS_MANAGE]),
            McpTool("jobs_resume", "Resume a paused job", id_only, action("resume", "Job resumed"), [JOBS_MANAGE]),
            McpTool("jobs_stop", "Stop a job (cancels a running execution)", id_only,
                    action("stop_job", "Job stopped"), [JOBS_MANAGE], dict(DESTRUCTIVE)),
            McpTool("jobs_cancel", "Cancel the running runs of a job (and a queued one)", id_only,
                    action("cancel_current", "Execution cancelled"), [JOBS_MANAGE], dict(DESTRUCTIVE)),
            McpTool(
                "jobs_delete_runs",
                "Delete finished runs of a job and their logs: one run (execution), "
                "or every finished run, optionally only those with a status",
                object_schema({
                    "id": _ID,
                    "execution": {"type": "string", "description": "Execution id: delete only this run"},
                    "status": {"type": "string", "description": "Delete only runs with this status (e.g. failed)"},
                }, ["id"]),
                jobs_delete_runs, [JOBS_MANAGE], dict(DESTRUCTIVE),
            ),
        ]
