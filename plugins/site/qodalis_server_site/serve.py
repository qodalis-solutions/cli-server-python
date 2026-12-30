"""Serving the published sites at the server's root, by host name and path (an ASGI middleware: ``GET`` and ``HEAD``,
never ``/api/``, ``/ws/`` or ``/qd/``; what no site serves goes on to the host application)."""

from __future__ import annotations

import re
from typing import Any, Optional
from urllib.parse import unquote

from starlette.responses import RedirectResponse, Response

from .service import SiteService

#: Sent on every response of a site: no script, styles and images from the site, frames of two video hosts, forms to itself.
SITE_CSP = ("default-src 'none'; img-src 'self' data: https:; style-src 'self'; "
            "frame-src https://www.youtube-nocookie.com https://player.vimeo.com; form-action 'self'; base-uri 'none'; frame-ancestors 'self'")

_RESERVED = re.compile(r"^/(api|ws|qd)(/|$)")


def hostname_of(value: str) -> str:
    """The host name of a ``Host`` header value: lower case, no port, no brackets of an IPv6 literal."""
    v = re.sub(r"^[a-z][a-z0-9+.-]*://", "", value.strip().lower())
    v = re.split(r"[/?#]", v, maxsplit=1)[0]
    if v.startswith("["):
        end = v.find("]")
        return v[1:end] if end != -1 else v[1:]
    return re.sub(r":\d*$", "", v)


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
        path: str = scope["path"]
        raw_path = scope.get("raw_path")
        raw = raw_path.decode("latin-1").split("?", 1)[0] if raw_path else path
        headers = {k.decode("latin-1").lower(): v.decode("latin-1") for k, v in scope.get("headers", [])}
        raw_host = headers.get("host", "")
        if getattr(getattr(scope.get("app"), "state", None), "qd_trust_proxy", False):
            # behind a trusted proxy the host is the first X-Forwarded-Host, as in the server's own host gate
            forwarded = headers.get("x-forwarded-host", "").split(",")[0].strip()
            raw_host = forwarded or raw_host
        host = hostname_of(raw_host)
        table = await service.routing_table()
        site = pick_site(table, host, path)
        if site is None:
            return None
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
        file = None if unsafe else await service.store.get_version_file(site["activeVersionId"], rel)
        if file:
            out = _base_headers("public, max-age=31536000, immutable" if rel.startswith("/assets/") else max_age)
            out["ETag"] = file["etag"]
            if headers.get("if-none-match") == file["etag"] and file["status"] == 200:
                return Response(status_code=304, headers=out)
            ctype = file["contentType"]
            if re.match(r"^(text/|application/xml)", ctype) and not re.search("charset", ctype, re.I):
                ctype += "; charset=utf-8"
            out["Content-Type"] = ctype
            body = file["content"].encode("utf-8")
            if head:
                out["Content-Length"] = str(len(body))
                body = b""
            return Response(content=body, status_code=file["status"] or 200, headers=out)
        redirect = None if unsafe else await service.store.find_redirect(site["siteId"], rel)
        if redirect:
            internal = redirect["toPath"].startswith("/")
            target = site["pathPrefix"] + redirect["toPath"] if internal else redirect["toPath"]
            if is_safe_internal_location(target) if internal else re.match(r"https?://", target, re.I):
                return RedirectResponse(target, status_code=301, headers=_base_headers(max_age))
        if site["pathPrefix"] == "" and not site["hosts"]:
            return None
        not_found = await service.store.get_version_file(site["activeVersionId"], "/404")
        out = _base_headers(max_age)
        out["Content-Type"] = "text/html; charset=utf-8"
        body = (not_found["content"] if not_found else "Not found").encode("utf-8")
        if head:
            out["Content-Length"] = str(len(body))
            body = b""
        return Response(content=body, status_code=404, headers=out)
