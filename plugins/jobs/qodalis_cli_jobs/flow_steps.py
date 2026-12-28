"""The flow step ``jobs.trigger``, shared with the flows plugin as the service ``flows.steps:jobs``: starts a job now (by id or name) and
answers the id of the run it started (``runId``; ``None`` while the run is only queued).  With ``wait`` the step follows the run and fails
with ``step_error`` when the job fails (output ``{runId, status}``)."""

from __future__ import annotations

import asyncio
import time
from typing import Any

from qodalis_cli_server_abstractions import FlowStepError, FlowStepPort, FlowStepType
from qodalis_cli_server_abstractions.jobs import JobExecutionQuery

from .cli_job_scheduler import InvalidInputError

__all__ = ["create_jobs_flow_steps"]


def create_jobs_flow_steps(scheduler: Any) -> list[FlowStepType]:
    async def recent(job_id: str, limit: int) -> list[Any]:
        items, _total = await scheduler.query_executions(JobExecutionQuery(job_ids=[job_id], limit=limit))
        return list(items)

    async def execute(ctx: Any) -> Any:
        wanted = str(ctx.config.get("job") if ctx.config.get("job") is not None else "")
        wait = ctx.config.get("wait") is True
        registrations = scheduler.jobs
        reg = registrations.get(wanted) or next((r for r in registrations.values() if r.options.name == wanted), None)
        if reg is None:
            raise FlowStepError("config_error", f"unknown job: {wanted}")
        job_id, name = reg.id, reg.options.name
        known = {e.id for e in await recent(job_id, 5)}
        params = ctx.config.get("params") if isinstance(ctx.config.get("params"), dict) else None
        try:
            queued = (await scheduler.trigger(job_id, params)) == "queued"
        except InvalidInputError as err:
            raise FlowStepError("config_error", str(err)) from None
        except Exception as err:  # noqa: BLE001
            raise FlowStepError("step_error", str(err)) from None
        if queued and not wait:
            return FlowStepPort(port="out", output={"runId": None, "queued": True})
        # The execution is created as the run starts (a queued one when the one before it ends): look for it
        run_id = None
        give = time.monotonic() + ((ctx.timeout_ms or 300_000) / 1000 if wait else 1.0)
        while run_id is None and time.monotonic() < give and not ctx.cancellation_event.is_set():
            current = None if queued else scheduler.jobs[job_id].current_execution_id if job_id in scheduler.jobs else None
            if current and current not in known:
                run_id = current
            else:
                fresh = next((e for e in await recent(job_id, 5) if e.id not in known), None)
                run_id = fresh.id if fresh else None
            if run_id is None:
                await asyncio.sleep(0.025)
        if not wait:
            return FlowStepPort(port="out", output={"runId": run_id})
        if run_id is None:
            raise FlowStepError("step_error", f"the run of {name} did not start in time")
        while True:
            run = next((e for e in await recent(job_id, 20) if e.id == run_id), None)
            if run is not None and run.status != "running":
                if run.status == "completed":
                    return FlowStepPort(port="out", output={"runId": run_id, "status": run.status})
                detail = f": {run.error}" if run.error else ""
                raise FlowStepError("step_error", f"the job {name} {'failed' if run.status == 'failed' else run.status}{detail}", {"runId": run_id, "status": run.status})
            if ctx.cancellation_event.is_set() or time.monotonic() > give:
                raise FlowStepError("step_error", f"the run of {name} did not finish in time", {"runId": run_id})
            await asyncio.sleep(0.05)

    return [FlowStepType(
        type="jobs.trigger", title="Trigger a job", group="Jobs", icon="⏱️",
        description='Starts a job of the jobs plugin now. With "Wait for the run" the step ends when the job run does and fails when the job fails.',
        ports=["out"],
        config_schema={"type": "object", "properties": {
            # ``format: job``: the Console offers the server's jobs (GET /api/v1/qcli/jobs, ids and names), so jobs added at runtime are listed too
            "job": {"type": "string", "title": "Job", "description": "The job to start (its id or name)", "format": "job", "choices": {"provider": "jobs"}},
            "params": {"type": "object", "title": "Parameters", "description": "The values of the job's parameters (templates are rendered); the defaults fill the rest"},
            "wait": {"type": "boolean", "title": "Wait for the run", "description": "End when the job run has finished; fail when it fails", "default": False}},
            "required": ["job"]},
        output_schema={"type": "object", "properties": {"runId": {"type": "string"}, "status": {"type": "string"}}},
        required_permissions=["jobs:manage"], execute=execute)]
