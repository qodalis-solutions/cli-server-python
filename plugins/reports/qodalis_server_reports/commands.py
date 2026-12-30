"""Terminal commands: ``reports`` — ``list``, ``show``, ``run``, ``export`` (a signed link), ``runs``, ``schedules``, and the
authoring commands ``create`` (a prompt wizard), ``edit``, ``set``, ``params``, ``datasets``, ``blocks``, ``import``,
``definition``, ``duplicate``, ``rm``, ``preview`` and ``schedules add|rm|enable|disable|run`` (contract section 12, decision 22).
Each subcommand declares the permission it needs; lists take ``--skip`` / ``--take``."""

from __future__ import annotations

import json
from typing import Any, Optional

from qodalis_server_abstractions import (
    CliCommandExample,
    CliCommandParameterDescriptor as Param,
    CliOutput,
    QdPageRequest,
    QdPaging,
    CliProcessCommand,
    col,
)

from . import commands_author as author
from .commands_common import (
    JSON_FLAG, PARAM_FLAG, TZ_FLAG, Group, ReportsProcessor, UsageError, arg, flag, positionals, run_args, terminal_caller, write_run,
)
from .service import QueuedWork, ReportsService
from .times import is_valid_time_zone
from qodalis_server_abstractions import CliCommandProcessor


def _page(command: CliProcessCommand) -> QdPageRequest:
    page = QdPaging.from_command(command, 20)
    return QdPageRequest(page.skip, min(page.take, 100))


async def _window(fetch: Any, page: QdPageRequest) -> dict:
    """The rows from ``skip`` of a service that pages by whole pages: ``fetch(page number, size)``."""
    first = page.skip // page.take
    result = await fetch(first + 1, page.take)
    offset = page.skip - first * page.take
    if offset:
        more = await fetch(first + 2, page.take)
        result["items"] = (result["items"] + more["items"])[offset:offset + page.take]
    return result


def _check_tz(tz: str) -> str:
    if not is_valid_time_zone(tz):
        raise UsageError(f'--tz "{tz}" is not an IANA time zone (e.g. Europe/Chisinau)')
    return tz


class _List(ReportsProcessor):
    command = "list"
    description = "Lists reports: id, title, category, origin"
    required_permissions = ["reports:read"]
    parameters = [Param("category", "Only this category", False, "string"), Param("q", "Search the id, title, description and category", False, "string"), JSON_FLAG, *QdPaging.parameters(20)]

    async def run(self, command: CliProcessCommand, out: CliOutput) -> Optional[int]:
        caller = terminal_caller()
        page = _page(command)

        async def fetch(number: int, size: int) -> dict:
            return await self.service.list_reports({"q": arg(command, "q"), "category": arg(command, "category"), "page": number, "size": size}, caller)

        result = await _window(fetch, page)
        if flag(command, "json"):
            out.text(json.dumps(result, indent=2, ensure_ascii=False))
            return 0
        if not result["items"]:
            out.info("No reports.")
            return 0
        out.table([[r["id"], r["title"], r.get("category") or "", r["origin"], r["parameters"], r["datasets"], r["blocks"]] for r in result["items"]],
                  [col.code("Id"), col.text("Title"), col.text("Category"), col.text("Origin"), col.number("Parameters"), col.number("Datasets"), col.number("Blocks")],
                  page=page, total=result["total"])
        return 0


