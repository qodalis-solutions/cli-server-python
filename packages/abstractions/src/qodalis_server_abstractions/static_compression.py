"""Compressed static files: the Console's files, a module's ``extension.js`` and the portal's assets.

One helper for every place that sends such a file (:class:`QdCompressedStaticFiles`, or
:func:`qd_static_file_response` for a route that answers with a file); plugins use it, they do not copy it.

* Only files of at least :data:`QD_COMPRESS_MIN_SIZE` bytes with a text-like extension (:data:`QD_COMPRESSIBLE_EXTENSIONS`)
  are compressed; everything else is sent as before. API responses and sockets never go through here.
* ``Accept-Encoding`` picks ``br`` (only when the ``brotli`` module happens to be importable, quality 6), else ``gzip``
  (level 6), else no compression; ``q=0`` and ``identity`` are honoured. A request with a ``Range`` header is answered
  uncompressed, exactly as before.
* Every answer for a compressible file carries ``Vary: Accept-Encoding``; a compressed one also ``Content-Encoding``,
  the compressed ``Content-Length`` and an ``ETag`` that carries the encoding (``"<etag>-br"`` / ``"<etag>-gz"``), and
  ``If-None-Match`` with that ETag answers 304.
* The compressed bytes are kept in memory (key: absolute path + encoding, valid while the file's size and mtime are
  unchanged, 64 MB in all, least recently used out first), made once even under concurrent requests and off the event
  loop. A file larger than 8 MB is not compressed.
"""

from __future__ import annotations

import gzip
import os
import threading
from collections import OrderedDict
from typing import Any, Mapping, Optional

import anyio.to_thread
from starlette.datastructures import Headers
from starlette.responses import FileResponse, Response
from starlette.staticfiles import StaticFiles
from starlette.types import Receive, Scope, Send

__all__ = [
    "QD_COMPRESSIBLE_EXTENSIONS",
    "QD_COMPRESS_MAX_FILE_SIZE",
    "QD_COMPRESS_MAX_CACHE_BYTES",
    "QD_COMPRESS_MIN_SIZE",
    "QdCompressedStaticFiles",
    "QdStaticCompression",
    "qd_accepted_encoding",
    "qd_is_compressible",
    "qd_static_compression",
    "qd_static_file_response",
]

#: Files smaller than this are not compressed.
QD_COMPRESS_MIN_SIZE = 1024
#: Files larger than this are not compressed (8 MB).
QD_COMPRESS_MAX_FILE_SIZE = 8 * 1024 * 1024
#: The compressed bytes kept in memory (64 MB).
QD_COMPRESS_MAX_CACHE_BYTES = 64 * 1024 * 1024
#: The extensions that are compressed.
QD_COMPRESSIBLE_EXTENSIONS = frozenset({".js", ".mjs", ".css", ".html", ".json", ".svg", ".map", ".txt", ".wasm"})

_SUFFIX = {"br": "-br", "gzip": "-gz"}


def _import_brotli() -> Any:
    try:
        import brotli  # type: ignore[import-not-found]

        return brotli
    except ImportError:
        return None


def qd_is_compressible(path: str, size: int) -> bool:
    """Whether a file of this name and size is one the helper may compress (and so answers with ``Vary``)."""
    return size >= QD_COMPRESS_MIN_SIZE and os.path.splitext(path)[1].lower() in QD_COMPRESSIBLE_EXTENSIONS


def _codings(header: Optional[str]) -> dict[str, float]:
    codings: dict[str, float] = {}
    for part in (header or "").split(","):
        name, _, params = part.strip().partition(";")
        name = name.strip().lower()
        if not name:
            continue
        q = 1.0
        for param in params.split(";"):
            key, _, value = param.strip().partition("=")
            if key.strip().lower() == "q":
                try:
                    q = float(value.strip())
                except ValueError:
                    q = 0.0
        codings[name] = q
    return codings


