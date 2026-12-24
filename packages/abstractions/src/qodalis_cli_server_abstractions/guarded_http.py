"""An HTTP client that never reaches a private network: the guard behind webhooks and the shared HTTP action.

Names are resolved once and every address is checked (the connection goes to a checked one, so a name cannot change its
answer between the check and the connect), IP literals are checked, only ``http`` and ``https`` are served, redirects are
never followed (a 3xx is the answer) and the answer's body is read only up to a limit.  Needs ``httpx`` (a dependency of the
server, and of every plugin that makes HTTP calls); it is imported when a request is made."""

from __future__ import annotations

import asyncio
import ipaddress
import socket
import urllib.parse
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable, Mapping, Optional, Union

__all__ = [
    "GuardedBlockedError",
    "GuardedFetchFn",
    "GuardedResponse",
    "guarded_fetch",
    "is_public_address",
    "resolve_public_address",
]


class GuardedBlockedError(Exception):
    """A request the guard refused: not an http(s) URL, or a private or special address."""


@dataclass
class GuardedResponse:
    """What a guarded request answers."""

    status: int
    #: Every answer header, lower-case names (repeated ones joined with ``, ``).
    headers: dict[str, str] = field(default_factory=dict)
    #: The body read, when ``max_body_bytes`` was set (UTF-8, at most that many bytes).
    text: Optional[str] = None
    #: True when the body was longer than ``max_body_bytes`` (``text`` holds what was read).
    truncated: bool = False

    @property
    def ok(self) -> bool:
        return 200 <= self.status < 300


#: What :func:`guarded_fetch` is: tests and actions inject their own (same keyword arguments).
GuardedFetchFn = Callable[..., Awaitable[GuardedResponse]]


def _private_v4(b: bytes) -> bool:
    a, c = b[0], b[1]
    return (
        a == 0  # this network, unspecified
        or a == 10
        or (a == 100 and 64 <= c <= 127)  # carrier-grade NAT
        or a == 127
        or (a == 169 and c == 254)  # link-local, cloud metadata
        or (a == 172 and 16 <= c <= 31)
        or (a == 192 and c == 0 and b[2] in (0, 2))  # 192.0.0.0/24 (protocol assignments), 192.0.2.0/24 (documentation)
        or (a == 192 and c == 168)
        or (a == 198 and c in (18, 19))  # benchmarking
        or (a == 198 and c == 51 and b[2] == 100)
        or (a == 203 and c == 0 and b[2] == 113)
        or a >= 224  # multicast, reserved, broadcast
    )


def is_public_address(ip: str) -> bool:
    """True when ``ip`` is a public unicast address a request may go to.  Loopback, private, link-local, carrier-grade NAT,
    unique-local, multicast, unspecified and documentation addresses are not, in IPv4 and IPv6, also as IPv4-mapped
    (``::ffff:127.0.0.1``), IPv4-compatible, NAT64 (``64:ff9b::/96``), 6to4 and Teredo forms."""
    text = ip.strip()
    if text.startswith("[") and text.endswith("]"):
        text = text[1:-1]
    text = text.split("%")[0]
    try:
        address = ipaddress.ip_address(text)
    except ValueError:
        return False
    b = address.packed
    if isinstance(address, ipaddress.IPv4Address):
        return not _private_v4(b)

    def zero(start: int, end: int) -> bool:
        return all(x == 0 for x in b[start:end])

    def eq(start: int, *values: int) -> bool:
        return all(b[start + n] == v for n, v in enumerate(values))

    def v4(*octets: int) -> bool:
        return not _private_v4(bytes(octets))

    if zero(0, 16):  # ::
        return False
    if zero(0, 15) and b[15] == 1:  # ::1
        return False
    # 100::/64 (discard-only) and 2001:db8::/32 (documentation)
    if eq(0, 0x01, 0x00) and zero(2, 8):
        return False
    if eq(0, 0x20, 0x01, 0x0D, 0xB8):
        return False
    # Forms that carry an IPv4 address are judged by it
    if zero(0, 12):  # ::a.b.c.d (IPv4-compatible)
        return v4(*b[12:])
    if zero(0, 10) and eq(10, 0xFF, 0xFF):  # ::ffff:a.b.c.d (IPv4-mapped)
        return v4(*b[12:])
    if zero(0, 8) and eq(8, 0xFF, 0xFF, 0x00, 0x00):  # ::ffff:0:a.b.c.d (IPv4-translated)
        return v4(*b[12:])
    if eq(0, 0x00, 0x64, 0xFF, 0x9B) and zero(4, 12):  # 64:ff9b::/96 (NAT64)
        return v4(*b[12:])
    # 64:ff9b:1::/48 (local-use NAT64, RFC 6052: the address sits in bits 48-63 and 72-87)
    if eq(0, 0x00, 0x64, 0xFF, 0x9B, 0x00, 0x01):
        return v4(b[6], b[7], b[9], b[10])
    if eq(0, 0x20, 0x02):  # 6to4: 2002:AABB:CCDD::/48
        return v4(*b[2:6])
    if eq(0, 0x20, 0x01, 0x00, 0x00):  # Teredo 2001::/32: the server and the client (inverted) must both be public
        return v4(*b[4:8]) and v4(*(x ^ 0xFF for x in b[12:16]))
    if (b[0] & 0xFE) == 0xFC:  # fc00::/7 unique local
        return False
    if b[0] == 0xFE and (b[1] & 0xC0) == 0x80:  # fe80::/10 link-local
        return False
    if b[0] == 0xFE and (b[1] & 0xC0) == 0xC0:  # fec0::/10 site-local (deprecated)
        return False
    if b[0] == 0xFF:  # multicast
        return False
    return True


