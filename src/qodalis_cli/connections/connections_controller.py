"""``/api/v1/qcli/connections`` (the gate requires ``connections:read`` for reads and ``connections:write`` for the rest, except ``/choices``, which any of
``connections:read``, ``config:read`` and ``data:admin`` may read): types, connections, defaults, tests.  A secret value is in no answer."""

from __future__ import annotations

import json
import time
from dataclasses import dataclass
from typing import Any, Awaitable, Callable, Optional

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from qodalis_cli_server_abstractions import CliSecretError
from qodalis_cli_server_abstractions.config import CLI_CONNECTION_NAME_PATTERN
from qodalis_cli_server_abstractions.connections import CliConnectionError, CliConnectionTypeDescriptor, CliConnectionUse

from ..paging import parse_page_required
from ..secrets.secret_access import SecretPerson
from ..request_keys import refuse_unknown_keys
from ..security import get_auth_context
from .cli_connections import CliConnections
from .rate_limit import ActorRateLimit
from ..utils.body_limit import declares_json, read_capped

CONNECTIONS_READ = "connections:read"
CONNECTIONS_WRITE = "connections:write"
#: The permissions that may read the names of the connections for a picker.
CONNECTION_CHOICE_PERMISSIONS = (CONNECTIONS_READ, "config:read", "data:admin")

_STATUS = {"invalid": 400, "not_found": 404, "exists": 409, "in_use": 409, "read_only_origin": 409, "default_in_code": 409, "version_conflict": 409}


@dataclass
class CliConnectionsApiOptions:
    """What the API and the ``connections`` command share."""

    connections: CliConnections
    #: Writes an audit entry (create, update, delete, default, test); never carries a value.
    audit: Optional[Callable[[Any], Awaitable[None]]] = None
    #: The limit of the test routes per caller (default 10 per minute): ``{"max", "window_ms"}``.
    rate_limit: Optional[dict[str, Any]] = None
    #: Whether the caller of a request holds the permission (every one on a server without sign-in, except the admin ones for an anonymous caller).
    can: Optional[Callable[[Request, str], bool]] = None
    #: Whether a caller who is not signed in holds the permission (the same rule as ``can`` without a session): the commands ask it, they have no request.
    anonymous_can: Optional[Callable[[str], bool]] = None
    #: Who the rules of the vault judge when a connection points at a shared secret: the person of a request (``None``: of the command being run).  Default: an
    #: administrator (a server without sign-in).
    person_of: Optional[Callable[..., SecretPerson]] = None


def connection_audit_entry(event: str, actor: str, details: str) -> Any:
    """The audit entry of a change: the event, who did it and which connection, never a value."""
    from qodalis_cli_server_abstractions.audit import AuditEntry

    return AuditEntry(event=event, username=actor, details=details, actor=actor, timestamp=int(time.time() * 1000))


def _field_data(f: Any) -> dict[str, Any]:
    """A field as the API shows it: plain data, no functions."""
    out: dict[str, Any] = {
        "key": f.key, "label": f.label or f.key, "description": f.description or "", "type": f.type,
        "default": f.default, "validation": f.validation.to_dict() if f.validation is not None else {},
    }
    if f.placeholder:
        out["placeholder"] = f.placeholder
    if f.advanced:
        out["advanced"] = True
    if getattr(f, "group", None):
        out["group"] = f.group
    if getattr(f, "visible_when", None) is not None:
        out["visibleWhen"] = f.visible_when.to_dict()
    if getattr(f, "endpoint", False):
        out["endpoint"] = True
    return out


#: A field as the API shows it (the secrets API shows the form of a backend the same way).
field_data = _field_data


def _type_data(connections: CliConnections, d: CliConnectionTypeDescriptor) -> dict[str, Any]:
    out: dict[str, Any] = {"id": d.id, "title": d.title, "kind": d.kind}
    if d.dialect:
        out["dialect"] = d.dialect
    out["fields"] = [_field_data(f) for f in d.fields]
    out["testable"] = connections.testable(d.id)
    return out