class _Show(ReportsProcessor):
    command = "show"
    read_only = True
    description = "Shows a report: parameters, datasets and blocks"
    required_permissions = ["reports:read"]
    parameters = [JSON_FLAG]
    examples = [CliCommandExample("reports show sales", "The definition of the sales report")]

    async def run(self, command: CliProcessCommand, out: CliOutput) -> Optional[int]:
        d = await self.service.get_report(author.report_id_of(command, "reports show <id>"), terminal_caller())
        if flag(command, "json"):
            out.text(json.dumps(d, indent=2, ensure_ascii=False))
            return 0
        out.heading(d["title"], icon="file")
        out.key_value({"Id": d["id"], "Origin": d["origin"], "Version": d["version"], "Category": d.get("category") or "", "Description": d.get("description") or "",
                       "Required permission": d.get("requiredPermission") or ""})
        if d["parameters"]:
            out.table([[p["key"], p["type"], p.get("label") or "", json.dumps(p["default"]) if p.get("default") is not None else "", "yes" if p.get("required") else ""] for p in d["parameters"]],
                      [col.code("Parameter"), col.text("Type"), col.text("Label"), col.text("Default"), col.text("Required")])
        out.table([[x["id"], x["source"]["provider"], x["source"]["source"], "query" if x["source"].get("query") else "visual" if x["source"].get("model") else "code"] for x in d["datasets"]],
                  [col.code("Dataset"), col.text("Provider"), col.text("Source"), col.text("Kind")])
        out.table([[b["id"], b["type"], b.get("dataset") or "", b.get("title") or "", b.get("width") or 12] for b in d["blocks"]],
                  [col.code("Block"), col.text("Type"), col.text("Dataset"), col.text("Title"), col.number("Width")])
        return 0


class _Run(ReportsProcessor):
    command = "run"
    description = "Runs a report and shows its stats, tables and charts"
    required_permissions = ["reports:run"]
    parameters = [PARAM_FLAG, TZ_FLAG, JSON_FLAG]
    examples = [CliCommandExample("reports run sales --param range=last-30-days --tz Europe/Chisinau", "Sales for the last 30 days")]

    async def run(self, command: CliProcessCommand, out: CliOutput) -> Optional[int]:
        rid = author.report_id_of(command, "reports run <id> [--param key=value]...")
        caller = terminal_caller()
        params, tz = run_args(command)
        d = await self.service.get_report(rid, caller)
        run = await self.service.run_report_by_id(rid, {"params": params, "timeZone": _check_tz(tz)}, caller)
        if flag(command, "json"):
            out.text(json.dumps(run, indent=2, ensure_ascii=False))
        else:
            write_run(out, run, d)
        return 1 if run["status"] == "failed" else 0


class _Preview(ReportsProcessor):
    command = "preview"
    description = "Runs the current definition without storing the run"
    required_permissions = ["reports:write"]
    parameters = [PARAM_FLAG, TZ_FLAG, JSON_FLAG]

    async def run(self, command: CliProcessCommand, out: CliOutput) -> Optional[int]:
        rid = author.report_id_of(command, "reports preview <id> [--param key=value]...")
        caller = terminal_caller()
        params, tz = run_args(command)
        d = await self.service.get_report(rid, caller)
        run = await self.service.preview({"definition": d, "params": params, "timeZone": _check_tz(tz)}, caller)
        if flag(command, "json"):
            out.text(json.dumps(run, indent=2, ensure_ascii=False))
        else:
            write_run(out, run, d)
        return 1 if run["status"] == "failed" else 0


class _Export(ReportsProcessor):
    command = "export"
    description = "Exports a report (csv, json, html, svg, and xlsx, pdf, png with their plugins) and answers a download link"
    required_permissions = ["reports:run"]
    parameters = [Param("format", "csv, json, html, svg, xlsx, pdf or png", False, "string"), Param("dataset", "csv: one dataset", False, "string"),
                  Param("block", "svg, png: one chart block", False, "string"), PARAM_FLAG, TZ_FLAG]

    async def run(self, command: CliProcessCommand, out: CliOutput) -> Optional[int]:
        from .commands_common import ask_select

        rid = author.report_id_of(command, "reports export <id> --format csv|json|html|svg|xlsx|pdf|png")
        caller = terminal_caller()
        local = [e.format for e in self.service.exporters_list()]
        # Formats only a live worker has are offered too: their exports are handed over
        fmt = await ask_select(out, command, "format", "Format", local + sorted(f for f in await self.service.live_worker_formats() if f not in local))
        params, tz = run_args(command)
        result = await self.service.export_report_or_queue(rid, {"format": fmt, "params": params, "timeZone": _check_tz(tz), "dataset": arg(command, "dataset"), "block": arg(command, "block")}, caller)
        if isinstance(result, QueuedWork):
            # This process cannot make the format: a worker does, and the file is waited for here
            progress = out.progress(f"Waiting for the worker to make the {fmt} file")
            view = await self.service.wait_for_run(result["runId"], caller, self.service.handoff_wait_ms)
            if view["status"] == "failed":
                progress.fail("The export failed")
                out.error(view["error"]["message"])
                return 1
            if view["status"] != "done" or not view.get("file"):
                progress.fail("The worker did not finish in time")
                out.info(f"The export keeps running; its run id is {result['runId']} (reports run-status {result['runId']}).")
                return 1
            progress.done("The worker made the file")
            made = view["file"]
            out.success(f"Exported {made['name']} ({made['size']} bytes).")
            out.link(made["url"], made["name"])
            out.info(f"The link works without signing in until {made['expiresAt']}.")
            return 0
        file = result
        link = await self.service.create_link(rid, file.run["id"], {"format": fmt}, caller)
        out.success(f"Exported {file.name} ({len(file.bytes)} bytes).")
        out.link(link["url"], file.name)
        out.info(f"The link works without signing in until {link['expiresAt']}.")
        return 0


