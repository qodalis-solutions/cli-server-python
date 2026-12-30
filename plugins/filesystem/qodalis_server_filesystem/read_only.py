"""A read-only view of a file storage: lists, reads and downloads; every write raises
:class:`FileStoragePermissionError` (the filesystem API answers 403)."""

from __future__ import annotations

from typing import AsyncIterator

from .errors import FileStoragePermissionError
from .i_file_storage_provider import IFileStorageProvider
from .models import FileEntry, FileRoot, FileStat, SearchOptions, SearchResult, WriteCondition
from .provider_defaults import storage_ops


class ReadOnlyFileStorage(IFileStorageProvider):
    """``ReadOnlyFileStorage(storage)``: the storage's reads, its writes refused.  Its roots say ``writable: False``."""

    def __init__(self, inner: IFileStorageProvider) -> None:
        self.inner = inner
        self._ops = storage_ops(inner)

    @property
    def name(self) -> str:
        return self.inner.name

    async def list(self, path: str) -> list[FileEntry]:
        return await self.inner.list(path)

    async def read_file(self, path: str) -> str:
        return await self.inner.read_file(path)

    async def stat(self, path: str) -> FileStat:
        return await self.inner.stat(path)

    async def exists(self, path: str) -> bool:
        return await self.inner.exists(path)

    async def get_download_stream(self, path: str) -> AsyncIterator[bytes]:
        async for chunk in self.inner.get_download_stream(path):
            yield chunk

    async def roots(self) -> list[FileRoot]:
        return [FileRoot(path=r.path, name=r.name, writable=False) for r in await self._ops.roots()]

    async def etag(self, path: str) -> str:
        return await self._ops.etag(path)

    def read_range(self, path: str, start: int, end: int) -> AsyncIterator[bytes]:
        return self._ops.read_range(path, start, end)

    async def read_bytes(self, path: str, max_bytes: int) -> bytes:
        return await self._ops.read_bytes(path, max_bytes)

    async def search(self, root: str, q: str, options: SearchOptions) -> SearchResult:
        return await self._ops.search(root, q, options)

    async def write_file(self, path: str, content: str | bytes) -> None:
        raise FileStoragePermissionError(f"{path} (read-only storage)")

    async def write_file_if(self, path: str, content: bytes, condition: WriteCondition) -> str:
        raise FileStoragePermissionError(f"{path} (read-only storage)")

    async def write_stream(self, path: str, content: AsyncIterator[bytes], size: int) -> None:
        raise FileStoragePermissionError(f"{path} (read-only storage)")

    async def mkdir(self, path: str, recursive: bool = False) -> None:
        raise FileStoragePermissionError(f"{path} (read-only storage)")

    async def remove(self, path: str, recursive: bool = False) -> None:
        raise FileStoragePermissionError(f"{path} (read-only storage)")

    async def copy(self, src: str, dest: str) -> None:
        raise FileStoragePermissionError(f"{dest} (read-only storage)")

    async def move(self, src: str, dest: str) -> None:
        raise FileStoragePermissionError(f"{dest} (read-only storage)")

    async def upload_file(self, path: str, content: bytes) -> None:
        raise FileStoragePermissionError(f"{path} (read-only storage)")


def read_only_file_storage(storage: IFileStorageProvider) -> IFileStorageProvider:
    """The storage, read-only (an already read-only one as it is)."""
    return storage if isinstance(storage, ReadOnlyFileStorage) else ReadOnlyFileStorage(storage)
