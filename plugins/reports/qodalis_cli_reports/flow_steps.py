"""The flow step ``reports.generate``, shared with the flows plugin as the service ``flows.steps:reports``: runs a report as the flow and, with a
``format``, makes the file and a download link.  The run is stored like any run of the Console."""

from __future__ import annotations

from typing import Any, Callable

from qodalis_cli_server_abstractions import FlowStepError, FlowStepPort, FlowStepType, has_cli_permission

from .model import ReportError
from .records import DataExplorerCaller, ReportsCaller

__all__ = ["create_reports_flow_steps"]


def _caller_of(ctx: Any) -> ReportsCaller:
    permissions = ctx.caller.permissions

    def can(p: str) -> bool:
        return has_cli_permission(permissions, p)

    return ReportsCaller(name=ctx.caller.user_name, user_id=ctx.caller.user_id, signed_in=True, can_fn=can,
                         explorer=DataExplorerCaller(user_id=ctx.caller.user_id, user_name=ctx.caller.user_name, has_permission=can))


def create_reports_flow_steps(service: Callable[[], Any]) -> list[FlowStepType]:
    async def execute(ctx: Any) -> Any:
        report_id = str(ctx.config.get("report") or "")
        caller = _caller_of(ctx)
        params = ctx.config.get("parameters") if isinstance(ctx.config.get("parameters"), dict) else {}
        fmt = ctx.config.get("format") if isinstance(ctx.config.get("format"), str) and ctx.config.get("format") else None
        try:
            reports = service()
            if not fmt:
                run = await reports.run_report_by_id(report_id, {"params": params}, caller)
                return FlowStepPort(port="out", output={"runId": run["id"], "status": run["status"]})
            # A format only a worker can make is not waited for: the step fails with the formats that work here
            here = [e.format for e in reports.exporters_list()]
            if fmt not in here:
                raise FlowStepError("format_unavailable", f'the format "{fmt}" is not available in a flow step; formats that work: {", ".join(here)}')
            file = await reports.export_report(report_id, {"format": fmt, "params": params}, caller)
            link = await reports.create_link(report_id, file.run["id"], {"format": fmt}, caller)
            return FlowStepPort(port="out", output={"runId": file.run["id"], "status": file.run["status"], "fileId": file.name, "url": link["url"]})
        except FlowStepError:
            raise
        except ReportError as err:
            code = "config_error" if err.code == "not_found" else "permission_denied" if err.code == "forbidden" else "step_error"
            raise FlowStepError(code, err.message) from None

    return [FlowStepType(
        type="reports.generate", title="Generate a report", group="Reports", icon="📊",
        description="Runs a report with these parameters. With a format the step also makes the file and answers a download link (valid for 24 hours); a format only a worker can make "
                    "fails the step with format_unavailable (it names the formats that work).",
        ports=["out"], required_permissions=["reports:run"],
        config_schema={"type": "object", "properties": {
            "report": {"type": "string", "title": "Report", "description": "The report id", "format": "report", "choices": {"provider": "reports"}},
            "parameters": {"type": "object", "title": "Parameters", "description": "The report's parameters (a date range as { from, to } or a preset); templates are rendered"},
            "format": {"type": "string", "title": "Format", "description": "csv, xlsx or pdf, as the server offers; leave empty for the run only", "choices": {"provider": "reports.formats"}},
            "wait": {"type": "boolean", "title": "Wait", "description": "Wait for the run (reports run to completion in the step); false is the same here and is kept for later", "default": True}},
            "required": ["report"]},
        output_schema={"type": "object", "properties": {"runId": {"type": "string"}, "status": {"type": "string"}, "fileId": {"type": "string"}, "url": {"type": "string"}}},
        execute=execute)]