class _RunStatus(ReportsProcessor):
    command = "run-status"
    read_only = True
    description = "How a run handed to a worker is going (queued, running, done with its link, failed)"
    required_permissions = ["reports:read"]

    async def run(self, command: CliProcessCommand, out: CliOutput) -> Optional[int]:
        ids = positionals(command)
        if not ids:
            raise UsageError("usage: reports run-status <run-id>")
        view = await self.service.run_status(ids[0], terminal_caller())
        if view["status"] == "failed":
            out.error(view["error"]["message"])
            return 1
        out.info(f"Run {view['runId']}: {view['status']}.")
        if view.get("file"):
            out.link(view["file"]["url"], view["file"]["name"])
        return 0


class _Runs(ReportsProcessor):
    command = "runs"
    read_only = True
    description = "The stored runs of a report, newest first"
    required_permissions = ["reports:read"]
    parameters = [JSON_FLAG, *QdPaging.parameters(20)]

    async def run(self, command: CliProcessCommand, out: CliOutput) -> Optional[int]:
        rid = author.report_id_of(command, "reports runs <id>")
        caller = terminal_caller()
        page = _page(command)

        async def fetch(number: int, size: int) -> dict:
            return await self.service.list_runs(rid, {"page": number, "size": size}, caller)

        result = await _window(fetch, page)
        if flag(command, "json"):
            out.text(json.dumps(result, indent=2, ensure_ascii=False))
            return 0
        if not result["items"]:
            out.info("No runs.")
            return 0
        out.table([[r["id"], r["startedAt"], r["status"], r["trigger"], r.get("user") or "", r["duration"]] for r in result["items"]],
                  [col.code("Id"), col.datetime("Started"), col.text("Status"), col.text("Trigger"), col.text("User"), col.number("ms")], page=page, total=result["total"])
        return 0


class _Definition(ReportsProcessor):
    command = "definition"
    read_only = True
    description = "Prints a report's definition as JSON, to copy or save"
    required_permissions = ["reports:read"]

    async def run(self, command: CliProcessCommand, out: CliOutput) -> Optional[int]:
        d = await self.service.definition_json(author.report_id_of(command, "reports definition <id>"), terminal_caller())
        out.text(json.dumps(d, indent=2, ensure_ascii=False))
        return 0


class _Origins(Group):
    command = "origins"
    description = "The report definition sources: id, title, kind, mode, reports, loaded, error; reports origins reload <id> reloads one"
    required_permissions = ["reports:admin"]
    parameters = [JSON_FLAG]

    async def run(self, command: CliProcessCommand, out: CliOutput) -> Optional[int]:
        items = await self.service.list_definition_sources(terminal_caller())
        if flag(command, "json"):
            out.text(json.dumps(items, indent=2, ensure_ascii=False))
            return 0
        if not items:
            out.info("No definition sources.")
            return 0
        out.table([[s["id"], s["title"], s["kind"], s["mode"], s["reports"], s.get("lastLoadedAt") or "", s.get("error") or ""] for s in items],
                  [col.code("Id"), col.text("Title"), col.text("Kind"), col.text("Mode"), col.number("Reports"), col.datetime("Loaded"), col.text("Error")])
        return 0


