"""``/api/v1/qcli/secrets`` (the gate requires ``secrets:read``; each route checks its own permission): the vault's secrets, its status, writing, deleting,
revealing one value (with a reason, audited), moving plain-text settings in and re-wrapping the keys.  A value is in no answer except ``POST /{name}/reveal``."""

from __future__ import annotations

import json
import logging
import math
import re
import time
from dataclasses import dataclass, field, replace
from typing import Any, Awaitable, Callable, Optional

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, Response
from qodalis_cli_server_abstractions import (
    CLI_SECRET_ACTIONS,
    CLI_SECRET_ON_EXPIRY,
    CLI_SECRET_STATUSES,
    CLI_SECRET_TYPES,
    CliSecretError,
    CliSecretFilter,
    CliSecretInfo,
    CliSecretMountError,
    CliSecretPut,
    CliSecretSetOptions,
    SecretFieldsError,
    SecretNotFoundError,
    SecretUnreadableError,
    is_valid_secret_environment,
    is_valid_secret_name,
    secret_key,
    split_secret_key,
)
from qodalis_cli_server_abstractions.js_compat import utf16_length

from ..connections.rate_limit import ActorRateLimit
from ..paging import parse_page_required
from ..request_keys import refuse_unknown_keys
from ..security import get_auth_context
from .cli_secrets import SECRET_ROOT_FOLDER
from .secret_access import SecretPerson
from .secret_generate import SECRET_GENERATE_KINDS, generate_secret
from .secret_transfer import SECRET_EXPORT_CONTENT_TYPE, SECRET_EXPORT_MIN_PASSPHRASE, SecretExportFileError, open_export_file, seal_export_file
from .secrets_transfer import TransferPlan, TransferRequestError, apply_transfer, build_import, build_restore, count_rows, items_of_export
from ..utils.body_limit import declares_json, read_capped

_log = logging.getLogger("qcli.secrets")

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
    #: Who the rules of the vault judge: the signed-in person (or the token's owner) of a request, or, without one, of the command being run
    #: (a :class:`~qodalis_cli.secrets.secret_access.SecretPerson`); without it the caller holds ``secrets:admin``.
    caller_person: Optional[Callable[..., Any]] = None
    #: Names for the subjects of rules: the labels of the ids of one kind (``user``, ``group``, ``plugin``, ``flow``, ``token``); an id it cannot resolve is left out.
    #: Read-only, never stored.  ``async (kind, ids) -> {id: label}``.
    subject_labels: Optional[Callable[[str, list[str]], Awaitable[dict[str, str]]]] = None
    #: The environment of this server, as ``GET /environments`` and ``status`` say it.
    environment: Optional[str] = None
    #: The limit of exports per person (default 3 an hour): ``{"max": n, "window_ms": ms}``.
    export_rate_limit: Optional[dict[str, float]] = None
    #: Set by :func:`create_secrets_router`: the limits of exports and of tries at opening a file, shared with the commands: ``{"exports": ActorRateLimit, "openings": ActorRateLimit}``
    #: (take a slot with ``reserve(actor)``, ``retry_after_ms(actor)`` says how long to wait).
    transfer_limits: Optional[dict[str, ActorRateLimit]] = None
    #: Set by :func:`create_secrets_router`: the reveal limit of the routes, shared with the ``secrets reveal`` command.
    reveal_limit: Optional[ActorRateLimit] = None
    #: The external backends' mounts (spec 1b.8); without it the mount routes answer 404 and the overview lists none.
    mounts: Any = None
    #: The limit of the mount test routes per caller (default 10 a minute), like the connection tests: ``{"max": n, "window_ms": ms}``.
    mount_test_rate_limit: Optional[dict[str, float]] = None
    #: Set by :func:`create_secrets_router`: the limit of mount tests, shared with the commands.
    mount_tests: Optional[ActorRateLimit] = None


def secret_audit_entry(event: str, actor: str, details: str) -> Any:
    """The audit entry of a change: the event, who did it and what (a name, a reason), never a value."""
    from qodalis_cli_server_abstractions.audit import AuditEntry

    secret = _secret_of_details(event, details)
    # The secret an entry is about is a field of its own, so the activity of a secret never has to guess it from the text
    if secret:
        properties: Optional[dict[str, Any]] = {"secret": secret}
    else:
        folders = _folders_of_details(event, details)
        properties = {"folders": folders} if folders else None
    return AuditEntry(event=event, username=actor, details=details, actor=actor, timestamp=int(time.time() * 1000), **({"properties": properties} if properties else {}))


#: Events whose details start with the name of the secret they are about (``name``, ``name v3``, ``name#field: reason``, ``name: 2 rule(s)``).
_SECRET_EVENTS = frozenset({
    "secrets.create", "secrets.set", "secrets.update", "secrets.delete", "secrets.rotate", "secrets.rules", "secrets.restore", "secrets.version.delete", "secrets.reveal",
    "secrets.import.item", "secrets.export.item", "secrets.restore.file.item",
})


def _secret_of_details(event: str, details: str) -> Optional[str]:
    """The name at the start of the details of an event of :data:`_SECRET_EVENTS`: up to the first space, without a ``#field`` or a closing ``:``."""
    if event not in _SECRET_EVENTS:
        return None
    token = re.split(r"\s", details, maxsplit=1)[0]
    token = token[:-1] if token.endswith(":") else token
    token = token.split("#")[0]
    return token if is_valid_secret_name(split_secret_key(token)["name"]) else None


def _folders_of_details(event: str, details: str) -> list[str]:
    """The folders a folder event changed the rules of, as far as the secrets below them are concerned: a rules change (``path (rules)``), a delete, and the new path of
    a rename (what is below the old one is below the new one now).  A change of the description is none."""
    if event == "secrets.folder.put":
        return [details[: -len(" (rules)")]] if details.endswith(" (rules)") else []
    if event == "secrets.folder.delete":
        return [details] if details else []
    if event == "secrets.folder.rename":
        m = re.match(r"^.+? -> (.+) \(\d+ renamed\)$", details)
        return [m.group(1)] if m else []
    return []


