"""The admin API (``/api/v1/qcli/reports``, CLI authentication) and the signed file links (``/api/qcli/reports/files/{token}``),
contract section 11."""

from __future__ import annotations

import functools
import json
from typing import Any, Awaitable, Callable, Dict, Optional
from urllib.parse import quote

from fastapi import APIRouter, Depends, Request, Response
from fastapi.responses import JSONResponse

from .model import ReportError
from .origin import origin_of, set_origin
from .records import SYSTEM_CALLER, ReportsCaller, ReportsPermissions as P
from .service import ExportedFile, QueuedWork, ReportsService

REPORTS_PREFIX = "/api/v1/qcli/reports"
REPORTS_FILES_PREFIX = "/api/qcli/reports/files"

#: Key under ``scope["state"]`` where an auth plugin stores the caller (shared with ``qodalis_cli.security``).
AUTH_STATE_KEY = "qcli_auth"

REPORTS_PERMISSION_ENTRIES = [
    {"name": P.READ, "description": "See reports, their runs and definitions, and favorite them", "group": "Reports"},
    {"name": P.RUN, "description": "Run reports and download their exports (reads the data sources with the plugin's access)", "group": "Reports"},
    {"name": P.WRITE, "description": "Create, edit, import and delete reports, preview and compile queries", "group": "Reports"},
    {"name": P.SCHEDULE, "description": "Schedule reports and send them to people", "group": "Reports"},
    {"name": P.ADMIN, "description": "Handler data sources in reports, report settings", "group": "Reports"},
]


def auth_context(request: Request) -> Any:
    state = request.scope.get("state")
    if isinstance(state, dict):
        return state.get(AUTH_STATE_KEY)
    return getattr(state, AUTH_STATE_KEY, None) if state is not None else None


def caller_from_auth(ctx: Any, ip: Optional[str] = None) -> ReportsCaller:
    """The :class:`ReportsCaller` of an auth context (the users plugin's, or a host's); everything is allowed without one."""
    try:
        from qodalis_cli.create_cli_server import data_explorer_caller

        explorer = data_explorer_caller(ctx, ip)
    except ImportError:  # pragma: no cover - without the server package
        from .records import DataExplorerCaller

        explorer = DataExplorerCaller(remote_address=ip)
    if ctx is None:
        return ReportsCaller(explorer=explorer, ip=ip)
    user = getattr(ctx, "user", None)
    name = getattr(user, "name", None) if user is not None else getattr(ctx, "user_name", None)
    user_id = getattr(user, "id", None) if user is not None else getattr(ctx, "user_id", None)
    can = getattr(ctx, "can", None)
    return ReportsCaller(name=name or None, user_id=str(user_id) if user_id else None, signed_in=True,
                         can_fn=can if callable(can) else (lambda _p: True), explorer=explorer, ip=ip)


def caller_of(request: Request) -> ReportsCaller:
    return caller_from_auth(auth_context(request), request.client.host if request.client else None)


def guarded(fn: Callable[..., Awaitable[Any]]) -> Callable[..., Awaitable[Any]]:
    """Answers a :class:`ReportError` with its status and ``{ error, code, ...extra }``."""

    @functools.wraps(fn)
    async def wrapper(*args: Any, **kwargs: Any) -> Any:
        try:
            return await fn(*args, **kwargs)
        except ReportError as e:
            return JSONResponse(e.to_body(), status_code=e.status, headers={"Cache-Control": "no-store"})

    return wrapper


async def json_body(request: Request, object_only: bool = True) -> Any:
    try:
        body = await request.json()
    except ValueError:
        raise ReportError.of("invalid_definition", "the body is not valid JSON") from None
    if object_only and not isinstance(body, dict):
        raise ReportError.of("invalid_definition", "the body must be a JSON object")
    return body


async def optional_body(request: Request) -> Dict[str, Any]:
    """The body of a route that works without one: ``{}`` when empty, else a JSON object (400 otherwise)."""
    raw = await request.body()
    if not raw.strip():
        return {}
    return await json_body(request)


def _int(v: Optional[str]) -> Optional[int]:
    return int(v) if v is not None and v.isdigit() else None


def _text(v: Optional[str]) -> Optional[str]:
    return v if v else None


def params_of(v: Optional[str]) -> Dict[str, Any]:
    """``params`` of a query string: a JSON object."""
    if v is None or v == "":
        return {}
    try:
        parsed = json.loads(v)
        if isinstance(parsed, dict):
            return parsed
    except ValueError:
        pass
    raise ReportError.of("invalid_parameter", "params must be a JSON object", {"parameter": "params"})