def qd_accepted_encoding(accept_encoding: Optional[str], brotli_available: bool = False) -> Optional[str]:
    """``"br"`` when accepted and available, else ``"gzip"`` when accepted, else ``None`` (send as is). ``q=0`` refuses a
    coding; ``*`` accepts those not listed."""
    codings = _codings(accept_encoding)

    def accepted(name: str) -> bool:
        return codings.get(name, codings.get("*", 0.0)) > 0

    if brotli_available and accepted("br"):
        return "br"
    if accepted("gzip"):
        return "gzip"
    return None


class QdStaticCompression:
    """The compressed bytes of static files: made once per file and encoding, kept while the file is unchanged."""

    def __init__(self, max_bytes: int = QD_COMPRESS_MAX_CACHE_BYTES, brotli: Any = "auto") -> None:
        self.max_bytes = max_bytes
        #: The ``brotli`` module (anything with ``compress(data, quality=)``), ``None`` when there is none.
        self.brotli = _import_brotli() if brotli == "auto" else brotli
        self._entries: "OrderedDict[tuple[str, str], tuple[int, int, bytes]]" = OrderedDict()
        self._size = 0
        self._lock = threading.Lock()
        self._making: dict[tuple[str, str], threading.Lock] = {}
        #: How many times a file was compressed (tests and diagnostics).
        self.compressions = 0

    @property
    def cached_bytes(self) -> int:
        return self._size

    def encoding_for(self, accept_encoding: Optional[str]) -> Optional[str]:
        return qd_accepted_encoding(accept_encoding, self.brotli is not None)

    def clear(self) -> None:
        with self._lock:
            self._entries.clear()
            self._size = 0

    def _lookup(self, key: tuple[str, str], size: int, mtime_ns: int) -> Optional[bytes]:
        with self._lock:
            entry = self._entries.get(key)
            if entry is None:
                return None
            if entry[0] != size or entry[1] != mtime_ns:
                del self._entries[key]
                self._size -= len(entry[2])
                return None
            self._entries.move_to_end(key)
            return entry[2]

    def _store(self, key: tuple[str, str], size: int, mtime_ns: int, data: bytes) -> None:
        if len(data) > self.max_bytes:
            return
        with self._lock:
            old = self._entries.pop(key, None)
            if old is not None:
                self._size -= len(old[2])
            self._entries[key] = (size, mtime_ns, data)
            self._size += len(data)
            while self._size > self.max_bytes and self._entries:
                _, evicted = self._entries.popitem(last=False)
                self._size -= len(evicted[2])

    def get(self, path: str, encoding: str, size: int, mtime_ns: int) -> bytes:
        """The file compressed (blocking: call it from a thread). Concurrent calls for one file compress it once."""
        key = (os.path.abspath(path), encoding)
        cached = self._lookup(key, size, mtime_ns)
        if cached is not None:
            return cached
        with self._lock:
            making = self._making.setdefault(key, threading.Lock())
        with making:
            try:
                cached = self._lookup(key, size, mtime_ns)
                if cached is not None:
                    return cached
                with open(path, "rb") as f:
                    opened = os.fstat(f.fileno())
                    raw = f.read()
                if encoding == "br" and self.brotli is not None:
                    data = self.brotli.compress(raw, quality=6)
                else:
                    data = gzip.compress(raw, compresslevel=6, mtime=0)
                self.compressions += 1
                # A file changed since the request looked at it is answered but not kept under the old stamp.
                if opened.st_size == size and opened.st_mtime_ns == mtime_ns:
                    self._store(key, size, mtime_ns, data)
                return data
            finally:
                with self._lock:
                    if self._making.get(key) is making:
                        del self._making[key]


#: The instance the helpers use unless given another.
qd_static_compression = QdStaticCompression()


