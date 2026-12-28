"""``/api/v1/qcli/secrets`` (the gate requires ``secrets:read``; each route checks its own permission): the vault's secrets, its status, writing, deleting,
revealing one value (with a reason, audited), moving plain-text settings in and re-wrapping the keys.  A value is in no answer except ``POST /{name}/reveal``."""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable, Optional

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from qodalis_cli_server_abstractions import (
    CLI_SECRET_NAME_PATTERN,
    CliSecretError,
    CliSecretFilter,
    CliSecretInfo,
    CliSecretSetOptions,
)

from ..paging import parse_page_required
from ..security import get_auth_context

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


def secret_audit_entry(event: str, actor: str, details: str) -> Any:
    """The audit entry of a change: the event, who did it and what (a name, a reason), never a value."""
    from qodalis_cli_server_abstractions.audit import AuditEntry

    return AuditEntry(event=event, username=actor, details=details, actor=actor, timestamp=int(time.time() * 1000))


def _bad(message: str, code: str = "invalid_request", status: int = 400) -> JSONResponse:
    return JSONResponse({"error": message, "code": code}, status_code=status)


def _list_item(info: CliSecretInfo, uses: list[dict[str, Any]]) -> dict[str, Any]:
    """A secret as the list shows it: metadata, ``readable`` and how many settings and connections use it."""
    return {
        **info.to_dict(),
        "usedBy": {"settings": sum(1 for u in uses if u.get("kind") == "setting"), "connections": sum(1 for u in uses if u.get("kind") == "connection")},
    }


def _fail(err: CliSecretError) -> JSONResponse:
    status = 400 if err.code == "invalid" else 403 if err.code == "scope" else 409
    return _bad(str(err), err.code, status)


def create_secrets_router(options: CliSecretsApiOptions) -> APIRouter:
    router = APIRouter()
    secrets = options.secrets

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

    def name_of(request: Request) -> Any:
        name = str(request.path_params.get("name") or "")
        if not CLI_SECRET_NAME_PATTERN.match(name):
            return _bad("not a valid secret name", "invalid_name")
        return name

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
        query = request.query_params
        filter = CliSecretFilter(page=page, size=size)
        if query.get("q"):
            filter.q = query["q"]
        # ``owner=`` (empty) or ``owner=none``: the shared secrets
        if "owner" in query:
            filter.owner = None if query["owner"] in ("", "none") else query["owner"]
        if query.get("managed") in ("true", "false"):
            filter.managed = query["managed"] == "true"
        result = await secrets.list(filter)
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

    @router.get("/{name}")
    async def get_one(request: Request) -> Any:
        if (refused := need(request, SECRETS_READ)) is not None:
            return seal(refused)
        name = name_of(request)
        if isinstance(name, JSONResponse):
            return seal(name)
        info = await secrets.describe(name)
        if info is None:
            return seal(_bad(f"no secret {name}", "not_found", 404))
        return seal(respond({**info.to_dict(), "usedBy": options.used_by(name)}))

    @router.put("/{name}")
    async def put_one(request: Request) -> Any:
        if (refused := need(request, SECRETS_WRITE)) is not None:
            return seal(refused)
        name = name_of(request)
        if isinstance(name, JSONResponse):
            return seal(name)
        body = await body_of(request)
        has_value = "value" in body
        value = body.get("value")
        if has_value and not isinstance(value, str):
            return seal(_bad("value is text"))
        if "description" in body and not isinstance(body["description"], str):
            return seal(_bad("description is text"))
        if "owner" in body and body["owner"] is not None and (not isinstance(body["owner"], str) or not body["owner"]):
            return seal(_bad("owner is a plugin id or null"))
        existing = await secrets.describe(name)
        if existing is not None and existing.managed:
            return seal(_bad(f"{name} is managed by the server: change the setting or connection it belongs to", "managed", 409))
        set_options = CliSecretSetOptions()
        if "description" in body:
            set_options.description = body["description"]
        if "owner" in body:
            set_options.owner = body["owner"]
        try:
            if not has_value:
                # Metadata only: the same value, sealed again at the next version
                if existing is None:
                    return seal(_bad("value is required to create a secret"))
                # Nothing to change (the same description and owner): the secret is not sealed again and keeps its version
                if ("description" not in body or body["description"] == (existing.description or "")) and ("owner" not in body or body["owner"] == existing.owner):
                    return seal(respond(existing.to_dict()))
                current = await secrets.get(name)
                if current is None:
                    return seal(_bad(f"{name} cannot be read with this server's keys (it needs {existing.kid})", "unreadable", 409))
                info = await secrets.set(name, current, set_options)
                await audit(request, "secrets.update", name)
                return seal(respond(info.to_dict()))
            info = await secrets.set(name, value, set_options)
        except CliSecretError as err:
            return seal(_fail(err))
        await audit(request, "secrets.set" if existing else "secrets.create", name)
        return seal(respond(info.to_dict(), 200 if existing else 201))

    @router.delete("/{name}")
    async def delete_one(request: Request) -> Any:
        if (refused := need(request, SECRETS_WRITE)) is not None:
            return seal(refused)
        name = name_of(request)
        if isinstance(name, JSONResponse):
            return seal(name)
        existing = await secrets.describe(name)
        if existing is None:
            return seal(_bad(f"no secret {name}", "not_found", 404))
        if existing.managed:
            return seal(_bad(f"{name} is managed by the server: it is removed with the setting or connection it belongs to", "managed", 409))
        uses = options.used_by(name)
        if uses and request.query_params.get("force") != "true":
            return seal(respond({"error": f"{name} is used by {len(uses)} setting(s) or connection(s)", "code": "in_use", "usedBy": uses}, 409))
        try:
            await secrets.delete(name)
        except CliSecretError as err:
            return seal(_fail(err))
        await audit(request, "secrets.delete", f"{name} (forced, used by {len(uses)})" if uses else name)
        return seal(respond({"deleted": True}))

    @router.post("/{name}/reveal")
    async def reveal(request: Request) -> Any:
        if (refused := need(request, SECRETS_REVEAL)) is not None:
            return seal(refused)
        name = name_of(request)
        if isinstance(name, JSONResponse):
            return seal(name)
        body = await body_of(request)
        reason = body["reason"].strip() if isinstance(body.get("reason"), str) else ""
        if len(reason) < 3 or len(reason) > 200:
            return seal(_bad("reason is required: 3 to 200 characters"))
        info = await secrets.describe(name)
        if info is None:
            return seal(_bad(f"no secret {name}", "not_found", 404))
        value = await secrets.get(name)
        if value is None:
            return seal(_bad(f"{name} cannot be read with this server's keys (it needs {info.kid})", "unreadable", 409))
        # The value leaves only when the reveal is on record
        try:
            await audit_now(request, "secrets.reveal", f"{name}: {reason}")
        except Exception:  # noqa: BLE001
            return seal(_bad("the reveal could not be audited, so the value is not returned", "audit_failed", 500))
        return seal(respond({"value": value}))

    return router
