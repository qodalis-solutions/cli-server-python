"""What the admin plugin's Plugin store client offers the other plugins (``services.get("plugin-store")``): the store's JSON, guarded downloads of
tarballs (the site plugin installs site themes with it), the integrity of bytes and the one strict tarball reader (``npm_tarball``).  Port of
Node's ``PluginStoreApi`` (``server-plugin-marketplace.ts`` ``storeApi()``).

A download is a security boundary.  The rules, all of them refusals with a message that never carries what the other side answered:

- the host must be the store's, the npm registry's or one of ``download_hosts`` (plus the ``extra_hosts`` of one call), compared with its port;
- ``https`` only (``http`` for the first address when the store itself is ``http``), no credentials in the address, no IP literal (any form:
  dotted, numeric, hex, IPv6), no backslash, blank or non-ASCII character in the address;
- ``Content-Length`` over the cap refused before the body is read, and a running cap while it is read;
- redirects are never followed by the transport: at most 3 hops are followed here, each checked like the first;
- the host resolves only to public addresses (no private, loopback, link-local, unique-local, carrier-grade NAT, documentation, benchmarking,
  multicast, nor an IPv6 form carrying one of them), and the connection goes to the address that was checked, with the TLS name of the host (the
  store's own host is exempt from the address check: an operator may run it locally);
- refused when an environment proxy would carry the request (``HTTPS_PROXY``, ``HTTP_PROXY``, ``ALL_PROXY``): the proxy resolves names itself, so the
  address cannot be checked;
- when a ``fetch`` or ``download`` is injected (tests), it is used as given: it must not follow redirects, and no address check is made.

The store's JSON is never followed to another address either (a redirect is an error).  Only ``sha512`` integrities exist here (``integrity``); the
caller refuses another algorithm (``integrity_unsupported``)."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import http.client
import io
import ipaddress
import os
import re
import select
import socket
import ssl
import threading
import time
from dataclasses import dataclass
from typing import Any, Callable, Iterable, Mapping, Optional
from urllib.parse import urljoin, urlsplit

from .console_marketplace import (
    MARKETPLACE_API_PATH,
    ConsoleMarketplaceError,
    MarketplaceFetch,
    MarketplaceResponse,
)
from .npm_tarball import read_npm_tarball

#: The most JSON the store may answer.
MAX_STORE_JSON_BYTES = 5 * 1024 * 1024
#: The redirects a download follows (each one checked like the first address).
MAX_REDIRECTS = 3
_USER_AGENT = "qodalis-server-python"
_PLAIN_ADDRESS = re.compile(r"[\x21-\x7e]+")
_NUMERIC_LABEL = re.compile(r"(0[xX][0-9a-fA-F]*|[0-9]+)")
_DEFAULT_PORTS = {"http": 80, "https": 443}


# ------------------------------------------------------------------------ addresses a download must not go to


def _private_v4(a: int, b: int, c: int) -> bool:
    return (
        a in (0, 10, 127) or (a == 100 and 64 <= b <= 127) or (a == 169 and b == 254) or (a == 172 and 16 <= b <= 31) or (a == 192 and b == 168)
        or (a == 192 and b == 0 and c <= 2) or (a == 192 and b == 88 and c == 99) or (a == 198 and b in (18, 19)) or (a == 198 and b == 51 and c == 100) or (a == 203 and b == 0 and c == 113)
        or a >= 224
    )


def is_private_address(address: str) -> bool:
    """Whether an address is one a download must not go to: private, loopback, link-local, unspecified, multicast, carrier-grade NAT, benchmarking,
    documentation, unique-local, and the IPv6 forms that carry an IPv4 address or hide one (IPv4-mapped in both spellings, IPv4-compatible, NAT64,
    6to4, Teredo).  An address that cannot be read is refused."""
    bare = address.strip()
    if bare.startswith("[") and bare.endswith("]"):
        bare = bare[1:-1]
    bare = bare.split("%", 1)[0]
    try:
        ip = ipaddress.ip_address(bare)
    except ValueError:
        return True
    if isinstance(ip, ipaddress.IPv4Address):
        a, b, c, _ = ip.packed
        return _private_v4(a, b, c)
    p = ip.packed

    def v4(at: int) -> bool:
        return _private_v4(p[at], p[at + 1], p[at + 2])

    if all(x == 0 for x in p[:12]):
        return True  # ::, ::1 and the IPv4-compatible ::a.b.c.d
    if all(x == 0 for x in p[:10]) and p[10] == 0xFF and p[11] == 0xFF:
        return v4(12)  # IPv4-mapped, dotted or hex
    if all(x == 0 for x in p[:8]) and p[8] == 0xFF and p[9] == 0xFF and p[10] == 0 and p[11] == 0:
        return v4(12)  # IPv4-translated ::ffff:0:a.b.c.d (SIIT, RFC 2765): the IPv4 address it carries is checked
    if p[0] == 0x01 and all(x == 0 for x in p[1:8]):
        return True  # the discard-only prefix 100::/64
    if p[0] == 0 and p[1] == 0x64 and p[2] == 0xFF and p[3] == 0x9B:
        return v4(12) if all(x == 0 for x in p[4:12]) else True  # NAT64 (the local-use 64:ff9b:1::/48 is refused)
    if p[0] == 0x20 and p[1] == 0x02:
        return v4(2)  # 6to4
    if p[0] == 0x20 and p[1] == 0x01 and p[2] == 0x00 and p[3] == 0x00:
        return True  # Teredo
    if p[0] == 0x20 and p[1] == 0x01 and p[2] == 0x0D and p[3] == 0xB8:
        return True  # documentation
    return (p[0] & 0xFE) == 0xFC or p[0] == 0xFF or (p[0] == 0xFE and ((p[1] & 0xC0) == 0x80 or (p[1] & 0xC0) == 0xC0))


def env_proxy_configured(scheme: str, host: str, env: Optional[Mapping[str, str]] = None) -> bool:
    """Whether the standard library's clients (urllib, httpx, requests) would send a ``scheme`` request to ``host`` through a proxy named in the
    environment (``HTTPS_PROXY``/``HTTP_PROXY``/``ALL_PROXY``, either case, unless ``NO_PROXY`` names the host or its domain).  The proxy resolves names itself, so
    the pinned-address check cannot be done."""
    source = os.environ if env is None else env
    lowered = {str(k).lower(): v for k, v in source.items() if str(k).lower().endswith("_proxy") and v}
    proxy = lowered.get(f"{scheme}_proxy") or lowered.get("all_proxy")
    if not proxy:
        return False
    for entry in lowered.get("no_proxy", "").split(","):
        item = entry.strip().lower().lstrip("*").lstrip(".")
        if entry.strip() == "*" or (item and (host == item or host.endswith("." + item))):
            return False
    return True


# ------------------------------------------------------------------------ addresses of downloads


@dataclass(frozen=True)
class _Target:
    url: str
    scheme: str
    hostname: str
    port: int
    #: ``host`` or ``host:port`` (the port only when not the scheme's default), lower case: what the allow-list holds
    host: str
    #: path and query, as sent
    request: str


def _ip_literal(hostname: str) -> bool:
    """An IP address in any form (IPv6, dotted, a whole number, hex, octal): a name never ends in a number label."""
    if ":" in hostname:
        return True
    try:
        ipaddress.ip_address(hostname)
        return True
    except ValueError:
        pass
    last = hostname.rstrip(".").rsplit(".", 1)[-1]
    return bool(_NUMERIC_LABEL.fullmatch(last))


def parse_download_address(url: Any) -> Optional[_Target]:
    """The checked parts of an address, or ``None`` when it is not a plain ``http(s)`` address (blank, backslash, non-ASCII or control characters,
    credentials, an invalid port, no host)."""
    if not isinstance(url, str) or _PLAIN_ADDRESS.fullmatch(url) is None or "\\" in url:
        return None
    try:
        parts = urlsplit(url)
        scheme = parts.scheme.lower()
        hostname = parts.hostname
        port = parts.port
    except ValueError:
        return None
    if scheme not in _DEFAULT_PORTS or not hostname or "@" in parts.netloc:
        return None
    hostname = hostname.lower()
    effective = port if port is not None else _DEFAULT_PORTS[scheme]
    if not 0 < effective < 65536:
        return None
    host = hostname if effective == _DEFAULT_PORTS[scheme] else f"{hostname}:{effective}"
    request = (parts.path or "/") + (f"?{parts.query}" if parts.query else "")
    return _Target(url=url, scheme=scheme, hostname=hostname, port=effective, host=host, request=request)


# ------------------------------------------------------------------------ the guarded transport (the real network)


def _default_resolver(host: str, port: int) -> list[str]:
    return [info[4][0] for info in socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)]


#: the longest one socket operation may wait; the deadline of the whole download is checked after every one of them
_STEP = 5.0
_TIMEOUT = "download failed: timeout"
#: the clock of the deadline (tests replace it with a fake one); every deadline of this module is a reading of it
_now: Callable[[], float] = time.monotonic


def _left(deadline: float) -> float:
    left = deadline - _now()
    if left <= 0:
        raise ConsoleMarketplaceError(502, _TIMEOUT)
    return left


def _resolve(resolver: Callable[[str, int], list[str]], host: str, port: int, deadline: float) -> list[str]:
    """The addresses of ``host``, waiting at most until ``deadline``: the lookup runs in a daemon thread, which may linger, the request does not."""
    box: list[Any] = []

    def run() -> None:
        try:
            box.append(resolver(host, port))
        except BaseException as exc:  # noqa: BLE001
            box.append(exc)

    worker = threading.Thread(target=run, name="plugin-store-resolve", daemon=True)
    worker.start()
    worker.join(_left(deadline))
    if not box:
        raise ConsoleMarketplaceError(502, _TIMEOUT)
    if isinstance(box[0], BaseException):
        raise box[0]
    return box[0]


def _connect(addresses: list[str], port: int, deadline: float) -> socket.socket:
    """Connects to the first address that answers; every address gets an equal share of the time that is left."""
    last: Optional[OSError] = None
    for index, address in enumerate(addresses):
        share = _left(deadline) / (len(addresses) - index)
        try:
            return socket.create_connection((address, port), timeout=share)
        except OSError as exc:
            last = exc
    raise last if last is not None else OSError("no address")


class _DeadlineReader(io.RawIOBase):
    """The read side of the connection: every ``recv`` waits at most ``_STEP`` seconds and the deadline is checked after each one, so a server that
    sends a byte every few seconds is cut off at the deadline."""

    def __init__(self, sock: socket.socket, deadline: float) -> None:
        super().__init__()
        self._sock = sock
        self._deadline = deadline
        #: the socket's own file object keeps the socket open until it is closed (the socket counts its file objects)
        self._inner = sock.makefile("rb", buffering=0)

    def readable(self) -> bool:
        return True

    def readinto(self, buffer: Any) -> int:
        self._sock.settimeout(min(_left(self._deadline), _STEP))
        got = self._inner.readinto(buffer) or 0
        if got:
            _left(self._deadline)
        return got

    def close(self) -> None:
        try:
            self._inner.close()
        finally:
            super().close()


class _DeadlineSocket:
    """A socket whose ``makefile`` reads through :class:`_DeadlineReader`; everything else is the socket's."""

    def __init__(self, sock: socket.socket, deadline: float) -> None:
        self._sock = sock
        self._deadline = deadline

    def makefile(self, mode: str = "rb", buffering: Optional[int] = None, **_: Any) -> Any:
        return io.BufferedReader(_DeadlineReader(self._sock, self._deadline), 16 * 1024)

    def sendall(self, data: Any) -> None:
        self._sock.settimeout(min(_left(self._deadline), _STEP))
        self._sock.sendall(data)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._sock, name)


