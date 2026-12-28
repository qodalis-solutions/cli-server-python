"""FastAPI router for the Data Explorer API."""

from __future__ import annotations

import asyncio
import contextlib
import re
from dataclasses import asdict
from datetime import datetime, timezone
from typing import Any, Awaitable, Callable, Optional

from fastapi import APIRouter, Request, Response
from fastapi.responses import StreamingResponse

from qodalis_cli_server_abstractions import (
    DataExplorerBrowseRequest,
    DataExplorerObjectsRequest,
    to_wire,
)

from ._http import BadRequest, BodyTooLarge, DisconnectWatcher, body_of, is_record, json_response, parse_json, query_value, read_body
from ._paging import PagingError, matches, parse_page, slice_page
from .data_explorer_capabilities import DataExplorerCapabilityExtras
from .data_explorer_executor import DataExplorerExecutor, DataExplorerRunOptions
from .data_explorer_export import (
    DATA_EXPLORER_EXPORT_FORMATS,
    DATA_EXPLORER_EXPORT_TYPES,
    DataExplorerExportWriter,
)
from .data_explorer_operations import (
    DEFAULT_EXPORT_MAX_ROWS,
    DataExplorerAccessCall,
    DataExplorerBrowseCall,
    DataExplorerExplainRequest,
    DataExplorerExportRequest,
    DataExplorerOperationFailure,
    DataExplorerRelationsCall,
    is_failure,
)
from .data_explorer_input import (
    MAX_BROWSE_PAGE_SIZE,
    MAX_CURSOR_LENGTH,
    MAX_NAME_LENGTH,
    MAX_OBJECTS_PAGE_SIZE,
    MAX_RELATIONS_LIMIT,
    MAX_REQUEST_ID_LENGTH,
    REFUSAL_STATUS,
    is_finite,
    optional_integer,
    optional_parameter_types,
    optional_parameters,
    optional_request_id,
    optional_string,
    require_string,
)
from .data_explorer_policy import filter_schema, missing_permissions
from .data_explorer_registry import DataExplorerRegistry
from .saved_queries.controller import SavedQueriesOptions, create_saved_queries_router
from .saved_queries.service import can_manage_saved_queries

#: Who makes a request (a ``DataExplorerCaller``: permissions, rate limit, audit); the server supplies it.
CallerResolver = Callable[[Request], Any]


def _to_camel(snake: str) -> str:
    """Convert a snake_case string to camelCase."""
    parts = snake.split("_")
    return parts[0] + "".join(w.capitalize() for w in parts[1:])


def _camel_keys(obj: Any, *, max_depth: int = 2, _depth: int = 0) -> Any:
    """Convert dict keys from snake_case to camelCase down to ``max_depth`` levels of objects, preserving row data as-is."""
    if isinstance(obj, dict):
        result: dict[str, Any] = {}
        for k, v in obj.items():
            new_key = _to_camel(k) if _depth < max_depth else k
            # Don't recurse into "rows" — that's user data
            if new_key == "rows":
                result[new_key] = v
            else:
                result[new_key] = _camel_keys(v, max_depth=max_depth, _depth=_depth + 1)
        return result
    if isinstance(obj, list):
        return [_camel_keys(item, max_depth=max_depth, _depth=_depth) for item in obj]
    return obj


def schema_table_wire(table: Any) -> dict[str, Any]:
    """One table of ``GET /schema`` as the wire sends it (three levels: schema, tables, columns with ``primaryKey``)."""
    wire = _camel_keys(asdict(table), max_depth=3)
    if wire.get("namespace") is None:
        wire.pop("namespace", None)
    return wire  # type: ignore[no-any-return]


def _compact(value: Any) -> Any:
    """A dict or list with its camelCase keys and without the ``None`` members (as the TypeScript contract omits them)."""
    if isinstance(value, dict):
        return {_to_camel(k): _compact(v) for k, v in value.items() if v is not None}
    if isinstance(value, (list, tuple)):
        return [_compact(item) for item in value]
    return getattr(value, "value", value) if hasattr(value, "value") and not isinstance(value, (str, int, float)) else value