class _OriginsReload(ReportsProcessor):
    command = "reload"
    description = "Reloads a definition source now: reports origins reload <id>"
    required_permissions = ["reports:admin"]

    async def run(self, command: CliProcessCommand, out: CliOutput) -> Optional[int]:
        ids = positionals(command)
        if not ids:
            raise UsageError("usage: reports origins reload <id>")
        row = await self.service.reload_definition_source(ids[0], terminal_caller())
        if row.get("error"):
            out.error(row["error"])
            return 1
        out.success(f"Reloaded {row['id']}: {row['reports']} report{'' if row['reports'] == 1 else 's'}.")
        return 0


class _Schedules(Group):
    command = "schedules"
    description = "The schedules of a report (reports schedules <id>), and add, rm, enable, disable, run"
    required_permissions = ["reports:schedule"]
    parameters = [JSON_FLAG]

    async def run(self, command: CliProcessCommand, out: CliOutput) -> Optional[int]:
        rid = author.report_id_of(command, "reports schedules <id>")
        items = await self.service.list_schedules(rid, terminal_caller())
        if flag(command, "json"):
            out.text(json.dumps(items, indent=2, ensure_ascii=False))
            return 0
        if not items:
            out.info("No schedules.")
            return 0
        out.table([[s["id"], s["name"], s["cron"], s["timeZone"], ",".join(s["formats"]), "yes" if s["enabled"] else "no", s.get("lastRunAt") or "", s.get("lastStatus") or ""] for s in items],
                  [col.code("Id"), col.text("Name"), col.code("Cron"), col.text("Time zone"), col.text("Formats"), col.text("Enabled"), col.datetime("Last run"), col.text("Last status")])
        return 0


class _Schedule(Group):
    """``reports schedule run <report-id> <schedule-id>``: the singular form of ``reports schedules run <schedule-id>``."""

    command = "schedule"
    destructive = True
    description = "Runs a schedule now: reports schedule run <report-id> <schedule-id>"
    required_permissions = ["reports:schedule"]


class _ParamsGroup(Group):
    command = "params"
    description = "Report parameters: add, rm"


class _DatasetsGroup(Group):
    command = "datasets"
    description = "Report datasets: add, edit, rm"


class _BlocksGroup(Group):
    command = "blocks"
    description = "Report blocks: add, edit, rm, move"


class CliReportsCommandProcessor(CliCommandProcessor):
    """``reports``: run, export and schedule reports, and create and edit them."""

    command = "reports"
    description = "Reports: run, export, schedule, create and edit reports"
    module = "reports"
    icon = "📊"
    value_required = False
    required_permissions: list = []

    def __init__(self, service: ReportsService) -> None:
        s = service
        self._list = _List(s)
        self._processors = [
            self._list, _Show(s), _Run(s), _Export(s), _RunStatus(s), _Runs(s), _Definition(s), _Preview(s),
            author.Create(s), author.Edit(s), author.Set(s), author.Import(s), author.Duplicate(s), author.Rm(s),
            _ParamsGroup(s, [author.ParamsAdd(s), author.ParamsRm(s)]),
            _DatasetsGroup(s, [author.DatasetsAdd(s), author.DatasetsEdit(s), author.DatasetsRm(s)]),
            _BlocksGroup(s, [author.BlocksAdd(s), author.BlocksEdit(s), author.BlocksRm(s), author.BlocksMove(s)]),
            _Origins(s, [_OriginsReload(s)]),
            _Schedule(s, [author.SchedulesRun(s)]),
            _Schedules(s, [author.SchedulesAdd(s), author.SchedulesRm(s), author.SchedulesEnable(s), author.SchedulesDisable(s), author.SchedulesRun(s)]),
        ]

    @property
    def processors(self) -> list:
        return self._processors

    async def handle_output(self, command: CliProcessCommand, out: CliOutput) -> int:
        return await self._list.handle_output(command, out)