def _target_of(url: str) -> tuple[urllib.parse.SplitResult, str]:
    try:
        parts = urllib.parse.urlsplit(url)
        host = parts.hostname or ""
        parts.port  # noqa: B018 - raises ValueError for a bad port
    except ValueError:
        raise GuardedBlockedError("the webhook URL is not valid") from None
    if parts.scheme not in ("http", "https"):
        raise GuardedBlockedError("the webhook URL must be http or https")
    if not host:
        raise GuardedBlockedError("the webhook URL is not valid")
    return parts, host


def _is_ip_literal(host: str) -> bool:
    try:
        ipaddress.ip_address(host.split("%")[0])
        return True
    except ValueError:
        return False


async def resolve_public_address(url: str) -> str:
    """The address of ``url``'s host that was checked and may be connected to.  Raises :class:`GuardedBlockedError` for a URL that
    is not http or https, an IP literal that is not public, or a name with any non-public address, and ``OSError`` for a name that
    does not resolve."""
    parts, host = _target_of(url)
    if _is_ip_literal(host):
        if not is_public_address(host):
            raise GuardedBlockedError("the webhook host is a private or special address")
        return host.split("%")[0]
    port = parts.port or (443 if parts.scheme == "https" else 80)
    infos = await asyncio.to_thread(socket.getaddrinfo, host, port, type=socket.SOCK_STREAM)
    addresses = [i[4][0].split("%")[0] for i in infos]
    if not addresses or any(not is_public_address(a) for a in addresses):
        raise GuardedBlockedError("the host resolves to a private or special address")
    return addresses[0]


async def guarded_fetch(
    url: str,
    *,
    method: str = "GET",
    headers: Optional[Mapping[str, str]] = None,
    body: Union[str, bytes, None] = None,
    timeout: Optional[float] = None,
    allow_private: bool = False,
    max_body_bytes: Optional[int] = None,
    client: Any = None,
) -> GuardedResponse:
    """One http(s) request whose target is checked (see the module's docstring).  ``allow_private`` allows loopback, private and
    other special addresses (a host's ``allow_private_webhook_hosts``).  The body is read only when ``max_body_bytes`` is set,
    up to that many bytes.  ``client`` is an ``httpx.AsyncClient`` (default: a new one that follows no redirect and reads no
    proxy setting); errors of the request are ``httpx.HTTPError``s.  Raises :class:`GuardedBlockedError` for a refused target."""
    try:
        import httpx  # noqa: PLC0415 - only needed when a request is made
    except ImportError as err:
        raise ImportError("guarded_fetch needs httpx: install the extra, pip install 'qodalis-cli-server-abstractions[http]'") from err

    parts, host = _target_of(url)
    send_url = url
    request_headers = dict(headers or {})
    extensions: dict[str, Any] = {}
    if not allow_private:
        ip = await resolve_public_address(url)
        if not _is_ip_literal(host):
            # Connect to the address that was checked; the Host header and the TLS server name stay the original host
            netloc = f"[{ip}]" if ":" in ip else ip
            if parts.port:
                netloc += f":{parts.port}"
            send_url = urllib.parse.urlunsplit((parts.scheme, netloc, parts.path, parts.query, ""))
            request_headers["Host"] = host + (f":{parts.port}" if parts.port else "")
            extensions = {"sni_hostname": host}
    content = body.encode("utf-8") if isinstance(body, str) else body
    own = client is None
    http = client if client is not None else httpx.AsyncClient(timeout=timeout, follow_redirects=False, trust_env=False)
    try:
        async with http.stream(
            method.upper(), send_url, headers=request_headers, content=content, extensions=extensions,
            **({"timeout": timeout} if timeout is not None and not own else {}),
        ) as res:
            answer_headers: dict[str, str] = {}
            for name, value in res.headers.multi_items():
                key = name.lower()
                answer_headers[key] = f"{answer_headers[key]}, {value}" if key in answer_headers else value
            answer = GuardedResponse(status=res.status_code, headers=answer_headers)
            if max_body_bytes is None:
                return answer
            chunks: list[bytes] = []
            size = 0
            async for chunk in res.aiter_bytes():
                room = max_body_bytes - size
                if len(chunk) > room:
                    chunks.append(chunk[:room])
                    answer.truncated = True
                    break
                chunks.append(chunk)
                size += len(chunk)
            answer.text = b"".join(chunks).decode("utf-8", errors="replace")
            return answer
    finally:
        if own:
            await http.aclose()