def folders_of_audit(entry: Any) -> list[str]:
    """The folders an audit entry of a folder event is about (its field, or for an older entry its details)."""
    get = (lambda k: entry.get(k)) if isinstance(entry, dict) else (lambda k: getattr(entry, k, None))
    properties = get("properties")
    field_ = properties.get("folders") if isinstance(properties, dict) else None
    if isinstance(field_, list):
        return [f for f in field_ if isinstance(f, str)]
    return _folders_of_details(str(get("event") or ""), str(get("details") or ""))


async def secret_audit_activity(options: "CliSecretsApiOptions", name: str, person: SecretPerson) -> list[dict[str, Any]]:
    """The audit part of the activity of a secret: the entries about it, and the rule changes of the folders above it, marked ``inherited`` with the folder, for a caller
    who may read that folder."""
    if options.audit_entries is None:
        return []

    def item(e: Any, **extra: Any) -> dict[str, Any]:
        stamp = getattr(e, "timestamp", None)
        return {"kind": "audit", "at": _iso_of(stamp if stamp is not None else time.time() * 1000), "event": e.event, "actor": getattr(e, "actor", None) or getattr(e, "username", None),
                "details": str(getattr(e, "details", None) or ""), **extra}

    items: list[dict[str, Any]] = []
    for e in await options.audit_entries(name):
        if secret_of_audit(e) == name:
            items.append(item(e))
    parts = split_secret_key(name)["name"].split("/")
    for i in range(1, len(parts)):
        folder = "/".join(parts[:i])
        if not options.secrets.permit_folder(folder, person, "read").allowed:
            continue
        for e in await options.audit_entries(folder):
            if folder in folders_of_audit(e):
                items.append(item(e, inherited=True, folder=folder))
    return items


async def _swallow(awaitable: Awaitable[Any]) -> None:
    """The per-item entries never fail the change that was made (like the entry of the whole)."""
    try:
        await awaitable
    except Exception:  # noqa: BLE001
        pass


async def audit_transfer_items(write: Callable[[str, str], Awaitable[None]], event: str, items: list[dict[str, Any]]) -> None:
    """One audit entry per secret an import, an export or a restore took (``name created``), so the activity of a secret shows it."""
    for i in items:
        await write(event, f"{secret_key(i['name'], i.get('environment'))} {i['what']}")


