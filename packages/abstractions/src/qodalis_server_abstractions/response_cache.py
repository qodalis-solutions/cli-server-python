"""The response cache (contract 12.1 and 20.2): an ASGI middleware for public GET and HEAD routes.  It never stores or serves a request that carries
``Authorization``, ``Cookie``, ``X-Api-Key`` or a resolved principal; such a request passes through untouched and gets no ``X-Cache`` header."""

from __future__ import annotations

import base64
import re
import time
from typing import Any, Callable, Iterable, Mapping, Optional, Union
from urllib.parse import parse_qsl, quote

from .cache import QdCacheOptions
from .http_cache import qd_etag, qd_not_modified

#: Headers a hit does not replay: never stored (``set-cookie``), or recomputed.
NOT_REPLAYED = {"set-cookie", "date", "connection", "keep-alive", "transfer-encoding", "content-length", "x-cache", "age"}
NEVER_HEADERS = ("authorization", "cookie", "x-api-key")
_PRIVATE = re.compile(r"(^|[\s,])(private|no-store|no-cache)(?=[\s,=]|$)")


def _encode(value: str) -> str:
    """JavaScript's ``encodeURIComponent``."""
    return quote(value, safe="!~*'()")


def qd_response_uncacheable(method: str, headers: Mapping[str, Any], has_principal: bool = False, after_guard: bool = False) -> bool:
    """True when the request must pass through: another method, or credentials of any kind (``headers`` have lower-case names)."""
    if method not in ("GET", "HEAD"):
        return True
    if after_guard:
        return headers.get("cookie") is not None
    if has_principal:
        return True
    return any(headers.get(h) is not None for h in NEVER_HEADERS)


def qd_response_cache_key(*, path: str, query: str = "", headers: Optional[Mapping[str, Optional[str]]] = None, vary: Optional[Iterable[str]] = None, host: str = "",
                           scope: Optional[str] = None) -> str:
    """``http:GET:<host>:<path>?<query>|<vary values>[|<scope>]`` (contract 20.2): ``host`` lower case; every query name and value and every vary value is
    percent-encoded (so ``&``, ``=``, ``|`` and ``?`` inside a value cannot collide with the separators); parameters sorted by encoded name, then value."""
    params = sorted((_encode(k), _encode(v)) for k, v in parse_qsl(query or "", keep_blank_values=True))
    joined = "&".join(f"{k}={v}" for k, v in params)
    names = [h for h in (list(vary) if vary is not None else ["accept-language"]) if h.lower() != "accept-encoding"]
    values = [_encode(((headers or {}).get(h.lower()) or "").lower()) for h in names]
    return f"http:GET:{host.lower()}:{path}?{joined}|{'|'.join(values)}{f'|{scope}' if scope else ''}"


def qd_response_not_stored_reason(*, status: int, headers: Mapping[str, Optional[str]], bytes: int, max_entry_bytes: int = 1_048_576) -> Optional[str]:  # noqa: A002
    """Whether a response is stored: status 200, no ``Set-Cookie``, a ``Cache-Control`` without ``private``, ``no-store`` or ``no-cache``, a body within the
    limit.  Answers the reason it is not, or ``None`` when it is."""
    if status != 200:
        return "status"
    if headers.get("set-cookie") is not None:
        return "set-cookie"
    if _PRIVATE.search((headers.get("cache-control") or "").lower()):
        return "cache-control"
    if bytes > max_entry_bytes:
        return "size"
    return None


