"""HTTP helpers of the site plugin's routes: the caller of a request, the body readers and the error answers."""

from __future__ import annotations

import functools
import json
from typing import Any, Awaitable, Callable, Optional
from urllib.parse import parse_qs

from qodalis_server.shell_security import forwarded_client_ip
from fastapi import Request, Response
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.formparsers import MultiPartException

from qodalis_server.utils.body_limit import RequestBodyTooLarge, declares_json, read_capped

from .model import StoreConflictError, SiteError
from .service_base import SYSTEM_CALLER, SiteCaller, explorer_caller

#: Key under ``scope["state"]`` where an auth plugin stores the caller (shared with ``qodalis_server.security``).
AUTH_STATE_KEY = "qd_auth"

#: The admin API's JSON body limit (the Node plugin's ``json({ limit: '2mb' })``) and the build upload's (26 MB, after authentication).
JSON_LIMIT = 2 * 1024 * 1024
VERSIONS_LIMIT = 26 * 1024 * 1024


def auth_context(request: Request) -> Any:
    state = request.scope.get("state")
    if isinstance(state, dict):
        return state.get(AUTH_STATE_KEY)
    return getattr(state, AUTH_STATE_KEY, None) if state is not None else None


def client_ip(request: Request) -> Optional[str]:
    """The visitor's address as the server resolves it everywhere (``X-Forwarded-For`` behind the trusted proxy hop of the
    ``trust_proxy`` setting, else the socket peer), the way Node uses ``req.ip``."""
    trusted = getattr(getattr(request.app, "state", None), "qd_trust_proxy_hops", False)
    forwarded = forwarded_client_ip(request.headers, trusted)
    if forwarded:
        return forwarded
    return request.client.host if request.client else None


def request_host_of(request: Request) -> Optional[str]:
    """The plain host a request arrived on (the ``Host`` header, or ``X-Forwarded-Host`` behind a trusted proxy), as the site middleware reads it."""
    from .serve import request_hostname

    return request_hostname(request.scope).rstrip(".") or None


def caller_of(request: Request) -> SiteCaller:
    """The signed-in user with their permissions, or (a server without sign-in) one who may do everything."""
    ctx = auth_context(request)
    ip = client_ip(request)
    if ctx is None:
        return SiteCaller(name=SYSTEM_CALLER.name, user_id=None, signed_in=False, can=SYSTEM_CALLER.can, ip=ip)
    user = getattr(ctx, "user", None)
    name = getattr(user, "name", None) if user is not None else getattr(ctx, "user_name", None)
    user_id = getattr(user, "id", None) if user is not None else getattr(ctx, "user_id", None)
    can = getattr(ctx, "can", None)
    allow = (lambda permission: bool(can(permission))) if callable(can) else (lambda permission: False)
    return SiteCaller(name=name or None, user_id=str(user_id) if user_id else None, signed_in=True, can=allow, ip=ip,
                      explorer=explorer_caller(str(user_id) if user_id else None, name or None, allow, ip))


def error_response(err: SiteError) -> JSONResponse:
    body: dict[str, Any] = {"error": err.message, "code": err.code}
    if err.field:
        body["field"] = err.field
    if err.extra:
        body.update(err.extra)
    return JSONResponse(body, status_code=err.status)


def too_large() -> JSONResponse:
    return JSONResponse({"error": "the body is too large", "code": "too_large"}, status_code=413)


def bad_json() -> JSONResponse:
    return JSONResponse({"error": "the body is not valid JSON", "code": "invalid"}, status_code=400)


class _Refused(Exception):
    def __init__(self, response: Response) -> None:
        self.response = response