def secret_of_audit(entry: Any) -> Optional[str]:
    """The secret an audit entry is about: its field, or for an entry written before the field existed the strict reading of its details; never a prefix match."""
    get = (lambda k: entry.get(k)) if isinstance(entry, dict) else (lambda k: getattr(entry, k, None))
    properties = get("properties")
    field_ = properties.get("secret") if isinstance(properties, dict) else None
    if isinstance(field_, str):
        return field_
    return _secret_of_details(str(get("event") or ""), str(get("details") or ""))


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
    if isinstance(err, CliSecretMountError):
        status = {"invalid": 400, "not_found": 404, "unavailable": 503}.get(err.code, 409)
        return _bad(str(err), err.code, status, **({"fields": err.fields} if err.fields else {}))
    if isinstance(err, CliSecretError):
        status = {"invalid": 400, "scope": 403, "forbidden": 403, "too_large": 413, "not_found": 404, "backend": 502}.get(err.code, 409)
        return _bad(str(err), err.code, status)
    # Anything else is ours: answered, never left hanging
    _log.error("secrets: %s", err)
    return JSONResponse({"error": "internal error", "code": "internal"}, status_code=500)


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
    options.reveal_limit = reveals
    # At most 3 exports an hour per person (spec 1b.7) and 20 tries an hour at opening a file (a passphrase cannot be guessed here)
    export_limit = options.export_rate_limit
    exports = ActorRateLimit(export_limit["max"] if export_limit else 3, export_limit["window_ms"] if export_limit else 3_600_000)
    openings = ActorRateLimit(export_limit["max"] * 7 if export_limit else 20, export_limit["window_ms"] if export_limit else 3_600_000)
    # The commands go through the same limits
    options.transfer_limits = {"exports": exports, "openings": openings}
    mount_limit = options.mount_test_rate_limit
    mount_tests = ActorRateLimit(mount_limit["max"] if mount_limit else 10, mount_limit["window_ms"] if mount_limit else 60_000)
    options.mount_tests = mount_tests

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

    def person_of(request: Request) -> SecretPerson:
        """Who the rules judge: the signed-in person (or the token's owner) and whether they hold ``secrets:admin``."""
        if options.caller_person is not None:
            return options.caller_person(request)
        return SecretPerson(admin=True)

    async def mount_as(request: Request, info: dict[str, Any]) -> Optional[dict[str, Any]]:
        return await view_of(request).mount_seen(info)

    def view_of(request: Request) -> Any:
        """The vault as the caller of this request sees it (the rules of the vault, spec 1b.4)."""
        return secrets.for_caller(person_of(request))

    def env_of(request: Request) -> Any:
        """``?env=``: the environment named (``""`` for none), or the answer (400)."""
        raw = request.query_params.get("env")
        if raw is None or raw == "":
            return ""
        if not is_valid_secret_environment(raw):
            return _bad("env is an environment name: lower case letters, digits and - (1 to 32 characters)", "invalid", 400, fields={"env": "must be an environment name"})
        return raw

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

    def take(bucket: ActorRateLimit, request: Request, what: str) -> Optional[JSONResponse]:
        """Takes a slot of a limit; the answer (429) when the caller has none."""
        key = actor_of(request)
        if bucket.reserve(key) is not None:
            return None
        retry_after = max(1, math.ceil(bucket.retry_after_ms(key) / 1000))
        response = _bad(f"too many {what}: wait a while", "rate_limited", 429, retryAfterSeconds=retry_after)
        response.headers["Retry-After"] = str(retry_after)
        return response

    async def body_of(request: Request) -> dict[str, Any]:
        if not declares_json(request):
            return {}  # as in Node: only application/json is parsed, any other body is an empty one
        try:
            body = json.loads(await read_capped(request))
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
        env = env_of(request)
        if isinstance(env, JSONResponse):
            return seal(env)
        if env:
            flt.environment = env
            if q.get("resolved") == "true":
                flt.resolved = True
        result = await view_of(request).list(flt)
        return seal(respond({"items": [_list_item(i, options.used_by(i.name)) for i in result["items"]], "total": result["total"]}))


    @router.get("/status")
    async def status(request: Request) -> Any:
        if (refused := need(request, SECRETS_READ)) is not None:
            return seal(refused)
        s = view_of(request).status()
        plain = await options.plain_text_settings()
        return seal(respond({
            "backend": options.backend, "environment": secrets.environment or None, "keySource": s.key_source, **({"kid": s.kid} if s.kid else {}),
            "previousKids": list(s.previous_kids), "unreadable": s.unreadable, "needsRekey": s.needs_rekey, "writable": s.writable,
            "plainTextSettings": plain,
        }))

    @router.get("/folders")
    async def folders(request: Request) -> Any:
        if (refused := need(request, SECRETS_READ)) is not None:
            return seal(refused)
        managed = secrets.managed_counts()
        return seal(respond([
            *view_of(request).folders(),
            {"path": "$settings", "count": managed["settings"], "builtin": "settings"},
            {"path": "$connections", "count": managed["connections"], "builtin": "connections"},
        ]))

    # Create a folder: the body names the path (the same as PUT on the folder)
    @router.post("/folders")
    async def create_folder(request: Request) -> Any:
        body = await body_of(request)
        path = body.get("path")
        if not isinstance(path, str) or path == "":
            return seal(_bad("path is the path of the folder", "invalid", 400, fields={"path": "is required"}))
        rest = {k: v for k, v in body.items() if k != "path"}
        return seal(await collection(request, ["folders", *path.split("/")], rest, "PUT"))

    @router.get("/environments")
    async def environments(request: Request) -> Any:
        if (refused := need(request, SECRETS_READ)) is not None:
            return seal(refused)
        return seal(respond({"current": secrets.environment or None, "known": secrets.known_environments()}))

    @router.get("/overview")
    async def overview(request: Request) -> Any:
        if (refused := need(request, SECRETS_READ)) is not None:
            return seal(refused)
        plain = await options.plain_text_settings()
        return seal(respond({**view_of(request).overview(), "environment": secrets.environment or None, "environments": secrets.known_environments(), "plainTextSettings": len(plain), "mounts": await shown_summaries(request)}))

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

    # Import (spec 1b.7): the preview and the chosen rows; the content is read, judged and dropped, never logged or kept
    async def import_plan(request: Request, body: dict[str, Any]) -> Any:
        """The plan of an import body, or the answer (400) when the body is not valid."""
        if (unknown := refuse_unknown_keys(body, ["format", "content", "folder", "env", "type", "name", "keepNames", "names", "comment"])) is not None:
            return unknown
        comment = body.get("comment")
        if "comment" in body and (not isinstance(comment, str) or utf16_length(comment) > 200):
            return _bad("comment is text of at most 200 characters", "invalid", 400, fields={"comment": "at most 200 characters"})
        names = body.get("names")
        if "names" in body and (not isinstance(names, list) or any(not isinstance(n, str) for n in names)):
            return _bad("names is a list of names", "invalid", 400, fields={"names": "must be a list of names"})
        return await build_import(view_of(request), body, actor_of(request), comment if isinstance(comment, str) else None)

    @router.post("/import/preview")
    async def import_preview(request: Request) -> Any:
        if (refused := need(request, SECRETS_WRITE)) is not None:
            return seal(refused)
        try:
            plan = await import_plan(request, await body_of(request))
            if isinstance(plan, JSONResponse):
                return seal(plan)
            return seal(respond({"items": plan.rows, "counts": count_rows(plan.rows)}))
        except Exception as err:  # noqa: BLE001
            return seal(_fail(err))

    @router.post("/import")
    async def import_apply(request: Request) -> Any:
        if (refused := need(request, SECRETS_WRITE)) is not None:
            return seal(refused)
        try:
            body = await body_of(request)
            plan = await import_plan(request, body)
            if isinstance(plan, JSONResponse):
                return seal(plan)
            folder = f", folder {body['folder']}" if isinstance(body.get("folder"), str) and body["folder"] else ""
            env = f", environment {body['env']}" if isinstance(body.get("env"), str) and body["env"] else ""
            result = await apply_transfer(view_of(request), plan, body.get("names"))
            await audit(request, "secrets.import", f"{result['created']} created, {result['updated']} updated, {result['same']} unchanged{folder}{env}")
            await _swallow(audit_transfer_items(lambda e, d: audit_now(request, e, d), "secrets.import.item", [{**i, "what": "created" if i["action"] == "create" else "updated"} for i in result["items"] if i["action"] in ("create", "update")]))
            return seal(respond(result))
        except Exception as err:  # noqa: BLE001
            return seal(_fail(err))

    # Export as an encrypted file and restore from one (spec 1b.7): the passphrase is in no log, audit entry or answer
    @router.post("/export")
    async def export_file(request: Request) -> Any:
        if (refused := need(request, SECRETS_ADMIN)) is not None:
            return seal(refused)
        body = await body_of(request)
        if (unknown := refuse_unknown_keys(body, ["paths", "passphrase", "history"])) is not None:
            return seal(unknown)
        passphrase, paths, history = body.get("passphrase"), body.get("paths"), body.get("history")
        fields: dict[str, str] = {}
        if not isinstance(passphrase, str) or utf16_length(passphrase) < SECRET_EXPORT_MIN_PASSPHRASE:
            fields["passphrase"] = f"needs at least {SECRET_EXPORT_MIN_PASSPHRASE} characters"
        elif utf16_length(passphrase) > 1024:
            fields["passphrase"] = "is too long"
        if "paths" in body and (not isinstance(paths, list) or any(not isinstance(p, str) or not is_valid_secret_name(re.sub(r"^/+|/+$", "", p)) for p in paths)):
            fields["paths"] = "must be a list of secret names or folders"
        if "history" in body and not isinstance(history, bool):
            fields["history"] = "must be true or false"
        if fields:
            return seal(_bad("the export needs a passphrase of at least 12 characters", "invalid", 400, fields=fields))
        if (limited := take(exports, request, "exports")) is not None:
            return seal(limited)
        try:
            found = view_of(request).export_items(paths if paths else None, history is True)
            items, skipped = found["items"], found["skipped"]
            if not items:
                return seal(_bad("there is nothing to export", "invalid", 400, fields={"paths": "no secret matches"}))
            plain = json.dumps({"format": 1, "exportedAt": _iso_of(time.time() * 1000), "items": items}, separators=(",", ":"), ensure_ascii=False)
            file = await seal_export_file(plain, passphrase)
            try:
                await audit_now(request, "secrets.export", f"{len(items)} secret(s){f', {skipped} unreadable left out' if skipped else ''}{f', paths {chr(32).join(paths)}' if paths else ''}{', with history' if history is True else ''}")
                await audit_transfer_items(lambda e, d: audit_now(request, e, d), "secrets.export.item", [{"name": str(i["name"]), **({"environment": i["environment"]} if i.get("environment") else {}), "what": "exported"} for i in items])
            except Exception:  # noqa: BLE001
                return seal(_bad("the export could not be audited, so the file is not returned", "audit_failed", 500))
            return seal(Response(content=file, headers={
                "Content-Type": f"{SECRET_EXPORT_CONTENT_TYPE}; charset=utf-8",
                "Content-Disposition": f'attachment; filename="secrets-{_iso_of(time.time() * 1000)[:10]}.qcli"',
                "X-Qcli-Secrets-Count": str(len(items)),
            }))
        except Exception as err:  # noqa: BLE001
            return seal(_fail(err))

    async def open_restore(request: Request, body: dict[str, Any]) -> Any:
        """Opens the file of a restore request: ``(plan, exported_at)``, or the answer; the same answer for a wrong passphrase and for a file that is not one."""
        if (unknown := refuse_unknown_keys(body, ["file", "content", "passphrase", "names", "comment"])) is not None:
            return unknown
        # The Console sends the text of the file as ``content``
        if "file" not in body and "content" in body:
            body["file"] = body["content"]
        file, passphrase, names, comment = body.get("file"), body.get("passphrase"), body.get("names"), body.get("comment")
        fields: dict[str, str] = {}
        if not isinstance(file, (str, dict, list)):
            fields["file"] = "must be the file"
        elif isinstance(file, str) and utf16_length(file) > 2_000_000:
            fields["file"] = "is too large"
        if not isinstance(passphrase, str) or passphrase == "":
            fields["passphrase"] = "is required"
        if "names" in body and (not isinstance(names, list) or any(not isinstance(n, str) for n in names)):
            fields["names"] = "must be a list of names"
        if "comment" in body and (not isinstance(comment, str) or utf16_length(comment) > 200):
            fields["comment"] = "at most 200 characters"
        if fields:
            return _bad("the file and the passphrase are required", "invalid", 400, fields=fields)
        if (limited := take(openings, request, "tries at opening a file")) is not None:
            return limited
        try:
            plain = await open_export_file(file, passphrase)
        except SecretExportFileError as err:
            return _bad(str(err), err.code, 400)
        opened = items_of_export(plain)
        plan = await build_restore(view_of(request), opened["items"], actor_of(request), comment if isinstance(comment, str) else None)
        return plan, opened.get("exportedAt")

    @router.post("/restore/preview")
    async def restore_preview(request: Request) -> Any:
        if (refused := need(request, SECRETS_ADMIN)) is not None:
            return seal(refused)
        try:
            opened = await open_restore(request, await body_of(request))
            if isinstance(opened, JSONResponse):
                return seal(opened)
            plan, exported_at = opened
            counts = count_rows(plan.rows)
            return seal(respond({"items": plan.rows, "counts": counts, "overwrites": counts["update"], "total": len(plan.rows), "historyRestored": False, **({"exportedAt": exported_at} if exported_at else {})}))
        except Exception as err:  # noqa: BLE001
            return seal(_fail(err))

    @router.post("/restore")
    async def restore_apply(request: Request) -> Any:
        if (refused := need(request, SECRETS_ADMIN)) is not None:
            return seal(refused)
        try:
            body = await body_of(request)
            opened = await open_restore(request, body)
            if isinstance(opened, JSONResponse):
                return seal(opened)
            plan, _ = opened
            result = await apply_transfer(view_of(request), plan, body["names"] if "names" in body else None)
            await audit(request, "secrets.restore.file", f"{result['created']} created, {result['updated']} overwritten, {result['same']} unchanged")
            await _swallow(audit_transfer_items(lambda e, d: audit_now(request, e, d), "secrets.restore.file.item", [{**i, "what": "created" if i["action"] == "create" else "overwritten"} for i in result["items"] if i["action"] in ("create", "update")]))
            return seal(respond({**result, "historyRestored": False}))
        except Exception as err:  # noqa: BLE001
            return seal(_fail(err))

    def put_of(body: dict[str, Any], by: str) -> Any:
        """The write body, checked: ``value`` or ``fields`` for the content, the metadata, ``expectedVersion`` and ``comment``; the answer (400) when it is not valid."""
        if (unknown := refuse_unknown_keys(body, ["value", "fields", "type", "description", "owner", "expiresAt", "rotateEveryDays", "onExpiry", "comment", "expectedVersion"])) is not None:
            return unknown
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
        view = view_of(request)
        info = await view.describe(name)
        if info is None:
            return _bad(f"no secret {name}", "not_found", 404)
        if not view.can(name, "reveal"):
            return _bad(f"you may not reveal {split_secret_key(name)['name']}", "forbidden", 403)
        if (limited := slot(request)) is not None:
            return limited
        try:
            if version is None:
                value = await view.get(name, field, True)
                if value is None:
                    if not info.readable:
                        raise SecretUnreadableError("unknown_key", info.kid)
                    raise SecretNotFoundError(f"{name} has no field {field}")
            else:
                value = await view.reveal_version(name, version, field)
        except CliSecretError as err:
            return _fail(err)
        # The value leaves only when the reveal is on record
        try:
            await audit_now(request, "secrets.reveal", _reveal_details(name, field, version, reason or None))
        except Exception:  # noqa: BLE001
            return _bad("the reveal could not be audited, so the value is not returned", "audit_failed", 500)
        return respond({"value": value})

    async def labelled(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """The rules (or one subject) with a read-only ``label`` beside each subject the server can name."""
        if options.subject_labels is None or not items:
            return items
        by_kind: dict[str, list[str]] = {}
        for i in items:
            ids = by_kind.setdefault(i["subject"]["kind"], [])
            if i["subject"]["id"] not in ids:
                ids.append(i["subject"]["id"])
        names: dict[str, dict[str, str]] = {}
        for kind, ids in by_kind.items():
            try:
                names[kind] = await options.subject_labels(kind, ids)
            except Exception:  # noqa: BLE001
                names[kind] = {}
        out: list[dict[str, Any]] = []
        for i in items:
            label = names.get(i["subject"]["kind"], {}).get(i["subject"]["id"])
            out.append({**i, "subject": {**i["subject"], "label": label}} if label else i)
        return out

    async def labelled_access(access: dict[str, Any]) -> dict[str, Any]:
        return {**access, "rules": await labelled(access["rules"])}

    async def folder_detail(request: Request, given: str) -> Optional[dict[str, Any]]:
        """What a folder is as the API shows it."""
        view = view_of(request)
        person = person_of(request)
        path = SECRET_ROOT_FOLDER if given == "" else given
        shown = "" if path == SECRET_ROOT_FOLDER else path
        record = next((f for f in secrets.folder_records() if f["path"] == path), None)
        listed = next((f for f in view.folders() if f["path"] == path), None)
        if record is None and listed is None and path != SECRET_ROOT_FOLDER:
            return None
        if record is not None and listed is None and not secrets.permit_folder(path, person, "read").allowed:
            return None
        rules = await labelled(record.get("rules", []) if record is not None else [])
        inherited = await labelled(secrets.inherited_rules(path))
        out: dict[str, Any] = {"path": shown}
        if record is not None and record.get("description"):
            out["description"] = record["description"]
        out["rules"] = rules
        out["inherit"] = not (record is not None and record.get("inherit") is False)
        out["count"] = view.overview()["total"] if path == SECRET_ROOT_FOLDER else (listed["count"] if listed is not None else 0)
        out["inherited"] = inherited
        if record is not None:
            out["explicit"] = True
            if record.get("createdAt"):
                out["createdAt"] = record["createdAt"]
            if record.get("updatedAt"):
                out["updatedAt"] = record["updatedAt"]
        return out

    async def shown_summaries(request: Request) -> list[dict[str, Any]]:
        """The mounts of the overview: the ones under folders the caller may read, counted from their own view."""
        shown: list[dict[str, Any]] = []
        for m in options.mounts.summaries() if options.mounts is not None else []:
            info = options.mounts.get(m["id"])
            mine = await mount_as(request, info) if info is not None else None
            if mine is not None:
                shown.append({**m, "count": mine["count"]})
        return shown

    async def mount_routes(request: Request, tail: list[str], method: str, body: dict[str, Any]) -> JSONResponse:
        """The routes of the mounts behind ``/-/mounts``: reads need secrets:read, everything else secrets:admin.  No answer holds a value."""
        mounts = options.mounts
        if mounts is None:
            return _bad("no such route", "not_found", 404)

        def label(id_: str) -> str:
            info = mounts.get(id_)
            return f"{id_} ({info['path'] if info else '?'})"

        def not_object(key: str, noun: str) -> Optional[JSONResponse]:
            if body.get(key) is not None and not isinstance(body[key], dict):
                return _bad(f"{key} is {noun}", "invalid", 400, fields={key: "must be an object"})
            return None

        try:
            if len(tail) == 0 and method == "GET":
                if (refused := need(request, SECRETS_READ)) is not None:
                    return refused
                page, size = parse_page_required(request.query_params)
                q = request.query_params.get("q")
                mine = [shown for info in mounts.list(q=q or None)["items"] if (shown := await mount_as(request, info)) is not None]
                start = (page - 1) * size
                return respond({"items": mine[start:start + size], "total": len(mine)})
            if len(tail) == 0 and method == "POST":
                if (refused := need(request, SECRETS_ADMIN)) is not None:
                    return refused
                if (unknown := refuse_unknown_keys(body, ["id", "path", "backend", "description", "settings", "refreshSeconds", "maxStaleSeconds", "readOnly"])) is not None:
                    return unknown
                if "settings" in body and (wrong := not_object("settings", "an object")) is not None:
                    return wrong
                given: dict[str, Any] = {}
                if isinstance(body.get("id"), str):
                    given["id"] = body["id"]
                given["path"] = body.get("path")
                given["backend"] = body.get("backend")
                if isinstance(body.get("description"), str):
                    given["description"] = body["description"]
                given["settings"] = body.get("settings") if body.get("settings") is not None else {}
                for key in ("refreshSeconds", "maxStaleSeconds", "readOnly"):
                    if key in body and body[key] is not None:
                        given[key] = body[key]
                info = await mounts.create(given)
                await audit(request, "secrets.mount.create", label(info["id"]))
                return respond(info, 201)
            if len(tail) == 1 and tail[0] == "test" and method == "POST":
                if (refused := need(request, SECRETS_ADMIN)) is not None:
                    return refused
                if (unknown := refuse_unknown_keys(body, ["backend", "settings", "id"])) is not None:
                    return unknown
                if not isinstance(body.get("backend"), str):
                    return _bad("backend is required", "invalid", 400, fields={"backend": "is required"})
                if "settings" in body and (wrong := not_object("settings", "an object")) is not None:
                    return wrong
                if body.get("id") is not None and not isinstance(body["id"], str):
                    return _bad("id is text", "invalid", 400, fields={"id": "must be text"})
                who = actor_of(request)
                slot_id = mount_tests.reserve(who)
                if slot_id is None:
                    return _bad("too many tests: try again in a minute", "rate_limited", 429, retryAfterSeconds=max(1, math.ceil(mount_tests.retry_after_ms(who) / 1000)))
                try:
                    result = await mounts.test({"backend": body["backend"], "settings": body.get("settings") if body.get("settings") is not None else {}, **({"id": body["id"]} if isinstance(body.get("id"), str) else {})})
                    await audit(request, "secrets.mount.test", body["id"] if isinstance(body.get("id"), str) else f"(unsaved {body['backend']})")
                    return respond(result)
                except CliSecretMountError as err:
                    # Settings that fail validation ran nothing: the slot is given back
                    if err.code == "invalid":
                        mount_tests.release(who, slot_id)
                    raise
            id_ = tail[0] if tail else ""
            if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}", id_):
                return _bad("not a valid mount id", "invalid", 400, fields={"id": "not a valid mount id"})
            if len(tail) == 1 and method == "GET":
                if (refused := need(request, SECRETS_READ)) is not None:
                    return refused
                found = mounts.get(id_)
                info = await mount_as(request, found) if found is not None else None
                return respond(info) if info is not None else _bad(f"there is no mount {id_}", "not_found", 404)
            if len(tail) == 1 and method == "PUT":
                if (refused := need(request, SECRETS_ADMIN)) is not None:
                    return refused
                if (unknown := refuse_unknown_keys(body, ["description", "settings", "refreshSeconds", "maxStaleSeconds", "readOnly", "expectedVersion"])) is not None:
                    return unknown
                current = mounts.get(id_)
                if current is None:
                    return _bad(f"there is no mount {id_}", "not_found", 404)
                if "settings" in body and (wrong := not_object("settings", "an object")) is not None:
                    return wrong
                expected = body.get("expectedVersion")
                if expected is not None and (isinstance(expected, bool) or not isinstance(expected, int)):
                    return _bad("expectedVersion is a number", "invalid", 400, fields={"expectedVersion": "must be a number"})
                patch: dict[str, Any] = {}
                if isinstance(body.get("description"), str):
                    patch["description"] = body["description"]
                if body.get("settings") is not None:
                    patch["settings"] = body["settings"]
                for key in ("refreshSeconds", "maxStaleSeconds", "readOnly"):
                    if key in body and body[key] is not None:
                        patch[key] = body[key]
                info = await mounts.update(id_, patch, expected if isinstance(expected, int) else current["version"])
                await audit(request, "secrets.mount.update", label(id_))
                return respond(info)
            if len(tail) == 1 and method == "DELETE":
                if (refused := need(request, SECRETS_ADMIN)) is not None:
                    return refused
                was = label(id_)
                if not await mounts.delete(id_):
                    return _bad(f"there is no mount {id_}", "not_found", 404)
                await audit(request, "secrets.mount.delete", was)
                return respond({"deleted": True})
            if len(tail) == 2 and tail[1] == "test" and method == "POST":
                if (refused := need(request, SECRETS_ADMIN)) is not None:
                    return refused
                if mounts.get(id_) is None:
                    return _bad(f"there is no mount {id_}", "not_found", 404)
                if (limited := take(mount_tests, request, "tests")) is not None:
                    return limited
                result = await mounts.test(id_)
                await audit(request, "secrets.mount.test", id_)
                return respond(result)
            if len(tail) == 2 and tail[1] == "refresh" and method == "POST":
                if (refused := need(request, SECRETS_ADMIN)) is not None:
                    return refused
                if mounts.get(id_) is None:
                    return _bad(f"there is no mount {id_}", "not_found", 404)
                info = await mounts.refresh(id_)
                await audit(request, "secrets.mount.refresh", id_)
                return respond(info)
        except (CliSecretMountError, CliSecretError) as err:
            return _fail(err)
        return _bad("no such route", "not_found", 404)

    async def collection(request: Request, rest: list[str], body: dict[str, Any], as_method: Optional[str] = None) -> JSONResponse:
        """The routes of the vault as a whole that sit behind ``/-/``: folders and the access check."""
        method = as_method or request.method
        verb, tail = (rest[0] if rest else None), rest[1:]
        try:
            if verb == "access" and len(tail) == 1 and tail[0] == "check" and method == "GET":
                if (refused := need(request, SECRETS_READ)) is not None:
                    return refused
                q = request.query_params
                name = q.get("name") or ""
                if not is_valid_secret_name(name):
                    return _bad("name is the name of a secret", "invalid", 400, fields={"name": "must be a secret name"})
                action = q.get("action") or "read"
                if action not in CLI_SECRET_ACTIONS:
                    return _bad(f"action is one of {', '.join(CLI_SECRET_ACTIONS)}", "invalid", 400, fields={"action": f"must be one of {', '.join(CLI_SECRET_ACTIONS)}"})
                # A secret that is hidden and one that is not there answer alike (an administrator may check a name that is not there yet)
                checked = view_of(request).check_access(name, q.get("subject") or "", action)
                if checked is None:
                    return _bad(f"no secret {name}", "not_found", 404)
                [with_label] = await labelled([{"subject": checked["subject"]}])
                return respond({"name": name, "action": action, **checked, "subject": with_label["subject"]})
            if verb == "backends" and len(tail) == 0 and method == "GET":
                if (refused := need(request, SECRETS_READ)) is not None:
                    return refused
                if options.mounts is None:
                    return respond([])
                from ..connections.connections_controller import field_data

                return respond([
                    {"id": b["id"], "title": b["title"], **({"description": b["description"]} if b.get("description") else {}), "capabilities": b["capabilities"],
                     "fields": [field_data(f) for f in b["settings"]]}
                    for b in options.mounts.backends()
                ])
            if verb == "mounts":
                return await mount_routes(request, tail, method, body)
            if verb == "folders" and len(tail) >= 1:
                renaming = method == "POST" and len(tail) >= 2 and tail[-1] == "rename"
                path = "/".join(tail[:-1] if renaming else tail)
                if renaming:
                    if (refused := need(request, SECRETS_ADMIN)) is not None:
                        return refused
                    if (unknown := refuse_unknown_keys(body, ["to"])) is not None:
                        return unknown
                    to = body.get("to")
                    if not isinstance(to, str) or to == "":
                        return _bad("to is the new path of the folder", "invalid", 400, fields={"to": "is required"})
                    result = await secrets.rename_folder(path, to)
                    await audit(request, "secrets.folder.rename", f"{path} -> {to} ({result['renamed']} renamed)")
                    return respond(result)
                if method == "GET":
                    if (refused := need(request, SECRETS_READ)) is not None:
                        return refused
                    detail = await folder_detail(request, path)
                    return respond(detail) if detail is not None else _bad(f"no folder {path}", "not_found", 404)
                if method == "PUT":
                    if (refused := need(request, SECRETS_WRITE)) is not None:
                        return refused
                    if (unknown := refuse_unknown_keys(body, ["description", "rules", "inherit"])) is not None:
                        return unknown
                    # ``rules: null`` is no change, here and in what is written below
                    rules_change = body.get("rules") is not None or "inherit" in body
                    refusal = view_of(request).folder_change_refusal(path, rules_change)
                    if refusal is not None:
                        return _bad(refusal["message"], "not_found" if refusal["status"] == 404 else "forbidden", refusal["status"])
                    known = any(f["path"] == path for f in secrets.folders())
                    await secrets.put_folder(path, {k: body[k] for k in ("description", "rules", "inherit") if k in body and not (k == "rules" and body[k] is None)})
                    await audit(request, "secrets.folder.put", f"{path} (rules)" if rules_change else path)
                    return respond(await folder_detail(request, path), 200 if known else 201)
                if method == "DELETE":
                    if (refused := need(request, SECRETS_WRITE)) is not None:
                        return refused
                    person = person_of(request)
                    if not any(f["path"] == path for f in secrets.folder_records()) or not secrets.permit_folder(path, person, "read").allowed:
                        return _bad(f"no folder {path}", "not_found", 404)
                    if not secrets.permit_folder(path, person, "admin").allowed:
                        return _bad(f"you may not delete the folder {path}", "forbidden", 403)
                    await secrets.delete_folder(path)
                    await audit(request, "secrets.folder.delete", path)
                    return respond({"deleted": True})
        except CliSecretError as err:
            return _fail(err)
        return _bad("no such route", "not_found", 404)

    @router.api_route("/{path:path}", methods=_METHODS)
    async def one(request: Request, path: str) -> Any:
        return seal(await dispatch(request, path))

    async def dispatch(request: Request, path: str) -> JSONResponse:
        segments = path.split("/")
        method = request.method
        if segments[0] == "-":
            return await collection(request, segments[1:], await body_of(request))
        # The folder routes as the Console writes them: /folders/<path>, the root at /folders/-/root, an action after /-/ (rename)
        if segments[0] == "folders" and len(segments) >= 2:
            tail = segments[1:]
            body = await body_of(request)
            if tail == ["-", "root"]:
                return await collection(request, ["folders", SECRET_ROOT_FOLDER], body)
            if "-" in tail:
                d = tail.index("-")
                if "/".join(tail[d + 1:]) == "rename":
                    return await collection(request, ["folders", *tail[:d], "rename"], body)
                return _bad("no such route", "not_found", 404)
            return await collection(request, ["folders", *tail], body)
        dash = segments.index("-") if "-" in segments else -1
        name_parts = segments if dash < 0 else segments[:dash]
        action = [] if dash < 0 else segments[dash + 1:]
        legacy_reveal = False
        # The first-round form: POST /secrets/<name>/reveal with a reason
        if dash < 0 and method == "POST" and len(segments) >= 2 and segments[-1] == "reveal":
            name_parts = segments[:-1]
            action = ["reveal"]
            legacy_reveal = True
        base_name = "/".join(name_parts)
        known = method in ("GET", "PUT", "DELETE") if not action else True
        if not known:
            return _bad("no such route", "not_found", 404)
        if not is_valid_secret_name(base_name):
            return _bad("not a valid secret name", "invalid_name")
        env = env_of(request)
        if isinstance(env, JSONResponse):
            return env
        # The key of the record the route is about: the secret, or its value in an environment
        name = secret_key(base_name, env or None)
        view = view_of(request)
        version: Optional[int] = None
        if len(action) >= 2 and action[0] == "versions":
            number = _js_number(action[1])
            if number is None or number != int(number) or number < 1:
                return _bad("a version is a whole number from 1", "invalid_request")
            version = int(number)

        try:
            # The secret itself
            if not action:
                if method == "GET":
                    if (refused := need(request, SECRETS_READ)) is not None:
                        return refused
                    info = await view.describe(name)
                    # ``resolved``: an environment without a value of its own answers the base value, marked
                    if info is None and env and request.query_params.get("resolved") == "true":
                        base = await view.describe(base_name)
                        if base is not None:
                            info = replace(base, fallback=True)
                    if info is None:
                        return _bad(f"no secret {name}", "not_found", 404)
                    return respond({**_list_item(info, []), "usedBy": [] if env else options.used_by(name)})
                if method == "PUT":
                    if (refused := need(request, SECRETS_WRITE)) is not None:
                        return refused
                    put = put_of(await body_of(request), actor_of(request))
                    if isinstance(put, JSONResponse):
                        return put
                    existing = await view.describe(name)
                    if existing is not None and existing.managed:
                        return _bad(f"{name} is managed by the server: change the setting or connection it belongs to", "managed", 409)
                    # What the service says it did decides the audit entry, never a comparison of timestamps
                    info, change = await view.put_with_change(name, put)
                    if change == "created":
                        await audit(request, "secrets.create", name)
                    elif change in ("value", "both"):
                        await audit(request, "secrets.set", name)
                    elif change == "metadata":
                        await audit(request, "secrets.update", name)
                    return respond(_list_item(info, []), 200 if existing is not None else 201)
                # DELETE
                if (refused := need(request, SECRETS_WRITE)) is not None:
                    return refused
                existing = await view.describe(name)
                if existing is None:
                    return _bad(f"no secret {name}", "not_found", 404)
                if existing.managed:
                    return _bad(f"{name} is managed by the server: it is removed with the setting or connection it belongs to", "managed", 409)
                uses = [] if env else options.used_by(name)
                if uses and request.query_params.get("force") != "true":
                    return respond({"error": f"{name} is used by {len(uses)} setting(s) or connection(s)", "code": "in_use", "usedBy": uses}, 409)
                await view.delete(name)
                await audit(request, "secrets.delete", f"{name} (forced, used by {len(uses)})" if uses else name)
                return respond({"deleted": True})

            # The actions behind /-/
            verb = action[0]
            if verb == "reveal" and len(action) == 1 and method == "POST":
                return await reveal(request, name, None, legacy_reveal)
            if verb == "rotate" and len(action) == 1 and method == "POST":
                if (refused := need(request, SECRETS_WRITE)) is not None:
                    return refused
                body = await body_of(request)
                if (unknown := refuse_unknown_keys(body, ["generate", "value", "field", "comment"])) is not None:
                    return unknown
                existing = await view.describe(name)
                if existing is None:
                    return _bad(f"no secret {name}", "not_found", 404)
                if existing.managed:
                    return _bad(f"{name} is managed by the server", "managed", 409)
                if "comment" in body and (not isinstance(body["comment"], str) or utf16_length(body["comment"]) > 200):
                    return _bad("comment is text of at most 200 characters", "invalid", 400, fields={"comment": "at most 200 characters"})
                if "field" in body and not isinstance(body["field"], str):
                    return _bad("field is the name of a field", "invalid", 400, fields={"field": "must be text"})
                if "generate" in body and not isinstance(body["generate"], dict):
                    return _bad("generate is an object", "invalid", 400, fields={"generate": "must be an object"})
                if "value" in body and not isinstance(body["value"], str):
                    return _bad("value is text", "invalid", 400, fields={"value": "must be text"})
                rotation: dict[str, Any] = {k: body[k] for k in ("generate", "value", "field", "comment") if k in body}
                rotation["by"] = actor_of(request)
                info = await view.rotate(name, rotation)
                await audit(request, "secrets.rotate", name)
                # Never a value: a generated one is in the vault only
                return respond(_list_item(info, []))
            if verb == "activity" and len(action) == 1 and method == "GET":
                if (refused := need(request, SECRETS_READ)) is not None:
                    return refused
                kind = request.query_params.get("kind")
                if kind is not None and kind not in ("audit", "usage"):
                    return _bad("kind is audit or usage")
                page, size = parse_page_required(request.query_params)
                if await view.describe(name) is None:
                    return _bad(f"no secret {name}", "not_found", 404)
                items: list[dict[str, Any]] = []
                if kind != "audit":
                    for u in secrets.usage_of(base_name):
                        items.append({"kind": "usage", "at": u["lastUsedAt"], "consumer": u["consumer"], "firstUsedAt": u["firstUsedAt"], "lastUsedAt": u["lastUsedAt"], "count": u["count"]})
                if kind != "usage":
                    items.extend(await secret_audit_activity(options, name, person_of(request)))
                items.sort(key=lambda i: i["at"], reverse=True)
                start = (page - 1) * size
                return respond({"items": items[start:start + size], "total": len(items)})
            if verb == "rules" and len(action) == 1 and method == "PUT":
                if (refused := need(request, SECRETS_WRITE)) is not None:
                    return refused
                if env:
                    return _bad("rules belong to the secret, not to one of its environments", "invalid", 400, fields={"env": "rules take no environment"})
                existing = await view.describe(name)
                if existing is None:
                    return _bad(f"no secret {name}", "not_found", 404)
                if existing.managed:
                    return _bad(f"{name} is managed by the server and takes no rules", "managed", 409)
                if not secrets.explicitly_granted(name, person_of(request), "admin", False):
                    return _bad("changing the rules of a secret needs secrets:admin or the admin right on it", "forbidden", 403)
                body = await body_of(request)
                if (unknown := refuse_unknown_keys(body, ["rules", "inherit"])) is not None:
                    return unknown
                if not isinstance(body.get("rules"), list):
                    return _bad("rules is a list", "invalid", 400, fields={"rules": "must be a list"})
                info = await secrets.set_rules(name, body["rules"], body.get("inherit"))
                await audit(request, "secrets.rules", f"{name}: {len(body['rules'])} rule(s){', not inherited' if body.get('inherit') is False else ''}")
                return respond({**_list_item(info, []), "access": await labelled_access(view.readable_access(name, secrets.explain_access(name)))})
            if verb == "access" and len(action) == 1 and method == "GET":
                if (refused := need(request, SECRETS_READ)) is not None:
                    return refused
                access = await view.explain_access(name)
                if access is None:
                    return _bad(f"no secret {name}", "not_found", 404)
                return respond(await labelled_access(access))
            if verb == "versions":
                if len(action) == 1 and method == "GET":
                    if (refused := need(request, SECRETS_READ)) is not None:
                        return refused
                    page, size = parse_page_required(request.query_params)
                    result = await view.versions(name, page, size)
                    return respond({"items": [v.to_dict() for v in result["items"]], "total": result["total"]})
                if len(action) == 3 and action[2] == "reveal" and method == "POST":
                    return await reveal(request, name, version, False)
                if len(action) == 3 and action[2] == "restore" and method == "POST":
                    if (refused := need(request, SECRETS_WRITE)) is not None:
                        return refused
                    existing = await view.describe(name)
                    if existing is None:
                        return _bad(f"no secret {name}", "not_found", 404)
                    if existing.managed:
                        return _bad(f"{name} is managed by the server", "managed", 409)
                    info = await view.restore(name, int(version or 0), CliSecretSetOptions(by=actor_of(request)))
                    await audit(request, "secrets.restore", f"{name} v{version}")
                    return respond(_list_item(info, []))
                if len(action) == 2 and method == "DELETE":
                    if (refused := need(request, SECRETS_ADMIN)) is not None:
                        return refused
                    await view.delete_version(name, int(version or 0))
                    await audit(request, "secrets.version.delete", f"{name} v{version}")
                    return respond({"deleted": True})
            return _bad("no such route", "not_found", 404)
        except CliSecretError as err:
            return _fail(err)

    return router