def send_file(file: ExportedFile) -> Response:
    """A download: ``Content-Disposition: attachment`` with ``filename`` and the RFC 5987 ``filename*``."""
    ascii_name = "".join(c if 0x20 <= ord(c) <= 0x7E and c not in '"\\' else "_" for c in file.name)
    return Response(content=file.bytes, media_type=file.content_type, headers={
        "Content-Disposition": f"attachment; filename=\"{ascii_name}\"; filename*=UTF-8''{quote(file.name, safe='')}",
        "Cache-Control": "private, no-store", "Content-Length": str(len(file.bytes)),
    })


def _flag(v: Optional[str]) -> Optional[bool]:
    return None if v is None else v == "true"


def create_reports_router(service: ReportsService) -> APIRouter:
    async def ready(request: Request) -> None:
        await service.start()
        set_origin(origin_of(request))

    router = APIRouter(dependencies=[Depends(ready)])

    def ok(value: Any, status: int = 200) -> JSONResponse:
        return JSONResponse(value, status_code=status)

    def send_or_queue(result: Any) -> Response:
        """The file, or the export handed to a worker (202 ``{ runId, reportId, status, format }``)."""
        return ok(dict(result), 202) if isinstance(result, QueuedWork) else send_file(result)

    def no_content() -> Response:
        return Response(status_code=204)

    @router.get("")
    @router.get("/")
    @guarded
    async def list_reports(request: Request) -> Any:
        q = request.query_params
        return ok(await service.list_reports({"q": q.get("q"), "category": _text(q.get("category")), "origin": _text(q.get("origin")),
                                              "favorite": q.get("favorite") == "true", "page": _int(q.get("page")), "size": _int(q.get("size"))}, caller_of(request)))

    @router.get("/categories")
    @guarded
    async def categories(request: Request) -> Any:
        return ok(await service.categories(caller_of(request)))

    @router.post("")
    @router.post("/")
    @guarded
    async def create_report(request: Request) -> Any:
        return ok(await service.create_report(await json_body(request, False), caller_of(request)), 201)

    @router.post("/preview")
    @guarded
    async def preview(request: Request) -> Any:
        return ok(await service.preview(await json_body(request), caller_of(request)))

    @router.post("/compile")
    @guarded
    async def compile_(request: Request) -> Any:
        return ok(await service.compile(await json_body(request), caller_of(request)))

    @router.post("/import")
    @guarded
    async def import_(request: Request) -> Any:
        return ok(await service.import_report(await json_body(request), caller_of(request)), 201)

    @router.get("/providers")
    @guarded
    async def providers(request: Request) -> Any:
        return ok(service.provider_list(caller_of(request)))

    @router.get("/sources")
    @guarded
    async def sources(request: Request) -> Any:
        return ok(await service.list_sources(_text(request.query_params.get("provider")), caller_of(request)))

    @router.get("/sources/{provider}/{source:path}/schema")
    @guarded
    async def source_schema(provider: str, source: str, request: Request) -> Any:
        return ok(await service.source_schema(provider, source, caller_of(request)))

    @router.get("/definition-sources")
    @guarded
    async def definition_sources(request: Request) -> Any:
        return ok(await service.list_definition_sources(caller_of(request)))

    @router.post("/definition-sources/{source_id}/reload")
    @guarded
    async def reload_definition_source(source_id: str, request: Request) -> Any:
        return ok(await service.reload_definition_source(source_id, caller_of(request)))

    # ``GET /reports/runs/{runId}``: a run handed to a worker (declared before ``/{report_id}/...`` so ``runs`` is the path here)
    @router.get("/runs/{run_id}")
    @guarded
    async def run_status(run_id: str, request: Request) -> Any:
        return ok(await service.run_status(run_id, caller_of(request)))

    @router.get("/{report_id}")
    @guarded
    async def get_report(report_id: str, request: Request) -> Any:
        return ok(await service.get_report(report_id, caller_of(request)))

    @router.put("/{report_id}")
    @guarded
    async def update_report(report_id: str, request: Request) -> Any:
        return ok(await service.update_report(report_id, await json_body(request, False), caller_of(request)))

    @router.delete("/{report_id}")
    @guarded
    async def delete_report(report_id: str, request: Request) -> Any:
        await service.delete_report(report_id, caller_of(request))
        return no_content()

    @router.post("/{report_id}/duplicate")
    @guarded
    async def duplicate(report_id: str, request: Request) -> Any:
        return ok(await service.duplicate_report(report_id, await optional_body(request), caller_of(request)), 201)

    @router.get("/{report_id}/definition")
    @guarded
    async def definition(report_id: str, request: Request) -> Any:
        d = await service.definition_json(report_id, caller_of(request))
        name = f"{d['id']}.json"
        return JSONResponse(d, headers={"Content-Disposition": f"attachment; filename=\"{name}\"; filename*=UTF-8''{quote(name, safe='')}"})

    @router.post("/{report_id}/run")
    @guarded
    async def run(report_id: str, request: Request) -> Any:
        return ok(await service.run_report_by_id(report_id, await optional_body(request), caller_of(request)))

    @router.get("/{report_id}/export")
    @guarded
    async def export(report_id: str, request: Request) -> Any:
        q = request.query_params
        query = {"format": _text(q.get("format")), "params": params_of(q.get("params")), "timeZone": _text(q.get("timeZone")),
                 "dataset": _text(q.get("dataset")), "block": _text(q.get("block")), "separator": _text(q.get("separator")),
                 "pageSize": _text(q.get("pageSize")), "landscape": _flag(q.get("landscape"))}
        return send_or_queue(await service.export_report_or_queue(report_id, query, caller_of(request)))

    @router.post("/{report_id}/export")
    @guarded
    async def export_post(report_id: str, request: Request) -> Any:
        b = await json_body(request)
        if "params" in b and not isinstance(b["params"], dict):
            raise ReportError.of("invalid_parameter", "params must be a JSON object", {"parameter": "params"})

        def text(key: str) -> Optional[str]:
            v = b.get(key)
            return v if isinstance(v, str) and v else None

        landscape = b.get("landscape")
        query = {"format": text("format"), "params": b.get("params") or {}, "timeZone": text("timeZone"), "dataset": text("dataset"), "block": text("block"),
                 "separator": text("separator"), "pageSize": text("pageSize"), "landscape": landscape if isinstance(landscape, bool) else None}
        return send_or_queue(await service.export_report_or_queue(report_id, query, caller_of(request)))

    @router.get("/{report_id}/runs")
    @guarded
    async def list_runs(report_id: str, request: Request) -> Any:
        q = request.query_params
        return ok(await service.list_runs(report_id, {"page": _int(q.get("page")), "size": _int(q.get("size"))}, caller_of(request)))

    @router.get("/{report_id}/runs/{run_id}")
    @guarded
    async def get_run(report_id: str, run_id: str, request: Request) -> Any:
        return ok(await service.get_run(report_id, run_id, caller_of(request)))

    @router.get("/{report_id}/runs/{run_id}/export")
    @guarded
    async def export_run(report_id: str, run_id: str, request: Request) -> Any:
        q = request.query_params
        query = {"format": _text(q.get("format")), "dataset": _text(q.get("dataset")), "block": _text(q.get("block")), "separator": _text(q.get("separator")),
                 "pageSize": _text(q.get("pageSize")), "landscape": _flag(q.get("landscape"))}
        return send_or_queue(await service.export_stored_run_or_queue(report_id, run_id, query, caller_of(request)))

    @router.post("/{report_id}/runs/{run_id}/link")
    @guarded
    async def link(report_id: str, run_id: str, request: Request) -> Any:
        return ok(await service.create_link(report_id, run_id, await optional_body(request), caller_of(request)), 201)

    @router.get("/{report_id}/schedules")
    @guarded
    async def list_schedules(report_id: str, request: Request) -> Any:
        return ok(await service.list_schedules(report_id, caller_of(request)))

    @router.post("/{report_id}/schedules")
    @guarded
    async def create_schedule(report_id: str, request: Request) -> Any:
        return ok(await service.create_schedule(report_id, await json_body(request), caller_of(request)), 201)

    @router.put("/{report_id}/schedules/{schedule_id}")
    @guarded
    async def update_schedule(report_id: str, schedule_id: str, request: Request) -> Any:
        return ok(await service.update_schedule(report_id, schedule_id, await json_body(request), caller_of(request)))

    @router.delete("/{report_id}/schedules/{schedule_id}")
    @guarded
    async def delete_schedule(report_id: str, schedule_id: str, request: Request) -> Any:
        await service.delete_schedule(report_id, schedule_id, caller_of(request))
        return no_content()

    @router.post("/{report_id}/schedules/{schedule_id}/run-now")
    @guarded
    async def run_now(report_id: str, schedule_id: str, request: Request) -> Any:
        result = await service.run_schedule_now(report_id, schedule_id, caller_of(request))
        if isinstance(result, QueuedWork):
            return ok({"queued": True, "job": result["job"], "runId": result["runId"]}, 202)
        return ok(result)

    @router.put("/{report_id}/favorite")
    @guarded
    async def favorite(report_id: str, request: Request) -> Any:
        await service.set_favorite(report_id, True, caller_of(request))
        return no_content()

    @router.delete("/{report_id}/favorite")
    @guarded
    async def unfavorite(report_id: str, request: Request) -> Any:
        await service.set_favorite(report_id, False, caller_of(request))
        return no_content()

    return router


def create_files_router(service: ReportsService) -> APIRouter:
    """``GET /api/qcli/reports/files/{token}``: a stored file by its signed link, without sign-in."""
    router = APIRouter()

    @router.get("/{token}")
    @guarded
    async def by_token(token: str) -> Any:
        await service.start()
        return send_file(await service.file_by_token(token))

    return router