def guarded(fn: Callable[..., Awaitable[Any]]) -> Callable[..., Awaitable[Any]]:
    """Answers a refused request (:class:`SiteError`, an over-large or malformed body) as the Node plugin does."""

    @functools.wraps(fn)
    async def wrapper(*args: Any, **kwargs: Any) -> Any:
        try:
            return await fn(*args, **kwargs)
        except SiteError as err:
            return error_response(err)
        except RequestBodyTooLarge:
            return too_large()
        except _Refused as refused:
            return refused.response
        except StoreConflictError:
            return JSONResponse({"error": "the same record exists already; try again", "code": "conflict"}, status_code=409)
        except Exception as err:  # noqa: BLE001
            from .db_errors import is_deadlock, is_unique_violation

            if is_deadlock(err):
                return JSONResponse({"error": "the database was busy with another change; nothing was saved, try again", "code": "conflict"}, status_code=409)
            if is_unique_violation(err):
                return JSONResponse({"error": "the same record was created at the same moment; try again", "code": "conflict"}, status_code=409)
            raise

    return wrapper


async def json_body(request: Request, limit: int = JSON_LIMIT) -> Any:
    """The JSON body (``express.json`` rules): an empty object when the request is not JSON or has no body; objects and
    lists only (anything else is a 400); over ``limit`` bytes a 413."""
    if not declares_json(request):
        return {}
    raw = await read_capped(request, limit)
    if not raw.strip():
        return {}
    try:
        value = json.loads(raw)
    except ValueError:
        raise _Refused(bad_json()) from None
    if not isinstance(value, (dict, list)):
        raise _Refused(bad_json())
    return value


async def _multipart_fields(request: Request, limit: int, parameter_limit: int) -> dict[str, Any]:
    """The text fields of a ``multipart/form-data`` body (what a page's own script sends with ``fetch`` and ``FormData``), as ``{name: str | [str]}``, the same shape
    and the same checks as a urlencoded body: the robot trap, ``_t``, ``_page`` and ``_block`` must be read from either.  A file part or a body that cannot be read is
    a 400 (never an empty body, which would let a filled trap through); more fields than ``parameter_limit`` is as too large as in a urlencoded body."""
    raw = await read_capped(request, limit)
    sent = False

    async def receive() -> dict[str, Any]:
        nonlocal sent
        if sent:
            return {"type": "http.disconnect"}
        sent = True
        return {"type": "http.request", "body": raw, "more_body": False}

    try:
        form = await Request(request.scope, receive).form(max_files=0, max_fields=parameter_limit, max_part_size=limit)
    except (MultiPartException, StarletteHTTPException) as err:  # starlette turns a MultiPartException into a 400 HTTPException
        if "too many fields" in str(getattr(err, "detail", None) or getattr(err, "message", None) or err).lower():
            raise RequestBodyTooLarge() from None
        raise SiteError("the form body cannot be read", 400, None, "invalid_body") from None
    out: dict[str, Any] = {}
    for key, value in form.multi_items():
        if not isinstance(value, str):
            raise SiteError("the form body cannot be read", 400, None, "invalid_body")
        out[key] = [*out[key], value] if isinstance(out.get(key), list) else ([out[key], value] if key in out else value)
    return out


async def form_body(request: Request, limit: int, parameter_limit: int = 200) -> dict[str, Any]:
    """A form body (``application/x-www-form-urlencoded`` or ``multipart/form-data``) as ``{name: str | [str]}``; a JSON object is taken as it is (the server's JSON
    parser does the same for Node); ``{}`` for any other type."""
    if declares_json(request):
        value = await json_body(request, limit)
        return value if isinstance(value, dict) else {}
    kind = str(request.headers.get("content-type", "")).split(";", 1)[0].strip().lower()
    if kind == "multipart/form-data":
        return await _multipart_fields(request, limit, parameter_limit)
    if kind != "application/x-www-form-urlencoded":
        return {}
    raw = await read_capped(request, limit)
    try:
        pairs = parse_qs(raw.decode("utf-8", "replace"), keep_blank_values=True, max_num_fields=parameter_limit + 1)
    except ValueError:  # more fields than the parser allows
        raise RequestBodyTooLarge() from None
    if sum(len(v) for v in pairs.values()) > parameter_limit:
        raise RequestBodyTooLarge()
    return {k: (v[0] if len(v) == 1 else v) for k, v in pairs.items()}
