"""``/api/v1/qcli/cache`` (contract section 14; the gate requires ``cache:read``): stats, keys, one entry (``cache:manage``, it shows values) and clearing
(``cache:manage``, audited)."""

from __future__ import annotations

import inspect
from typing import Any, Callable, Optional

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from ..cache import CliCache
from ..paging import parse_page_required
from ..security import auth_can, get_auth_context

READ = "cache:read"
MANAGE = "cache:manage"
MAX_VALUE_CHARS = 4096


def create_cache_router(cache: CliCache, audit: Optional[Callable[[str, str], None]] = None, copy: str = "") -> APIRouter:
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

    def store_of(source: Any) -> Any:
        """The cache a request names with ``store`` (``main`` by default); a 400 ``unknown_store`` answer for another name."""
        store_id = source.get("store") if hasattr(source, "get") else None
        store_id = store_id if isinstance(store_id, str) and store_id else "main"
        found = cache.for_store(store_id)
        if found is None:
            return JSONResponse({"error": f"unknown store {store_id}: the stores of this server are {', '.join(cache.store_ids())}", "code": "unknown_store"}, status_code=400)
        return found

    @router.get("/stats")
    async def stats(request: Request) -> Any:
        if not can(request, READ):
            return refuse(READ)
        target = store_of(request.query_params)
        if isinstance(target, JSONResponse):
            return target
        out = (await target.statistics()).to_dict()
        out["store"] = request.query_params.get("store") or "main"
        out["stores"] = await cache.stores_stats()
        return out

    @router.get("/keys")
    async def keys(request: Request) -> Any:
        if not can(request, READ):
            return refuse(READ)
        page, size = parse_page_required(request.query_params)
        namespace = request.query_params.get("namespace") or None
        target = store_of(request.query_params)
        if isinstance(target, JSONResponse):
            return target
        items, total = await target.keys(namespace, request.query_params.get("q") or "", page, size)
        # A private entry (a principal, an answer kept for one token, a private namespace) is marked so a list can badge it
        return {"items": [{**k.to_dict(), **({"private": True} if target.is_private(k.key) else {})} for k in items], "total": total}

    @router.get("/entry")
    async def entry(request: Request) -> Any:
        if not can(request, MANAGE):
            return refuse(MANAGE)
        key = request.query_params.get("key") or ""
        if not key:
            return invalid("key is required")
        target = store_of(request.query_params)
        if isinstance(target, JSONResponse):
            return target
        try:
            found = await target.entry(key)
        except ValueError as err:
            return invalid(str(err))
        if found is None:
            return JSONResponse({"error": "cache entry not found", "code": "not_found"}, status_code=404)
        # A private entry (an answer kept for one token, a private namespace such as the step results): it exists and has a size, its value stays in the cache
        if target.is_private(found["key"]):
            return {"key": found["key"], "private": True, "size": found["bytes"], "bytes": found["bytes"], "expiresAt": found["expiresAt"], "tags": found["tags"], "value": ""}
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
        given = [k for k in ("key", "tag", "namespace", "all", "registered") if body.get(k) is not None]
        if len(given) != 1:
            return invalid("give exactly one of key, tag, namespace, all and registered")
        if given[0] == "registered":
            # A cache a plugin keeps in its own process (contract 35.4): this copy only
            name = body["registered"]
            if not isinstance(name, str) or not name:
                return invalid("registered is text")
            found = cache.registered(name)
            if found is None:
                return JSONResponse({"error": f"no registered cache {name}", "code": "not_found"}, status_code=404)
            if not callable(found.clear):
                return invalid(f"the cache {name} cannot be cleared")
            before = next((s["entries"] for s in cache.registered_stats() if s["id"] == name), 0)
            try:
                result = found.clear()
                if inspect.isawaitable(result):
                    await result
            except Exception as err:  # noqa: BLE001
                return JSONResponse({"error": f"clearing {name} failed: {err}", "code": "clear_failed"}, status_code=500)
            after = next((s["entries"] for s in cache.registered_stats() if s["id"] == name), 0)
            cleared = max(0, before - after)
            if audit:
                audit("cache.clear", f"{actor(request)}: registered {name} (this copy only): {cleared} cleared")
            return {"cleared": True, "copy": copy, "deleted": cleared}
        target = store_of(body)
        if isinstance(target, JSONResponse):
            return target
        what = given[0]
        try:
            if what == "key":
                if not isinstance(body["key"], str):
                    return invalid("key is text")
                deleted, label = (1 if await target.delete(body["key"]) else 0), f"key {body['key']}"
            elif what == "tag":
                if not isinstance(body["tag"], str):
                    return invalid("tag is text")
                deleted, label = await target.delete_by_tag(body["tag"]), f"tag {body['tag']}"
            elif what == "namespace":
                if not isinstance(body["namespace"], str) or not body["namespace"]:
                    return invalid("namespace is text")
                deleted, label = await target.clear_namespace(body["namespace"]), f"namespace {body['namespace']}"
            else:
                if body["all"] is not True:
                    return invalid("all is true")
                deleted, label = await target.clear_all(), "everything"
        except ValueError as err:
            return invalid(str(err))
        if audit:
            audit("cache.clear", f"{actor(request)}: {'store ' + body['store'] + ', ' if isinstance(body.get('store'), str) and body['store'] not in ('', 'main') else ''}{label}: {deleted} deleted")
        return {"deleted": deleted}

    return router
