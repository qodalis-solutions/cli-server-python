"""Which ``Host`` a server without sign-in answers (contract 21.2).

DNS rebinding lets any page be "same origin" with a server it reaches by a name it controls, so a server without sign-in (which treats every
caller as its administrator) accepts a domain name only when it is listed (option ``allowed_hosts`` / ``QD_ALLOWED_HOSTS``, or the host of an
allowed origin; ``*`` accepts every name, for a deployment that chose to).  Loopback names and IP literals are always accepted.  A protected
server is not affected: a page that rebinds a name has no session."""

from __future__ import annotations

import ipaddress
import json
import re
from typing import Any, Callable, Iterable, Optional

#: The attribute of ``app.state`` the policy is stored under, so the origin checks (``is_same_origin``) can read it from the scope's app.
STATE_KEY = "qd_host_policy"


def hostname_of(value: str) -> str:
    """The host name of a ``Host`` header value, a URL or an origin: lower case, no port, no brackets of an IPv6 literal."""
    v = value.strip().lower()
    v = re.sub(r"^[a-z][a-z0-9+.-]*://", "", v)
    v = re.split(r"[/?#]", v, maxsplit=1)[0]
    if v.startswith("["):
        end = v.find("]")
        return v[1:end] if end != -1 else v[1:]
    return re.sub(r":\d*$", "", v)


def is_loopback_or_ip_host(hostname: str) -> bool:
    """``localhost``, ``*.localhost`` or an IP literal: a name no other site can point at the server from a browser's point of view."""
    if hostname == "localhost" or hostname.endswith(".localhost"):
        return True
    try:
        ipaddress.ip_address(hostname)
        return True
    except ValueError:
        return False


def parse_allowed_hosts(option: Optional[Iterable[str]], env: Optional[str]) -> list[str]:
    """The entries of the option and of ``QD_ALLOWED_HOSTS`` (comma separated), as host names."""
    entries = [hostname_of(e) for e in [*(option or []), *(env or "").split(",")]]
    seen: list[str] = []
    for e in entries:
        if e and e not in seen:
            seen.append(e)
    return seen


class HostPolicy:
    def __init__(self, listed: Callable[[], Iterable[str]], enforced: Callable[[], bool]) -> None:
        self._listed = listed
        self._enforced = enforced

    @property
    def enforcing(self) -> bool:
        return bool(self._enforced())

    def names(self) -> list[str]:
        """The names an unprotected server accepts besides loopback and IP literals."""
        out: list[str] = []
        for e in self._listed():
            n = hostname_of(e)
            if n and n not in out:
                out.append(n)
        return out

    def knows(self, hostname: str) -> bool:
        """Whether a host name may reach the server (always true on a protected one)."""
        if not self._enforced():
            return True
        name = hostname_of(hostname)
        if is_loopback_or_ip_host(name):
            return True
        for entry in self.names():
            if entry == "*":
                return True
            if entry.startswith("*."):
                if name.endswith(entry[1:]) and len(name) > len(entry) - 1:
                    return True
            elif entry == name:
                return True
        return False

    def allows_scope(self, scope: Any, trust_proxy: bool | int = False) -> bool:
        """Whether the host this request was made to is accepted (no ``Host`` header: not a browser, accepted)."""
        if not self._enforced():
            return True
        # The ``Host`` the connection carries must be allowed; with ``trust_proxy`` the forwarded host (used for building URLs) must be too (contract 23):
        # a page cannot name an allowed host in a header it sets itself
        host = _header(scope, "host")
        if host and not self.knows(host):
            return False
        if trust_proxy:
            fwd = _header(scope, "x-forwarded-host")
            if fwd and fwd.split(",")[0].strip():
                return self.knows(fwd.split(",")[0].strip())
        return True


def _header(scope: Any, name: str) -> Optional[str]:
    raw = name.encode("latin-1")
    for key, value in (scope.get("headers") if isinstance(scope, dict) else None) or []:
        if key.lower() == raw:
            return value.decode("latin-1")
    return None


HOST_NOT_ALLOWED_MESSAGE = "forbidden: this host name is not allowed on a server without sign-in (set allowed_hosts or QD_ALLOWED_HOSTS)"


class AllowedHostsMiddleware:
    """Refuses an HTTP request or a socket upgrade made to a host name an unprotected server does not know (403 ``host_not_allowed``), and the origin
    checks read the policy from ``app.state``."""

    def __init__(self, app: Any, policy: HostPolicy, trust_proxy: bool | int = False, pages: Any = None) -> None:
        self.app = app
        self.policy = policy
        self.trust_proxy = trust_proxy
        #: The server's error pages (``server.errorPages``): a browser gets the 403 page, everything else the JSON answer
        self.pages = pages

    async def __call__(self, scope: dict, receive: Any, send: Any) -> None:
        if scope["type"] in ("http", "websocket"):
            if not self.policy.allows_scope(scope, self.trust_proxy):
                if scope["type"] == "websocket":
                    # Refused before the handshake: the client sees HTTP 403
                    await receive()
                    if "websocket.http.response" in (scope.get("extensions") or {}):
                        await send({"type": "websocket.http.response.start", "status": 403, "headers": [(b"content-length", b"0")]})
                        await send({"type": "websocket.http.response.body", "body": b""})
                    else:
                        await send({"type": "websocket.close", "code": 1008})
                    return
                if self.pages is not None and await self._page(scope, receive, send):
                    return
                body = json.dumps({"error": HOST_NOT_ALLOWED_MESSAGE, "code": "host_not_allowed"}).encode()
                await send({"type": "http.response.start", "status": 403, "headers": [(b"content-type", b"application/json"), (b"content-length", str(len(body)).encode())]})
                await send({"type": "http.response.body", "body": body})
                return
        await self.app(scope, receive, send)

    async def _page(self, scope: dict, receive: Any, send: Any) -> bool:
        """The 403 page for a browser outside ``/api`` and ``/ws``; false when the request is not one."""
        from starlette.requests import Request

        from .error_pages import is_api_path, request_wants_html

        request = Request(scope, receive)
        if is_api_path(request.url.path) or not request_wants_html(request):
            return False
        try:
            response = await self.pages.render(request, 403)
        except Exception:  # noqa: BLE001 - the JSON answer follows
            return False
        await response(scope, receive, send)
        return True


class ServerRootService:
    """The plugin service ``server.root``: who answers ``GET /``.

    The admin plugin sets ``console_redirect`` (true while "Open the Console at the server's address" is on); a plugin that serves pages at the
    root adds an owner to ``owners`` (``async def owns(scope) -> bool``, true when it answers that request).  An owner wins over the redirect,
    whatever order the plugins are mounted in."""

    def __init__(self) -> None:
        self.console_redirect: Optional[Callable[[], bool]] = None
        self.owners: list[Callable[[Any], Any]] = []

    def redirects_to_console(self) -> bool:
        try:
            return bool(self.console_redirect and self.console_redirect() is True)
        except Exception:  # noqa: BLE001 - a setting that cannot be read leaves the root to the host
            return False
