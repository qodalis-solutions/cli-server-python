"""The route cache of the public API (contracts 12.1, 20.2 and 22): ``guard(permission, cache=...)`` and ``cached(...)`` keep the answers of a route in the
server's cache (the namespace ``public-api``), after the guard that counted the request: a hit is counted in the quota like any request, and by default the entry
is the token's own (its id is part of the key).  A request without a token id, or with a ``Cookie``, is not cached, and a guard that runs after the cache
stops the answer from being stored (the cache would sit between two guards)."""

from __future__ import annotations

from typing import Any, Callable, Optional, Union

from fastapi import Request
from fastapi.responses import Response
from starlette.exceptions import HTTPException

from qodalis_cli_server_abstractions import CliResponseCacheMiddleware
from qodalis_cli_server_abstractions.cache import CACHE_MISS
from qodalis_cli_server_abstractions.response_cache import cli_response_cache_key, cli_response_uncacheable

#: Set on the ASGI scope by the cache dependency: what the middleware needs to store the answer.
MARK = "qcli.public_api.route_cache"
#: Set by a guard that runs after the cache: nothing is stored.
SKIP = "qcli.public_api.route_cache_skip"


class CacheHit(HTTPException):
    """Raised by the cache dependency on a hit; the handler installed by :func:`install_route_cache` answers with the stored response."""

    def __init__(self, hit: dict, engine: CliResponseCacheMiddleware) -> None:
        super().__init__(status_code=200)
        self.hit, self.engine = hit, engine


async def _answer(request: Request, exc: CacheHit) -> Response:
    messages: list[dict] = []

    async def send(message: dict) -> None:
        messages.append(message)

    headers = exc.engine._headers(request.scope)
    await exc.engine._serve(request.scope, send, headers, exc.hit)
    start = next(m for m in messages if m["type"] == "http.response.start")
    body = b"".join(m.get("body", b"") for m in messages if m["type"] == "http.response.body")
    response = Response(content=body, status_code=start["status"])
    response.raw_headers = list(start["headers"])
    return response


class RouteCacheMiddleware:
    """Stores the answer of a route whose cache dependency marked the scope (it decides at the first byte of the response, when the dependencies have run)."""

    def __init__(self, app: Any) -> None:
        self.app = app

    async def __call__(self, scope: dict, receive: Callable, send: Callable) -> None:
        if scope["type"] != "http" or scope["method"] != "GET":
            return await self.app(scope, receive, send)
        held: dict = {"mode": None, "start": None, "chunks": [], "size": 0}

        async def wrapped(message: dict) -> None:
            mark = scope.get(MARK)
            if held["mode"] is None and message["type"] == "http.response.start":
                if mark is None or scope.get(SKIP):
                    held["mode"] = "pass"
                    return await send(message)
                held["mode"] = "hold"
                held["start"] = {**message, "headers": [*message.get("headers", []), (b"x-cache", b"MISS")]}
                return
            if held["mode"] != "hold":
                return await send(message)
            if message["type"] != "http.response.body":
                return await send(message)
            engine = mark["engine"]
            body = message.get("body", b"")
            if held["size"] + len(body) > engine.max_bytes:
                held["mode"] = "pass"
                await send(held["start"])
                for chunk in held["chunks"]:
                    await send({"type": "http.response.body", "body": chunk, "more_body": True})
                held["chunks"].clear()
                return await send(message)
            held["chunks"].append(body)
            held["size"] += len(body)
            if message.get("more_body", False):
                return
            held["mode"] = "done"
            await engine._finish(scope, send, mark["cache"], mark["key"], mark["path"], mark["tags"], held["start"], b"".join(held["chunks"]))

        await self.app(scope, receive, wrapped)


def install_route_cache(app: Any) -> None:
    """The handler of a hit and the middleware that stores a miss, once per app (a plugin mounted after the app started rebuilds the stack, as the others do)."""
    if getattr(app.state, "qcli_public_api_route_cache", False):
        return
    app.state.qcli_public_api_route_cache = True
    from starlette.middleware import Middleware

    app.add_exception_handler(CacheHit, _answer)
    app.user_middleware.append(Middleware(RouteCacheMiddleware))
    app.middleware_stack = None


def make_cached(get_cache: Callable[[], Any], ttl: float, tags: Union[list, Callable[[Request], list], None] = None, shared: bool = False) -> Callable:
    """A FastAPI dependency: put it after every guard of the route."""
    engine = CliResponseCacheMiddleware(None, cache=get_cache, ttl=ttl, should_store=lambda scope: not scope.get(SKIP))

    async def dependency(request: Request) -> None:
        cache = get_cache()
        caller = getattr(request.state, "qcli_caller", None)
        token_id = getattr(caller, "token_id", None)
        if cache is None or not token_id:
            return
        scope = request.scope
        headers = engine._headers(scope)
        if cli_response_uncacheable(request.method, headers, False, True):
            return
        query = scope.get("query_string", b"").decode("latin-1")
        path = scope.get("raw_path", b"").decode("latin-1").split("?", 1)[0] or scope["path"]
        key = cli_response_cache_key(host=engine.request_host(scope, headers), path=path, query=query, headers=headers, vary=engine.vary, scope=None if shared else f"token:{token_id}")
        try:
            hit = await cache.get(key)
        except Exception:  # noqa: BLE001
            hit = CACHE_MISS
        if hit is not CACHE_MISS and isinstance(hit, dict):
            raise CacheHit(hit, engine)
        if request.method != "GET" or not engine._room(path, key):
            return
        scope[MARK] = {"engine": engine, "cache": cache, "key": key, "path": path, "tags": tags(request) if callable(tags) else list(tags or [])}

    return dependency