def _handshake(tls: ssl.SSLContext, raw: socket.socket, server_name: str, deadline: float) -> ssl.SSLSocket:
    """A TLS handshake that is checked against ``deadline`` after every step (a server may answer it one byte at a time)."""
    wrapped = tls.wrap_socket(raw, server_hostname=server_name, do_handshake_on_connect=False)
    try:
        wrapped.setblocking(False)
        while True:
            left = _left(deadline)
            try:
                wrapped.do_handshake()
                break
            except ssl.SSLWantReadError:
                select.select([wrapped], [], [], min(left, 1.0))
            except ssl.SSLWantWriteError:
                select.select([], [wrapped], [], min(left, 1.0))
        wrapped.settimeout(min(_left(deadline), _STEP))
    except BaseException:
        wrapped.close()
        raise
    return wrapped


class _PinnedHTTP(http.client.HTTPConnection):
    """Connects to the addresses that were checked, not to a name that is resolved again."""

    def __init__(self, hostname: str, port: int, addresses: list[str], deadline: float) -> None:
        super().__init__(hostname, port, timeout=max(_left(deadline), 0.001))
        self._addresses = addresses
        self._deadline = deadline

    def connect(self) -> None:
        raw = _connect(self._addresses, self.port, self._deadline)
        self.sock = _DeadlineSocket(raw, self._deadline)  # type: ignore[assignment]


