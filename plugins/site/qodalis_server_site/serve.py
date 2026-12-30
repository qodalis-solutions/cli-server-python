"""Serving the published sites at the server's root, by host name and path (an ASGI middleware: ``GET`` and ``HEAD``,
never ``/api/``, ``/ws/`` or ``/qd/``; what no site serves goes on to the host application)."""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
from typing import Any, Optional
from urllib.parse import parse_qs, unquote

from starlette.responses import RedirectResponse, Response

from .data import SourceUnavailableError, is_site_key
from .inputs import whatwg_href
from .regions import scan_regions
from .service import SiteService

#: Sent on every response of a site: no script, styles and images from the site, frames of two video hosts, forms to itself.
SITE_CSP = ("default-src 'none'; img-src 'self' data: https:; font-src 'self'; style-src 'self'; "
            "frame-src https://www.youtube-nocookie.com https://player.vimeo.com; form-action 'self'; base-uri 'none'; frame-ancestors 'self'")

_SURROGATES = re.compile("[\ud800-\udfff]")
_REGION_CACHE: dict[str, Optional[list[str]]] = {}
_REGION_CACHE_MAX = 2000
_REGION_PENDING: dict[str, "asyncio.Future[Optional[list[str]]]"] = {}


def _collections_of(text: str) -> Optional[list[str]]:
    """The collections the regions of a file name (None: the file has no regions); a region that is not well formed fills to nothing."""
    if "<!--qs:" not in text:
        return None
    names: dict[str, None] = {}
    for region in scan_regions(text).regions:
        collection = json.loads(region.json).get("collection")
        if isinstance(collection, str):
            names[collection] = None
    return list(names)


async def region_collections(file: dict) -> Optional[list[str]]:
    """The collections the regions of a file name (None: the file has no regions), worked out once per etag (at most 2000 kept); requests that arrive together
    for a file not seen yet share one pending parse."""
    etag = file["etag"]
    if etag in _REGION_CACHE:
        return _REGION_CACHE[etag]
    pending = _REGION_PENDING.get(etag)
    if pending is None:
        text = file["content"]
        text = text.decode("utf-8", "replace") if isinstance(text, (bytes, bytearray)) else str(text)
        pending = _REGION_PENDING[etag] = asyncio.ensure_future(asyncio.to_thread(_collections_of, text))
        pending.add_done_callback(lambda done, key=etag: _region_done(key, done))
    return await asyncio.shield(pending)


def _region_done(etag: str, done: "asyncio.Future[Optional[list[str]]]") -> None:
    _REGION_PENDING.pop(etag, None)
    if done.cancelled() or done.exception() is not None:
        return
    if len(_REGION_CACHE) > _REGION_CACHE_MAX:
        _REGION_CACHE.clear()
    _REGION_CACHE[etag] = done.result()


_RESERVED = re.compile(r"^/(api|ws|qd)(/|$)")


def hostname_of(value: str) -> str:
    """The host name of a ``Host`` header value: lower case, no port, no brackets of an IPv6 literal."""
    v = re.sub(r"^[a-z][a-z0-9+.-]*://", "", value.strip().lower())
    v = re.split(r"[/?#]", v, maxsplit=1)[0]
    if v.startswith("["):
        end = v.find("]")
        return v[1:end] if end != -1 else v[1:]
    return re.sub(r":\d*$", "", v)


def request_hostname(scope: dict) -> str:
    """The host name a request is for: the ``Host`` header, or the first ``X-Forwarded-Host`` behind a trusted proxy (as in the server's own
    host gate).  The one reader of the site middleware and of the root owner of the Console redirect."""
    headers = {k.decode("latin-1").lower(): v.decode("latin-1") for k, v in scope.get("headers", [])}
    raw_host = headers.get("host", "")
    if getattr(getattr(scope.get("app"), "state", None), "qd_trust_proxy", False):
        forwarded = headers.get("x-forwarded-host", "").split(",")[0].strip()
        raw_host = forwarded or raw_host
    return hostname_of(raw_host)


def pick_site(table: list[dict], host: str, path: str) -> Optional[dict]:
    """The site of a request: among the sites whose prefix matches, one that lists the host wins over one with no hosts,
    then the longest prefix."""
    matching = [s for s in table
                if (s["pathPrefix"] == "" or path == s["pathPrefix"] or path.startswith(s["pathPrefix"] + "/"))
                and (not s["hosts"] or host in s["hosts"])]
    matching.sort(key=lambda s: (-int(bool(s["hosts"])), -len(s["pathPrefix"])))
    return matching[0] if matching else None


_SAFE_LOCATION = re.compile(r"^/[^/\\\x00-\x1f\x7f]")
_UNSAFE_CHARS = re.compile(r"[\\\x00-\x1f\x7f]")


def is_safe_internal_location(location: str) -> bool:
    """An internal redirect target stays on this server: ``/`` or one ``/`` followed by a character that is not ``/``, ``\\`` or a
    control character (a browser reads ``//host`` and ``/\\host`` as another host)."""
    return location == "/" or bool(_SAFE_LOCATION.match(location))


