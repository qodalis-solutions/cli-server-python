"""The defaults of the optional members of :class:`IFileStorageProvider`, in one place.

``storage_ops(provider)`` answers the optional members (``roots``, ``etag``, ``read_range``, ``read_bytes``, ``write_file_if``,
``write_stream``, ``search``) with the provider's own version when it has one, else the default computed from the original
members: a storage with only the original members works through it."""

from __future__ import annotations

import asyncio
import hashlib
import inspect
import time
import weakref
from typing import Any, AsyncIterator

from .errors import (
    FileStorageConflictError,
    FileStorageExistsError,
    FileStorageIsADirectoryError,
    FileStorageNotFoundError,
)
from .models import FileEntry, FileRoot, SearchHit, SearchOptions, SearchResult, WriteCondition


def join_path(folder: str, name: str) -> str:
    """Joins a folder path and a name with one ``/``."""
    return folder + name if folder.endswith("/") else f"{folder}/{name}"


def default_etag(size: int, modified: str) -> str:
    """The default etag: hex SHA-256 of ``"<size>:<modified ISO>"``, first 32 characters (never a hash of the content)."""
    return hashlib.sha256(f"{size}:{modified}".encode("utf-8")).hexdigest()[:32]


# The per-path locks of this process: by event loop (a lock belongs to the loop that uses it), then by owner and key.
_locks: "weakref.WeakKeyDictionary[Any, dict[tuple[int, str], asyncio.Lock]]" = weakref.WeakKeyDictionary()


class _PathLock:
    def __init__(self, owner: object, key: str) -> None:
        self._owner = owner
        self._key = key
        self._lock: asyncio.Lock | None = None
        self._map: dict[tuple[int, str], asyncio.Lock] | None = None

    async def __aenter__(self) -> None:
        loop = asyncio.get_running_loop()
        self._map = _locks.setdefault(loop, {})
        slot = (id(self._owner), self._key)
        self._lock = self._map.get(slot)
        if self._lock is None:
            self._lock = self._map[slot] = asyncio.Lock()
        self._users = getattr(self._lock, "_qd_users", 0) + 1
        self._lock._qd_users = self._users  # type: ignore[attr-defined]
        await self._lock.acquire()

    async def __aexit__(self, *exc: object) -> None:
        assert self._lock is not None and self._map is not None
        self._lock.release()
        left = self._lock._qd_users - 1  # type: ignore[attr-defined]
        self._lock._qd_users = left  # type: ignore[attr-defined]
        if left <= 0:
            self._map.pop((id(self._owner), self._key), None)


def with_path_lock(owner: object, key: str) -> _PathLock:
    """``async with with_path_lock(owner, key):`` runs the block after every earlier one for the same ``(owner, key)`` finished
    (a per-path lock of this process)."""
    return _PathLock(owner, key)


async def open_stream(provider: Any, path: str) -> AsyncIterator[bytes]:
    """The download stream of a file: ``provider.get_download_stream(path)``, awaited when the provider's is a coroutine (the original
    members answer a stream from a coroutine; an async generator is accepted too)."""
    stream = provider.get_download_stream(path)
    if inspect.isawaitable(stream):
        stream = await stream
    return stream


async def _buffer_of(stream: AsyncIterator[bytes], limit: int) -> bytes:
    """Reads a stream into at most ``limit`` bytes (the rest is dropped) and closes it."""
    chunks: list[bytes] = []
    total = 0
    try:
        async for chunk in stream:
            chunks.append(bytes(chunk))
            total += len(chunk)
            if total >= limit:
                break
    finally:
        await _close(stream)
    data = b"".join(chunks)
    return data[:limit]


async def _close(stream: Any) -> None:
    close = getattr(stream, "aclose", None)
    if close is not None:
        try:
            await close()
        except Exception:  # noqa: BLE001 - closing a stream that already ended
            pass


async def _slice_stream(source: AsyncIterator[bytes], start: int, end: int) -> AsyncIterator[bytes]:
    """The bytes ``start`` to ``end`` (both inclusive) of ``source``."""
    position = 0
    try:
        async for chunk in source:
            data = bytes(chunk)
            lo = max(start - position, 0)
            hi = min(end - position + 1, len(data))
            position += len(data)
            if hi > lo:
                yield data[lo:hi]
            if position > end:
                return
    finally:
        await _close(source)