class _PinnedHTTPS(http.client.HTTPSConnection):
    """As :class:`_PinnedHTTP`, with TLS verified against the host's name."""

    def __init__(self, hostname: str, port: int, addresses: list[str], deadline: float) -> None:
        tls = ssl.create_default_context()
        super().__init__(hostname, port, timeout=max(_left(deadline), 0.001), context=tls)
        self._addresses = addresses
        self._tls = tls
        self._deadline = deadline

    def connect(self) -> None:
        raw = _connect(self._addresses, self.port, self._deadline)
        try:
            self.sock = _DeadlineSocket(_handshake(self._tls, raw, self.host, self._deadline), self._deadline)  # type: ignore[assignment]
        except BaseException:
            raw.close()
            raise


def _get_blocking(
    target: _Target, headers: Mapping[str, str], deadline: float, max_bytes: int, too_large: str, allow_private: bool,
    resolver: Callable[[str, int], list[str]], read_body: bool = True,
) -> MarketplaceResponse:
    """One GET without redirects.  Refuses an address that is private (unless ``allow_private``) before connecting, a ``Content-Length`` over
    ``max_bytes`` before reading, and stops reading at ``max_bytes``.  A 3xx answer comes back with its headers and no body."""
    _left(deadline)
    try:
        addresses = list(dict.fromkeys(_resolve(resolver, target.hostname, target.port, deadline)))
    except OSError:
        raise ConsoleMarketplaceError(502, "download failed: the host cannot be resolved") from None
    if not addresses or (not allow_private and any(is_private_address(a) for a in addresses)):
        raise ConsoleMarketplaceError(502, "download refused: the host resolves to a private address")
    connection_type = _PinnedHTTPS if target.scheme == "https" else _PinnedHTTP
    connection = connection_type(target.hostname, target.port, addresses, deadline)
    try:
        connection.request(
            "GET", target.request,
            headers={"User-Agent": _USER_AGENT, "Accept-Encoding": "identity", "Connection": "close", **headers},
        )
        response = connection.getresponse()
        answer = {k.lower(): v for k, v in response.getheaders()}
        if 300 <= response.status < 400 or not read_body:
            return MarketplaceResponse(response.status, b"", answer)
        try:
            length = int(answer.get("content-length", ""))
        except ValueError:
            length = -1
        if length > max_bytes:
            raise ConsoleMarketplaceError(502, too_large)
        chunks: list[bytes] = []
        total = 0
        while True:
            _left(deadline)
            chunk = response.read(64 * 1024)
            if not chunk:
                break
            total += len(chunk)
            if total > max_bytes:
                raise ConsoleMarketplaceError(502, too_large)
            chunks.append(chunk)
        return MarketplaceResponse(response.status, b"".join(chunks), answer)
    except ConsoleMarketplaceError:
        raise
    except (http.client.HTTPException, OSError, ssl.SSLError, ValueError):
        raise ConsoleMarketplaceError(502, "download failed: tarball") from None
    finally:
        connection.close()


