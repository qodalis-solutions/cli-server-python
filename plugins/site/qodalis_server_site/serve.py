"""Serving the published sites at the server's root, by host name and path (an ASGI middleware: ``GET`` and ``HEAD``,
never ``/api/``, ``/ws/`` or ``/qd/``; what no site serves goes on to the host application)."""

from __future__ import annotations

import re
from typing import Any, Optional
from urllib.parse import urlsplit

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
        headers = {k.decode("latin-1").lower(): v.decode("latin-1") for k, v in scope.get("headers", [])}
        host = hostname_of(headers.get("host", ""))
        table = await service.routing_table()
        site = pick_site(table, host, path)
        if site is None:
            return None
        head = scope["method"] == "HEAD"
        max_age = f"public, max-age={service.cache_seconds}"
        query = scope.get("query_string", b"").decode("latin-1")
        search = f"?{query}" if query else ""
        if len(path) > 1 and path.endswith("/"):
            return RedirectResponse(f"{path.rstrip('/') or '/'}{search}", status_code=301, headers=_base_headers(max_age))
        rel = path[len(site["pathPrefix"]):] or "/"
        file = await service.store.get_version_file(site["activeVersionId"], rel)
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
        redirect = await service.store.find_redirect(site["siteId"], rel)
        if redirect:
            target = site["pathPrefix"] + redirect["toPath"] if redirect["toPath"].startswith("/") else redirect["toPath"]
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
