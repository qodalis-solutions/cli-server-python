"""MCP tools of the reports plugin (``reports_*``), registered on the server's MCP tool registry when the plugin is mounted.
Imported lazily (needs ``qodalis_server``). The tools that change something are left out in read-only mode (they carry no
``readOnlyHint``)."""

from __future__ import annotations

import json
from typing import Any, Awaitable, Callable, Dict

from qodalis_server.mcp import McpCallContext, McpTool, McpToolResult, object_schema
from qodalis_server_abstractions import diff_block

from .controller import caller_from_auth
from .model import ReportError
from .origin import origin_of, using_origin
from .records import ReportsPermissions as P
from .service import QueuedWork, ReportsService

#: Rows each dataset of ``reports_run`` returns.
MCP_ROWS = 50
READ_ONLY = {"readOnlyHint": True}
DESTRUCTIVE = {"destructiveHint": True}


def _changes(args: dict[str, Any], context: Any) -> str:
    """``reports_run`` and ``reports_export`` keep the read-only hint (the MCP read-only mode lists them) but store a run (export also issues a signed link): ``change``."""
    return "change"


def _reads(args: dict[str, Any], context: Any) -> str:
    """``reports_preview`` and ``reports_compile`` store nothing (they need ``reports:write``, so the read-only mode hides them): ``read``."""
    return "read"

Handler = Callable[[Dict[str, Any], McpCallContext], Awaitable[McpToolResult]]
Preview = Callable[[Dict[str, Any], McpCallContext], Awaitable[Dict[str, Any]]]

#: What the server stamps on every save: the diff of a definition leaves it out.
STAMPS = ("version", "createdAt", "updatedAt", "updatedBy", "origin", "originSource", "originTitle", "originDetail")


def _definition_text(definition: Any) -> str:
    """A definition as the text the diff compares: pretty JSON without what the server stamps on every save."""
    body = {k: v for k, v in definition.items() if k not in STAMPS} if isinstance(definition, dict) else {}
    return json.dumps(body, indent=2, ensure_ascii=False)


def _callout(tone: str, value: str) -> Dict[str, Any]:
    return {"type": "callout", "tone": tone, "value": value}


def _valid_callout(d: Dict[str, Any]) -> Dict[str, Any]:
    return _callout("success", f'The definition of "{d["id"]}" is valid: {len(d.get("parameters") or [])} parameter(s), {len(d.get("datasets") or [])} dataset(s), {len(d.get("blocks") or [])} block(s)')


def _previewed(fn: Callable[[Dict[str, Any], McpCallContext], Awaitable[list[Dict[str, Any]]]]) -> Preview:
    """A preview that never raises: a refusal is an error callout, with the path of a definition error as the call says it."""
    async def preview(args: Dict[str, Any], context: McpCallContext) -> Dict[str, Any]:
        try:
            return {"blocks": await fn(args, context)}
        except ReportError as e:
            return {"blocks": [_callout("danger", f"{e.extra.get('path') or e.code}: {e.message}")]}
        except Exception as e:  # noqa: BLE001 - the dry run's answer
            return {"blocks": [_callout("danger", str(e))]}

    return preview


def _json(value: Any, text: str | None = None) -> McpToolResult:
    structured = value if isinstance(value, dict) else {"items": value}
    return McpToolResult(text=text if text is not None else json.dumps(value, indent=2, ensure_ascii=False), structured=structured)


def _guarded(fn: Handler) -> Handler:
    async def call(args: Dict[str, Any], context: McpCallContext) -> McpToolResult:
        try:
            with using_origin(origin_of(context.request) if context.request is not None else None):
                return await fn(args, context)
        except ReportError as e:
            # decision 32: ``path: message`` (``code: message`` without a path) and ``{ error, code, path }``
            body = e.to_body()
            where = e.extra.get("path") or e.code
            return McpToolResult(text=f"{where}: {e.message}", structured=body, is_error=True)
        except Exception as e:  # noqa: BLE001 - the tool's error
            return McpToolResult.error(str(e))

    return call


def _params(args: Dict[str, Any]) -> Dict[str, Any]:
    return args["params"] if isinstance(args.get("params"), dict) else {}


def _tz(args: Dict[str, Any]) -> str:
    return args["timeZone"] if isinstance(args.get("timeZone"), str) else "UTC"


