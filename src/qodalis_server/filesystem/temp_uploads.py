"""Uploads are spooled to temporary files under the OS temp folder while they arrive (the limits are enforced on the bytes as they
stream) and handed to the storage as streams, so a request never sits in memory.  One folder per request, always removed."""

from __future__ import annotations

import asyncio
import os
import shutil
import tempfile
import uuid
from dataclasses import dataclass, field
from typing import Any, AsyncIterator
from urllib.parse import unquote

from python_multipart import MultipartParser
from python_multipart.exceptions import MultipartParseError
from python_multipart.multipart import parse_options_header
from starlette.requests import ClientDisconnect, Request

from .fs_errors import FsApiError

_CHUNK = 64 * 1024
#: The longest text field (``path``, ``conflict``, ``relativePath``) of an upload.
_MAX_FIELD_BYTES = 8 * 1024


class TempUpload:
    """A temporary folder for one request."""

    def __init__(self) -> None:
        self.dir = tempfile.mkdtemp(prefix="qd-fs-")
        self._disposed = False

    def new_path(self) -> str:
        return os.path.join(self.dir, uuid.uuid4().hex)

    async def dispose(self) -> None:
        """Removes the folder and everything in it (also after an error or an abort); safe to call twice."""
        if self._disposed:
            return
        self._disposed = True
        shutil.rmtree(self.dir, ignore_errors=True)


@dataclass
class SpooledFile:
    """A file part that was written to the temp folder."""

    path: str
    size: int
    filename: str


@dataclass
class ParsedUpload:
    """What a multipart upload held: its text fields and its ``file`` parts, in order."""

    fields: dict[str, list[str]] = field(default_factory=dict)
    files: list[SpooledFile] = field(default_factory=list)

    def first(self, name: str) -> str | None:
        values = self.fields.get(name)
        return values[0] if values else None


def read_spooled(path: str) -> AsyncIterator[bytes]:
    """A fresh stream of a spooled file (each call reads it from the start)."""

    async def generate() -> AsyncIterator[bytes]:
        handle = await asyncio.to_thread(open, path, "rb")
        try:
            while True:
                chunk = await asyncio.to_thread(handle.read, _CHUNK)
                if not chunk:
                    return
                yield chunk
        finally:
            handle.close()

    return generate()


def _filename_of(options: dict[bytes, Any]) -> str | None:
    """The file name of a ``Content-Disposition`` (``filename*`` wins), decoded as UTF-8 (Latin-1 when it is not valid UTF-8)."""
    star = options.get(b"filename*")
    if star is not None:
        text = bytes(star).decode("latin-1")
        charset, _, rest = text.partition("'")
        _, _, encoded = rest.partition("'")
        try:
            return unquote(encoded, encoding=charset or "utf-8")
        except LookupError:
            return unquote(encoded)
    raw = options.get(b"filename")
    if raw is None:
        return None
    data = bytes(raw)
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        return data.decode("latin-1")


def _has_control(name: str) -> bool:
    return any(ord(c) < 0x20 or 0x7F <= ord(c) <= 0x9F for c in name)


