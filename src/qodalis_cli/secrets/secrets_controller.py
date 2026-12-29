"""``/api/v1/qcli/secrets`` (the gate requires ``secrets:read``; each route checks its own permission): the vault's secrets, its status, writing, deleting,
revealing one value (with a reason, audited), moving plain-text settings in and re-wrapping the keys.  A value is in no answer except ``POST /{name}/reveal``."""

from __future__ import annotations

import math
import time
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable, Optional

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from qodalis_cli_server_abstractions import (
    CLI_SECRET_ON_EXPIRY,
    CLI_SECRET_STATUSES,
    CLI_SECRET_TYPES,
    CliSecretError,
    CliSecretFilter,
    CliSecretInfo,
    CliSecretPut,
    CliSecretSetOptions,
    SecretFieldsError,
    SecretNotFoundError,
    SecretUnreadableError,
    is_valid_secret_name,
)
from qodalis_cli_server_abstractions.js_compat import utf16_length

from ..connections.rate_limit import ActorRateLimit
from ..paging import parse_page_required
from ..security import get_auth_context
from .secret_generate import SECRET_GENERATE_KINDS, generate_secret

SECRETS_READ = "secrets:read"
SECRETS_WRITE = "secrets:write"
SECRETS_REVEAL = "secrets:reveal"
SECRETS_ADMIN = "secrets:admin"


async def _no_plain_text() -> list[dict[str, Any]]:
    return []


async def _no_migrate() -> dict[str, int]:
    return {"moved": 0, "failed": 0}


@dataclass
class CliSecretsApiOptions:
    """What the API and the ``secrets`` command share."""

    secrets: Any
    #: Where the vault keeps its records, as ``status`` says it: ``file``, ``settings-store`` or ``custom``.
    backend: str = "file"
    #: The settings and connections that refer to a secret (``CliSecrets.usages``).
    used_by: Callable[[str], list[dict[str, Any]]] = lambda name: []
    #: Writes an audit entry (set, metadata change, delete, reveal, migrate, rekey); never carries a value.
    audit: Optional[Callable[[Any], Awaitable[None]]] = None
    #: The secret settings that hold plain text.
    plain_text_settings: Callable[[], Awaitable[list[dict[str, Any]]]] = field(default=_no_plain_text)
    #: Moves them into the vault (idempotent).
    migrate: Callable[[], Awaitable[dict[str, int]]] = field(default=_no_migrate)
    #: Whether the caller of a request holds the permission (every one on a server without sign-in, except the admin ones for an anonymous caller).
    can: Optional[Callable[[Request, str], bool]] = None
    #: Whether a caller who is not signed in holds the permission (the same rule as ``can`` without a session): the commands ask it, they have no request.
    anonymous_can: Optional[Callable[[str], bool]] = None
    #: The limit of the reveal routes per caller (default 30 a minute): ``{"max": n, "window_ms": ms}``.
    reveal_rate_limit: Optional[dict[str, float]] = None
    #: The folder the commands read ``--file`` from (``<data_dir>/secrets-input``).
    input_dir: Optional[str] = None
    #: The audit entries about a secret (its name in the details), newest first; without it the activity has no audit part.
    audit_entries: Optional[Callable[[str], Awaitable[list[Any]]]] = None


def secret_audit_entry(event: str, actor: str, details: str) -> Any:
    """The audit entry of a change: the event, who did it and what (a name, a reason), never a value."""
    from qodalis_cli_server_abstractions.audit import AuditEntry

    return AuditEntry(event=event, username=actor, details=details, actor=actor, timestamp=int(time.time() * 1000))


def _iso_of(ms: float) -> str:
    from .secret_expiry import iso_of_ms

    return iso_of_ms(ms)


def _bad(message: str, code: str = "invalid_request", status: int = 400, **extra: Any) -> JSONResponse:
    return JSONResponse({"error": message, "code": code, **extra}, status_code=status)