class ReportsMcpToolProvider:
    """Reads: ``reports_list``, ``reports_get``, ``reports_run``, ``reports_export``, ``reports_run_status``, ``reports_providers``, ``reports_sources``,
    ``reports_schema``, ``reports_origins``. Changes: ``reports_create``, ``reports_update``, ``reports_delete``, ``reports_preview`` (``reports_compile`` only turns a builder
    model into a query and stays on a read-only server), ``reports_schedule_create|update|delete``."""

    name = "reports"

    def __init__(self, service: ReportsService) -> None:
        self.service = service

    def get_tools(self, context: McpCallContext) -> list[McpTool]:
        s = self.service

        def caller(ctx: McpCallContext) -> Any:
            return caller_from_auth(ctx.auth)

        async def list_(args: Dict[str, Any], ctx: McpCallContext) -> McpToolResult:
            r = await s.list_reports({"q": args.get("q"), "category": args.get("category"), "origin": args.get("origin") or None, "page": args.get("page") or 1, "size": args.get("size") or 25}, caller(ctx))
            lines = [f"{i['id']}: {i['title']}" + (f" [{i['category']}]" if i.get("category") else "") for i in r["items"]]
            return _json(r, "\n".join(lines) or "No reports")

        async def get(args: Dict[str, Any], ctx: McpCallContext) -> McpToolResult:
            return _json(await s.get_report(str(args.get("id") or ""), caller(ctx)))

        async def run(args: Dict[str, Any], ctx: McpCallContext) -> McpToolResult:
            r = await s.run_report_by_id(str(args.get("id") or ""), {"params": _params(args), "timeZone": _tz(args)}, caller(ctx))
            datasets = {}
            for k, d in r["datasets"].items():
                item = {"columns": [c["key"] for c in d["columns"]], "rowCount": d["rowCount"], "truncated": d["truncated"], "rows": d["rows"][:MCP_ROWS]}
                if d.get("error"):
                    item["error"] = d["error"]
                datasets[k] = item
            return _json({"id": r["id"], "status": r["status"], "startedAt": r["startedAt"], "params": r["params"], "stats": r["stats"], "texts": r["texts"], "datasets": datasets})

        async def export(args: Dict[str, Any], ctx: McpCallContext) -> McpToolResult:
            rid, fmt = str(args.get("id") or ""), str(args.get("format") or "")
            c = caller(ctx)
            result = await s.export_report_or_queue(rid, {"format": fmt, "params": _params(args), "timeZone": _tz(args), "dataset": args.get("dataset"), "block": args.get("block")}, c)
            if isinstance(result, QueuedWork):
                return _json({"status": "queued", "runId": result["runId"]}, f"Queued: a worker makes the {fmt} file (run {result['runId']}). Ask reports_run_status for it")
            file = result
            link = await s.create_link(rid, file.run["id"], {"format": fmt}, c)
            return _json({"name": file.name, "size": len(file.bytes), "url": link["url"], "expiresAt": link["expiresAt"]}, f"{file.name}: {link['url']} (until {link['expiresAt']})")

        async def run_status(args: Dict[str, Any], ctx: McpCallContext) -> McpToolResult:
            view = await s.run_status(str(args.get("runId") or ""), caller(ctx))
            text = (f"{view['file']['name']}: {view['file']['url']} (until {view['file']['expiresAt']})" if view["status"] == "done" and view.get("file")
                    else f"Run {view['runId']}: {view['status']}" + (f" ({view['error']['message']})" if view.get("error") else ""))
            return _json(view, text)

        async def providers(args: Dict[str, Any], ctx: McpCallContext) -> McpToolResult:
            return _json(s.provider_list(caller(ctx)))

        async def sources(args: Dict[str, Any], ctx: McpCallContext) -> McpToolResult:
            return _json(await s.list_sources(args.get("provider") or None, caller(ctx)))

        async def schema(args: Dict[str, Any], ctx: McpCallContext) -> McpToolResult:
            return _json(await s.source_schema(str(args.get("provider") or ""), str(args.get("source") or ""), caller(ctx)))

        async def origins(args: Dict[str, Any], ctx: McpCallContext) -> McpToolResult:
            items = await s.list_definition_sources(caller(ctx))
            lines = [f"{i['id']} ({i['kind']}, {i['mode']}): {i['reports']} reports" + (f" - ERROR {i['error']}" if i.get("error") else "") for i in items]
            return _json(items, "\n".join(lines) or "No definition sources")

        async def create(args: Dict[str, Any], ctx: McpCallContext) -> McpToolResult:
            return _json(await s.create_report(args.get("definition"), caller(ctx)))

        def update_target(args: Dict[str, Any]) -> tuple[str, Any]:
            definition = args.get("definition")
            rid = str(args.get("id") or (definition or {}).get("id") or "") if isinstance(definition, dict) else str(args.get("id") or "")
            return rid, definition

        async def update(args: Dict[str, Any], ctx: McpCallContext) -> McpToolResult:
            rid, definition = update_target(args)
            return _json(await s.update_report(rid, definition, caller(ctx)))

        async def create_preview(args: Dict[str, Any], ctx: McpCallContext) -> list[Dict[str, Any]]:
            # The checks of the save (permission, definition, sources, free id); the datasets are not run
            d = await s.check_create(args.get("definition"), caller(ctx))
            return [_valid_callout(d), diff_block("", _definition_text(d), "json")]

        async def update_preview(args: Dict[str, Any], ctx: McpCallContext) -> list[Dict[str, Any]]:
            rid, definition = update_target(args)
            d, current = await s.check_update(rid, definition, caller(ctx))
            return [_valid_callout(d), diff_block(_definition_text(current), _definition_text(d), "json")]

        async def delete(args: Dict[str, Any], ctx: McpCallContext) -> McpToolResult:
            await s.delete_report(str(args.get("id") or ""), caller(ctx))
            return _json({"deleted": str(args.get("id") or "")})

        async def preview(args: Dict[str, Any], ctx: McpCallContext) -> McpToolResult:
            r = await s.preview({"definition": args.get("definition"), "params": _params(args), "timeZone": _tz(args), "maxRows": args.get("maxRows")}, caller(ctx))
            datasets = {k: {"columns": [c["key"] for c in d["columns"]], "rowCount": d["rowCount"], "truncated": d["truncated"], "rows": d["rows"][:MCP_ROWS],
                            **({"error": d["error"]} if d.get("error") else {})} for k, d in r["datasets"].items()}
            return _json({"status": r["status"], "stats": r["stats"], "texts": r["texts"], "datasets": datasets})

        async def compile_(args: Dict[str, Any], ctx: McpCallContext) -> McpToolResult:
            return _json(await s.compile({"provider": args.get("provider"), "source": args.get("source"), "model": args.get("model")}, caller(ctx)))

        async def schedule_create(args: Dict[str, Any], ctx: McpCallContext) -> McpToolResult:
            body = {k: v for k, v in args.items() if k != "reportId"}
            return _json(await s.create_schedule(str(args.get("reportId") or ""), body, caller(ctx)))

        async def schedule_update(args: Dict[str, Any], ctx: McpCallContext) -> McpToolResult:
            body = {k: v for k, v in args.items() if k not in ("reportId", "scheduleId")}
            return _json(await s.update_schedule(str(args.get("reportId") or ""), str(args.get("scheduleId") or ""), body, caller(ctx)))

        async def schedule_delete(args: Dict[str, Any], ctx: McpCallContext) -> McpToolResult:
            await s.delete_schedule(str(args.get("reportId") or ""), str(args.get("scheduleId") or ""), caller(ctx))
            return _json({"deleted": str(args.get("scheduleId") or "")})

        rid = {"type": "string", "description": "The report id"}
        definition = {"type": "object", "description": "The report definition: id, title, parameters, datasets ({ id, source: { provider, source, query | model } }) and blocks"}
        schedule_props = {
            "name": {"type": "string"}, "cron": {"type": "string", "description": "Five fields: minute hour day month weekday"},
            "timeZone": {"type": "string", "description": "IANA time zone, default UTC"}, "params": {"type": "object", "description": "Parameter values by key"},
            "formats": {"type": "array", "items": {"type": "string"}, "description": "csv, json, html, svg, xlsx, pdf, png"},
            "delivery": {"type": "object", "description": "{ kind: 'messaging', channel, to[], attach } or { kind: 'hook' } or null"}, "enabled": {"type": "boolean"},
        }
        tools = [
            McpTool("reports_list", "Lists reports: id, title, category, origin (code or ui). Filter by category or a text in the id, title or description",
                    object_schema({"q": {"type": "string", "description": "Text to search"}, "category": {"type": "string"}, "origin": {"type": "string", "description": "code, ui, plugins or a definition source id"}, "page": {"type": "integer", "default": 1},
                                   "size": {"type": "integer", "description": "Reports per page (1-100)", "default": 25}}),
                    _guarded(list_), [P.READ], dict(READ_ONLY)),
            McpTool("reports_get", "One report definition: parameters, datasets and blocks", object_schema({"id": rid}, ["id"]), _guarded(get), [P.READ], dict(READ_ONLY)),
            McpTool("reports_run", f"Runs a report: the status, stats, texts and the first {MCP_ROWS} rows of each dataset. params: an object of parameter values "
                    "(a date range: a preset such as last-7-days or { from, to }); timeZone: IANA, default UTC",
                    object_schema({"id": rid, "params": {"type": "object", "description": "Parameter values by key"}, "timeZone": {"type": "string", "description": "IANA time zone, default UTC"}}, ["id"]),
                    _guarded(run), [P.RUN], dict(READ_ONLY), classify=_changes),
            McpTool("reports_export", "Runs a report, exports it (csv, json, html, svg, xlsx, pdf or png) and returns a signed download link that works without signing in; a format only a worker makes answers { status: queued, runId } (follow it with reports_run_status)",
                    object_schema({"id": rid, "format": {"type": "string", "description": "csv, json, html, svg, xlsx, pdf or png"}, "params": {"type": "object", "description": "Parameter values by key"},
                                   "timeZone": {"type": "string"}, "dataset": {"type": "string", "description": "csv: one dataset"}, "block": {"type": "string", "description": "svg, png: one chart block"}}, ["id", "format"]),
                    _guarded(export), [P.RUN], dict(READ_ONLY), classify=_changes),
            McpTool("reports_run_status", "How a run handed to a worker is going (an export in a format only the worker makes): queued, running, done (with the signed download link) or failed (with the error)",
                    object_schema({"runId": {"type": "string", "description": "The runId reports_export answered"}}, ["runId"]), _guarded(run_status), [P.READ], dict(READ_ONLY)),
            McpTool("reports_providers", "The data providers reports can read from (data-explorer, code, and any a plugin adds)", object_schema({}), _guarded(providers), [P.WRITE], dict(READ_ONLY)),
            McpTool("reports_sources", "The sources of the data providers you may use, with their query language, dialect and capabilities (query, builder, schema, parameters)",
                    object_schema({"provider": {"type": "string", "description": "Only this provider"}}), _guarded(sources), [P.WRITE], dict(READ_ONLY)),
            McpTool("reports_schema", "The tables and columns of a source, for the visual builder and column pickers",
                    object_schema({"provider": {"type": "string"}, "source": {"type": "string"}}, ["provider", "source"]), _guarded(schema), [P.WRITE], dict(READ_ONLY)),
            McpTool("reports_origins", "The report definition sources (configuration, files, directories, packages, URLs, host-made): id, title, kind, mode, number of reports, last load and the last error",
                    object_schema({}), _guarded(origins), [P.ADMIN], dict(READ_ONLY)),
            McpTool("reports_create", "Creates a report from a full definition (validated like the API: an error names the path to fix). "
                    "Read the guide topic reports and the columns of the data source (data tools) before you write the definition.",
                    object_schema({"definition": definition}, ["definition"]), _guarded(create), [P.WRITE], preview=_previewed(create_preview)),
            McpTool("reports_update", "Replaces a report with a full definition; it must carry the current version (409 stale_version otherwise)",
                    object_schema({"id": rid, "definition": definition}, ["definition"]), _guarded(update), [P.WRITE], preview=_previewed(update_preview)),
            McpTool("reports_delete", "Deletes a report made in the Console or here, with its runs and schedules", object_schema({"id": rid}, ["id"]),
                    _guarded(delete), [P.WRITE], dict(DESTRUCTIVE)),
            McpTool("reports_preview", f"Runs an unsaved definition (the first {MCP_ROWS} rows of each dataset), to check it before saving",
                    object_schema({"definition": definition, "params": {"type": "object"}, "timeZone": {"type": "string"}, "maxRows": {"type": "integer"}}, ["definition"]),
                    _guarded(preview), [P.WRITE], classify=_reads),
            McpTool("reports_compile", "Compiles a visual query model to the provider's query language (shows the SQL)",
                    object_schema({"provider": {"type": "string"}, "source": {"type": "string"}, "model": {"type": "object", "description": "The query model: from, joins, columns, where, orderBy, limit"}}, ["provider", "source", "model"]),
                    # Only turns the model into the query text: nothing runs, nothing is written, no address is contacted
                    _guarded(compile_), [P.WRITE], dict(READ_ONLY), classify=_reads),
            McpTool("reports_schedule_create", "Schedules a report: cron, time zone, parameters, formats and delivery",
                    object_schema({"reportId": rid, **schedule_props}, ["reportId", "name", "cron"]), _guarded(schedule_create), [P.SCHEDULE]),
            McpTool("reports_schedule_update", "Changes a schedule (only the fields given)",
                    object_schema({"reportId": rid, "scheduleId": {"type": "string"}, **schedule_props}, ["reportId", "scheduleId"]), _guarded(schedule_update), [P.SCHEDULE]),
            McpTool("reports_schedule_delete", "Deletes a schedule", object_schema({"reportId": rid, "scheduleId": {"type": "string"}}, ["reportId", "scheduleId"]),
                    _guarded(schedule_delete), [P.SCHEDULE], dict(DESTRUCTIVE)),
        ]
        return tools