#: The members of a source as ``GET /sources`` lists them (the others stay on the server).
_SOURCE_KEYS = (
    "name", "description", "language", "dialect", "default_output_format", "templates", "parameters", "read_only", "can_export",
    "kind", "terms", "capabilities", "max_rows", "masking", "type", "origin",
)


def source_to_wire(info: dict[str, Any]) -> dict[str, Any]:
    """One source of ``GET /sources`` as the wire sends it."""
    picked = {key: info[key] for key in _SOURCE_KEYS if key in info}
    wire = _compact(picked)
    wire["templates"] = wire.get("templates") or []
    wire["parameters"] = wire.get("parameters") or []
    return wire  # type: ignore[no-any-return]


def _stamp(date: datetime) -> str:
    """``yyyyMMdd-HHmmss`` in UTC."""
    return date.strftime("%Y%m%d-%H%M%S")


def export_file_name(source: str, format: str) -> str:
    """The download's name: the source's letters, digits, ``-`` and ``_`` and a timestamp."""
    name = re.sub(r"[^A-Za-z0-9_-]", "", source) or "export"
    return f"{name}-{_stamp(datetime.now(timezone.utc))}.{DATA_EXPLORER_EXPORT_TYPES[format]['extension']}"


class _ExportAborted(Exception):
    """An export failed after rows were sent: the response is dropped so the download is not a short file."""


class _ExportStream(StreamingResponse):
    """A streamed export that tells its source when the answer is over: sent whole, failed, or the client went away."""

    def __init__(self, content: Any, on_close: Callable[[], None]) -> None:
        super().__init__(content)
        self._on_close = on_close

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        try:
            await super().__call__(scope, receive, send)
        finally:
            self._on_close()