def is_unsafe_request_path(raw: str) -> bool:
    """A request path that is never redirected: raw or after one decode it starts with ``//`` or ``/\\``, or holds a backslash or
    a control character (an undecodable path is unsafe)."""
    try:
        decoded = unquote(raw, errors="strict")
    except UnicodeDecodeError:
        return True
    if re.search(r"%(?![0-9A-Fa-f]{2})", raw):
        return True
    return any(p.startswith(("//", "/\\")) or _UNSAFE_CHARS.search(p) for p in (raw, decoded))


def _base_headers(cache_control: str) -> dict[str, str]:
    return {"Content-Security-Policy": SITE_CSP, "X-Content-Type-Options": "nosniff",
            "Referrer-Policy": "strict-origin-when-cross-origin", "Cache-Control": cache_control}


class SiteRootMiddleware:
    def __init__(self, app: Any, service: SiteService) -> None:
        self.app = app
        self.service = service

    async def __call__(self, scope: dict, receive: Any, send: Any) -> None:
        if scope["type"] != "http" or scope.get("method") not in ("GET", "HEAD") or _RESERVED.match(scope.get("path", "")):
            await self.app(scope, receive, send)
            return
        response = await self._answer(scope)
        if response is None:
            await self.app(scope, receive, send)
            return
        await response(scope, receive, send)

    async def _answer(self, scope: dict) -> Optional[Response]:
        service = self.service
        decoded_path: str = scope["path"]
        raw_path = scope.get("raw_path")
        raw = raw_path.decode("latin-1").split("?", 1)[0] if raw_path else decoded_path
        # as in Node (``req.path``), the site, the files, the redirects and the item keys are matched on the path as sent (a percent sign is never in a key)
        path: str = raw
        headers = {k.decode("latin-1").lower(): v.decode("latin-1") for k, v in scope.get("headers", [])}
        host = request_hostname(scope)
        table = await service.routing_table()
        site = pick_site(table, host, path)
        if site is None:
            return None
        # Maintenance: every site answers the server's 503 page (the Console, the API and the sockets are reserved above)
        pages = service.error_pages()
        if pages is not None and pages.is_maintenance():
            from starlette.requests import Request

            return await pages.render(Request(scope), 503)
        head = scope["method"] == "HEAD"
        max_age = f"public, max-age={service.cache_seconds}"
        query = scope.get("query_string", b"").decode("latin-1")
        search = f"?{query}" if query else ""
        unsafe = is_unsafe_request_path(raw) or is_unsafe_request_path(path)
        if not unsafe and len(path) > 1 and path.endswith("/"):
            location = f"{path.rstrip('/') or '/'}{search}"
            if is_safe_internal_location(location):
                return RedirectResponse(location, status_code=301, headers=_base_headers(max_age))
        rel = path[len(site["pathPrefix"]):] or "/"
        # an item page's own file (``<path>/[key]``) is a template: never sent as it is
        file = None if unsafe or rel.endswith("/[key]") else await service.store.get_version_file(site["activeVersionId"], rel)
        if file:
            collections = await region_collections(file)
            if collections is not None:
                return await self._send_filled(scope, site, file, collections, None, head, headers)
            out = _base_headers("public, max-age=31536000, immutable" if rel.startswith("/assets/") else max_age)
            out["ETag"] = file["etag"]
            if headers.get("if-none-match") == file["etag"] and file["status"] == 200:
                return Response(status_code=304, headers=out)
            return _send_file(out, file, file["content"].encode("utf-8"), head)
        redirect = None if unsafe else await service.store.find_redirect(site["siteId"], rel)
        if redirect:
            internal = redirect["toPath"].startswith("/")
            target = site["pathPrefix"] + redirect["toPath"] if internal else redirect["toPath"]
            if not internal and re.match(r"https?://", target, re.I):
                target = whatwg_href(target) or ""  # sent as the WHATWG serialisation (punycode host, percent-encoded path), so clients that are not browsers follow it
            if is_safe_internal_location(target) if internal else re.match(r"https?://", target, re.I):
                return RedirectResponse(target, status_code=301, headers=_base_headers(max_age))
        if not unsafe:
            slash = rel.rfind("/")
            key = rel[slash + 1:]
            template = await service.store.get_version_file(site["activeVersionId"], f"{rel[:slash]}/[key]") if slash >= 0 and is_site_key(key) else None
            if template:
                collections = await region_collections(template)
                if collections is not None:
                    return await self._send_filled(scope, site, template, collections, key, head, headers)
        # A root site without hosts hands the request on: a route of another plugin may serve it.  What nobody serves comes back through
        # ``site_not_found_owner`` (the server's not-found handler, after every route), which answers with this site's 404 page
        if site["pathPrefix"] == "" and not site["hosts"] and service.error_pages() is not None:
            return None
        return await _site_not_found(service, site, head, max_age)


    async def _send_filled(self, scope: dict, entry: dict, file: dict, collections: list[str], key: Optional[str], head: bool,
                           request_headers: dict[str, str]) -> Response:
        """A file with regions, filled for this request: rows only of the collections the site may use (any other is "unavailable", whatever the file says).  An
        item file needs its row: none is a 404 of the site, a source that is down (or a collection the site no longer may use) a 503 with ``Retry-After: 30`` and
        the 404 design."""
        service = self.service
        site = await service.store.get_site(entry["siteId"])
        text = file["content"]
        text = text.decode("utf-8", "replace") if isinstance(text, (bytes, bytearray)) else str(text)
        fetched: dict[str, Optional[dict]] = {}
        allowed_map = await service.data.allowed(site) if site else None
        if site and allowed_map is not None:
            for cid in collections:
                offered = allowed_map.get(cid)
                if offered is None:
                    fetched[cid] = None
                    continue
                try:
                    got = await service.data.rows(site, cid, None, allowed_map)
                    fetched[cid] = {"rows": got["rows"], "fields": [f["name"] for f in offered.fields]}
                except SourceUnavailableError:
                    fetched[cid] = None
        data_age = min(service.cache_seconds, service.data_cache_seconds)
        row = None
        if key is not None:
            cid = ""
            first = scan_regions(text).regions[:1] if text.startswith("<!--qs:item {") else []
            if first:
                try:
                    value = json.loads(first[0].json).get("collection")
                    cid = "" if value is None else str(value)
                except Exception:  # noqa: BLE001
                    cid = ""
            found = None
            down = site is None or not cid or fetched.get(cid) is None
            if not down:
                try:
                    found = await service.data.row(site, cid, key, allowed_map)
                except SourceUnavailableError:
                    down = True
            if down or not found:
                not_found = await service.store.get_version_file(entry["activeVersionId"], "/404")
                out = _base_headers("no-store" if down else f"public, max-age={_age(data_age)}")
                if down:
                    out["Retry-After"] = "30"
                out["Content-Type"] = "text/html; charset=utf-8"
                content = not_found["content"] if not_found else ("Unavailable" if down else "Not found")
                body = (content if isinstance(content, (bytes, bytearray)) else str(content).encode("utf-8"))
                if head:
                    out["Content-Length"] = str(len(body))
                    body = b""
                return Response(content=body, status_code=503 if down else 404, headers=out)
            row = found
        query = parse_qs(scope.get("query_string", b"").decode("latin-1"), keep_blank_values=True).get("p", [])
        raw_p = query[0] if len(query) == 1 else ",".join(query)
        page = int(raw_p) if re.fullmatch(r"[1-9][0-9]{0,8}", raw_p) else 1
        raw_path = scope.get("raw_path")
        url = (raw_path.decode("latin-1") if raw_path else scope["path"])
        if scope.get("query_string"):
            url += "?" + scope["query_string"].decode("latin-1")
        from .template import fill_template
        body_text = _SURROGATES.sub("\ufffd", fill_template(text, {"rows": lambda c: fetched.get(c), "row": row, "page": page, "url": url}))
        data = body_text.encode("utf-8")
        etag = '"' + hashlib.sha256(data).hexdigest()[:32] + '"'
        out = _base_headers(f"public, max-age={_age(data_age)}")
        out["ETag"] = etag
        if request_headers.get("if-none-match") == etag:
            return Response(status_code=304, headers=out)
        return _send_file(out, {**file, "status": file.get("status") or 200}, data, head)