def _list_item(info: CliSecretInfo, uses: list[dict[str, Any]]) -> dict[str, Any]:
    """A secret as the list shows it: metadata, ``readable``, its state and how many settings and connections use it."""
    return {
        **info.to_dict(),
        "usedBy": {"settings": sum(1 for u in uses if u.get("kind") == "setting"), "connections": sum(1 for u in uses if u.get("kind") == "connection")},
    }


def _fail(err: BaseException) -> JSONResponse:
    """The error of the vault as the API answers it."""
    if isinstance(err, SecretUnreadableError):
        return _bad(str(err), "unreadable", 409)
    if isinstance(err, SecretFieldsError):
        return _bad(str(err), "invalid", 400, fields=err.fields)
    if isinstance(err, CliSecretError):
        status = {"invalid": 400, "scope": 403, "too_large": 413, "not_found": 404}.get(err.code, 409)
        return _bad(str(err), err.code, status)
    raise err


_SORTS = ("name", "updatedAt", "lastUsedAt", "expiresAt")
_METHODS = ["GET", "PUT", "POST", "DELETE", "PATCH"]


def _reveal_details(name: str, field: Optional[str], version: Optional[int], reason: Optional[str]) -> str:
    """What a reveal's audit entry says: the name, the field and version asked for and the reason, never a value."""
    return f"{name}{f' v{version}' if version is not None else ''}{f'#{field}' if field else ''}{f': {reason}' if reason else ''}"


def _js_number(text: str) -> Optional[float]:
    """``Number(text)`` for the plain decimals a version can be (``None`` for ``NaN`` and anything that is not finite)."""
    try:
        if "_" in text or text.strip() == "":
            return None
        n = float(text)
    except ValueError:
        return None
    return n if n == n and n not in (float("inf"), float("-inf")) else None


