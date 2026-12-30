"""Abstract base class for file storage providers."""

from __future__ import annotations

from abc import ABC, abstractmethod
from typing import AsyncIterator

from .models import FileEntry, FileStat


class IFileStorageProvider(ABC):
    """Abstract base class for file storage providers.

    All methods are async to support both local and remote backends.

    The abstract methods are the original members and are required.  The members below are **optional**: a provider without
    them works, the filesystem API uses the defaults of :func:`storage_ops` (``provider_defaults.py``); a built-in provider
    implements the ones it can do cheaper.  Streams are async iterators of ``bytes``.

    * ``async roots() -> list[FileRoot]``: the top-level folders (default: one root ``/``, writable).
    * ``async etag(path) -> str``: changes whenever the file's content changes (default: ``stat.etag``, else
      ``default_etag(size, modified)``, first 32 hex characters of SHA-256 of ``"<size>:<modified ISO>"``; a folder is
      ``FileStorageIsADirectoryError``).  The value ``list``/``stat`` put in ``etag`` must be the same.
    * ``read_range(path, start, end) -> AsyncIterator[bytes]``: the bytes ``start`` to ``end``, both inclusive, ``end < size``.
    * ``async read_bytes(path, max_bytes) -> bytes``: at most ``max_bytes`` from the start of the file.
    * ``async write_file_if(path, content, condition) -> str``: writes when the :class:`WriteCondition` holds, else raises
      ``FileStorageConflictError`` or ``FileStorageExistsError``; returns the new etag (atomic per path).
    * ``async write_stream(path, content, size) -> None``: writes ``size`` bytes from an async iterator without holding them.
    * ``async search(root, q, options) -> SearchResult``: entries below ``root`` whose name contains ``q`` (case-insensitive).
    """

    @property
    @abstractmethod
    def name(self) -> str:
        """Human-readable name for this provider."""
        ...

    @abstractmethod
    async def list(self, path: str) -> list[FileEntry]:
        """List entries in a directory."""
        ...

    @abstractmethod
    async def read_file(self, path: str) -> str:
        """Read a file and return its text content."""
        ...

    @abstractmethod
    async def write_file(self, path: str, content: str | bytes) -> None:
        """Write content to a file, creating or overwriting it."""
        ...

    @abstractmethod
    async def stat(self, path: str) -> FileStat:
        """Return metadata for a file or directory."""
        ...

    @abstractmethod
    async def mkdir(self, path: str, recursive: bool = False) -> None:
        """Create a directory."""
        ...

    @abstractmethod
    async def remove(self, path: str, recursive: bool = False) -> None:
        """Remove a file or directory."""
        ...

    @abstractmethod
    async def copy(self, src: str, dest: str) -> None:
        """Copy a file or directory from *src* to *dest*."""
        ...

    @abstractmethod
    async def move(self, src: str, dest: str) -> None:
        """Move (rename) a file or directory from *src* to *dest*."""
        ...

    @abstractmethod
    async def exists(self, path: str) -> bool:
        """Return True if the path exists."""
        ...

    @abstractmethod
    async def get_download_stream(self, path: str) -> AsyncIterator[bytes]:
        """Yield the file content as an async byte stream."""
        ...

    @abstractmethod
    async def upload_file(self, path: str, content: bytes) -> None:
        """Upload raw bytes to the given path."""
        ...