async def _site_not_found(service: SiteService, site: dict, head: bool, max_age: str) -> Response:
    not_found = await service.store.get_version_file(site["activeVersionId"], "/404")
    out = _base_headers(max_age)
    out["Content-Type"] = "text/html; charset=utf-8"
    body = (not_found["content"] if not_found else "Not found").encode("utf-8")
    if head:
        out["Content-Length"] = str(len(body))
        body = b""
    return Response(content=body, status_code=404, headers=out)


def site_not_found_owner(service: SiteService) -> Any:
    """Registered with ``server.errorPages.not_found``: runs after every route of the server for a request nobody answered.  A live site at the
    root without hosts answers its own 404 page for every address except ``/api``, ``/ws`` and ``/qd``; the response, or ``None``."""

    async def owner(request: Any) -> Optional[Response]:
        if request.method not in ("GET", "HEAD") or _RESERVED.match(request.url.path):
            return None
        scope = request.scope
        raw_path = scope.get("raw_path")
        path = raw_path.decode("latin-1").split("?", 1)[0] if raw_path else scope["path"]
        site = pick_site(await service.routing_table(), request_hostname(scope), path)
        if site is None or site["pathPrefix"] != "" or site["hosts"]:
            return None
        return await _site_not_found(service, site, request.method == "HEAD", f"public, max-age={service.cache_seconds}")

    return owner


def _age(seconds: float) -> str:
    return str(int(seconds)) if float(seconds).is_integer() else str(seconds)


def _send_file(out: dict[str, str], file: dict, body: bytes, head: bool) -> Response:
    ctype = file["contentType"]
    if re.match(r"^(text/|application/xml)", ctype) and not re.search("charset", ctype, re.I):
        ctype += "; charset=utf-8"
    out["Content-Type"] = ctype
    if head:
        out["Content-Length"] = str(len(body))
        body = b""
    return Response(content=body, status_code=file["status"] or 200, headers=out)
