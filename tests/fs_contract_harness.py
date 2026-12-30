"""Shared pieces of the filesystem API contract tests (``test_fs_*.py``): the storages the cases run on, an app around the router,
a zip reader and request helpers.  The cases and their ids are listed in the Node server's ``plugins/filesystem/CONTRACT.md``.

The tests are ``async`` (pytest-asyncio, ``asyncio_mode = auto``) and call the app in process through ``httpx.ASGITransport``, so the
storage and the app share one event loop."""

from __future__ import annotations

import importlib
import os
import shutil
import tempfile
import zlib
from dataclasses import dataclass
from typing import Any, Callable

import httpx
from fastapi import FastAPI

from qodalis_server.controllers.filesystem_controller import create_filesystem_router
from qodalis_server.filesystem.file_service import FileService
from qodalis_server.filesystem.filesystem_options import FileSystemApiOptions
from qodalis_server_filesystem import FileUsageRegistry, read_only_file_storage
from qodalis_server_filesystem.providers.in_memory_provider import InMemoryFileStorageProvider
from qodalis_server_filesystem.providers.os_provider import OsFileStorageProvider, OsProviderOptions

#: Storages that run without an external service.  ``read-only`` is the in-memory one behind ``read_only_file_storage``.
WRITABLE_KINDS = ["os", "in-memory", "json", "sqlite"]
ALL_KINDS = [*WRITABLE_KINDS, "read-only"]

ALL_BYTES = bytes(range(256))


@dataclass
class Harness:
    kind: str
    provider: Any
    #: The folder the cases work in (``''`` is the root ``/`` of a virtual storage).
    base: str
    #: The real folder (OS only).
    dir: str | None
    _seed: Any
    _tmp: str

    def p(self, rel: str = "") -> str:
        """``base`` + ``/`` + rel."""
        return (self.base or "/") if rel == "" else f"{self.base}/{rel}"

    async def put(self, rel: str, content: str | bytes) -> None:
        """Creates a file (and its folders) straight in the storage."""
        full = self.p(rel)
        await self._seed.mkdir(full[: full.rfind("/")] or "/", True)
        await self._seed.write_file(full, content)

    def cleanup(self) -> None:
        shutil.rmtree(self._tmp, ignore_errors=True)


async def make_harness(kind: str) -> Harness:
    tmp = os.path.realpath(tempfile.mkdtemp(prefix="qd-fs-contract-"))
    base = ""
    directory = None
    if kind == "os":
        root = os.path.join(tmp, "root")
        os.mkdir(root)
        seed = provider = OsFileStorageProvider(OsProviderOptions(allowed_paths=[root]))
        base = root
        directory = root
    elif kind == "json":
        module = importlib.import_module("plugins.filesystem-json")
        seed = provider = module.JsonFileStorageProvider(module.JsonFileProviderOptions(file_path=os.path.join(tmp, "fs.json")))
    elif kind == "sqlite":
        module = importlib.import_module("plugins.filesystem-sqlite")
        seed = provider = module.SqliteFileStorageProvider(module.SqliteProviderOptions(db_path=os.path.join(tmp, "fs.db")))
        await provider.list("/")  # runs the migrations
    else:
        seed = InMemoryFileStorageProvider()
        provider = read_only_file_storage(seed) if kind == "read-only" else seed
    return Harness(kind=kind, provider=provider, base=base, dir=directory, _seed=seed, _tmp=tmp)


@dataclass
class AppHandle:
    app: FastAPI
    service: FileService
    registry: FileUsageRegistry
    options: FileSystemApiOptions

    def client(self) -> httpx.AsyncClient:
        """A client of the app at ``/fs`` (use as ``async with app_handle.client() as c``, or call and ``aclose`` it)."""
        return httpx.AsyncClient(transport=httpx.ASGITransport(app=self.app), base_url="http://testserver")


def app_for(
    provider_or_harness: Any, options: FileSystemApiOptions | None = None, registry: FileUsageRegistry | None = None,
    *, tickets: Any = None, audit: Callable[..., Any] | None = None, prefix: str = "/fs",
) -> AppHandle:
    """An app with the router of a harness (or a bare storage) at ``/fs``."""
    provider = provider_or_harness.provider if isinstance(provider_or_harness, Harness) else provider_or_harness
    options = options or FileSystemApiOptions()
    registry = registry or FileUsageRegistry()
    service = FileService(provider, options, registry)
    app = FastAPI()
    app.include_router(
        create_filesystem_router(provider, options=options, service=service, tickets=tickets, audit=audit), prefix=prefix,
    )
    return AppHandle(app=app, service=service, registry=registry, options=options)


def read_zip(data: bytes) -> dict[str, bytes | None]:
    """The files of a zip (stored entries only, as the API writes them): name -> content (``None`` for a folder); checks sizes and
    CRC-32."""
    end = data.rfind(b"PK\x05\x06")
    if end < 0:
        raise ValueError("not a zip: no end of central directory")
    count = int.from_bytes(data[end + 10:end + 12], "little")
    at = int.from_bytes(data[end + 16:end + 20], "little")
    files: dict[str, bytes | None] = {}
    for _ in range(count):
        if int.from_bytes(data[at:at + 4], "little") != 0x02014B50:
            raise ValueError("bad central directory")
        method = int.from_bytes(data[at + 10:at + 12], "little")
        crc = int.from_bytes(data[at + 16:at + 20], "little")
        size = int.from_bytes(data[at + 20:at + 24], "little")
        name_length = int.from_bytes(data[at + 28:at + 30], "little")
        extra_length = int.from_bytes(data[at + 30:at + 32], "little")
        comment_length = int.from_bytes(data[at + 32:at + 34], "little")
        local = int.from_bytes(data[at + 42:at + 46], "little")
        name = data[at + 46:at + 46 + name_length].decode("utf-8")
        if method != 0:
            raise ValueError("only stored entries are expected")
        if name.endswith("/"):
            files[name] = None
        else:
            start = local + 30 + int.from_bytes(data[local + 26:local + 28], "little") + int.from_bytes(data[local + 28:local + 30], "little")
            content = data[start:start + size]
            if zlib.crc32(content) != crc:
                raise ValueError(f"bad CRC of {name}")
            files[name] = content
        at += 46 + name_length + extra_length + comment_length
    return files


def multipart(fields: list[tuple[str, str]], files: list[tuple[str, bytes, str]] | None = None, boundary: str = "xBOUNDARYx") -> tuple[bytes, dict[str, str]]:
    """A hand-built ``multipart/form-data`` body: ``fields`` are ``(name, value)``, ``files`` are ``(field name, content, file name)``
    (the file name is written as is, UTF-8: raw control characters included).  Returns ``(body, headers)``."""
    out = b""
    for name, value in fields:
        out += f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"\r\n\r\n{value}\r\n'.encode("utf-8")
    for name, content, filename in files or []:
        out += (
            f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"; filename="'.encode("utf-8")
            + filename.encode("utf-8")
            + b'"\r\nContent-Type: application/octet-stream\r\n\r\n' + content + b"\r\n"
        )
    out += f"--{boundary}--\r\n".encode("utf-8")
    return out, {"content-type": f"multipart/form-data; boundary={boundary}"}