class QdResponseCacheMiddleware:
    """``QdResponseCacheMiddleware(app, cache=..., ttl=..., ...)``.  ``cache`` is an ``IQdCache`` or a function that returns it; ``match(scope)`` limits the
    middleware to the routes it is for (default: every path).  Options as in the contract: ``tags`` (list or function of the scope), ``vary``, ``query`` (the
    parameters the route knows), ``max_variants``, ``should_store(scope)``, ``max_entry_bytes``, ``has_principal(scope)``, ``after_guard``, ``scope_of(scope)``
    (the entry is one caller's own), ``host_of(scope)``."""

    #: The most paths whose variants the table keeps (the one unused the longest is dropped); a class attribute so a test can shrink it.
    max_paths = 10_000

    def __init__(self, app: Any, *, cache: Any, ttl: float, tags: Union[list, Callable[[dict], list], None] = None, vary: Optional[list] = None,
                 query: Optional[list] = None, max_variants: int = 200, should_store: Optional[Callable[[dict], bool]] = None, max_entry_bytes: int = 1_048_576,
                 has_principal: Optional[Callable[[dict], bool]] = None, after_guard: bool = False, scope_of: Optional[Callable[[dict], Optional[str]]] = None,
                 match: Optional[Callable[[dict], bool]] = None, host_of: Optional[Callable[[dict], str]] = None) -> None:
        self.app = app
        self._cache = cache
        self.ttl = ttl
        self.tags = tags or []
        self.vary = [h.lower() for h in (vary if vary is not None else ["accept-language"]) if h.lower() != "accept-encoding"]
        self.known = set(query) if query is not None else None
        self.max_variants = max_variants
        self.should_store = should_store
        self.max_bytes = max_entry_bytes
        self.has_principal = has_principal
        self.after_guard = after_guard
        self.scope_of = scope_of
        self.match = match
        self.host_of = host_of
        #: path -> key -> time its entry ends (per process): bounds the variants of a path
        self._variants: dict[str, dict[str, float]] = {}

    def _cache_obj(self) -> Any:
        return self._cache() if callable(self._cache) and not hasattr(self._cache, "get_or_create") else self._cache

    def _room(self, path: str, key: str) -> bool:
        if self.known is not None:
            return True
        now = time.time()
        keys = self._variants.get(path)
        if keys is not None:
            # Most recently used last: the table drops the path unused the longest, so a new path is always cached
            self._variants.pop(path)
            self._variants[path] = keys
        else:
            if len(self._variants) >= self.max_paths:
                del self._variants[next(iter(self._variants))]
            keys = self._variants[path] = {}
        if key in keys:
            return True
        if len(keys) >= self.max_variants:
            for k in [k for k, end in keys.items() if end <= now]:
                del keys[k]
        return len(keys) < self.max_variants

    @staticmethod
    def request_host(scope: dict, headers: dict) -> str:
        """The host a request is for (contract 20.2): the first ``X-Forwarded-Host`` when the server trusts its proxy (``app.state.qd_trust_proxy``), else ``Host``;
        without the port."""
        app = scope.get("app")
        trusted = bool(getattr(getattr(app, "state", None), "qd_trust_proxy", False))
        forwarded = (headers.get("x-forwarded-host") or "").split(",")[0].strip() if trusted else ""
        return re.sub(r":\d+$", "", forwarded or headers.get("host", ""))

    @staticmethod
    def _headers(scope: dict) -> dict:
        out: dict[str, str] = {}
        for k, v in scope.get("headers", []):
            name = k.decode("latin-1").lower()
            value = v.decode("latin-1")
            out[name] = f"{out[name]},{value}" if name in out else value
        return out

    async def __call__(self, scope: dict, receive: Callable, send: Callable) -> None:
        if scope["type"] != "http" or (self.match is not None and not self.match(scope)):
            return await self.app(scope, receive, send)
        headers = self._headers(scope)
        principal = self.has_principal(scope) if self.has_principal else _has_principal(scope)
        if qd_response_uncacheable(scope["method"], headers, principal, self.after_guard):
            return await self.app(scope, receive, send)
        query = scope.get("query_string", b"").decode("latin-1")
        path = scope.get("raw_path", b"").decode("latin-1").split("?", 1)[0] or scope["path"]
        if self.known is not None and any(k not in self.known for k, _ in parse_qsl(query, keep_blank_values=True)):
            return await self.app(scope, receive, send)
        cache = self._cache_obj()
        if cache is None:
            return await self.app(scope, receive, send)
        host = self.host_of(scope) if self.host_of else self.request_host(scope, headers)
        key = qd_response_cache_key(host=host, path=path, query=query, headers=headers, vary=self.vary, scope=self.scope_of(scope) if self.scope_of else None)
        from .cache import CACHE_MISS

        try:
            hit = await cache.get(key)
        except Exception:  # noqa: BLE001
            hit = CACHE_MISS
        if hit is not CACHE_MISS and isinstance(hit, dict):
            return await self._serve(scope, send, headers, hit)
        # A HEAD request never makes an entry (it is answered from GET's), and a path over its variants stores nothing
        if scope["method"] != "GET" or not self._room(path, key):
            return await self.app(scope, receive, send)
        tags = self.tags(scope) if callable(self.tags) else list(self.tags)
        await self._capture(scope, receive, send, cache, key, path, tags)

    async def _serve(self, scope: dict, send: Callable, request_headers: dict, hit: dict) -> None:
        out = [(k.encode("latin-1"), v.encode("latin-1")) for k, v in hit["headers"]]
        out.append((b"x-cache", b"HIT"))
        out.append((b"age", str(max(0, int(time.time() - hit["storedAt"] / 1000))).encode("ascii")))
        etag = next((v for k, v in hit["headers"] if k == "etag"), None)
        if etag and qd_not_modified(request_headers, {"etag": etag}):
            out = [(k, v) for k, v in out if k != b"content-type"]
            await send({"type": "http.response.start", "status": 304, "headers": out})
            await send({"type": "http.response.body", "body": b""})
            return
        body = base64.b64decode(hit["body"]) if hit.get("encoding") == "base64" else hit["body"].encode("utf-8")
        out.append((b"content-length", str(len(body)).encode("ascii")))
        await send({"type": "http.response.start", "status": hit["status"], "headers": out})
        await send({"type": "http.response.body", "body": b"" if scope["method"] == "HEAD" else body})

    async def _capture(self, scope: dict, receive: Callable, send: Callable, cache: Any, key: str, path: str, tags: list) -> None:
        start: dict = {}
        chunks: list[bytes] = []
        size = 0
        state = {"passthrough": False, "start_sent": False}

        async def flush_start() -> None:
            if not state["start_sent"]:
                state["start_sent"] = True
                await send(start)

        async def wrapped(message: dict) -> None:
            nonlocal size
            if state["passthrough"]:
                await send(message)
                return
            if message["type"] == "http.response.start":
                start.update(message)
                start["headers"] = [*message.get("headers", []), (b"x-cache", b"MISS")]
                # An answer that will not be stored is not held (a stream, an error, a private one): it goes out as it comes
                names: dict[str, str] = {}
                for k, v in message.get("headers", []):
                    names[k.decode("latin-1").lower()] = v.decode("latin-1")
                reason = qd_response_not_stored_reason(status=message["status"], headers={"set-cookie": names.get("set-cookie"), "cache-control": names.get("cache-control")}, bytes=0,
                                                        max_entry_bytes=self.max_bytes)
                if reason is not None:
                    state["passthrough"] = True
                    await flush_start()
                return
            if message["type"] != "http.response.body":
                await send(message)
                return
            body = message.get("body", b"")
            more = message.get("more_body", False)
            if size + len(body) > self.max_bytes:
                # Larger than the limit: what was held goes out and the rest is passed through as it comes
                state["passthrough"] = True
                await flush_start()
                for held in chunks:
                    await send({"type": "http.response.body", "body": held, "more_body": True})
                chunks.clear()
                await send(message)
                return
            chunks.append(body)
            size += len(body)
            if more:
                return
            await self._finish(scope, send, cache, key, path, tags, start, b"".join(chunks))
            state["start_sent"] = True

        await self.app(scope, receive, wrapped)

    async def _finish(self, scope: dict, send: Callable, cache: Any, key: str, path: str, tags: list, start: dict, body: bytes) -> None:
        headers = list(start["headers"])
        by_name: dict[str, str] = {}
        for k, v in headers:
            name = k.decode("latin-1").lower()
            by_name[name] = f"{by_name[name]}, {v.decode('latin-1')}" if name in by_name else v.decode("latin-1")
        status = start["status"]
        store_ok = (self.should_store(scope) if self.should_store else True) and qd_response_not_stored_reason(
            status=status, headers={"set-cookie": by_name.get("set-cookie"), "cache-control": by_name.get("cache-control")}, bytes=len(body), max_entry_bytes=self.max_bytes) is None
        # The handler's own ETag stays; one is computed only when it set none
        if status == 200 and "etag" not in by_name:
            etag = qd_etag(body)
            headers.append((b"etag", etag.encode("ascii")))
            by_name["etag"] = etag
        if store_ok:
            kept = [[k.decode("latin-1").lower(), v.decode("latin-1")] for k, v in headers if k.decode("latin-1").lower() not in NOT_REPLAYED and k != b"x-cache" and not k.decode("latin-1").lower().startswith("access-control-")]
            try:
                text = body.decode("utf-8")
                stored = {"status": status, "headers": kept, "body": text, "encoding": "utf8", "storedAt": time.time() * 1000}
            except UnicodeDecodeError:
                stored = {"status": status, "headers": kept, "body": base64.b64encode(body).decode("ascii"), "encoding": "base64", "storedAt": time.time() * 1000}
            self._variants.setdefault(path, {})[key] = time.time() + self.ttl
            try:
                await cache.set(key, stored, QdCacheOptions(ttl=self.ttl, tags=tags))
            except Exception:  # noqa: BLE001
                pass
        if "content-length" not in by_name:
            headers.append((b"content-length", str(len(body)).encode("ascii")))
        await send({**start, "headers": headers})
        await send({"type": "http.response.body", "body": b"" if scope["method"] == "HEAD" else body})


def _has_principal(scope: dict) -> bool:
    state = scope.get("state")
    if state is None:
        return False
    for name in ("qd_server_auth", "qd_auth", "auth"):
        if (state.get(name) if isinstance(state, dict) else getattr(state, name, None)) is not None:
            return True
    return False
