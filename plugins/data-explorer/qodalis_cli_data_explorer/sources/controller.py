"""The routes under ``/api/qcli/data-explorer/admin/sources`` (every one needs ``data:admin``; the prefix keeps needing ``data:query``): ``GET /`` paged
``{items, total}`` (``page``, ``size``, ``q``), ``POST /`` (201), ``POST /test``, ``GET|PUT|DELETE /{name}`` (``PUT`` takes ``expectedVersion``; a key it does not name
stays as it was, ``null`` clears it).  Errors are ``{error, code}`` (and ``fields`` for ``invalid``): 400 invalid, 404 not_found, 409 exists, read_only_origin and
version_conflict."""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any, Awaitable, Callable, Optional

from fastapi import APIRouter, Request, Response
from qodalis_cli_server_abstractions.data_explorer_sources import DataExplorerSourceError

from .._http import BadRequest, BodyTooLarge, body_of, json_response, query_value
from .._paging import PagingError, parse_page_required
from .manager import DataExplorerSourceManager

#: The permission that manages sources.
DATA_ADMIN_PERMISSION = "data:admin"

#: What a source takes (``DataExplorerSourceInput``).
_SOURCE_KEYS = ["name", "description", "type", "connection", "readOnly", "timeoutMs", "maxRows", "masking", "maskColumns", "dropColumns", "allowedObjects", "requiredPermissions", "exportPermissions", "audit"]

_STATUS = {"invalid": 400, "exists": 409, "read_only_origin": 409, "version_conflict": 409, "not_found": 404}


@dataclass
class DataExplorerSourcesRouterOptions:
    #: The manager (read on every request: it is made once the connections service started).
    manager: Callable[[], Optional[DataExplorerSourceManager]]
    #: Whether the request's caller holds the permission (an open server answers by its own rule).
    can: Callable[[Request, str], bool]
    #: Tells the audit log what was done (never a credential: a source holds none); awaited.
    audit: Optional[Callable[[Request, str, str], Awaitable[None]]] = None


def create_sources_admin_router(options: DataExplorerSourcesRouterOptions) -> APIRouter:
    router = APIRouter()

    def route(handler: Callable[[Request, DataExplorerSourceManager], Awaitable[Response]]) -> Callable[[Request], Awaitable[Response]]:
        async def wrapped(request: Request) -> Response:
            if not options.can(request, DATA_ADMIN_PERMISSION):
                return json_response({"error": f"forbidden: missing permission {DATA_ADMIN_PERMISSION}", "code": "forbidden"}, 403)
            manager = options.manager()
            if manager is None:
                return json_response({"error": "the data sources are not started yet", "code": "not_ready"}, 503)
            try:
                return await handler(request, manager)
            except DataExplorerSourceError as err:
                body: dict[str, Any] = {"error": str(err), "code": err.code}
                if err.fields:
                    body["fields"] = err.fields
                return json_response(body, _STATUS.get(err.code, 400))
            except PagingError as err:
                return json_response(err.body(), 400)
            except BadRequest:
                return json_response({"error": "the request body must be a JSON object", "code": "invalid"}, 400)
            except BodyTooLarge as err:
                return json_response({"error": str(err)}, 413)
            except Exception:  # noqa: BLE001
                return json_response({"error": "the data sources could not be read or changed", "code": "internal_error"}, 500)

        return wrapped

    async def audited(request: Request, event: str, details: str) -> None:
        if options.audit is not None:
            try:
                await options.audit(request, event, details)
            except Exception:  # noqa: BLE001 - a failing audit never fails the change
                pass

    async def body(request: Request) -> dict[str, Any]:
        try:
            return await body_of(request)
        except BadRequest:
            raise DataExplorerSourceError("invalid", "the request body must be a JSON object") from None

    async def known_body(request: Request, allowed: list[str]) -> dict[str, Any]:
        """The body, a JSON object that holds no key the request does not take (an ignored key would let it look like it worked)."""
        data = await body(request)
        key = next((k for k in data if k not in allowed), None)
        if key is not None:
            raise DataExplorerSourceError("invalid", f"{json.dumps(key, ensure_ascii=False)} is not a field of this request: it takes {', '.join(allowed)}", {key: "is not a field of this request"})
        return data

    async def list_sources(request: Request, manager: DataExplorerSourceManager) -> Response:
        page, size = parse_page_required(request.query_params)
        q = query_value(request.query_params, "q")
        listed = manager.list(page=page, size=size, q=q if isinstance(q, str) else None)
        return json_response({"items": [s.to_json() for s in listed["items"]], "total": listed["total"]})

    async def test_source(request: Request, manager: DataExplorerSourceManager) -> Response:
        data = await known_body(request, ["connection", "type"])
        connection = data.get("connection")
        if not isinstance(connection, str) or not connection.strip():
            raise DataExplorerSourceError("invalid", "connection is required", {"connection": "name the connection to test"})
        wanted = data.get("type")
        result = await manager.test({"connection": connection, **({"type": wanted} if isinstance(wanted, str) and wanted else {})})
        return json_response(result.to_json())

    async def create_source(request: Request, manager: DataExplorerSourceManager) -> Response:
        created = await manager.create(await known_body(request, _SOURCE_KEYS))
        await audited(request, "data_source_created", created.name)
        return json_response(created.to_json(), 201)

    async def get_source(request: Request, manager: DataExplorerSourceManager) -> Response:
        name = request.path_params["name"]
        found = manager.get(name)
        if found is None:
            raise DataExplorerSourceError("not_found", f"no data source named {name}")
        return json_response(found.to_json())

    async def update_source(request: Request, manager: DataExplorerSourceManager) -> Response:
        name = request.path_params["name"]
        data = await known_body(request, [*_SOURCE_KEYS, "expectedVersion"])
        expected = data.pop("expectedVersion", None)
        if isinstance(expected, bool) or not isinstance(expected, int):
            raise DataExplorerSourceError("invalid", "expectedVersion is required", {"expectedVersion": "send the version the edit is based on"})
        if isinstance(data.get("name"), str) and data["name"] != name:
            raise DataExplorerSourceError("invalid", "the name of a source cannot change", {"name": "a source keeps its name"})
        updated = await manager.update(name, data, expected)
        await audited(request, "data_source_updated", updated.name)
        return json_response(updated.to_json())

    async def delete_source(request: Request, manager: DataExplorerSourceManager) -> Response:
        name = request.path_params["name"]
        if not await manager.delete(name):
            raise DataExplorerSourceError("not_found", f"no data source named {name}")
        await audited(request, "data_source_deleted", name)
        return json_response({"deleted": True})

    router.add_api_route("", route(list_sources), methods=["GET"])
    router.add_api_route("/test", route(test_source), methods=["POST"])
    router.add_api_route("", route(create_source), methods=["POST"], status_code=201)
    router.add_api_route("/{name}", route(get_source), methods=["GET"])
    router.add_api_route("/{name}", route(update_source), methods=["PUT"])
    router.add_api_route("/{name}", route(delete_source), methods=["DELETE"])
    return router


__all__ = ["DATA_ADMIN_PERMISSION", "DataExplorerSourcesRouterOptions", "create_sources_admin_router"]