def _bad(message: str, code: str = "invalid", status: int = 400, **extra: Any) -> JSONResponse:
    return JSONResponse({"error": message, "code": code, **extra}, status_code=status)



def create_connections_router(options: CliConnectionsApiOptions) -> APIRouter:
    router = APIRouter()
    connections = options.connections

    def person_of(request: Request) -> SecretPerson:
        return options.person_of(request) if options.person_of is not None else SecretPerson(admin=True)

    limit = options.rate_limit or {"max": 10, "window_ms": 60_000}
    calls = ActorRateLimit(limit["max"], limit["window_ms"])

    def actor_of(request: Request) -> str:
        user = getattr(get_auth_context(request), "user", None)
        return getattr(user, "name", None) or "anonymous"

    async def audit(request: Request, event: str, details: str) -> None:
        # Waited for (a record exists before the answer) but a failing store never fails the change
        if options.audit is None:
            return
        try:
            await options.audit(connection_audit_entry(event, actor_of(request), details))
        except Exception:  # noqa: BLE001
            pass

    def allowed(request: Request, permission: str) -> bool:
        return options.can is None or options.can(request, permission)

    def need(request: Request, permission: str) -> Optional[JSONResponse]:
        if allowed(request, permission):
            return None
        return _bad(f"forbidden: missing permission {permission}", "forbidden", 403)

    def fail(err: Exception) -> JSONResponse:
        if isinstance(err, CliConnectionError):
            extra: dict[str, Any] = {}
            if err.fields:
                extra["fields"] = err.fields
            if err.used_by:
                extra["usedBy"] = [u.to_json() if hasattr(u, "to_json") else u for u in err.used_by]
            return _bad(str(err), err.code, _STATUS.get(err.code, 400), **extra)
        if isinstance(err, CliSecretError):
            extra = {"fields": {"settings": str(err)}} if err.code == "invalid" else {}
            return _bad(str(err), err.code, 400 if err.code == "invalid" else 403 if err.code == "scope" else 409, **extra)
        raise err

    def name_of(request: Request) -> Any:
        name = str(request.path_params.get("name") or "")
        if not CLI_CONNECTION_NAME_PATTERN.match(name):
            return _bad("not a valid connection name", "invalid", 400, fields={"name": "not a valid connection name"})
        return name

    async def body_of(request: Request) -> dict[str, Any]:
        if not declares_json(request):
            return {}  # as in Node: only application/json is parsed, any other body is an empty one
        try:
            body = json.loads(await read_capped(request))
        except ValueError:
            return {}
        return body if isinstance(body, dict) else {}

    def with_usage(record: Any) -> dict[str, Any]:
        # The counts are the settings and sources that name the connection; an empty setting that falls back to the default is listed in ``usedBy`` of one
        # connection but not counted
        uses = [u for u in connections.used_by(record.name) if not u.implicit]
        out = {
            **record.to_json(),
            "usedBy": {"total": len(uses), "settings": sum(1 for u in uses if u.kind == "setting"), "sources": sum(1 for u in uses if u.kind == "source")},
        }
        if record.is_default and connections.default_in_code(record.kind):
            out["defaultInCode"] = True
        return out

    def seal(response: JSONResponse) -> JSONResponse:
        response.headers["Cache-Control"] = "no-store"
        return response

    def respond(content: Any, status: int = 200) -> JSONResponse:
        return seal(JSONResponse(content, status_code=status))

    def is_object(value: Any) -> bool:
        return isinstance(value, dict)

    @router.get("/types")
    async def types(request: Request) -> Any:
        if (refused := need(request, CONNECTIONS_READ)) is not None:
            return seal(refused)
        return respond([_type_data(connections, d) for d in connections.types()])

    @router.get("/choices")
    async def choices(request: Request) -> Any:
        if not any(allowed(request, p) for p in CONNECTION_CHOICE_PERMISSIONS):
            return seal(_bad(f"forbidden: missing permission {' or '.join(CONNECTION_CHOICE_PERMISSIONS)}", "forbidden", 403))
        kind = request.query_params.get("kind") or None
        types_param = request.query_params.get("types") or ""
        wanted = [t.strip() for t in types_param.split(",") if t.strip()]
        out = []
        for c in connections.list(kind=kind)["items"]:
            if wanted and c.type not in wanted:
                continue
            item: dict[str, Any] = {"name": c.name, "type": c.type, "kind": c.kind}
            if c.description:
                item["description"] = c.description
            item["isDefault"] = c.is_default
            if c.last_test is not None:
                item["lastTest"] = c.last_test.to_json()
            out.append(item)
        return respond(out)

    @router.get("")
    @router.get("/")
    async def list_connections(request: Request) -> Any:
        if (refused := need(request, CONNECTIONS_READ)) is not None:
            return seal(refused)
        page, size = parse_page_required(request.query_params)
        q = request.query_params
        result = connections.list(page=page, size=size, q=q.get("q") or None, kind=q.get("kind") or None, type=q.get("type") or None)
        return respond({"items": [with_usage(r) for r in result["items"]], "total": result["total"]})

    @router.post("/test")
    async def test_unsaved(request: Request) -> Any:
        if (refused := need(request, CONNECTIONS_WRITE)) is not None:
            return seal(refused)
        body = await body_of(request)
        if (unknown := refuse_unknown_keys(body, ["type", "settings", "name"])) is not None:
            return seal(unknown)
        if not isinstance(body.get("type"), str):
            return seal(_bad("type is required", "invalid", 400, fields={"type": "is required"}))
        if body.get("settings") is not None and not is_object(body["settings"]):
            return seal(_bad("settings is an object", "invalid", 400, fields={"settings": "must be an object"}))
        if body.get("name") is not None and not isinstance(body["name"], str):
            return seal(_bad("name is text", "invalid", 400, fields={"name": "must be text"}))
        slot = calls.reserve(actor_of(request))
        if slot is None:
            return seal(_bad("too many tests: try again in a minute", "rate_limited", 429))
        try:
            result = await connections.test({"type": body["type"], "settings": body.get("settings") or {}, **({"name": body["name"]} if isinstance(body.get("name"), str) else {})}, person_of(request))
        except Exception as err:  # noqa: BLE001
            # Settings that fail validation ran nothing: the slot is given back
            if isinstance(err, CliConnectionError) and err.code == "invalid":
                calls.release(actor_of(request), slot)
            return seal(fail(err))
        await audit(request, "connections.test", body["name"] if isinstance(body.get("name"), str) else f"(unsaved {body['type']})")
        return respond(result.to_json())

    @router.get("/{name}")
    async def get_one(request: Request) -> Any:
        if (refused := need(request, CONNECTIONS_READ)) is not None:
            return seal(refused)
        name = name_of(request)
        if isinstance(name, JSONResponse):
            return seal(name)
        record = connections.get(name)
        if record is None:
            return seal(_bad(f"no connection {name}", "not_found", 404))
        out = {**record.to_json(), "usedBy": [u.to_json() for u in connections.used_by(name)]}
        if record.is_default and connections.default_in_code(record.kind):
            out["defaultInCode"] = True
        return respond(out)

    @router.post("")
    @router.post("/")
    async def create(request: Request) -> Any:
        if (refused := need(request, CONNECTIONS_WRITE)) is not None:
            return seal(refused)
        body = await body_of(request)
        if (unknown := refuse_unknown_keys(body, ["name", "type", "description", "settings", "default"])) is not None:
            return seal(unknown)
        if not isinstance(body.get("name"), str):
            return seal(_bad("name is required", "invalid", 400, fields={"name": "is required"}))
        if not isinstance(body.get("type"), str):
            return seal(_bad("type is required", "invalid", 400, fields={"type": "is required"}))
        if body.get("settings") is not None and not is_object(body["settings"]):
            return seal(_bad("settings is an object", "invalid", 400, fields={"settings": "must be an object"}))
        if body.get("description") is not None and not isinstance(body["description"], str):
            return seal(_bad("description is text", "invalid", 400, fields={"description": "must be text"}))
        from qodalis_cli_server_abstractions.connections import CliConnectionInput

        try:
            record = await connections.create(CliConnectionInput(
                name=body["name"], type=body["type"], description=body.get("description") if isinstance(body.get("description"), str) else None,
                settings=body.get("settings") or {}, default=body.get("default") is True,
            ), caller=person_of(request))
        except Exception as err:  # noqa: BLE001
            return seal(fail(err))
        await audit(request, "connections.create", record.name)
        return respond(record.to_json(), 201)

    @router.put("/{name}/default")
    async def set_default(request: Request) -> Any:
        if (refused := need(request, CONNECTIONS_WRITE)) is not None:
            return seal(refused)
        name = name_of(request)
        if isinstance(name, JSONResponse):
            return seal(name)
        try:
            await connections.set_default(name)
        except Exception as err:  # noqa: BLE001
            return seal(fail(err))
        await audit(request, "connections.default", name)
        return respond(connections.get(name).to_json())

    @router.put("/{name}")
    async def update(request: Request) -> Any:
        if (refused := need(request, CONNECTIONS_WRITE)) is not None:
            return seal(refused)
        name = name_of(request)
        if isinstance(name, JSONResponse):
            return seal(name)
        body = await body_of(request)
        if (unknown := refuse_unknown_keys(body, ["description", "settings", "expectedVersion"])) is not None:
            return seal(unknown)
        if body.get("settings") is not None and not is_object(body["settings"]):
            return seal(_bad("settings is an object", "invalid", 400, fields={"settings": "must be an object"}))
        if body.get("description") is not None and not isinstance(body["description"], str):
            return seal(_bad("description is text", "invalid", 400, fields={"description": "must be text"}))
        expected = body.get("expectedVersion")
        if expected is not None and (isinstance(expected, bool) or not isinstance(expected, int)):
            return seal(_bad("expectedVersion is a number", "invalid", 400, fields={"expectedVersion": "must be a number"}))
        current = connections.get(name)
        if current is None:
            return seal(_bad(f"no connection {name}", "not_found", 404))
        try:
            record, restart = await connections.update(
                name, body.get("settings") or {}, expected if expected is not None else current.version,
                description=body["description"] if isinstance(body.get("description"), str) else None, caller=person_of(request),
            )
        except Exception as err:  # noqa: BLE001
            return seal(fail(err))
        await audit(request, "connections.update", name)
        return respond({**record.to_json(), "restartNeeded": [u.to_json() for u in restart]})

    @router.delete("/{name}")
    async def delete(request: Request) -> Any:
        if (refused := need(request, CONNECTIONS_WRITE)) is not None:
            return seal(refused)
        name = name_of(request)
        if isinstance(name, JSONResponse):
            return seal(name)
        try:
            force = request.query_params.get("force") == "true"
            uses = connections.used_by(name)
            if not await connections.delete(name, force=force):
                return seal(_bad(f"no connection {name}", "not_found", 404))
        except Exception as err:  # noqa: BLE001
            return seal(fail(err))
        await audit(request, "connections.delete", f"{name} (forced, used by {len(uses)})" if force and uses else name)
        return respond({"deleted": True})

    @router.post("/{name}/test")
    async def test_stored(request: Request) -> Any:
        if (refused := need(request, CONNECTIONS_WRITE)) is not None:
            return seal(refused)
        name = name_of(request)
        if isinstance(name, JSONResponse):
            return seal(name)
        if connections.get(name) is None:
            return seal(_bad(f"no connection {name}", "not_found", 404))
        if calls.reserve(actor_of(request)) is None:
            return seal(_bad("too many tests: try again in a minute", "rate_limited", 429))
        try:
            result = await connections.test(name)
        except Exception as err:  # noqa: BLE001
            return seal(fail(err))
        await audit(request, "connections.test", name)
        return respond(result.to_json())

    return router