def create_data_explorer_router(
    registry: DataExplorerRegistry,
    executor: DataExplorerExecutor,
    *,
    caller: Optional[CallerResolver] = None,
    saved_queries: Optional[SavedQueriesOptions] = None,
    source_types: Optional[Callable[[], list[Any]]] = None,
    sources_admin: Optional[APIRouter] = None,
) -> APIRouter:
    """Create and return a FastAPI router with data-explorer endpoints (relative to the mount point).

    - ``GET /sources``: the data sources the caller may use, with kind, terms, capabilities and row limit
    - ``GET /schema``: a source's schema (allowed tables, without dropped columns)
    - ``GET /objects``: a page of a source's objects (tables, collections, keys, indices)
    - ``GET /objects/describe``: one object: fields, indexes, references, properties and a sample
    - ``GET /relations``: the objects of a source with their fields and the foreign keys among them (for a diagram)
    - ``GET /access``: who the source connects as and what that account may do
    - ``POST /objects/browse``: a page of an object's rows, sorted by a described field
    - ``POST /objects/count``: the number of rows of an object
    - ``POST /execute``: run a query (one or several statements)
    - ``POST /explain``: the plan of a query, without running it
    - ``POST /cancel``: stop a running request by its ``requestId`` (204, or 404)
    - ``POST /export``: stream the rows of a query or an object as CSV, JSON or NDJSON
    - ``GET/POST /saved-queries``, ``GET/PUT/DELETE /saved-queries/{id}``: the caller's saved queries and the shared
      ones (see ``saved_queries/controller.py``)

    Refusals map to 403 ``forbidden``, 404 ``unknown_source`` and ``unknown_object``, 409 ``duplicate_request``, 429
    ``rate_limited``, 413 ``query_too_long``.  Other refusals are 400 ``{ error, errorCode }`` on the GET routes and 200
    ``success: false`` on the POST routes.  ``/execute``, ``/explain``, browse, count and ``/export`` abort the run when
    the client disconnects.

    ``caller`` tells who makes a request (the server supplies it); ``saved_queries`` mounts the saved queries."""
    router = APIRouter()

    def caller_of(request: Request) -> Any:
        return caller(request) if caller is not None else None

    def route(handler: Callable[[Request], Awaitable[Response]]) -> Callable[[Request], Awaitable[Response]]:
        """Runs a route; a bad input is 400 ``{ error }``, an unexpected failure 500 with the error's message only."""

        async def wrapped(request: Request) -> Response:
            try:
                return await handler(request)
            except BadRequest as err:
                return json_response({"error": str(err), "errorCode": "invalid_argument"}, 400)
            except BodyTooLarge as err:
                return json_response({"error": str(err)}, 413)
            except PagingError as err:
                return json_response(err.body(), 400)
            except (asyncio.CancelledError, _ExportAborted):
                raise
            except Exception as err:  # noqa: BLE001 - reported to the caller
                return json_response({"error": str(err) or type(err).__name__, "errorCode": "internal_error"}, 500)

        return wrapped

    def send_refusal(failure: DataExplorerOperationFailure) -> Response:
        """Answers a refusal of a GET route: the code's own status, else 400."""
        status = (failure.error_code and REFUSAL_STATUS.get(failure.error_code)) or 400
        body: dict[str, Any] = {"error": failure.error}
        if failure.error_code:
            body["errorCode"] = failure.error_code
        return json_response(body, status)

    def send_post_failure(failure: DataExplorerOperationFailure) -> Response:
        """Answers the failure of a POST route: the code's own status when it has one (``{ error, errorCode }``), else 200
        with ``success: false`` like ``/execute``."""
        status = failure.error_code and REFUSAL_STATUS.get(failure.error_code)
        if status:
            return json_response({"error": failure.error, "errorCode": failure.error_code}, status)
        body: dict[str, Any] = {"success": False, "source": failure.source, "error": failure.error}
        if failure.error_code:
            body["errorCode"] = failure.error_code
        return json_response(body)

    async def run_watched(request: Request, call: Callable[[DataExplorerRunOptions], Awaitable[Any]]) -> Any:
        """Runs ``call`` with a run option whose signal is set when the client goes away."""
        watcher = DisconnectWatcher(request)
        try:
            return await call(DataExplorerRunOptions(signal=watcher.signal))
        finally:
            await watcher.stop()

    async def get_sources(request: Request) -> Response:
        who = caller_of(request)
        store = saved_queries.store() if saved_queries is not None else None
        extras = DataExplorerCapabilityExtras(saved_queries=store is not None, manage_saved_queries=store is not None and can_manage_saved_queries(who))
        return json_response([source_to_wire(info) for info in registry.get_sources(who, extras)])

    router.add_api_route("/sources", get_sources, methods=["GET"])

    async def get_source_types(request: Request) -> Response:
        out: list[dict[str, Any]] = []
        for t in (source_types() if source_types is not None else []):
            info: dict[str, Any] = {"type": t.type, "title": t.title, "connectionTypes": list(t.connection_types), "language": t.language}
            if t.dialect:
                info["dialect"] = t.dialect
            if t.kind:
                info["kind"] = t.kind
            if t.settings:
                from qodalis_cli_server_abstractions.config.stored_config_provider import cli_config_setting_data

                info["settings"] = [cli_config_setting_data(f) for f in t.settings]
            out.append(info)
        return json_response(out)

    router.add_api_route("/source-types", get_source_types, methods=["GET"])
    if sources_admin is not None:
        router.include_router(sources_admin, prefix="/admin/sources")

    if saved_queries is not None:
        router.include_router(create_saved_queries_router(registry, saved_queries, caller), prefix="/saved-queries")

    async def get_schema(request: Request) -> Response:
        params = request.query_params
        source = params.get("source")
        if not source:
            return json_response({"error": '"source" query parameter is required.', "errorCode": "invalid_argument"}, 400)
        entry = registry.get(source)
        if entry is None:
            return json_response({"error": f"Unknown data source: '{source}'", "errorCode": "unknown_source"}, 404)
        provider, options = entry
        missing = missing_permissions(getattr(options, "required_permissions", None), caller_of(request))
        if missing:
            return json_response({"error": f"forbidden: missing permission {', '.join(missing)}", "errorCode": "forbidden"}, 403)
        try:
            paging = parse_page(params)
            # Kept in the server's cache for 600 seconds; ``refresh=1`` reads the source again (at most once every 10 seconds)
            filtered = await registry.schema_of(entry, params.get("refresh") in ("1", "true"))
            if filtered is None:
                return json_response({"error": "Schema introspection is not supported by this data source.", "errorCode": "not_supported"}, 404)
            # Three levels: schema → tables → columns (``primaryKey``)

            if paging is None:
                return json_response({"source": filtered.source, "tables": [schema_table_wire(t) for t in filtered.tables]})
            tables = sorted((t for t in filtered.tables if matches(params.get("q"), t.name)), key=lambda t: t.name.lower())
            result = slice_page(tables, *paging)
            return json_response({"source": filtered.source, "items": [schema_table_wire(t) for t in result["items"]], "total": result["total"]})
        except PagingError as err:
            return json_response(err.body(), 400)
        except Exception as err:  # noqa: BLE001
            return json_response({"error": str(err) or type(err).__name__, "errorCode": "internal_error"}, 500)

    router.add_api_route("/schema", get_schema, methods=["GET"])

    async def get_objects(request: Request) -> Response:
        params = request.query_params
        source = require_string(query_value(params, "source"), "source")
        objects_request = DataExplorerObjectsRequest(
            namespace=optional_string(query_value(params, "namespace"), "namespace"),
            q=optional_string(query_value(params, "q"), "q"),
            page=optional_integer(query_value(params, "page"), "page", 1, 1_000_000),
            size=optional_integer(query_value(params, "size"), "size", 1, MAX_OBJECTS_PAGE_SIZE),
            cursor=optional_string(query_value(params, "cursor"), "cursor", MAX_CURSOR_LENGTH),
        )
        result = await run_watched(request, lambda run: executor.list_objects(source, objects_request, caller_of(request), run))
        if is_failure(result):
            return send_refusal(result)
        return json_response(to_wire(result))

    router.add_api_route("/objects", route(get_objects), methods=["GET"])

    async def describe_object(request: Request) -> Response:
        params = request.query_params
        source = require_string(query_value(params, "source"), "source")
        name = require_string(query_value(params, "object"), "object")
        result = await run_watched(request, lambda run: executor.describe_object(source, name, caller_of(request), run))
        if is_failure(result):
            return send_refusal(result)
        return json_response(to_wire(result))

    router.add_api_route("/objects/describe", route(describe_object), methods=["GET"])

    async def get_relations(request: Request) -> Response:
        params = request.query_params
        source = require_string(query_value(params, "source"), "source")
        call = DataExplorerRelationsCall(
            namespace=optional_string(query_value(params, "namespace"), "namespace"),
            q=optional_string(query_value(params, "q"), "q"),
            limit=optional_integer(query_value(params, "limit"), "limit", 1, MAX_RELATIONS_LIMIT),
        )
        result = await run_watched(request, lambda run: executor.list_relations(source, call, caller_of(request), run))
        if is_failure(result):
            return send_refusal(result)
        return json_response(to_wire(result))

    router.add_api_route("/relations", route(get_relations), methods=["GET"])

    async def get_access(request: Request) -> Response:
        params = request.query_params
        source = require_string(query_value(params, "source"), "source")
        refresh = query_value(params, "refresh")
        if refresh is not None and refresh not in ("", "true", "false"):
            raise BadRequest('"refresh" must be true or false.')
        call = DataExplorerAccessCall(
            q=optional_string(query_value(params, "q"), "q"),
            page=optional_integer(query_value(params, "page"), "page", 1, 1_000_000),
            size=optional_integer(query_value(params, "size"), "size", 1, MAX_OBJECTS_PAGE_SIZE),
            refresh=refresh == "true",
        )
        result = await run_watched(request, lambda run: executor.describe_access(source, call, caller_of(request), run))
        if is_failure(result):
            return send_refusal(result)
        return json_response(to_wire(result))

    router.add_api_route("/access", route(get_access), methods=["GET"])

    async def browse(request: Request) -> Response:
        body = await body_of(request)
        source = require_string(body.get("source"), "source")
        name = require_string(body.get("object"), "object")
        sort: Optional[dict[str, Any]] = None
        raw_sort = body.get("sort")
        if raw_sort is not None:
            if not is_record(raw_sort):
                raise BadRequest('"sort" must be an object with a "field".')
            if raw_sort.get("descending") is not None and not isinstance(raw_sort["descending"], bool):
                raise BadRequest('"sort.descending" must be a boolean.')
            sort = {"field": require_string(raw_sort.get("field"), "sort.field")}
            if raw_sort.get("descending") is not None:
                sort["descending"] = raw_sort["descending"]
        call = DataExplorerBrowseCall(
            object=name,
            page=optional_integer(body.get("page"), "page", 1, 1_000_000),
            size=optional_integer(body.get("size"), "size", 1, MAX_BROWSE_PAGE_SIZE),
            cursor=optional_string(body.get("cursor"), "cursor", MAX_CURSOR_LENGTH),
            sort=sort,
            request_id=optional_request_id(body.get("requestId")),
        )
        result = await run_watched(request, lambda run: executor.browse_object(source, call, caller_of(request), run))
        if is_failure(result):
            return send_post_failure(result)
        return json_response({"success": True, **to_wire(result), "error": None})

    router.add_api_route("/objects/browse", route(browse), methods=["POST"])

    async def count(request: Request) -> Response:
        body = await body_of(request)
        source = require_string(body.get("source"), "source")
        name = require_string(body.get("object"), "object")
        result = await run_watched(request, lambda run: executor.count_object(source, name, caller_of(request), run))
        if is_failure(result):
            return send_post_failure(result)
        return json_response(to_wire(result))

    router.add_api_route("/objects/count", route(count), methods=["POST"])

    async def execute(request: Request) -> Response:
        raw = await read_body(request)
        body: Any = None
        if raw.strip():
            try:
                body = parse_json(raw)
            except (ValueError, RecursionError):
                raise BadRequest("The request body must be a JSON object.") from None
        if not is_record(body) or not body.get("source") or not body.get("query"):
            return json_response({"error": 'Request body must include "source" and "query" fields.', "errorCode": "invalid_argument"}, 400)
        if not isinstance(body["source"], str) or not isinstance(body["query"], str):
            raise BadRequest('"source" and "query" must be strings.')
        parameters = optional_parameters(body.get("parameters"))
        request_id = optional_request_id(body.get("requestId"))
        statement = body.get("statement")
        if statement is not None and statement != "all" and not (
            isinstance(statement, (int, float)) and not isinstance(statement, bool) and is_finite(statement)
            and statement == int(statement) and statement >= 0
        ):
            raise BadRequest('"statement" must be "all" or the number of a statement.')
        for flag in ("confirmWrites", "confirmed"):
            if body.get(flag) is not None and not isinstance(body[flag], bool):
                raise BadRequest(f'"{flag}" must be a boolean.')
        if body.get("confirmationToken") is not None and not isinstance(body["confirmationToken"], str):
            raise BadRequest('"confirmationToken" must be a string.')
        call = {
            "source": body["source"],
            "query": body["query"],
            "parameters": parameters,
            "request_id": request_id,
            "statement": int(statement) if isinstance(statement, (int, float)) else statement,
            "confirmation_token": body.get("confirmationToken"),
            "parameter_types": optional_parameter_types(body.get("parameterTypes")),
        }
        result = await run_watched(request, lambda run: executor.execute_async(call, caller_of(request), run))
        code = result.error_code
        if code == "forbidden":
            return json_response({"error": result.error, "errorCode": "forbidden"}, 403)
        if code == "rate_limited":
            return json_response({"error": result.error, "errorCode": "rate_limited"}, 429)
        if code == "duplicate_request":
            return json_response({"error": result.error, "errorCode": code}, 409)
        return json_response(to_wire(result))

    router.add_api_route("/execute", route(execute), methods=["POST"])

    async def explain(request: Request) -> Response:
        body = await body_of(request)
        call = DataExplorerExplainRequest(
            source=require_string(body.get("source"), "source"),
            query=require_string(body.get("query"), "query", 2**62),
            parameters=optional_parameters(body.get("parameters")),
            parameter_types=optional_parameter_types(body.get("parameterTypes")),
            request_id=optional_request_id(body.get("requestId")),
        )
        result = await run_watched(request, lambda run: executor.explain(call, caller_of(request), run))
        if is_failure(result):
            return send_post_failure(result)
        return json_response(to_wire(result))

    router.add_api_route("/explain", route(explain), methods=["POST"])

    async def cancel(request: Request) -> Response:
        body = await body_of(request)
        request_id = require_string(body.get("requestId"), "requestId", MAX_REQUEST_ID_LENGTH)
        if not executor.running.cancel(request_id, caller_of(request)):
            return json_response({"error": "No running request has that id.", "errorCode": "not_found"}, 404)
        return Response(status_code=204)

    router.add_api_route("/cancel", route(cancel), methods=["POST"])

    async def export(request: Request) -> Response:
        body = await body_of(request)
        source = require_string(body.get("source"), "source")
        fmt = body.get("format")
        if not isinstance(fmt, str) or fmt not in DATA_EXPLORER_EXPORT_FORMATS:
            raise BadRequest(f'"format" must be one of {", ".join(DATA_EXPLORER_EXPORT_FORMATS)}.')
        query = None if body.get("query") is None else require_string(body["query"], "query", 2**62)
        obj = None if body.get("object") is None else require_string(body["object"], "object")
        if (query is None) == (obj is None):
            raise BadRequest('Give either "query" or "object" to export.')
        call = DataExplorerExportRequest(
            source=source, query=query, object=obj, parameters=optional_parameters(body.get("parameters")),
            parameter_types=optional_parameter_types(body.get("parameterTypes")),
            request_id=optional_request_id(body.get("requestId")),
        )
        kind = DATA_EXPLORER_EXPORT_TYPES[fmt]
        writer = DataExplorerExportWriter(fmt)
        watcher = DisconnectWatcher(request)
        # A stream the export task fills chunk by chunk: one item is held at a time, so a slow client slows the export
        # down (the provider waits in ``on_rows``) and nothing keeps the whole result
        queue: asyncio.Queue[tuple[str, Any]] = asyncio.Queue(maxsize=1)

        closed = False

        async def on_rows(columns: Optional[list[str]], rows: list[Any]) -> None:
            if closed:
                raise _ExportAborted()
            text = writer.on_rows(columns, rows)
            if text:
                await queue.put(("chunk", text))
                if closed:
                    # The answer ended while this chunk waited to be taken
                    raise _ExportAborted()

        async def runner() -> None:
            result = await executor.export_rows(call, caller_of(request), DataExplorerRunOptions(signal=watcher.signal), on_rows)
            if not closed:
                await queue.put(("done", result))

        task = asyncio.get_running_loop().create_task(runner())
        streaming = False
        try:
            first_kind, first = await queue.get()
            if first_kind == "done":
                if is_failure(first):
                    return send_post_failure(first)
                max_rows = getattr(registry.get(source).options, "export_max_rows", None) if registry.get(source) else None  # type: ignore[union-attr]
                return _export_response(Response(content=writer.end().encode("utf-8")), kind, source, fmt, max_rows)
            await watcher.stop()
            streaming = True
            max_rows = getattr(registry.get(source).options, "export_max_rows", None) if registry.get(source) else None  # type: ignore[union-attr]

            def close() -> None:
                # The answer ended, was dropped or failed: the export stops with it (not when the generator is
                # collected).  The signal reaches the provider through the executor, which answers and audits the run
                # as cancelled; a chunk still waiting to be taken is dropped so its sender wakes up.
                nonlocal closed
                closed = True
                watcher.signal.set()
                while not queue.empty():
                    queue.get_nowait()

            async def stream() -> Any:
                yield first.encode("utf-8")
                while True:
                    item_kind, item = await queue.get()
                    if item_kind == "chunk":
                        yield item.encode("utf-8")
                        continue
                    # Rows were sent: a failure now ends the stream and breaks the connection, so the download is not a short file
                    if is_failure(item):
                        raise _ExportAborted()
                    tail = writer.end()
                    if tail:
                        yield tail.encode("utf-8")
                    return

            return _export_response(_ExportStream(stream(), close), kind, source, fmt, max_rows)
        finally:
            if not streaming:
                await watcher.stop()
                if not task.done():
                    task.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await task

    router.add_api_route("/export", route(export), methods=["POST"])
    return router


def _export_response(response: Response, kind: dict[str, str], source: str, fmt: str, max_rows: Any) -> Response:
    """The status line and headers of an export that has started."""
    limit = int(max_rows) if max_rows and max_rows > 0 else DEFAULT_EXPORT_MAX_ROWS
    response.headers["Content-Type"] = kind["content_type"]
    response.headers["Content-Disposition"] = f'attachment; filename="{export_file_name(source, fmt)}"'
    response.headers["X-Qcli-Export-Max-Rows"] = str(limit)
    response.headers["Cache-Control"] = "no-store"
    return response