@dataclass
class UnpackedTarball:
    """The files of an npm tarball below its top folder: ``root`` is ``package/``, ``files`` are by path inside it."""

    root: str
    files: dict[str, bytes]


class PluginStoreApi:
    """The Plugin store client for other plugins (see the module's docstring): ``json``, ``download``, ``integrity`` and ``unpack``."""

    def __init__(
        self,
        url: str,
        install: str,
        registry: str,
        download_hosts: Iterable[str] = (),
        *,
        fetch: Optional[MarketplaceFetch] = None,
        download: Optional[MarketplaceFetch] = None,
        timeout: float = 15.0,
        resolver: Optional[Callable[[str, int], list[str]]] = None,
    ) -> None:
        self.url = url.strip().rstrip("/")
        self.install = install
        self._timeout = timeout
        #: ``fetch`` / ``download`` injected (tests): used as given, no address check
        self._fetch = fetch
        self._download = download or fetch
        self._resolver = resolver or _default_resolver
        hosts: set[str] = set()
        for address in (self.url, registry, *download_hosts):
            target = parse_download_address(address if "://" in address else f"https://{address}")
            if target is not None:
                hosts.add(target.host)
        self._hosts = hosts
        store = parse_download_address(self.url)
        self._store_host = store.host if store is not None else ""
        self._store_http = self.url.lower().startswith("http:")

    # ------------------------------------------------------------------ json

    async def json(self, path: str) -> Any:
        """``GET <store>/api/v1/qd/marketplace<path>``: the JSON, ``None`` for a 404; raises ``ConsoleMarketplaceError`` (502 ``plugin store unreachable``)
        otherwise.  The answer is never followed to another address (a redirect is an error)."""
        if not isinstance(path, str) or not path.startswith("/") or _PLAIN_ADDRESS.fullmatch(path) is None or "\\" in path:
            raise ConsoleMarketplaceError(400, "invalid plugin store path")
        url = f"{self.url}{MARKETPLACE_API_PATH}{path}"
        unreachable = ConsoleMarketplaceError(502, "plugin store unreachable")
        try:
            if self._fetch is not None:
                res = await self._fetch(url, {"Accept": "application/json"}, self._timeout)
            else:
                target = parse_download_address(url)
                if target is None:
                    raise unreachable
                deadline = _now() + self._timeout
                res = await asyncio.to_thread(
                    _get_blocking, target, {"Accept": "application/json"}, deadline, MAX_STORE_JSON_BYTES, "plugin store unreachable", True, self._resolver,
                )
        except Exception as exc:  # noqa: BLE001
            raise unreachable from exc
        if res.status == 404:
            return None
        if not res.ok:
            raise unreachable
        try:
            return res.json()
        except Exception as exc:  # noqa: BLE001
            raise unreachable from exc

    # ------------------------------------------------------------------ downloads

    async def download(self, url: str, max_bytes: int, extra_hosts: Iterable[str] = ()) -> bytes:
        """The bytes of a tarball: only from an allowed host (see the module's docstring), at most ``max_bytes``.  Raises ``ConsoleMarketplaceError``
        (502; ``download refused: ...`` for an address that may not be used, ``tarball too large``, ``download failed: tarball``)."""
        extra = {h.lower() for h in extra_hosts}
        current = url
        # one budget for the whole download: every redirect hop and the body together
        deadline = _now() + max(self._timeout, 60.0)
        for hop in range(MAX_REDIRECTS + 1):
            target = parse_download_address(current)
            if target is None:
                raise ConsoleMarketplaceError(502, "download refused: not an address")
            secure = target.scheme == "https" or (hop == 0 and target.scheme == "http" and self._store_http)
            if not secure or target.host not in self._hosts | extra or _ip_literal(target.hostname):
                raise ConsoleMarketplaceError(502, f"download refused: {target.host[:100]} is not a host the plugin store's downloads may come from")
            exempt = target.host == self._store_host
            res = await self._get(target, max_bytes, exempt, deadline)
            if 300 <= res.status < 400:
                location = _header(res.headers, "location")
                if not location or hop == MAX_REDIRECTS:
                    raise ConsoleMarketplaceError(502, "download refused: too many redirects")
                try:
                    current = urljoin(current, location)
                except ValueError:
                    raise ConsoleMarketplaceError(502, "download refused: not an address") from None
                continue
            return self._body(res, max_bytes)
        raise ConsoleMarketplaceError(502, "download refused: too many redirects")

    async def _get(self, target: _Target, max_bytes: int, exempt: bool, deadline: float) -> MarketplaceResponse:
        try:
            if self._download is not None:
                return await self._download(target.url, {}, _left(deadline))
            if not exempt and env_proxy_configured(target.scheme, target.hostname):
                raise ConsoleMarketplaceError(502, "download refused: an environment proxy is configured, so the address cannot be checked")
            _left(deadline)
            return await asyncio.to_thread(_get_blocking, target, {}, deadline, max_bytes, "tarball too large", exempt, self._resolver)
        except ConsoleMarketplaceError:
            raise
        except Exception:  # noqa: BLE001
            raise ConsoleMarketplaceError(502, "download failed: tarball") from None

    @staticmethod
    def _body(res: MarketplaceResponse, max_bytes: int) -> bytes:
        """The body of a download answer, at most ``max_bytes``: refused by ``Content-Length`` before anything is read (the transport does that), and by
        its size again here (an injected client has read it all)."""
        if not res.ok:
            raise ConsoleMarketplaceError(502, "download failed: tarball")
        try:
            length = int(_header(res.headers, "content-length") or "")
        except ValueError:
            length = -1
        if length > max_bytes or len(res.body) > max_bytes:
            raise ConsoleMarketplaceError(502, "tarball too large")
        return bytes(res.body)

    # ------------------------------------------------------------------ bytes

    @staticmethod
    def integrity(data: bytes) -> str:
        """``sha512-<base64>`` of bytes, as npm and the store write an integrity."""
        return "sha512-" + base64.b64encode(hashlib.sha512(data).digest()).decode("ascii")

    @staticmethod
    def unpack(data: bytes, max_bytes: int) -> UnpackedTarball:
        """The files of an npm tarball below its top folder (``package/``), at most ``max_bytes`` unpacked.  The one strict reader
        (``npm_tarball.read_npm_tarball``): whatever it is open to interpretation about, it refuses with a ``TarballError`` (``code``; ``too_large`` for
        a package over the cap)."""
        return UnpackedTarball("package/", read_npm_tarball(bytes(data), {"maxInflatedBytes": max_bytes}))


def _header(headers: Mapping[str, str], name: str) -> Optional[str]:
    for key, value in headers.items():
        if key.lower() == name:
            return value
    return None


__all__ = [
    "MAX_REDIRECTS", "PluginStoreApi", "UnpackedTarball", "env_proxy_configured", "is_private_address", "parse_download_address",
]
