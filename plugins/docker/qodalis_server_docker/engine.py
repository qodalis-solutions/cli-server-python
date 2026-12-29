"""A small client of the Docker Engine API over plain HTTP/1.1 on asyncio streams: unix sockets, TCP and TLS.

It speaks the unversioned paths (the engine uses its own latest API), buffers answers under one timeout, streams the long
ones (logs, pulls, events) and hijacks the connection for an exec (``Connection: Upgrade``).  Each request opens its own
connection (``Connection: close``), so nothing is bound to an event loop and a stuck engine cannot hold a pool."""

from __future__ import annotations

import asyncio
import json
import socket
import os
import ssl
from dataclasses import dataclass
from typing import Any, AsyncIterator, Mapping, Optional
from urllib.parse import quote, urlsplit


class DockerError(Exception):
    """An error with the HTTP status a route answers with."""

    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.message = message


@dataclass
class DockerHostConfig:
    """A host's connection settings (the default host's ``endpoint``/``tls*`` settings, or an entry of ``hosts``)."""

    endpoint: str
    tls_ca: Optional[str] = None
    tls_cert: Optional[str] = None
    tls_key: Optional[str] = None
    tls_verify: bool = True

    def key(self) -> tuple[Any, ...]:
        return (self.endpoint, self.tls_ca, self.tls_cert, self.tls_key, self.tls_verify)


@dataclass
class ParsedEndpoint:
    """An endpoint split into how to connect."""

    #: The socket path of a ``unix://`` endpoint.
    socket_path: Optional[str] = None
    host: Optional[str] = None
    port: Optional[int] = None
    #: ``https`` when TLS is on.
    protocol: str = "http"
    #: The endpoint as shown: no credentials, no paths of keys.
    display: str = ""


def parse_endpoint(config: DockerHostConfig) -> ParsedEndpoint:
    """Parses ``unix:///var/run/docker.sock``, ``tcp://host:2375``, ``http(s)://host:port`` or a bare socket path."""
    raw = str(config.endpoint or "").strip()
    if not raw:
        raise ValueError("the endpoint is empty")
    if raw.startswith("/"):
        return ParsedEndpoint(socket_path=raw, display=f"unix://{raw}")
    if raw.startswith("unix://"):
        path = raw[len("unix://"):]
        if not path.startswith("/"):
            raise ValueError(f"invalid unix endpoint: {raw}")
        return ParsedEndpoint(socket_path=path, display=f"unix://{path}")
    try:
        url = urlsplit(raw)
        port_value = url.port
    except ValueError as exc:
        raise ValueError(f"invalid endpoint: {raw}") from exc
    if not url.scheme or "://" not in raw:
        raise ValueError(f"invalid endpoint: {raw}")
    if url.scheme not in ("tcp", "http", "https"):
        raise ValueError(f"unsupported endpoint scheme: {url.scheme}")
    if not url.hostname:
        raise ValueError(f"invalid endpoint: {raw}")
    default_port = 2376 if url.scheme == "https" else 2375
    port = port_value if port_value is not None else default_port
    tls = url.scheme == "https" or bool(config.tls_cert) or bool(config.tls_ca) or port == 2376
    hostname = f"[{url.hostname}]" if ":" in url.hostname else url.hostname
    return ParsedEndpoint(host=url.hostname, port=port, protocol="https" if tls else "http", display=f"{url.scheme}://{hostname}:{port}")


def query_string(query: Optional[Mapping[str, Any]]) -> str:
    if not query:
        return ""
    parts = []
    for key, value in query.items():
        if value is None:
            continue
        if isinstance(value, bool):
            value = 1 if value else 0
        elif isinstance(value, float) and value.is_integer():
            value = int(value)
        parts.append(f"{quote(str(key), safe=_SAFE)}={quote(str(value), safe=_SAFE)}")
    return f"?{'&'.join(parts)}" if parts else ""


#: What ``encodeURIComponent`` leaves alone.
_SAFE = "-_.!~*'()"


def encode_component(value: str) -> str:
    """``encodeURIComponent``. Callers refuse ``.`` and ``..`` first (:func:`assert_path_name`)."""
    return quote(value, safe=_SAFE)


def assert_path_name(kind: str, name: Optional[str]) -> None:
    """A name or id of ``.`` or ``..`` would be normalised away from the engine path (``/volumes/..`` is ``/``): never sent."""
    if name in (".", ".."):
        raise DockerError(404, f"no such {kind}: {name}")


def network_message(err: BaseException) -> str:
    """The text of a connection failure (the part after ``cannot reach Docker at <host>:``)."""
    if isinstance(err, (asyncio.TimeoutError, TimeoutError)):
        return "timed out"
    if isinstance(err, ConnectionRefusedError):
        return "connection refused"
    if isinstance(err, FileNotFoundError):
        return "the socket does not exist"
    if isinstance(err, PermissionError):
        return "permission denied"
    if isinstance(err, socket.gaierror):
        return "host not found"
    return str(err) or type(err).__name__