def create_secrets_router(options: CliSecretsApiOptions) -> APIRouter:
    """``/api/v1/qcli/secrets`` (the gate requires ``secrets:read``; each route checks its own permission).  A secret's name is a path, so its own actions sit
    behind ``/-/`` (``GET /prod/db/-/versions``).  Values are in no answer except the reveal routes."""
    router = APIRouter()
    secrets = options.secrets
    limit = options.reveal_rate_limit or {"max": 30, "window_ms": 60_000}
    reveals = ActorRateLimit(limit["max"], limit["window_ms"])

    def actor_of(request: Request) -> str:
        user = getattr(get_auth_context(request), "user", None)
        return getattr(user, "name", None) or "anonymous"

    async def audit_now(request: Request, event: str, details: str) -> None:
        """Writes the entry and waits; raises when the audit store does."""
        if options.audit is not None:
            await options.audit(secret_audit_entry(event, actor_of(request), details))

    async def audit(request: Request, event: str, details: str) -> None:
        # Waited for (a record exists before the answer) but a failing store never fails the change
        try:
            await audit_now(request, event, details)
        except Exception:  # noqa: BLE001
            pass

    def need(request: Request, permission: str) -> Optional[JSONResponse]:
        if options.can is None or options.can(request, permission):
            return None
        return JSONResponse({"error": f"forbidden: missing permission {permission}", "code": "forbidden"}, status_code=403)

    def slot(request: Request) -> Optional[JSONResponse]:
        """Takes a slot of the reveal limit; the answer (429) when the caller has none."""
        key = actor_of(request)
        if reveals.reserve(key) is not None:
            return None
        retry_after = max(1, math.ceil(reveals.retry_after_ms(key) / 1000))
        response = _bad("too many reveals: wait a moment", "rate_limited", 429, retryAfterSeconds=retry_after)
        response.headers["Retry-After"] = str(retry_after)
        return response

    async def body_of(request: Request) -> dict[str, Any]:
        try:
            body = await request.json()
        except ValueError:
            return {}
        return body if isinstance(body, dict) else {}

    def respond(content: Any, status: int = 200) -> JSONResponse:
        return JSONResponse(content, status_code=status)

    def seal(response: JSONResponse) -> JSONResponse:
        response.headers["Cache-Control"] = "no-store"
        return response

    @router.get("")
    @router.get("/")
    async def list_secrets(request: Request) -> Any:
        if (refused := need(request, SECRETS_READ)) is not None:
            return seal(refused)
        page, size = parse_page_required(request.query_params)
        q = request.query_params
        flt = CliSecretFilter(page=page, size=size)
        if q.get("q"):
            flt.q = q["q"]
        # ``owner=`` (empty) or ``owner=none``: the shared secrets
        if "owner" in q:
            flt.owner = None if q["owner"] in ("", "none") else q["owner"]
        if q.get("managed") in ("true", "false"):
            flt.managed = q["managed"] == "true"
        if "folder" in q:
            flt.folder = q["folder"].strip("/")
        if q.get("direct") == "true":
            flt.direct = True
        if "type" in q:
            if q["type"] not in CLI_SECRET_TYPES:
                return seal(_bad(f"type is one of {', '.join(CLI_SECRET_TYPES)}"))
            flt.type = q["type"]
        if "status" in q:
            if q["status"] not in CLI_SECRET_STATUSES:
                return seal(_bad(f"status is one of {', '.join(CLI_SECRET_STATUSES)}"))
            flt.status = q["status"]
        if q.get("readable") in ("true", "false"):
            flt.readable = q["readable"] == "true"
        if q.get("neverUsed") == "true":
            flt.never_used = True
        if "sort" in q:
            if q["sort"] not in _SORTS:
                return seal(_bad(f"sort is one of {', '.join(_SORTS)}"))
            flt.sort = q["sort"]
        if "dir" in q:
            if q["dir"] not in ("asc", "desc"):
                return seal(_bad("dir is asc or desc"))
            flt.dir = q["dir"]
        result = await secrets.list(flt)
        return seal(respond({"items": [_list_item(i, options.used_by(i.name)) for i in result["items"]], "total": result["total"]}))

    @router.get("/status")
    async def status(request: Request) -> Any:
        if (refused := need(request, SECRETS_READ)) is not None:
            return seal(refused)
        s = secrets.status()
        plain = await options.plain_text_settings()
        return seal(respond({
            "backend": options.backend, "keySource": s.key_source, **({"kid": s.kid} if s.kid else {}),
            "previousKids": list(s.previous_kids), "unreadable": s.unreadable, "needsRekey": s.needs_rekey, "writable": s.writable,
            "plainTextSettings": plain,
        }))

    @router.get("/folders")
    async def folders(request: Request) -> Any:
        if (refused := need(request, SECRETS_READ)) is not None:
            return seal(refused)
        managed = secrets.managed_counts()
        return seal(respond([
            *secrets.folders(),
            {"path": "$settings", "count": managed["settings"], "builtin": "settings"},
            {"path": "$connections", "count": managed["connections"], "builtin": "connections"},
        ]))

    @router.get("/overview")
    async def overview(request: Request) -> Any:
        if (refused := need(request, SECRETS_READ)) is not None:
            return seal(refused)
        plain = await options.plain_text_settings()
        return seal(respond({**secrets.overview(), "plainTextSettings": len(plain), "mounts": []}))

    @router.post("/generate")
    async def generate(request: Request) -> Any:
        if (refused := need(request, SECRETS_WRITE)) is not None:
            return seal(refused)
        body = await body_of(request)
        try:
            # Nothing is stored or logged: the value goes to the caller only
            return seal(respond(generate_secret(body)))
        except CliSecretError as err:
            return seal(_fail(err))

    @router.post("/migrate")
    async def migrate(request: Request) -> Any:
        if (refused := need(request, SECRETS_ADMIN)) is not None:
            return seal(refused)
        try:
            result = await options.migrate()
        except CliSecretError as err:
            return seal(_fail(err))
        await audit(request, "secrets.migrate", f"{result['moved']} moved, {result['failed']} failed")
        return seal(respond(result))

    @router.post("/rekey")
    async def rekey(request: Request) -> Any:
        if (refused := need(request, SECRETS_ADMIN)) is not None:
            return seal(refused)
        try:
            result = await secrets.rekey()
        except CliSecretError as err:
            return seal(_fail(err))
        await audit(request, "secrets.rekey", f"{result['rewrapped']} re-wrapped, {result['unreadable']} unreadable")
        return seal(respond(result))

    def put_of(body: dict[str, Any], by: str) -> Any:
        """The write body, checked: ``value`` or ``fields`` for the content, the metadata, ``expectedVersion`` and ``comment``; the answer (400) when it is not valid."""
        put = CliSecretPut(by=by)
        if "value" in body:
            if not isinstance(body["value"], str):
                return _bad("value is text", "invalid", 400, fields={"value": "must be text"})
            put.value = body["value"]
        if "fields" in body:
            if not isinstance(body["fields"], dict):
                return _bad("fields is an object", "invalid", 400, fields={"fields": "must be an object"})
            put.fields = body["fields"]
        if "type" in body:
            if not isinstance(body["type"], str):
                return _bad("type is text")
            put.type = body["type"]
        if "description" in body:
            if not isinstance(body["description"], str):
                return _bad("description is text")
            put.description = body["description"]
        if "owner" in body:
            if body["owner"] is not None and (not isinstance(body["owner"], str) or not body["owner"]):
                return _bad("owner is a plugin id or null")
            put.owner = body["owner"]
        if "expiresAt" in body:
            if body["expiresAt"] is not None and not isinstance(body["expiresAt"], str):
                return _bad("expiresAt is a date or null", "invalid", 400, fields={"expiresAt": "must be a date or null"})
            put.expires_at = body["expiresAt"]
        if "rotateEveryDays" in body:
            days = body["rotateEveryDays"]
            if days is not None and (isinstance(days, bool) or not isinstance(days, (int, float))):
                return _bad("rotateEveryDays is a number or null", "invalid", 400, fields={"rotateEveryDays": "must be a number or null"})
            put.rotate_every_days = days
        if "onExpiry" in body:
            if not isinstance(body["onExpiry"], str) or body["onExpiry"] not in CLI_SECRET_ON_EXPIRY:
                return _bad("onExpiry is warn or block", "invalid", 400, fields={"onExpiry": f"must be one of {', '.join(CLI_SECRET_ON_EXPIRY)}"})
            put.on_expiry = body["onExpiry"]
        if "comment" in body:
            if not isinstance(body["comment"], str) or utf16_length(body["comment"]) > 200:
                return _bad("comment is text of at most 200 characters")
            put.comment = body["comment"]
        if "expectedVersion" in body:
            v = body["expectedVersion"]
            whole = isinstance(v, int) and not isinstance(v, bool) or (isinstance(v, float) and v.is_integer())
            if not whole or v < 0:
                return _bad("expectedVersion is a whole number")
            put.expected_version = int(v)
        return put

    async def reveal(request: Request, name: str, version: Optional[int], legacy: bool) -> JSONResponse:
        """Reveals a value (the current one, or a version) when the reveal is on record; the value is withheld if it cannot be audited."""
        if (refused := need(request, SECRETS_REVEAL)) is not None:
            return refused
        body = await body_of(request)
        reason_given = body.get("reason") is not None
        reason = body["reason"].strip() if isinstance(body.get("reason"), str) else ""
        if (legacy or reason_given) and (utf16_length(reason) < 3 or utf16_length(reason) > 200):
            return _bad("reason is required: 3 to 200 characters")
        if "field" in body and (not isinstance(body["field"], str) or body["field"] == ""):
            return _bad("field is the name of a field")
        field = body["field"] if isinstance(body.get("field"), str) else None
        info = await secrets.describe(name)
        if info is None:
            return _bad(f"no secret {name}", "not_found", 404)
        if (limited := slot(request)) is not None:
            return limited
        try:
            if version is None:
                value = await secrets.get(name, field)
                if value is None:
                    if not info.readable:
                        raise SecretUnreadableError("unknown_key", info.kid)
                    raise SecretNotFoundError(f"{name} has no field {field}")
            else:
                value = await secrets.reveal_version(name, version, field)
        except CliSecretError as err:
            return _fail(err)
        # The value leaves only when the reveal is on record
        try:
            await audit_now(request, "secrets.reveal", _reveal_details(name, field, version, reason or None))
        except Exception:  # noqa: BLE001
            return _bad("the reveal could not be audited, so the value is not returned", "audit_failed", 500)
        return respond({"value": value})

    @router.api_route("/{path:path}", methods=_METHODS)
    async def one(request: Request, path: str) -> Any:
        segments = path.split("/")
        dash = segments.index("-") if "-" in segments else -1
        name_parts = segments if dash < 0 else segments[:dash]
        action = [] if dash < 0 else segments[dash + 1:]
        legacy_reveal = False
        method = request.method
        # The first-round form: POST /secrets/<name>/reveal with a reason
        if dash < 0 and method == "POST" and len(segments) >= 2 and segments[-1] == "reveal":
            name_parts = segments[:-1]
            action = ["reveal"]
            legacy_reveal = True
        name = "/".join(name_parts)
        known = method in ("GET", "PUT", "DELETE") if not action else True
        if not known:
            return seal(_bad("no such route", "not_found", 404))
        if not is_valid_secret_name(name):
            return seal(_bad("not a valid secret name", "invalid_name"))
        version: Optional[int] = None
        if len(action) >= 2 and action[0] == "versions":
            number = _js_number(action[1])
            if number is None or number != int(number) or number < 1:
                return seal(_bad("a version is a whole number from 1", "invalid_request"))
            version = int(number)

        try:
            # The secret itself
            if not action:
                if method == "GET":
                    if (refused := need(request, SECRETS_READ)) is not None:
                        return seal(refused)
                    info = await secrets.describe(name)
                    if info is None:
                        return seal(_bad(f"no secret {name}", "not_found", 404))
                    return seal(respond({**_list_item(info, []), "usedBy": options.used_by(name)}))
                if method == "PUT":
                    if (refused := need(request, SECRETS_WRITE)) is not None:
                        return seal(refused)
                    put = put_of(await body_of(request), actor_of(request))
                    if isinstance(put, JSONResponse):
                        return seal(put)
                    existing = await secrets.describe(name)
                    if existing is not None and existing.managed:
                        return seal(_bad(f"{name} is managed by the server: change the setting or connection it belongs to", "managed", 409))
                    # What the service says it did decides the audit entry, never a comparison of timestamps
                    info, change = await secrets.put_with_change(name, put)
                    if change == "created":
                        await audit(request, "secrets.create", name)
                    elif change in ("value", "both"):
                        await audit(request, "secrets.set", name)
                    elif change == "metadata":
                        await audit(request, "secrets.update", name)
                    return seal(respond(_list_item(info, []), 200 if existing is not None else 201))
                # DELETE
                if (refused := need(request, SECRETS_WRITE)) is not None:
                    return seal(refused)
                existing = await secrets.describe(name)
                if existing is None:
                    return seal(_bad(f"no secret {name}", "not_found", 404))
                if existing.managed:
                    return seal(_bad(f"{name} is managed by the server: it is removed with the setting or connection it belongs to", "managed", 409))
                uses = options.used_by(name)
                if uses and request.query_params.get("force") != "true":
                    return seal(respond({"error": f"{name} is used by {len(uses)} setting(s) or connection(s)", "code": "in_use", "usedBy": uses}, 409))
                await secrets.delete(name)
                await audit(request, "secrets.delete", f"{name} (forced, used by {len(uses)})" if uses else name)
                return seal(respond({"deleted": True}))

            # The actions behind /-/
            verb = action[0]
            if verb == "reveal" and len(action) == 1 and method == "POST":
                return seal(await reveal(request, name, None, legacy_reveal))
            if verb == "rotate" and len(action) == 1 and method == "POST":
                if (refused := need(request, SECRETS_WRITE)) is not None:
                    return seal(refused)
                body = await body_of(request)
                existing = await secrets.describe(name)
                if existing is None:
                    return seal(_bad(f"no secret {name}", "not_found", 404))
                if existing.managed:
                    return seal(_bad(f"{name} is managed by the server", "managed", 409))
                if "comment" in body and (not isinstance(body["comment"], str) or utf16_length(body["comment"]) > 200):
                    return seal(_bad("comment is text of at most 200 characters", "invalid", 400, fields={"comment": "at most 200 characters"}))
                if "field" in body and not isinstance(body["field"], str):
                    return seal(_bad("field is the name of a field", "invalid", 400, fields={"field": "must be text"}))
                if "generate" in body and not isinstance(body["generate"], dict):
                    return seal(_bad("generate is an object", "invalid", 400, fields={"generate": "must be an object"}))
                if "value" in body and not isinstance(body["value"], str):
                    return seal(_bad("value is text", "invalid", 400, fields={"value": "must be text"}))
                rotation: dict[str, Any] = {k: body[k] for k in ("generate", "value", "field", "comment") if k in body}
                rotation["by"] = actor_of(request)
                info = await secrets.rotate(name, rotation)
                await audit(request, "secrets.rotate", name)
                # Never a value: a generated one is in the vault only
                return seal(respond(_list_item(info, [])))
            if verb == "activity" and len(action) == 1 and method == "GET":
                if (refused := need(request, SECRETS_READ)) is not None:
                    return seal(refused)
                kind = request.query_params.get("kind")
                if kind is not None and kind not in ("audit", "usage"):
                    return seal(_bad("kind is audit or usage"))
                page, size = parse_page_required(request.query_params)
                if await secrets.describe(name) is None:
                    return seal(_bad(f"no secret {name}", "not_found", 404))
                items: list[dict[str, Any]] = []
                if kind != "audit":
                    for u in secrets.usage_of(name):
                        items.append({"kind": "usage", "at": u["lastUsedAt"], "consumer": u["consumer"], "firstUsedAt": u["firstUsedAt"], "lastUsedAt": u["lastUsedAt"], "count": u["count"]})
                if kind != "usage" and options.audit_entries is not None:
                    for e in await options.audit_entries(name):
                        details = str(getattr(e, "details", None) or "")
                        if details != name and not details.startswith((f"{name} ", f"{name}#", f"{name}:")):
                            continue
                        stamp = getattr(e, "timestamp", None)
                        at = _iso_of(stamp if stamp is not None else time.time() * 1000)
                        items.append({"kind": "audit", "at": at, "event": e.event, "actor": getattr(e, "actor", None) or getattr(e, "username", None), "details": details})
                items.sort(key=lambda i: i["at"], reverse=True)
                start = (page - 1) * size
                return seal(respond({"items": items[start:start + size], "total": len(items)}))
            if verb == "versions":
                if len(action) == 1 and method == "GET":
                    if (refused := need(request, SECRETS_READ)) is not None:
                        return seal(refused)
                    page, size = parse_page_required(request.query_params)
                    result = await secrets.versions(name, page, size)
                    return seal(respond({"items": [v.to_dict() for v in result["items"]], "total": result["total"]}))
                if len(action) == 3 and action[2] == "reveal" and method == "POST":
                    return seal(await reveal(request, name, version, False))
                if len(action) == 3 and action[2] == "restore" and method == "POST":
                    if (refused := need(request, SECRETS_WRITE)) is not None:
                        return seal(refused)
                    existing = await secrets.describe(name)
                    if existing is None:
                        return seal(_bad(f"no secret {name}", "not_found", 404))
                    if existing.managed:
                        return seal(_bad(f"{name} is managed by the server", "managed", 409))
                    info = await secrets.restore(name, int(version or 0), CliSecretSetOptions(by=actor_of(request)))
                    await audit(request, "secrets.restore", f"{name} v{version}")
                    return seal(respond(_list_item(info, [])))
                if len(action) == 2 and method == "DELETE":
                    if (refused := need(request, SECRETS_ADMIN)) is not None:
                        return seal(refused)
                    await secrets.delete_version(name, int(version or 0))
                    await audit(request, "secrets.version.delete", f"{name} v{version}")
                    return seal(respond({"deleted": True}))
            return seal(_bad("no such route", "not_found", 404))
        except CliSecretError as err:
            return seal(_fail(err))

    return router