async def default_search(provider: Any, root: str, q: str, options: SearchOptions) -> SearchResult:
    """The default breadth-first ``search`` over ``list``: never follows an entry marked ``symlink``, stops at the limits."""
    needle = q.strip().lower()
    items: list[SearchHit] = []
    deadline = time.monotonic() + options.timeout_ms / 1000 if options.timeout_ms else float("inf")
    visited = 0
    truncated = False
    queue: list[str] = [root]
    while queue and not truncated:
        folder = queue.pop(0)
        try:
            entries: list[FileEntry] = await provider.list(folder)
        except Exception:  # noqa: BLE001
            # the root must exist; a folder that vanished or cannot be read below it is skipped
            if folder == root:
                raise
            continue
        for entry in entries:
            if visited >= options.max_visited or time.monotonic() > deadline:
                truncated = True
                break
            visited += 1
            path = join_path(folder, entry.name)
            if needle == "" or needle in entry.name.lower():
                if len(items) >= options.limit:
                    truncated = True
                    break
                items.append(SearchHit(path=path, entry=entry))
            if entry.type == "directory" and not entry.symlink:
                queue.append(path)
    return SearchResult(items=items, truncated=truncated)


class StorageOps:
    """The optional members of a provider, each with its native version or the default."""

    def __init__(self, provider: Any) -> None:
        self.provider = provider

    def _native(self, name: str) -> Any:
        member = getattr(self.provider, name, None)
        return member if callable(member) else None

    async def roots(self) -> list[FileRoot]:
        native = self._native("roots")
        if native is not None:
            return list(await native())
        # read-only storages (``read_only_file_storage``) answer writable=False themselves
        return [FileRoot(path="/", name="/", writable=True)]

    async def etag(self, path: str) -> str:
        native = self._native("etag")
        if native is not None:
            return await native(path)
        stat = await self.provider.stat(path)
        if stat.type == "directory":
            raise FileStorageIsADirectoryError(path)
        # a storage that fills ``FileStat.etag`` without an ``etag`` member is still asked the same thing everywhere
        return stat.etag or default_etag(stat.size, stat.modified)

    def read_range(self, path: str, start: int, end: int) -> AsyncIterator[bytes]:
        native = self._native("read_range")
        if native is not None:
            return native(path, start, end)
        return self._default_range(path, start, end)

    async def _default_range(self, path: str, start: int, end: int) -> AsyncIterator[bytes]:
        source = await open_stream(self.provider, path)
        async for chunk in _slice_stream(source, start, end):
            yield chunk

    async def read_bytes(self, path: str, max_bytes: int) -> bytes:
        native = self._native("read_bytes")
        if native is not None:
            return await native(path, max_bytes)
        return await _buffer_of(await open_stream(self.provider, path), max_bytes)

    async def write_file_if(self, path: str, content: bytes, condition: WriteCondition) -> str:
        """Writes the file when the condition holds, else raises ``FileStorageConflictError`` (``if_match`` differs, or the file is
        gone) or ``FileStorageExistsError`` (``if_none_match == "*"`` and the file exists); returns the new etag."""
        native = self._native("write_file_if")
        if native is not None:
            return await native(path, content, condition)
        async with with_path_lock(self.provider, path):
            current: str | None = None
            try:
                current = await self.etag(path)
            except FileStorageNotFoundError:
                current = None
            if condition.if_none_match == "*" and current is not None:
                raise FileStorageExistsError(path)
            if condition.if_match is not None and (current is None or current != condition.if_match):
                raise FileStorageConflictError(path, current)
            await self.provider.write_file(path, content)
            return await self.etag(path)

    async def write_stream(self, path: str, content: AsyncIterator[bytes], size: int) -> None:
        native = self._native("write_stream")
        if native is not None:
            await native(path, content, size)
            return
        # A storage that cannot stream: the bytes are held for this one write
        await self.provider.upload_file(path, await _buffer_of(content, 1 << 62))

    async def search(self, root: str, q: str, options: SearchOptions) -> SearchResult:
        native = self._native("search")
        if native is not None:
            return await native(root, q, options)
        return await default_search(self.provider, root, q, options)


def storage_ops(provider: Any) -> StorageOps:
    """``storage_ops(provider).etag(path)`` calls the provider's ``etag`` when it has one, else computes the default from ``stat``."""
    return StorageOps(provider)