@dataclass
class EngineResponse:
    status: int
    headers: dict[str, str]
    body: bytes


class _Head:
    def __init__(self, status: int, reason: str, headers: dict[str, str]) -> None:
        self.status = status
        self.reason = reason
        self.headers = headers


async def _read_head(reader: asyncio.StreamReader) -> _Head:
    raw = await reader.readuntil(b"\r\n\r\n")
    lines = raw.decode("latin-1").split("\r\n")
    parts = lines[0].split(" ", 2)
    if len(parts) < 2 or not parts[0].startswith("HTTP/"):
        raise DockerError(502, "the engine sent an answer that is not HTTP")
    headers: dict[str, str] = {}
    for line in lines[1:]:
        if ":" in line:
            name, _, value = line.partition(":")
            headers[name.strip().lower()] = value.strip()
    return _Head(int(parts[1]), parts[2] if len(parts) > 2 else "", headers)


#: One chunk of a chunked answer, and a whole buffered answer, are never larger than these (a misbehaving engine cannot
#: make the server hold more).
MAX_CHUNK = 16 * 1024 * 1024
MAX_BUFFERED = 64 * 1024 * 1024
MAX_REFUSAL = 64 * 1024


async def _iter_body(reader: asyncio.StreamReader, head: _Head) -> AsyncIterator[bytes]:
    """The decoded body of an answer, piece by piece (chunked, by length, or until the connection closes)."""
    if head.status in (204, 304) or 100 <= head.status < 200:
        return
    if "chunked" in head.headers.get("transfer-encoding", "").lower():
        while True:
            size_line = await reader.readline()
            if not size_line:
                # the connection ended where a chunk should begin: the body is not complete
                raise asyncio.IncompleteReadError(b"", None)
            try:
                size = int(size_line.split(b";")[0].strip() or b"0", 16)
            except ValueError:
                # not a chunk size: the stream is broken, as if the connection had dropped
                raise asyncio.IncompleteReadError(size_line, None) from None
            if size < 0 or size > MAX_CHUNK:
                raise DockerError(502, "the engine sent a chunk that is too large")
            if size == 0:
                # trailers, then the end
                while True:
                    trailer = await reader.readline()
                    if trailer in (b"\r\n", b"\n", b""):
                        return
            data = await reader.readexactly(size)
            await reader.readexactly(2)
            yield data
    length = head.headers.get("content-length")
    if length is not None:
        try:
            remaining = int(length)
        except ValueError:
            raise asyncio.IncompleteReadError(b"", None) from None
        while remaining > 0:
            data = await reader.read(min(65536, remaining))
            if not data:
                return
            remaining -= len(data)
            yield data
        return
    while True:
        data = await reader.read(65536)
        if not data:
            return
        yield data


def _close(writer: Optional[asyncio.StreamWriter]) -> None:
    if writer is None:
        return
    try:
        writer.close()
    except Exception:  # noqa: BLE001 - closing a dead connection
        pass


class EngineStream:
    """A streamed answer: iterate the decoded body; :meth:`close` ends it."""

    def __init__(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter, head: _Head) -> None:
        self._reader = reader
        self._writer = writer
        self.status = head.status
        self.headers = head.headers
        self._head = head
        #: True when the connection ended before the end of the body.
        self.incomplete = False

    def __aiter__(self) -> AsyncIterator[bytes]:
        return self._chunks()

    async def _chunks(self) -> AsyncIterator[bytes]:
        try:
            async for data in _iter_body(self._reader, self._head):
                yield data
        except (ConnectionError, asyncio.IncompleteReadError, ssl.SSLError):
            self.incomplete = True
            return
        finally:
            self.close()

    def close(self) -> None:
        _close(self._writer)


