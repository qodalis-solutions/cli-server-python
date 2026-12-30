"""Data models for file storage entries and metadata."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any


@dataclass
class FileEntry:
    """Represents a single entry in a directory listing."""

    name: str
    type: str  # 'file' or 'directory'
    size: int
    modified: str  # ISO 8601
    permissions: str | None = None
    #: Files only: changes whenever the content changes (see ``IFileStorageProvider.etag``).  Filled by the API when the
    #: provider leaves it out.
    etag: str | None = None
    #: Files only: the media type from the extension (``mime_of``).  Filled by the API.
    mime: str | None = None
    #: True for a symbolic link (OS storage): zip and search never follow it.
    symlink: bool = False


@dataclass
class FileStat:
    """Detailed metadata for a file or directory."""

    name: str
    type: str  # 'file' or 'directory'
    size: int
    created: str  # ISO 8601
    modified: str  # ISO 8601
    permissions: str | None = None
    #: Files only (see :attr:`FileEntry.etag`).
    etag: str | None = None
    #: Files only (see :attr:`FileEntry.mime`).
    mime: str | None = None


@dataclass
class FileRoot:
    """A top-level folder of a storage."""

    path: str
    name: str
    writable: bool


@dataclass
class WriteCondition:
    """The precondition of ``write_file_if``.  Values are etags without quotes; ``if_none_match`` may be ``*``."""

    if_match: str | None = None
    if_none_match: str | None = None


@dataclass
class SearchOptions:
    """Limits of a ``search``."""

    #: The most hits returned (the walk stops, ``truncated`` is true).
    limit: int
    #: The most entries looked at.
    max_visited: int
    #: The longest walk, in milliseconds (default: none).
    timeout_ms: int | None = None


@dataclass
class SearchHit:
    """A match of a ``search``: the entry and its full path."""

    path: str
    entry: FileEntry


@dataclass
class SearchResult:
    """The result of a ``search``."""

    items: list[SearchHit]
    truncated: bool = False


def entry_dict(item: FileEntry | FileStat) -> dict[str, Any]:
    """The JSON form of an entry or stat: ``None`` fields (and ``symlink: false``) are left out, like the other servers."""
    out: dict[str, Any] = {}
    for key, value in item.__dict__.items():
        if value is None or (key == "symlink" and value is False):
            continue
        out[key] = value
    return out
