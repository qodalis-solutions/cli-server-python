"""The saved queries router, mounted by the data explorer router at ``/saved-queries``:

- ``GET /``: the queries the caller may see (``source``, ``q``, ``scope``, ``page``, ``size``) as ``{ items, total }``
- ``POST /``: save a query (201)
- ``GET /{id}``: one query (404 when it is not the caller's to see)
- ``PUT /{id}``: change a query (``version`` is required; 409 ``{ error, current }`` when it changed)
- ``DELETE /{id}``: delete a query (204)
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable, Optional

from fastapi import APIRouter, Request, Response

from .._http import BadRequest, BodyTooLarge, body_of, json_response, parse_json, query_value, read_body
from .._paging import PagingError, parse_page_required
from ..data_explorer_policy import can_use_source
from ..data_explorer_registry import DataExplorerRegistry
from .service import (
    AuditSink,
    SavedQueryError,
    SavedQueryListRequest,
    SavedQueryService,
    SavedQuerySourceView,
)
from .store import DataExplorerSavedQueryStore

SCOPES = ("mine", "shared", "all")
MAX_FILTER_LENGTH = 200


@dataclass
class SavedQueriesOptions:
    """The saved queries of the data explorer routes: the store, read on every request (none: every route under
    ``/saved-queries`` answers 404 and the sources say ``savedQueries: false``), and where their audit entries go."""

    store: Callable[[], Optional[DataExplorerSavedQueryStore]]
    audit: Optional[Callable[[], Optional[AuditSink]]] = None


def source_views(registry: DataExplorerRegistry, caller: Any) -> list[SavedQuerySourceView]:
    """The sources as the service sees them: all registered, each marked usable by the caller's permissions."""
    views: list[SavedQuerySourceView] = []
    for name in registry.names():
        entry = registry.get(name)
        assert entry is not None
        language = entry.options.language
        views.append(SavedQuerySourceView(name=name, language=str(getattr(language, "value", language)), usable=can_use_source(entry.options, caller)))
    return views


def create_saved_queries_router(
    registry: DataExplorerRegistry,
    options: SavedQueriesOptions,
    caller: Optional[Callable[[Request], Any]] = None,
) -> APIRouter:
    """The saved queries router (see the module's doc for the routes)."""
    router = APIRouter()
    state: dict[str, Any] = {"service": None}

    def service_of(store: DataExplorerSavedQueryStore) -> SavedQueryService:
        existing: Optional[SavedQueryService] = state["service"]
        if existing is None or existing.store is not store:
            existing = SavedQueryService(store, lambda who: source_views(registry, who), lambda: options.audit() if options.audit else None)
            state["service"] = existing
        return existing

    def route(handler: Callable[[SavedQueryService, Any, Request], Any]) -> Callable[[Request], Any]:
        async def wrapped(request: Request) -> Response:
            store = options.store()
            if store is None:
                return json_response({"error": "Saved queries are not available on this server.", "errorCode": "not_supported"}, 404)
            try:
                return await handler(service_of(store), caller(request) if caller else None, request)
            except SavedQueryError as err:
                body: dict[str, Any] = {"error": err.message, "errorCode": err.error_code}
                if err.current is not None:
                    body["current"] = err.current.to_wire()
                return json_response(body, err.status)
            except PagingError as err:
                return json_response(err.body(), 400)
            except BadRequest as err:
                return json_response({"error": str(err), "errorCode": "invalid_argument"}, 400)
            except BodyTooLarge as err:
                return json_response({"error": str(err)}, 413)
            except Exception as err:  # noqa: BLE001 - reported to the caller
                return json_response({"error": str(err) or type(err).__name__, "errorCode": "internal_error"}, 500)

        return wrapped

    def text(value: Any, name: str) -> Optional[str]:
        """A query-string value that must be a short string when present (given twice, it is refused, as on the Node server)."""
        if value is None or value == "":
            return None
        if not isinstance(value, str):
            raise SavedQueryError(400, f'"{name}" must be given once.')
        if len(value) > MAX_FILTER_LENGTH:
            raise SavedQueryError(400, f'"{name}" must be a string of at most {MAX_FILTER_LENGTH} characters.')
        return value

    async def list_queries(svc: SavedQueryService, who: Any, request: Request) -> Response:
        params = request.query_params
        page, size = parse_page_required(params)
        scope = text(query_value(params, "scope"), "scope") or "all"
        if scope not in SCOPES:
            raise SavedQueryError(400, '"scope" must be mine, shared or all.')
        items, total = await svc.list(who, SavedQueryListRequest(
            scope=scope, page=page, size=size, source=text(query_value(params, "source"), "source"), q=text(query_value(params, "q"), "q"),
        ))
        return json_response({"items": [q.to_wire() for q in items], "total": total})

    async def create_query(svc: SavedQueryService, who: Any, request: Request) -> Response:
        created = await svc.create(who, await _raw_body(request))
        return json_response(created.to_wire(), 201)

    async def get_query(svc: SavedQueryService, who: Any, request: Request) -> Response:
        return json_response((await svc.get(who, request.path_params["id"])).to_wire())

    async def put_query(svc: SavedQueryService, who: Any, request: Request) -> Response:
        return json_response((await svc.update(who, request.path_params["id"], await _raw_body(request))).to_wire())

    async def delete_query(svc: SavedQueryService, who: Any, request: Request) -> Response:
        await svc.remove(who, request.path_params["id"])
        return Response(status_code=204)

    router.add_api_route("", route(list_queries), methods=["GET"], include_in_schema=False)
    router.add_api_route("/", route(list_queries), methods=["GET"], include_in_schema=False)
    router.add_api_route("", route(create_query), methods=["POST"], include_in_schema=False)
    router.add_api_route("/", route(create_query), methods=["POST"], include_in_schema=False)
    router.add_api_route("/{id}", route(get_query), methods=["GET"], include_in_schema=False)
    router.add_api_route("/{id}", route(put_query), methods=["PUT"], include_in_schema=False)
    router.add_api_route("/{id}", route(delete_query), methods=["DELETE"], include_in_schema=False)
    return router


async def _raw_body(request: Request) -> Any:
    """The JSON body as sent (the service answers a body that is not an object with its own 400)."""
    raw = await read_body(request)
    if not raw.strip():
        return {}
    try:
        return parse_json(raw)
    except (ValueError, RecursionError):
        return None