async def parse_upload(
    request: Request, temp: TempUpload, *, file_limit: int, total_limit: int, max_files: int,
) -> ParsedUpload:
    """Reads a ``multipart/form-data`` request into the temp folder: every ``file`` part is written to a temporary file while it
    streams (413 ``too_large`` as soon as a file passes ``file_limit`` or all files together pass ``total_limit``; more than
    ``max_files`` file parts: 400 ``too_many_files``; a file part with another name: 400 ``invalid_request``); the other parts
    are text fields.  A file name with a raw control character refuses the whole request (400 ``invalid_name``)."""
    content_type = request.headers.get("content-type", "")
    main, options = parse_options_header(content_type.encode("latin-1", "replace"))
    boundary = options.get(b"boundary")
    if main.lower() != b"multipart/form-data" or not boundary:
        raise FsApiError(400, "invalid_request", "The request must be multipart/form-data")

    result = ParsedUpload()
    state: dict[str, Any] = {
        "headers": {}, "field": b"", "value": b"", "handle": None, "current": None, "name": None, "buffer": bytearray(),
        "file_size": 0, "total": 0,
    }

    def on_part_begin() -> None:
        state["headers"] = {}
        state["field"] = b""
        state["value"] = b""
        state["current"] = None
        state["buffer"] = bytearray()

    def on_header_field(data: bytes, start: int, end: int) -> None:
        state["field"] += data[start:end]

    def on_header_value(data: bytes, start: int, end: int) -> None:
        state["value"] += data[start:end]

    def on_header_end() -> None:
        state["headers"][state["field"].lower()] = state["value"]
        state["field"] = b""
        state["value"] = b""

    def on_headers_finished() -> None:
        disposition = state["headers"].get(b"content-disposition")
        if disposition is None:
            raise FsApiError(400, "invalid_request", "The multipart body is not valid")
        _, params = parse_options_header(disposition)
        name_raw = params.get(b"name")
        name = bytes(name_raw).decode("utf-8", "replace") if name_raw is not None else ""
        filename = _filename_of(params)
        state["name"] = name
        if filename is None:
            # Text fields (conflict, relativePath, path) are held in memory: few and short
            state["fields"] = state.get("fields", 0) + 1
            if state["fields"] > max_files * 2 + 10:
                raise FsApiError(400, "invalid_request", "Too many fields in one upload")
            state["current"] = ("field", name)
            return
        if _has_control(filename):
            raise FsApiError(400, "invalid_name", "Invalid name: a file name has a control character")
        if name != "file":
            raise FsApiError(400, "invalid_request", f"Unexpected file part: {name}")
        if len(result.files) >= max_files:
            raise FsApiError(400, "too_many_files", f"Too many files in one upload (at most {max_files})")
        path = temp.new_path()
        state["handle"] = open(path, "wb")
        state["current"] = ("file", path, filename)
        state["file_size"] = 0

    def on_part_data(data: bytes, start: int, end: int) -> None:
        current = state["current"]
        chunk = data[start:end]
        if current is None:
            return
        if current[0] == "field":
            state["buffer"] += chunk
            if len(state["buffer"]) > _MAX_FIELD_BYTES:
                raise FsApiError(400, "invalid_request", f"The field {current[1]} is too long")
            return
        state["file_size"] += len(chunk)
        state["total"] += len(chunk)
        if state["file_size"] > file_limit:
            raise FsApiError(413, "too_large", f"File too large: the upload limit is {file_limit} bytes", {"limit": file_limit})
        if state["total"] > total_limit:
            raise FsApiError(413, "too_large", f"The upload is larger than {total_limit} bytes", {"limit": total_limit})
        state["handle"].write(chunk)

    def on_part_end() -> None:
        current = state["current"]
        if current is None:
            return
        if current[0] == "field":
            result.fields.setdefault(current[1], []).append(bytes(state["buffer"]).decode("utf-8", "replace"))
        else:
            state["handle"].close()
            state["handle"] = None
            result.files.append(SpooledFile(path=current[1], size=state["file_size"], filename=current[2]))
        state["current"] = None

    parser = MultipartParser(
        bytes(boundary),
        {
            "on_part_begin": on_part_begin, "on_header_field": on_header_field, "on_header_value": on_header_value,
            "on_header_end": on_header_end, "on_headers_finished": on_headers_finished, "on_part_data": on_part_data,
            "on_part_end": on_part_end,
        },
    )
    try:
        async for chunk in request.stream():
            parser.write(chunk)
        parser.finalize()
    except MultipartParseError:
        raise FsApiError(400, "invalid_request", "The multipart body is not valid") from None
    except ClientDisconnect:
        raise FsApiError(400, "invalid_request", "The request was aborted") from None
    finally:
        handle = state["handle"]
        if handle is not None:
            handle.close()
    if state["current"] is not None:
        raise FsApiError(400, "invalid_request", "The multipart body is not valid")
    return result


async def spool_body(request: Request, temp: TempUpload, limit: int) -> SpooledFile:
    """Copies the request body to a file in the temp folder, failing with 413 as soon as it passes ``limit`` bytes."""
    path = temp.new_path()
    size = 0
    handle = open(path, "wb")
    try:
        async for chunk in request.stream():
            size += len(chunk)
            if size > limit:
                raise FsApiError(413, "too_large", f"File too large: the upload limit is {limit} bytes", {"limit": limit})
            handle.write(chunk)
    except ClientDisconnect:
        raise FsApiError(400, "invalid_request", "The request was aborted") from None
    finally:
        handle.close()
    return SpooledFile(path=path, size=size, filename="")