class _CompressedFileResponse(Response):
    """A file's compressed bytes, made (or taken from the cache) off the event loop when the response is sent."""

    def __init__(self, base: FileResponse, path: str, encoding: str, size: int, mtime_ns: int, etag: str, compression: QdStaticCompression, method: str) -> None:
        super().__init__(status_code=base.status_code)
        self.raw_headers = list(base.raw_headers)
        self.headers["etag"] = etag
        self.headers["content-encoding"] = encoding
        self._path, self._encoding, self._size, self._mtime_ns = path, encoding, size, mtime_ns
        self._compression = compression
        self._head = method == "HEAD"

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        self.body = await anyio.to_thread.run_sync(self._compression.get, self._path, self._encoding, self._size, self._mtime_ns)
        self.headers["content-length"] = str(len(self.body))
        if self._head:
            self.body = b""
        await super().__call__(scope, receive, send)


_NOT_MODIFIED_HEADERS = ("cache-control", "content-location", "date", "etag", "expires", "vary")


def _not_modified_response(headers: Headers) -> Response:
    return Response(status_code=304, headers={k: v for k, v in headers.items() if k in _NOT_MODIFIED_HEADERS})


def _matches(if_none_match: str, etag: str) -> bool:
    if if_none_match.strip() == "*":
        return True
    return etag in [tag.strip().removeprefix("W/") for tag in if_none_match.split(",")]


def qd_static_file_response(
    full_path: "str | os.PathLike[str]",
    request_headers: Mapping[str, str],
    method: str = "GET",
    *,
    stat_result: Optional[os.stat_result] = None,
    status_code: int = 200,
    media_type: Optional[str] = None,
    headers: Optional[Mapping[str, str]] = None,
    compression: Optional[QdStaticCompression] = None,
) -> Response:
    """The response for a static file: what ``FileResponse`` gives, compressed when the file and the request allow it.
    ``request_headers`` is the request's headers (any mapping with lower-case keys, such as ``request.headers``)."""
    compression = compression or qd_static_compression
    path = os.fspath(full_path)
    stat_result = stat_result or os.stat(path)
    req = Headers(headers=dict(request_headers)) if not isinstance(request_headers, Headers) else request_headers
    response = FileResponse(path, status_code=status_code, headers=dict(headers) if headers else None, media_type=media_type, stat_result=stat_result)
    size = stat_result.st_size
    compressible = qd_is_compressible(path, size)
    if compressible:
        response.headers["Vary"] = "Accept-Encoding"
    encoding = None
    if compressible and size <= QD_COMPRESS_MAX_FILE_SIZE and status_code == 200 and "range" not in req:
        encoding = compression.encoding_for(req.get("accept-encoding"))
    if encoding is None:
        # As before: the identity representation, with its own 304
        if _not_modified(response.headers, req, response.headers["etag"]):
            return _not_modified_response(response.headers)
        return response
    identity_etag = response.headers["etag"]
    etag = identity_etag[:-1] + _SUFFIX[encoding] + '"' if identity_etag.endswith('"') else identity_etag + _SUFFIX[encoding]
    if _not_modified(response.headers, req, etag):
        response.headers["etag"] = etag
        return _not_modified_response(response.headers)
    return _CompressedFileResponse(response, path, encoding, size, stat_result.st_mtime_ns, etag, compression, method)


def _not_modified(response_headers: Headers, request_headers: Headers, etag: str) -> bool:
    if_none_match = request_headers.get("if-none-match")
    if if_none_match:
        return _matches(if_none_match, etag)
    from email.utils import parsedate

    try:
        since = parsedate(request_headers["if-modified-since"])
        modified = parsedate(response_headers["last-modified"])
        return since is not None and modified is not None and since >= modified
    except KeyError:
        return False


class QdCompressedStaticFiles(StaticFiles):
    """``StaticFiles`` whose files go through :func:`qd_static_file_response`."""

    def __init__(self, *args: Any, compression: Optional[QdStaticCompression] = None, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.compression = compression

    def file_response(self, full_path: Any, stat_result: os.stat_result, scope: Scope, status_code: int = 200) -> Response:
        return qd_static_file_response(
            full_path, Headers(scope=scope), scope.get("method", "GET"),
            stat_result=stat_result, status_code=status_code, compression=self.compression,
        )

