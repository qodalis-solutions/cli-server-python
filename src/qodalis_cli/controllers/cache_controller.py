"""``/api/v1/qcli/cache`` (contract section 14; the gate requires ``cache:read``): stats, keys, one entry (``cache:manage``, it shows values) and clearing
(``cache:manage``, audited)."""

from __future__ import annotations

from typing import Any, Callable, Optional

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from ..cache import CliCache, is_private_cache_key
from ..paging import parse_page_required
from ..security import auth_can, get_auth_context

READ = "cache:read"
MANAGE = "cache:manage"
MAX_VALUE_CHARS = 4096


def create_cache_router(cache: CliCache, audit: Optional[Callable[[str, str], None]] = None) -> APIRouter:
    router = APIRouter()

    def can(request: Request, permission: str) -> bool:
        return auth_can(get_auth_context(request), permission)

    def refuse(permission: str) -> JSONResponse:
        return JSONResponse({"error": f"forbidden: missing permission {permission}"}, status_code=403)

    def invalid(message: str) -> JSONResponse:
        return JSONResponse({"error": message, "code": "invalid_request"}, status_code=400)

    def actor(request: Request) -> str:
        user = getattr(get_auth_context(request), "user", None)
        return getattr(user, "name", None) or "anonymous"

    @router.get("/stats")
    async def stats(request: Request) -> Any:
        if not can(request, READ):
            return refuse(READ)
        return (await cache.statistics()).to_dict()

    @router.get("/keys")
    async def keys(request: Request) -> Any:
        if not can(request, READ):
            return refuse(READ)
        page, size = parse_page_required(request.query_params)
        namespace = request.query_params.get("namespace") or None
        items, total = await cache.keys(namespace, request.query_params.get("q") or "", page, size)
        return {"items": [k.to_dict() for k in items], "total": total}

    @router.get("/entry")
    async def entry(request: Request) -> Any:
        if not can(request, MANAGE):
            return refuse(MANAGE)
        key = request.query_params.get("key") or ""
        if not key:
            return invalid("key is required")
        try:
            found = await cache.entry(key)
        except ValueError as err:
            return invalid(str(err))
        if found is None:
            return JSONResponse({"error": "cache entry not found", "code": "not_found"}, status_code=404)
        # An answer kept for one token is private: it exists and has a size, its value stays in the cache
        if is_private_cache_key(found["key"]):
            return {**found, "value": "", "private": True}
        truncated = len(found["value"]) > MAX_VALUE_CHARS
        return {**found, "value": found["value"][:MAX_VALUE_CHARS] if truncated else found["value"], **({"truncated": True} if truncated else {})}

    @router.post("/clear")
    async def clear(request: Request) -> Any:
        if not can(request, MANAGE):
            return refuse(MANAGE)
        try:
            body = await request.json()
        except ValueError:
            body = {}
        body = body if isinstance(body, dict) else {}
        given = [k for k in ("key", "tag", "namespace", "all") if body.get(k) is not None]
        if len(given) != 1:
            return invalid("give exactly one of key, tag, namespace and all")
        what = given[0]
        try:
            if what == "key":
                if not isinstance(body["key"], str):
                    return invalid("key is text")
                deleted, label = (1 if await cache.delete(body["key"]) else 0), f"key {body['key']}"
            elif what == "tag":
                if not isinstance(body["tag"], str):
                    return invalid("tag is text")
                deleted, label = await cache.delete_by_tag(body["tag"]), f"tag {body['tag']}"
            elif what == "namespace":
                if not isinstance(body["namespace"], str) or not body["namespace"]:
                    return invalid("namespace is text")
                deleted, label = await cache.clear_namespace(body["namespace"]), f"namespace {body['namespace']}"
            else:
                if body["all"] is not True:
                    return invalid("all is true")
                deleted, label = await cache.clear_all(), "everything"
        except ValueError as err:
            return invalid(str(err))
        if audit:
            audit("cache.clear", f"{actor(request)}: {label}: {deleted} deleted")
        return {"deleted": deleted}

    return router