class EngineUpgrade:
    """A hijacked connection (an exec): read what the engine sends, write the input, close."""

    def __init__(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        self.reader = reader
        self.writer = writer

    async def read(self, n: int = 65536) -> bytes:
        try:
            return await self.reader.read(n)
        except (ConnectionError, ssl.SSLError):
            return b""

    def write(self, data: bytes) -> None:
        self.writer.write(data)

    async def drain(self) -> None:
        try:
            await self.writer.drain()
        except (ConnectionError, ssl.SSLError):
            pass

    def close(self) -> None:
        _close(self.writer)


class EngineClient:
    """A connection to one Docker host."""

    def __init__(self, name: str, config: DockerHostConfig, default_timeout: float = 15.0) -> None:
        #: The host's name, used in the messages.
        self.name = name
        self._config = config
        self._timeout = default_timeout
        self._endpoint = parse_endpoint(config)
        self._tls_context: Optional[ssl.SSLContext] = None
        self._tls_stamp: Any = None
        #: The health list watches the host (contract 37): ``ok`` when the engine answered (any status), ``failing`` when it could not be reached.
        self.reach: Any = None

    @property
    def display(self) -> str:
        return self._endpoint.display

    @property
    def connection(self) -> dict[str, Any]:
        """How a docker CLI reaches this host (the compose CLI is started with it)."""
        e = self._endpoint
        host = e.host or ""
        return {
            "unixPath": e.socket_path,
            "tcp": None if e.socket_path else f"tcp://{'[' + host + ']' if ':' in host else host}:{e.port}",
            "tls": e.protocol == "https",
            "tlsVerify": self._config.tls_verify is not False,
            "tlsCa": self._config.tls_ca,
            "tlsCert": self._config.tls_cert,
            "tlsKey": self._config.tls_key,
        }

    @property
    def is_unix_socket(self) -> bool:
        """Whether the host is a unix socket (the compose file can then be read from the server's disk)."""
        return self._endpoint.socket_path is not None

    # -- connections ---------------------------------------------------------------------------------------------

    def _ssl_context(self) -> Optional[ssl.SSLContext]:
        if self._endpoint.protocol != "https":
            return None
        stamp = self._tls_files_stamp()
        if self._tls_context is not None and stamp == self._tls_stamp:
            return self._tls_context
        # The files are read here, in their own try: the error of a missing file names a path, which no text may show
        try:
            context = ssl.create_default_context(cafile=self._config.tls_ca) if self._config.tls_ca else ssl.create_default_context()
            if self._config.tls_cert:
                context.load_cert_chain(self._config.tls_cert, self._config.tls_key or None)
        except (OSError, ssl.SSLError, ValueError) as err:
            raise DockerError(502, f"cannot read the TLS files of {self.name}") from err
        if self._config.tls_verify is False:
            context.check_hostname = False
            context.verify_mode = ssl.CERT_NONE
        # built once per client; a replaced file (rotated certificate) makes a new one
        self._tls_context, self._tls_stamp = context, stamp
        return context

    def _tls_files_stamp(self) -> tuple[Any, ...]:
        stamp: list[Any] = []
        for path in (self._config.tls_ca, self._config.tls_cert, self._config.tls_key):
            try:
                stamp.append(os.stat(path).st_mtime_ns if path else None)
            except OSError:
                stamp.append(-1)
        return tuple(stamp)

    async def _open(self) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
        if self._endpoint.socket_path:
            return await asyncio.open_unix_connection(self._endpoint.socket_path)
        return await asyncio.open_connection(self._endpoint.host, self._endpoint.port, ssl=self._ssl_context())

    def unreachable(self, err: BaseException, connected: bool = False) -> DockerError:
        """The 502 for a request that failed.  The health entry turns failing only for a failed connection: a request that timed out or broke after the
        engine accepted the connection (``connected``) is a slow or aborted request, not an engine that cannot be reached (contract 38)."""
        if isinstance(err, DockerError):
            return err
        unreachable = DockerError(502, f"cannot reach Docker at {self.name}: {network_message(err)}")
        if self.reach is not None and not connected:
            self.reach.failing(str(unreachable))
        return unreachable

    def _answered(self) -> None:
        if self.reach is not None:
            self.reach.ok()

    def _head_bytes(self, method: str, path: str, query: Optional[Mapping[str, Any]], body: Any, extra: Optional[Mapping[str, str]] = None) -> bytes:
        headers = {"Host": "docker", "Connection": "close", "User-Agent": "qodalis-server-docker"}
        payload = b""
        if body is not None:
            payload = json.dumps(body, separators=(",", ":")).encode("utf-8")
            headers["Content-Type"] = "application/json"
            headers["Content-Length"] = str(len(payload))
        elif method == "POST":
            headers["Content-Length"] = "0"
        headers.update(extra or {})
        head = f"{method} {path}{query_string(query)} HTTP/1.1\r\n" + "".join(f"{k}: {v}\r\n" for k, v in headers.items()) + "\r\n"
        return head.encode("latin-1") + payload

    async def _refusal(self, reader: asyncio.StreamReader, head: _Head) -> DockerError:
        chunks: list[bytes] = []
        size = 0
        try:
            async for chunk in _iter_body(reader, head):
                chunks.append(chunk)
                size += len(chunk)
                if size > MAX_REFUSAL:
                    break
        except (DockerError, asyncio.IncompleteReadError, ConnectionError, ssl.SSLError):
            pass  # what arrived is the message
        text = b"".join(chunks)[:MAX_REFUSAL].decode("utf-8", "replace").strip()
        message = text
        try:
            parsed = json.loads(text)
            if isinstance(parsed, dict) and isinstance(parsed.get("message"), str):
                message = parsed["message"]
        except ValueError:
            pass
        return DockerError(head.status, message or head.reason or f"the engine answered {head.status}")

    # -- requests ------------------------------------------------------------------------------------------------

    async def request(
        self, method: str, path: str, *, query: Optional[Mapping[str, Any]] = None, body: Any = None,
        timeout: Optional[float] = None, allow_304: bool = False, headers: Optional[Mapping[str, str]] = None,
    ) -> EngineResponse:
        """A request whose whole answer is buffered under one timeout; errors become :class:`DockerError`."""
        writer: Optional[asyncio.StreamWriter] = None
        connected = False

        async def run() -> EngineResponse:
            nonlocal writer, connected
            reader, writer = await self._open()
            connected = True
            writer.write(self._head_bytes(method, path, query, body, headers))
            await writer.drain()
            head = await _read_head(reader)
            self._answered()
            if not 200 <= head.status < 300 and not (head.status == 304 and allow_304):
                raise await self._refusal(reader, head)
            pieces: list[bytes] = []
            size = 0
            async for piece in _iter_body(reader, head):
                size += len(piece)
                if size > MAX_BUFFERED:
                    raise DockerError(502, f"cannot reach Docker at {self.name}: the engine's answer is too large")
                pieces.append(piece)
            return EngineResponse(head.status, head.headers, b"".join(pieces))

        try:
            return await asyncio.wait_for(run(), timeout if timeout is not None else self._timeout)
        except DockerError:
            raise
        except asyncio.CancelledError:
            raise
        except (asyncio.IncompleteReadError, asyncio.LimitOverrunError) as exc:
            raise self.unreachable(exc, connected) from exc
        except Exception as exc:  # noqa: BLE001 - every failure to talk to the engine is a 502
            raise self.unreachable(exc, connected) from exc
        finally:
            _close(writer)

    async def json(
        self, method: str, path: str, *, query: Optional[Mapping[str, Any]] = None, body: Any = None, timeout: Optional[float] = None,
        headers: Optional[Mapping[str, str]] = None,
    ) -> Any:
        res = await self.request(method, path, query=query, body=body, timeout=timeout, headers=headers)
        if not res.body:
            return None
        try:
            return json.loads(res.body.decode("utf-8"))
        except ValueError as exc:
            raise DockerError(502, f"cannot reach Docker at {self.name}: the engine sent an answer that is not JSON") from exc

    async def stream(
        self, method: str, path: str, *, query: Optional[Mapping[str, Any]] = None, body: Any = None, timeout: Optional[float] = None,
        headers: Optional[Mapping[str, str]] = None,
    ) -> EngineStream:
        """A streamed answer (logs, pulls, events): resolves at the response headers (under ``timeout``) with the stream to
        read.  A refusal of the engine raises with its status and message."""
        writer: Optional[asyncio.StreamWriter] = None
        connected = False

        async def run() -> EngineStream:
            nonlocal writer, connected
            reader, writer = await self._open()
            connected = True
            writer.write(self._head_bytes(method, path, query, body, headers))
            await writer.drain()
            head = await _read_head(reader)
            self._answered()
            if not 200 <= head.status < 300:
                raise await self._refusal(reader, head)
            return EngineStream(reader, writer, head)

        try:
            return await asyncio.wait_for(run(), timeout if timeout is not None else self._timeout)
        except BaseException as exc:
            _close(writer)
            if isinstance(exc, (DockerError, asyncio.CancelledError)):
                raise
            raise self.unreachable(exc, connected) from exc

    async def upgrade(self, path: str, body: Any, timeout: Optional[float] = None) -> EngineUpgrade:
        """Hijacks the connection of a POST (an exec): resolves with the raw duplex after the ``101``."""
        writer: Optional[asyncio.StreamWriter] = None
        connected = False

        async def run() -> EngineUpgrade:
            nonlocal writer, connected
            reader, writer = await self._open()
            connected = True
            writer.write(self._head_bytes("POST", path, None, body, {"Connection": "Upgrade", "Upgrade": "tcp"}))
            await writer.drain()
            head = await _read_head(reader)
            self._answered()
            if head.status != 101:
                raise await self._refusal(reader, head)
            return EngineUpgrade(reader, writer)

        try:
            return await asyncio.wait_for(run(), timeout if timeout is not None else self._timeout)
        except BaseException as exc:
            _close(writer)
            if isinstance(exc, (DockerError, asyncio.CancelledError)):
                raise
            raise self.unreachable(exc, connected) from exc
