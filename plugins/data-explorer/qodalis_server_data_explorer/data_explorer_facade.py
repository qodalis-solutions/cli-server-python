"""The data explorer's operations as one set of functions over raw arguments: what the ``data_*`` MCP tools and the ``data``
server command call (the REST routes share its input rules and refusal statuses, ``data_explorer_input``).  Each function
takes the arguments as a JSON object (the tool's input; the command builds the same object from its flags), checks them
with the one set of rules, runs the executor as the given caller (its permissions, rate limit, allowed objects, masking,
read-only rule, row cap and audit apply) and answers a :class:`DataAnswer`.

It never raises for a refusal or a failure: ``ok`` is false and ``data`` holds ``{ error, errorCode?, ... }``.  A big
integer in an answer is its digits as a string (the wire form).  A statement that changes data runs only with the
``confirmationToken`` of the answer that listed it (``confirmation_required``, ``ok`` false, ``confirmation`` set): there
is no other way.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from typing import Any, Callable, Optional

from qodalis_server_abstractions import (
    DataExplorerObjectsRequest,
    scrub_secrets,
    to_wire,
)

from ._http import BadRequest, is_record, wire_json
from .data_explorer_capabilities import DataExplorerCapabilityExtras
from .data_explorer_controller import schema_table_wire, source_to_wire
from .data_explorer_executor import DataExplorerExecutor, DataExplorerRunOptions
from .data_explorer_export import DATA_EXPLORER_EXPORT_FORMATS, DataExplorerExportWriter
from .data_explorer_input import (
    MAX_BROWSE_PAGE_SIZE,
    MAX_CURSOR_LENGTH,
    MAX_OBJECTS_PAGE_SIZE,
    MAX_RELATIONS_LIMIT,
    MAX_REQUEST_ID_LENGTH,
    REFUSAL_STATUS,
    optional_integer,
    optional_parameter_types,
    optional_parameters,
    optional_request_id,
    optional_string,
    require_string,
)
from .data_explorer_operations import (
    DataExplorerAccessCall,
    DataExplorerBrowseCall,
    DataExplorerExplainRequest,
    DataExplorerExportRequest,
    DataExplorerRelationsCall,
    is_failure,
)
from .data_explorer_policy import missing_permissions
from .data_explorer_registry import DataExplorerRegistry
from .saved_queries.controller import SavedQueriesOptions, source_views
from .saved_queries.service import (
    ANONYMOUS_OWNER,
    SavedQueryError,
    SavedQueryListRequest,
    SavedQueryService,
    can_manage_saved_queries,
)

#: The name the facade is shared under (``context.services.get("data-explorer.facade")``).
DATA_EXPLORER_FACADE_SERVICE = "data-explorer.facade"

#: Rows an export returns as text unless the call asks for fewer or more (the source's own ``export_max_rows`` still applies).
EXPORT_DEFAULT_ROWS = 1000
#: The most rows one export call may return as text.
EXPORT_MAX_ROWS = 10_000

SAVED_SCOPES = ("mine", "shared", "all")

__all__ = [
    "DATA_EXPLORER_FACADE_SERVICE",
    "EXPORT_DEFAULT_ROWS",
    "EXPORT_MAX_ROWS",
    "DataAnswer",
    "DataCall",
    "DataExplorerFacade",
]


def error_code_of_status(status: int) -> str:
    """The ``errorCode`` a failure carries when its route names none: what its HTTP status stands for.  The REST routes answer the same codes (a body
    ``{ error, errorCode }``), so a client tells a failure by its code whether it asked over REST, MCP or the ``data`` command."""
    if status == 400:
        return "invalid_argument"
    if status == 401:
        return "unauthorized"
    if status == 403:
        return "forbidden"
    if status == 404:
        return "not_found"
    if status == 409:
        return "conflict"
    if status == 413:
        return "query_too_long"
    if status == 429:
        return "rate_limited"
    return "internal_error" if status >= 500 else "failed"


class InvalidArgument(Exception):
    """An argument refused by a rule of the facade itself (the shared readers raise :class:`BadRequest`)."""

    def __init__(self, message: str, code: str = "invalid_argument") -> None:
        super().__init__(message)
        self.code = code


@dataclass
class DataAnswer:
    """What an operation answers."""

    #: The operation succeeded (a request that needs confirmation is not a success).
    ok: bool
    #: The HTTP status the REST route answers with.
    status: int
    #: The structured answer (what the MCP tools return as structured content): the REST answer, or ``{ error, errorCode?, ... }``.
    data: dict[str, Any]
    #: The JSON the REST route sends for the same request (equal to ``data`` except for browse, bad arguments, a schema
    #: refusal, a cancel and the refusals of ``/execute``).
    body: Any
    #: The failure's message (scrubbed of credentials), when ``ok`` is false.
    error: Optional[str] = None
    #: The failure's code, when it has one.
    error_code: Optional[str] = None
    #: The executor's result of a query (also when it failed or needs confirmation).
    result: Any = None
    #: Set when the request changes data and was not run: ``{statements: [...], token}``.
    confirmation: Optional[dict[str, Any]] = None


@dataclass
class DataCall:
    """Who calls and how the call stops."""

    caller: Any = None
    #: Set when the call must stop (the client went away, ``data cancel``).
    signal: Optional[asyncio.Event] = None


@dataclass
class DataExplorerFacadeOptions:
    """What the facade reads from the server, on every call (the sources may be added after it is made)."""

    registry: Callable[[], Optional[DataExplorerRegistry]]
    executor: Callable[[], Optional[DataExplorerExecutor]]
    #: The saved queries the server keeps (without it, or while the store is absent, saved queries answer ``not_supported``).
    saved_queries: Optional[SavedQueriesOptions] = None
    #: Who runs the current command (the server's caller of the request in flight); the ``data`` command reads it.
    current_caller: Optional[Callable[[], Any]] = None


def _statement_of(args: dict[str, Any]) -> Any:
    """The statement of a script to run: ``all``, absent or the number of one (from 0)."""
    value = args.get("statement")
    if value is None or value == "all":
        return value
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value != int(value) or value < 0:
        raise InvalidArgument('"statement" must be "all" or the number of a statement, from 0.')
    return int(value)


def _cut_bom(text: str) -> str:
    return text[1:] if text.startswith("﻿") else text


class DataExplorerFacade:
    """The operations.  Make one per server (the sources are read on every call)."""

    def __init__(self, options: DataExplorerFacadeOptions) -> None:
        self._options = options
        self._service: Optional[SavedQueryService] = None

    def current_caller(self) -> Any:
        """The caller of the command in flight, as the server knows it (``None``: an open server or no request)."""
        return self._options.current_caller() if self._options.current_caller is not None else None

    # ── Answers ─────────────────────────────────────────────────────

    @staticmethod
    def _fail(status: int, raw: str, code: Optional[str] = None, extra: Optional[dict[str, Any]] = None, body: Any = None) -> DataAnswer:
        # The one place every failure is made: never a credential of a connection string, and always a code (the route's own, else the one its status stands for)
        error = scrub_secrets(raw)
        code = code or error_code_of_status(status)
        data: dict[str, Any] = {"error": error, "errorCode": code, **(extra or {})}
        return DataAnswer(
            ok=False, status=status, data=data, error=error, error_code=code,
            body=body if body is not None else {"error": error, "errorCode": code},
        )

    @staticmethod
    def _success(data: dict[str, Any], status: int = 200, body: Any = None) -> DataAnswer:
        return DataAnswer(ok=True, status=status, data=data, body=data if body is None else body)

    @classmethod
    def _refusal(cls, failure: Any, verb: str) -> DataAnswer:
        """A refusal of the executor: a GET route answers ``{ error, errorCode? }``, a POST route the same for the statuses
        that have one and ``success: false`` with the source otherwise."""
        code = failure.error_code
        status = REFUSAL_STATUS.get(code) if code else None
        if verb == "get":
            status = status or 400
            body: dict[str, Any] = {"error": failure.error, **({"errorCode": code} if code else {})}
        elif status:
            body = {"error": failure.error, "errorCode": code}
        else:
            status = 200
            body = {"success": False, "source": failure.source, "error": failure.error, **({"errorCode": code} if code else {})}
        # A failure without a code is the database's own error (``query_failed``); the REST body of it carries the message only
        return cls._fail(status, failure.error or "The operation failed", code or "query_failed", {}, wire_json(body))

    async def _guard(self, fn: Callable[[], Any]) -> DataAnswer:
        """Runs an operation: a refused argument and an unexpected error are answers (never raised)."""
        try:
            return await fn()  # type: ignore[no-any-return]
        except InvalidArgument as err:
            return self._fail(400, str(err), err.code, {}, {"error": scrub_secrets(str(err)), "errorCode": err.code})
        except BadRequest as err:
            return self._fail(400, str(err), "invalid_argument", {}, {"error": scrub_secrets(str(err)), "errorCode": "invalid_argument"})
        except SavedQueryError as err:
            current = err.current.to_wire() if err.current is not None else None
            body: dict[str, Any] = {"error": scrub_secrets(err.message), "errorCode": err.error_code}
            if current is not None:
                body["current"] = current
            return self._fail(err.status, err.message, err.error_code, {"status": err.status, **({"current": current} if current is not None else {})}, wire_json(body))
        except asyncio.CancelledError:
            raise
        except Exception as err:  # noqa: BLE001 - reported to the caller
            raw = getattr(err, "error_code", None)
            code = raw if isinstance(raw, str) else "internal_error"
            return self._fail(500, str(err) or type(err).__name__, code, {}, {"error": scrub_secrets(str(err) or type(err).__name__), "errorCode": code})

    def _parts(self) -> Optional[tuple[DataExplorerRegistry, DataExplorerExecutor]]:
        registry = self._options.registry()
        executor = self._options.executor()
        return (registry, executor) if registry is not None and executor is not None else None

    def _unknown_source(self, source: str) -> DataAnswer:
        return self._fail(404, f"Unknown data source: '{source}'", "unknown_source")

    def _operation(self, result: Any, verb: str) -> DataAnswer:
        if is_failure(result):
            return self._refusal(result, verb)
        return self._success(wire_json(to_wire(result)))

    @staticmethod
    def _run(call: DataCall, **extra: Any) -> DataExplorerRunOptions:
        return DataExplorerRunOptions(signal=call.signal, **extra)

    # ── Sources and schema ──────────────────────────────────────────

    async def sources(self, call: DataCall) -> DataAnswer:
        """``GET /sources``: the sources the caller may use."""

        async def go() -> DataAnswer:
            registry = self._options.registry()
            store = self._options.saved_queries.store() if self._options.saved_queries is not None else None
            extras = DataExplorerCapabilityExtras(saved_queries=store is not None, manage_saved_queries=store is not None and can_manage_saved_queries(call.caller))
            sources = wire_json([source_to_wire(s) for s in registry.get_sources(call.caller, extras)]) if registry is not None else []
            return self._success({"sources": sources}, 200, sources)

        return await self._guard(go)

    async def schema(self, args: dict[str, Any], call: DataCall) -> DataAnswer:
        """``GET /schema`` without paging: the allowed tables and their columns."""

        async def go() -> DataAnswer:
            source = require_string(args.get("source"), "source")
            parts = self._parts()
            entry = parts[0].get(source) if parts else None
            if entry is None:
                message = f"Unknown data source: '{source}'"
                return self._fail(404, message, "unknown_source", {}, {"error": message, "errorCode": "unknown_source"})
            provider, options = entry
            missing = missing_permissions(getattr(options, "required_permissions", None), call.caller)
            if missing:
                message = f"forbidden: missing permission {', '.join(missing)}"
                return self._fail(403, message, "forbidden", {}, {"error": message, "errorCode": "forbidden"})
            filtered = await parts[0].schema_of(entry)
            if filtered is None:
                message = "Schema introspection is not supported by this data source."
                return self._fail(404, message, "not_supported", {}, {"error": message, "errorCode": "not_supported"})
            return self._success(wire_json({"source": filtered.source, "tables": [schema_table_wire(t) for t in filtered.tables]}))

        return await self._guard(go)

    # ── Objects ─────────────────────────────────────────────────────

    async def objects(self, args: dict[str, Any], call: DataCall) -> DataAnswer:
        """``GET /objects``."""

        async def go() -> DataAnswer:
            source = require_string(args.get("source"), "source")
            request = DataExplorerObjectsRequest(
                namespace=optional_string(args.get("namespace"), "namespace"), q=optional_string(args.get("q"), "q"),
                page=optional_integer(args.get("page"), "page", 1, 1_000_000), size=optional_integer(args.get("size"), "size", 1, MAX_OBJECTS_PAGE_SIZE),
                cursor=optional_string(args.get("cursor"), "cursor", MAX_CURSOR_LENGTH),
            )
            parts = self._parts()
            if parts is None:
                return self._unknown_source(source)
            return self._operation(await parts[1].list_objects(source, request, call.caller, self._run(call)), "get")

        return await self._guard(go)

    async def describe(self, args: dict[str, Any], call: DataCall) -> DataAnswer:
        """``GET /objects/describe``."""

        async def go() -> DataAnswer:
            source = require_string(args.get("source"), "source")
            name = require_string(args.get("object"), "object")
            parts = self._parts()
            if parts is None:
                return self._unknown_source(source)
            return self._operation(await parts[1].describe_object(source, name, call.caller, self._run(call)), "get")

        return await self._guard(go)

    async def browse(self, args: dict[str, Any], call: DataCall) -> DataAnswer:
        """``POST /objects/browse``."""

        async def go() -> DataAnswer:
            source = require_string(args.get("source"), "source")
            name = require_string(args.get("object"), "object")
            sort: Optional[dict[str, Any]] = None
            raw_sort = args.get("sort")
            if raw_sort is not None:
                if not is_record(raw_sort):
                    raise BadRequest('"sort" must be an object with a "field".')
                if raw_sort.get("descending") is not None and not isinstance(raw_sort["descending"], bool):
                    raise BadRequest('"sort.descending" must be a boolean.')
                sort = {"field": require_string(raw_sort.get("field"), "sort.field")}
                if raw_sort.get("descending") is not None:
                    sort["descending"] = raw_sort["descending"]
            request = DataExplorerBrowseCall(
                object=name, page=optional_integer(args.get("page"), "page", 1, 1_000_000),
                size=optional_integer(args.get("size"), "size", 1, MAX_BROWSE_PAGE_SIZE),
                cursor=optional_string(args.get("cursor"), "cursor", MAX_CURSOR_LENGTH), sort=sort,
                request_id=optional_request_id(args.get("requestId")),
            )
            parts = self._parts()
            if parts is None:
                return self._unknown_source(source)
            result = await parts[1].browse_object(source, request, call.caller, self._run(call))
            answer = self._operation(result, "post")
            # REST sends the whole result with ``success`` and a null ``error``
            if not is_failure(result):
                answer.body = wire_json({"success": True, **to_wire(result), "error": None})
            return answer

        return await self._guard(go)

    async def count(self, args: dict[str, Any], call: DataCall) -> DataAnswer:
        """``POST /objects/count``."""

        async def go() -> DataAnswer:
            source = require_string(args.get("source"), "source")
            name = require_string(args.get("object"), "object")
            parts = self._parts()
            if parts is None:
                return self._unknown_source(source)
            return self._operation(await parts[1].count_object(source, name, call.caller, self._run(call)), "post")

        return await self._guard(go)

    async def relations(self, args: dict[str, Any], call: DataCall) -> DataAnswer:
        """``GET /relations``."""

        async def go() -> DataAnswer:
            source = require_string(args.get("source"), "source")
            request = DataExplorerRelationsCall(
                namespace=optional_string(args.get("namespace"), "namespace"), q=optional_string(args.get("q"), "q"),
                limit=optional_integer(args.get("limit"), "limit", 1, MAX_RELATIONS_LIMIT),
            )
            parts = self._parts()
            if parts is None:
                return self._unknown_source(source)
            return self._operation(await parts[1].list_relations(source, request, call.caller, self._run(call)), "get")

        return await self._guard(go)

    async def access(self, args: dict[str, Any], call: DataCall) -> DataAnswer:
        """``GET /access`` (``grants`` and ``roles`` only for a caller with ``data:manage``: the executor decides)."""

        async def go() -> DataAnswer:
            source = require_string(args.get("source"), "source")
            refresh = args.get("refresh")
            if refresh is not None and refresh not in ("", True, False, "true", "false"):
                raise BadRequest('"refresh" must be true or false.')
            request = DataExplorerAccessCall(
                q=optional_string(args.get("q"), "q"), page=optional_integer(args.get("page"), "page", 1, 1_000_000),
                size=optional_integer(args.get("size"), "size", 1, MAX_OBJECTS_PAGE_SIZE), refresh=refresh is True or refresh == "true",
            )
            parts = self._parts()
            if parts is None:
                return self._unknown_source(source)
            return self._operation(await parts[1].describe_access(source, request, call.caller, self._run(call)), "get")

        return await self._guard(go)

    # ── Queries ─────────────────────────────────────────────────────

    async def execute(self, args: dict[str, Any], call: DataCall) -> DataAnswer:
        """``POST /execute``: runs a query or a script.  A statement that changes data is asked about first (``ok`` false,
        ``error_code`` ``confirmation_required``, ``confirmation``) and runs only with the ``confirmationToken`` of that
        answer (the deprecated ``confirmed`` flag is ignored)."""

        async def go() -> DataAnswer:
            source = require_string(args.get("source"), "source")
            query = require_string(args.get("query"), "query", 2**62)
            confirmed = args.get("confirmed")
            if confirmed is not None and not isinstance(confirmed, bool):
                raise InvalidArgument('"confirmed" must be true or false.')
            token = args.get("confirmationToken")
            if token is not None and not isinstance(token, str):
                raise InvalidArgument('"confirmationToken" must be a string.')
            request = {
                "source": source,
                "query": query,
                "parameters": optional_parameters(args.get("parameters")),
                "parameter_types": optional_parameter_types(args.get("parameterTypes")),
                "request_id": optional_request_id(args.get("requestId")),
                "statement": _statement_of(args),
                # Never a write without the token of its own preview
                "confirmation_token": token or None,
            }
            parts = self._parts()
            if parts is None:
                return self._unknown_source(source)
            # ``maxRows`` (not a tool argument): at most this many rows, lower than the source's own cap
            max_rows = optional_integer(args.get("maxRows"), "maxRows", 1, 1_000_000)
            result = await parts[1].execute_async(request, call.caller, self._run(call, **({"max_rows": max_rows} if max_rows is not None else {})))
            data = wire_json(to_wire(result))
            code = result.error_code
            status = 403 if code == "forbidden" else 429 if code == "rate_limited" else 409 if code == "duplicate_request" else 200
            if code in ("forbidden", "rate_limited"):
                body: Any = wire_json({"error": result.error, "errorCode": code})
            elif code == "duplicate_request":
                body = wire_json({"error": result.error, "errorCode": code})
            else:
                body = data
            answer = DataAnswer(ok=bool(result.success), status=status, data=data, body=body, result=result)
            if not result.success:
                answer.error = scrub_secrets(result.error or "Query failed")
                # A failure without a code is the database's own error: ``query_failed`` (the REST answer, the result itself, carries ``success: false`` and the message)
                answer.error_code = code or "query_failed"
            if code == "confirmation_required" and result.confirmation:
                answer.confirmation = data.get("confirmation")
            return answer

        return await self._guard(go)

    async def explain(self, args: dict[str, Any], call: DataCall) -> DataAnswer:
        """``POST /explain``: the plan of one query, without running it."""

        async def go() -> DataAnswer:
            request = DataExplorerExplainRequest(
                source=require_string(args.get("source"), "source"), query=require_string(args.get("query"), "query", 2**62),
                parameters=optional_parameters(args.get("parameters")), parameter_types=optional_parameter_types(args.get("parameterTypes")),
                request_id=optional_request_id(args.get("requestId")),
            )
            parts = self._parts()
            if parts is None:
                return self._unknown_source(request.source)
            return self._operation(await parts[1].explain(request, call.caller, self._run(call)), "post")

        return await self._guard(go)

    async def cancel(self, args: dict[str, Any], call: DataCall) -> DataAnswer:
        """``POST /cancel``: stops a running request of the caller by its ``requestId``."""

        async def go() -> DataAnswer:
            request_id = require_string(args.get("requestId"), "requestId", MAX_REQUEST_ID_LENGTH)
            parts = self._parts()
            if parts is None or not parts[1].running.cancel(request_id, call.caller):
                message = "No running request has that id."
                return self._fail(404, message, "not_found", {}, {"error": message, "errorCode": "not_found"})
            return self._success({"cancelled": True, "requestId": request_id}, 204)

        return await self._guard(go)

    async def export_text(self, args: dict[str, Any], call: DataCall) -> DataAnswer:
        """An export as text: the rows of one query that only reads, or of a whole object, as CSV, JSON or NDJSON, at most
        ``maxRows`` (1 to 10,000, default 1,000; the source's own ``export_max_rows`` and export permission still apply),
        then the run is stopped and the answer says it was cut.  Large exports belong to ``POST /export``, which streams."""

        async def go() -> DataAnswer:
            fmt = args.get("format") or "csv"
            if fmt not in DATA_EXPLORER_EXPORT_FORMATS:
                raise InvalidArgument(f'"format" must be one of {", ".join(DATA_EXPLORER_EXPORT_FORMATS)}.')
            query = None if args.get("query") is None else require_string(args["query"], "query", 2**62)
            obj = None if args.get("object") is None else require_string(args["object"], "object")
            if (query is None) == (obj is None):
                raise InvalidArgument('Give either "query" or "object" to export.')
            cap = optional_integer(args.get("maxRows"), "maxRows", 1, EXPORT_MAX_ROWS) or EXPORT_DEFAULT_ROWS
            source = require_string(args.get("source"), "source")
            request = DataExplorerExportRequest(
                source=source, query=query, object=obj, parameters=optional_parameters(args.get("parameters")),
                parameter_types=optional_parameter_types(args.get("parameterTypes")), request_id=optional_request_id(args.get("requestId")),
            )
            parts = self._parts()
            if parts is None:
                return self._unknown_source(source)

            writer = DataExplorerExportWriter(fmt)
            chunks: list[str] = []
            state = {"rows": 0, "cut": False}
            stop = asyncio.Event()
            follow = asyncio.ensure_future(_follow(call.signal, stop)) if call.signal is not None else None

            async def on_rows(columns: Optional[list[str]], rows: list[Any]) -> None:
                if not rows:
                    return
                room = cap - state["rows"]
                if room <= 0:
                    state["cut"] = True
                    stop.set()
                    return
                if len(rows) > room:
                    state["cut"] = True
                chunks.append(writer.on_rows(columns, rows[:room]))
                state["rows"] += min(len(rows), room)
                if state["cut"]:
                    stop.set()

            try:
                result = await parts[1].export_rows(request, call.caller, DataExplorerRunOptions(signal=stop), on_rows)
            finally:
                if follow is not None:
                    follow.cancel()
            # The run stopped by the cap is not a failure
            if is_failure(result) and not state["cut"]:
                return self._refusal(result, "post")
            chunks.append(writer.end())
            content = _cut_bom("".join(chunks))
            truncated = state["cut"] or bool(getattr(result, "truncated", False))
            return self._success({"source": source, "format": fmt, "rows": state["rows"], "truncated": truncated, "maxRows": cap, "content": content})

        return await self._guard(go)

    # ── Saved queries ───────────────────────────────────────────────

    def _saved_service(self) -> SavedQueryService:
        options = self._options.saved_queries
        store = options.store() if options is not None else None
        registry = self._options.registry()
        if store is None or registry is None or options is None:
            raise InvalidArgument("Saved queries are not available on this server.", "not_supported")
        if self._service is None or self._service.store is not store:
            self._service = SavedQueryService(store, lambda who: source_views(registry, who), lambda: options.audit() if options.audit else None)
        return self._service

    async def saved_list(self, args: dict[str, Any], call: DataCall) -> DataAnswer:
        """``GET /saved-queries``."""

        async def go() -> DataAnswer:
            service = self._saved_service()
            scope = args.get("scope") or "all"
            if scope not in SAVED_SCOPES:
                raise InvalidArgument(f'"scope" must be one of {", ".join(SAVED_SCOPES)}.')
            items, total = await service.list(call.caller, SavedQueryListRequest(
                scope=scope, page=optional_integer(args.get("page"), "page", 1, 1_000_000) or 1,
                size=optional_integer(args.get("size"), "size", 1, 100) or 20,
                source=optional_string(args.get("source"), "source", 200), q=optional_string(args.get("q"), "q", 200),
            ))
            return self._success(wire_json({"items": [q.to_wire() for q in items], "total": total}))

        return await self._guard(go)

    async def saved_get(self, args: dict[str, Any], call: DataCall) -> DataAnswer:
        """``GET /saved-queries/{id}``."""

        async def go() -> DataAnswer:
            query = await self._saved_service().get(call.caller, require_string(args.get("id"), "id", 200))
            return self._success(wire_json(query.to_wire()))

        return await self._guard(go)

    @staticmethod
    def _body_of(args: dict[str, Any]) -> dict[str, Any]:
        """The fields of a create or an update: the id is the path, not the body (an explicit null source stays)."""
        return {k: v for k, v in args.items() if k != "id" and (v is not None or k == "source")}

    async def saved_create(self, args: dict[str, Any], call: DataCall) -> DataAnswer:
        """``POST /saved-queries``."""

        async def go() -> DataAnswer:
            created = await self._saved_service().create(call.caller, self._body_of(args))
            return self._success(wire_json(created.to_wire()), 201)

        return await self._guard(go)

    async def saved_update(self, args: dict[str, Any], call: DataCall) -> DataAnswer:
        """``PUT /saved-queries/{id}`` (``version`` is the one the caller read)."""

        async def go() -> DataAnswer:
            updated = await self._saved_service().update(call.caller, require_string(args.get("id"), "id", 200), self._body_of(args))
            return self._success(wire_json(updated.to_wire()))

        return await self._guard(go)

    async def saved_delete(self, args: dict[str, Any], call: DataCall) -> DataAnswer:
        """``DELETE /saved-queries/{id}``."""

        async def go() -> DataAnswer:
            query_id = require_string(args.get("id"), "id", 200)
            await self._saved_service().remove(call.caller, query_id)
            return self._success({"deleted": True, "id": query_id}, 204)

        return await self._guard(go)

    async def _saved_to_run(self, service: SavedQueryService, args: dict[str, Any], call: DataCall) -> Any:
        """The saved query to run, found by its id or its (exact, case-insensitive) name."""
        who = call.caller
        if args.get("id") is not None:
            return await service.get(who, args["id"])
        name = str(args["name"])[:200]
        wanted = name.strip().lower()
        found, _total = await service.list(who, SavedQueryListRequest(scope="all", page=1, size=100, q=name))
        matches = [q for q in found if q.name.strip().lower() == wanted]
        mine = [q for q in matches if q.owner_id == ((getattr(who, "user_id", None) if who is not None else None) or ANONYMOUS_OWNER)]
        matches = mine or matches
        if not matches:
            raise SavedQueryError(404, "Unknown saved query.")
        if len(matches) > 1:
            raise SavedQueryError(400, f'More than one saved query is called "{name}": run it by "id".', "ambiguous_name")
        return matches[0]

    async def saved_statement(self, args: dict[str, Any], call: DataCall) -> tuple[str, str] | None:
        """The ``(source, query)`` a ``saved_run`` with these arguments would run, found the way it finds it: ``None`` when they cannot be told (no such query,
        not visible to the caller, not tied to a source, no saved queries).  Runs nothing."""
        try:
            if (args.get("id") is None) == (args.get("name") is None):
                return None
            query = await self._saved_to_run(self._saved_service(), args, call)
            source = query.source or (args["source"] if isinstance(args.get("source"), str) and args["source"] else None)
            return (source, query.query) if source else None
        except Exception:  # noqa: BLE001 - whatever refuses the run makes the statement unknown
            return None

    async def saved_run(self, args: dict[str, Any], call: DataCall) -> DataAnswer:
        """Runs a saved query by ``id`` or ``name``, as :meth:`execute` does (the same confirmation rule)."""

        async def go() -> DataAnswer:
            if (args.get("id") is None) == (args.get("name") is None):
                raise InvalidArgument('Give either "id" or "name" of the saved query.')
            service = self._saved_service()
            query = await self._saved_to_run(service, args, call)
            source = query.source or (args["source"] if isinstance(args.get("source"), str) and args["source"] else None)
            if not source:
                raise InvalidArgument('This saved query is not tied to a source: give "source".')
            registry = self._options.registry()
            target = registry.get(source) if registry is not None else None
            if target is not None:
                language = str(getattr(target.options.language, "value", target.options.language))
                if getattr(query, "language", language) != language:
                    raise InvalidArgument(f'This saved query is written in {query.language}, but source "{source}" speaks {language}.')
            given = optional_parameters(args.get("parameters"))
            return await self.execute({**args, "source": source, "query": query.query, "parameters": {**(query.parameters or {}), **(given or {})}}, call)

        return await self._guard(go)


async def _follow(source: asyncio.Event, target: asyncio.Event) -> None:
    """Sets ``target`` when ``source`` is set."""
    await source.wait()
    target.set()
