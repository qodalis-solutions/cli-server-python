"""Serving the published sites at the server's root, by host name and path (an ASGI middleware: ``GET`` and ``HEAD``,
never ``/api/``, ``/ws/`` or ``/qd/``; what no site serves goes on to the host application)."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import re
from typing import Any, Optional
from urllib.parse import parse_qs, unquote, urlsplit

from starlette.responses import JSONResponse, RedirectResponse, Response

from .data import SourceUnavailableError, is_site_key
from .inputs import whatwg_href
from .regions import scan_regions
from .service import SiteService
from .model import SITE_PUBLIC_PREFIX
from .service_base import THEME_ASSET
from .service_publish import ENGINE_XML_FILES, SITE_STYLESHEET, expected_content_type

#: Sent on every response of a site: no script, styles and images from the site, frames of two video hosts, forms to itself.
SITE_CSP = ("default-src 'none'; img-src 'self' data: https:; font-src 'self'; style-src 'self'; "
            "frame-src https://www.youtube-nocookie.com https://player.vimeo.com; form-action 'self'; base-uri 'none'; frame-ancestors 'self'")

#: What every file of a theme or a block pack is sent with (spec "How the servers send theme and pack files").
THEME_FILE_CSP = "sandbox; default-src 'none'; style-src 'unsafe-inline'"

#: What every file of a version that is not a page is sent with: a sandbox with nothing loadable, whatever the file holds (a stylesheet, a script or a picture the
#: page loads is not affected by the policy of its own response).
NON_HTML_CSP = "sandbox; default-src 'none'"


def is_hash_checked_asset(path: str) -> bool:
    """A file whose name holds the hash of its bytes, checked at upload (a built theme or pack file, a script of the site, the engine's stylesheet): the only ones
    sent ``immutable``."""
    return THEME_ASSET.fullmatch(path) is not None or SITE_STYLESHEET.fullmatch(path) is not None


def served_type(path: str) -> str:
    """The Content-Type a file of a version is sent as: the one its path implies (a fixed table: a page, ``.css``, ``.xml``, ``.txt`` and the built assets), never the
    type the upload or the store holds; a path the table does not know is ``application/octet-stream``."""
    return expected_content_type(path) or "application/octet-stream"


_HOST_HEADER = re.compile(r"(?:[A-Za-z0-9.-]+|\[[0-9A-Fa-f:.]+\])(?::[0-9]{1,5})?", re.ASCII)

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
    return hostname_of(raw_host).rstrip(".")  # a trailing dot (the absolute form of the name) is the same host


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


def script_page_csp(origin: str, prefix: str, scripts: list[str], routes: Optional[list[str]] = None) -> str:
    """The policy of a page that runs theme or pack scripts (spec "Safety of theme scripts"): the scripts only from their exact addresses, the page in a sandbox
    without ``allow-same-origin`` (so it has an origin of its own, and cannot read the Console's storage or cookies).  Origins are written out because ``'self'``
    is unreliable in a sandboxed page."""
    assets = f"{origin}{prefix}/assets/"
    connect = [f"{origin}/api/qd/site/public/", *(f"{origin}{r}" for r in (routes or []))]
    return "; ".join([
        "default-src 'none'",
        f"script-src {' '.join(origin + a for a in scripts)}",
        f"style-src {assets}",
        "img-src 'self' data: https:",
        f"font-src {origin}",
        f"connect-src {' '.join(connect)}",
        "media-src 'self' https:",
        "form-action 'self'",
        "frame-ancestors 'self'",
        "base-uri 'none'",
        "sandbox allow-scripts allow-forms allow-popups allow-popups-to-escape-sandbox allow-top-navigation-by-user-activation",
    ])


def trusted_page_csp(scripts: list[str], hosts: list[str], origin: str, routes: Optional[list[str]] = None, *, connect_self: bool = False) -> str:
    """The policy of a page that runs only trusted scripts (the engine's forms and consent files, a bundled theme's, the owner's own): no sandbox, the scripts only
    from their exact addresses and the outside hosts the site's scripts name (``scriptHosts`` of the version), which may also be connected to.  ``connect_self``
    (a script that needs it runs: the owner's, a trusted theme's): ``connect-src 'self'``; else only the site's public routes (and ``routes``)."""
    outside = [f"https://{h}" for h in hosts]
    connect = "'self'" if connect_self else " ".join([f"{origin}/api/qd/site/public/", *(f"{origin}{r}" for r in (routes or []))])
    return "; ".join([
        "default-src 'none'",
        f"script-src {' '.join([*scripts, *outside])}",
        "style-src 'self'",
        f"img-src 'self' data: https: {' '.join(outside)}".strip(),
        "font-src 'self'",
        f"connect-src {connect} {' '.join(outside)}".strip(),
        "frame-src https://www.youtube-nocookie.com https://player.vimeo.com",
        "form-action 'self'",
        "base-uri 'none'",
        "frame-ancestors 'self'",
    ])


def _own_origin(site: dict, scheme: str) -> Optional[str]:
    """The address of the site itself: the origin of its ``baseUrl``, else its first host, else None."""
    base = site.get("baseUrl")
    if base:
        try:
            u = urlsplit(base)
            port = u.port
            host = u.hostname or ""
        except ValueError:
            u, port, host = None, None, ""
        if u is not None and u.scheme in ("http", "https") and host:
            shown = f"[{host}]" if ":" in host else host
            default = 443 if u.scheme == "https" else 80
            netloc = shown if port in (None, default) else f"{shown}:{port}"
            if _HOST_HEADER.fullmatch(netloc):
                return f"{u.scheme}://{netloc}"
    hosts = site.get("hosts") or []
    if hosts and _HOST_HEADER.fullmatch(hosts[0]):
        return f"{scheme}://{hosts[0]}"
    return None


def request_origin(scope: dict, headers: dict[str, str], site: Optional[dict] = None) -> Optional[str]:
    """``<scheme>://<host>`` of a request for the page policy (as Node's ``requestOrigin``).  The ``Host`` header is taken only when it is a plain host (a value with
    ``;`` or a space would write into the policy) and, when the site has hosts, one of them (any host when the site has neither hosts nor ``baseUrl``); otherwise the
    origin of the site's ``baseUrl``, else its first host, else None: the page then gets the plain site policy.  Behind a trusted proxy the scheme is the one it says."""
    scheme = scope.get("scheme") or "http"
    if getattr(getattr(scope.get("app"), "state", None), "qd_trust_proxy", False):
        scheme = headers.get("x-forwarded-proto", "").split(",")[0].strip().lower() or scheme
    if scheme not in ("http", "https"):
        return None
    host = headers.get("host", "")
    if _HOST_HEADER.fullmatch(host):
        hosts = [h.lower() for h in (site or {}).get("hosts") or []]
        own = (not (site or {}).get("baseUrl")) if not hosts else re.sub(r":[0-9]{1,5}$", "", host.lower()) in hosts
        if site is None or own:
            return f"{scheme}://{host}"
    return _own_origin(site, scheme) if site is not None else None


async def apply_page_policy(service: SiteService, site: dict, version_id: str, html: str, origin: Optional[str], out: dict[str, str]) -> None:
    """The Content-Security-Policy of an HTML response, decided when it is served from the scripts the page links and the current settings (see
    ``SiteService.page_policy``)."""
    if origin is None:
        return
    policy = await service.page_policy(site, version_id, html, origin)
    if policy:
        out["Content-Security-Policy"] = policy["csp"]


def _base_headers(cache_control: str) -> dict[str, str]:
    return {"Content-Security-Policy": SITE_CSP, "X-Content-Type-Options": "nosniff",
            "Referrer-Policy": "strict-origin-when-cross-origin", "Cache-Control": cache_control}


_ESCAPES = {"&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;"}


def _maintenance_page(message: str) -> str:
    """The small page of a site in maintenance: the owner's message (or a default), escaped."""
    shown = "".join(_ESCAPES.get(c, c) for c in (message or "This site is being updated. Please come back in a few minutes."))
    return ('<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">'
            '<title>Back soon</title></head><body><main style="font-family:system-ui,sans-serif;max-width:36rem;margin:20vh auto;padding:0 1rem">'
            f"<h1>Back soon</h1><p>{shown}</p></main></body></html>")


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
        # This site is in maintenance (a flow or a person set it): every address of it answers 503 with its message
        if site.get("maintenance") is not None:
            return Response(None if head else _maintenance_page(site["maintenance"]), status_code=503, media_type="text/html; charset=utf-8",
                            headers={**_base_headers("no-store"), "Retry-After": str(site.get("retryAfter") or 300)})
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
            binary = file.get("encoding") == "base64"
            built = THEME_ASSET.fullmatch(rel) is not None
            kind = served_type(rel)
            is_page = kind == "text/html"
            # only a page (``text/html`` by its path) and the files the engine itself fills (the sitemap) are ever filled; only a page gets the page policy
            collections = None if binary or built or not (is_page or rel in ENGINE_XML_FILES) else await region_collections(file)
            if collections is not None:
                return await self._send_filled(scope, site, file, collections, None, head, headers, is_page=is_page)
            out = _base_headers("public, max-age=31536000, immutable" if is_hash_checked_asset(rel) else max_age)
            if is_page:
                await apply_page_policy(service, site, site["activeVersionId"], file["content"], request_origin(scope, headers, site), out)
            else:
                # A file that is not a page never runs anything, whatever it holds or the upload said: sandboxed, nothing loadable, never sniffed.  A theme or pack
                # file (an SVG above all) keeps its own policy
                out["Content-Security-Policy"] = THEME_FILE_CSP if built else NON_HTML_CSP
            file = {**file, "contentType": kind}
            out["ETag"] = file["etag"]
            # fonts, pictures and scripts of a theme are read by a sandboxed page, which has no origin: they carry no credentials
            if built:
                out["Access-Control-Allow-Origin"] = "*"
            if headers.get("if-none-match") == file["etag"] and file["status"] == 200:
                return Response(status_code=304, headers=out)
            return _send_file(out, file, base64.b64decode(file["content"]) if binary else file["content"].encode("utf-8"), head)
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
        return await _site_not_found(service, site, head, max_age, request_origin(scope, headers, site), path, headers.get("referer", ""))


    async def _send_filled(self, scope: dict, entry: dict, file: dict, collections: list[str], key: Optional[str], head: bool,
                           request_headers: dict[str, str], is_page: bool = True) -> Response:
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
                if not_found:
                    await apply_page_policy(service, entry, entry["activeVersionId"], content, request_origin(scope, request_headers, entry), out)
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
        if is_page:
            await apply_page_policy(service, entry, entry["activeVersionId"], body_text, request_origin(scope, request_headers, entry), out)
        else:
            # a file the engine fills that is not a page (the sitemap): its fixed type, sandboxed, never the page policy
            file = {**file, "contentType": served_type(file.get("path") or "/sitemap.xml")}
            out["Content-Security-Policy"] = NON_HTML_CSP
        out["ETag"] = etag
        if request_headers.get("if-none-match") == etag:
            return Response(status_code=304, headers=out)
        return _send_file(out, {**file, "status": file.get("status") or 200}, data, head)


async def _site_not_found(service: SiteService, site: dict, head: bool, max_age: str, origin: Optional[str], path: str = "", referrer: str = "") -> Response:
    # sampled, never awaited by the visitor: the event is for "tell me about broken links" (a GET only; ``path`` is the full request path)
    if not head and path:
        service.report_not_found(site["siteId"], path, referrer)
    not_found = await service.store.get_version_file(site["activeVersionId"], "/404")
    out = _base_headers(max_age)
    if not_found:
        await apply_page_policy(service, site, site["activeVersionId"], not_found["content"], origin, out)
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
        headers = {k.decode("latin-1").lower(): v.decode("latin-1") for k, v in scope.get("headers", [])}
        return await _site_not_found(service, site, request.method == "HEAD", f"public, max-age={service.cache_seconds}", request_origin(scope, headers, site), path,
                                     headers.get("referer", ""))

    return owner


_PLAIN_HOST = re.compile(r"[a-z0-9.-]*")
_ID_SEGMENT = re.compile(r"[A-Za-z0-9_-]{1,64}")
_HOST_SPLIT = re.compile(r"[\s,;@\\/]+")


def _isolated_for(host: str, isolated: dict[str, str]) -> Optional[str]:
    """The site that isolates one host value: lower case, no port, no trailing dot; a value that is not a plain host name (junk around a listed host) counts as
    that host, so a malformed value can only make a request more isolated, never less."""
    host = host.strip(".")
    found = isolated.get(host)
    if found is not None or _PLAIN_HOST.fullmatch(host):
        return found
    for token in _HOST_SPLIT.split(host):
        found = isolated.get(re.sub(r":\d*$", "", token).strip("."))
        if found is not None:
            return found
    return None


def request_hosts(scope: dict) -> list[str]:
    """Every host value the gate looks at: the derived host, the ``Host`` header and every ``X-Forwarded-Host`` value (plain, lower case, no port, no trailing dot)."""
    headers = {k.decode("latin-1").lower(): v.decode("latin-1") for k, v in scope.get("headers", [])}
    candidates = [request_hostname(scope), hostname_of(headers.get("host", "")), *(hostname_of(x) for x in headers.get("x-forwarded-host", "").split(",") if x.strip())]
    return list(dict.fromkeys(x.strip(".") for x in candidates if x.strip(".")))


def isolated_site_of(scope: dict, isolated: dict[str, str]) -> Optional[str]:
    """The id of the site that keeps the Console off the host this request is for, or None.  A request is isolated when its ``Host`` header, ANY of its
    ``X-Forwarded-Host`` values (trusted proxy or not) or the host the site middleware derives (``request_hostname``) is a host of a site with ``isolateHost`` on: a
    header can only add isolation, never remove it."""
    for host in request_hosts(scope):
        found = _isolated_for(host, isolated)
        if found is not None:
            return found
    return None


class SiteHostGate:
    """The outermost middleware of the app (``isolateHost``, spec "A site and the Console on one address"): a request for a host of a site that keeps the Console
    off its hosts is answered only with the site's pages and built files (through the site middleware), the anonymous public routes of that site and the public
    routes the block packs that are on declare; everything else (the Console, the private API, the sockets, other plugins' and other sites' routes) gets the site's
    404 page, whatever the sign-in middleware or any route would have said.  A WebSocket on such a host is closed before it is accepted (no allowed route is one)."""

    def __init__(self, app: Any, service: SiteService) -> None:
        self.app = app
        self.service = service
        self._pages = SiteRootMiddleware(None, service)

    async def __call__(self, scope: dict, receive: Any, send: Any) -> None:
        kind = scope["type"]
        if kind not in ("http", "websocket"):
            await self.app(scope, receive, send)
            return
        isolated = await self.service.isolated_hosts()
        site_id = isolated_site_of(scope, isolated) if isolated else None
        if site_id is None:
            await self.app(scope, receive, send)
            return
        if kind == "websocket":
            await send({"type": "websocket.close", "code": 1008})
            return
        if await self._allowed(scope, site_id):
            await self.app(scope, receive, send)
            return
        response = await self._site_answer(scope, site_id)
        if _isolated_for(request_hostname(scope), isolated) is None:
            # isolated only by a header (a forwarded host that is not the one the request was made for): a cache in front must neither keep this answer for the
            # address the request was made for nor serve it to a request without the header
            response.headers["Cache-Control"] = "no-store"
            response.headers["Vary"] = "Host, X-Forwarded-Host"
        await response(scope, receive, send)

    async def _allowed(self, scope: dict, site_id: str) -> bool:
        path: str = scope["path"]
        if not path.startswith("/api/"):
            return False
        store = self.service.store
        if path.startswith(SITE_PUBLIC_PREFIX + "/"):
            segments = path[len(SITE_PUBLIC_PREFIX) + 1:].removesuffix("/").split("/")
            if any(x in ("", ".", "..") for x in segments):
                return False
            if segments[0] == "sites":
                return len(segments) >= 3 and segments[1] == site_id and all(_ID_SEGMENT.fullmatch(x) for x in segments[1:3])
            if segments[0] == "forms" and len(segments) == 2 and _ID_SEGMENT.fullmatch(segments[1]):
                form = await store.get_form(segments[1])
                return bool(form) and form["siteId"] == site_id
            if segments[0] == "media" and len(segments) == 3 and _ID_SEGMENT.fullmatch(segments[1]):
                media = await store.get_media(segments[1])
                return bool(media) and media["siteId"] == site_id
            return False
        # a route ending in ``/`` is a prefix (as in the page policy's ``connect-src``: ``/api/qd/weather/public/``), any other is that address
        if any(x in (".", "..") for x in path.split("/")):
            return False
        return any(path == route if not route.endswith("/") else path.startswith(route) or path == route[:-1]
                   for pack in self.service.blocks.bundle_packs() for route in pack.get("publicRoutes") or [])  # type: ignore[attr-defined]

    async def _site_answer(self, scope: dict, site_id: str) -> Response:
        service = self.service
        path: str = scope["path"]
        method = scope.get("method")
        if method not in ("GET", "HEAD"):
            # a script or an API client gets something it can parse, and no page is rendered for a POST
            return JSONResponse({"error": "not found", "code": "not_found"}, status_code=404, headers=_base_headers("no-store"))
        table = await service.routing_table()
        if method in ("GET", "HEAD") and not _RESERVED.match(path):
            raw_path = scope.get("raw_path")
            raw = raw_path.decode("latin-1").split("?", 1)[0] if raw_path else path
            host = request_hostname(scope)
            site = pick_site(table, host, raw)
            # only a site that lists this host (never a site without hosts, which the Console's address would also show)
            if site is not None and host in site["hosts"] and site["siteId"] == site_id:  # never another site (a forwarded host can isolate a request that is for another host)
                response = await self._pages._answer(scope)
                if response is not None:
                    return response
        entry = next((e for e in table if e["siteId"] == site_id), None)
        if entry is None:
            out = _base_headers("no-store")
            out["Content-Type"] = "text/html; charset=utf-8"
            return Response(content=b"" if method == "HEAD" else b"Not found", status_code=404, headers=out)
        headers = {k.decode("latin-1").lower(): v.decode("latin-1") for k, v in scope.get("headers", [])}
        return await _site_not_found(service, entry, method == "HEAD", f"public, max-age={service.cache_seconds}", request_origin(scope, headers, entry))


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
