"""Qodalis CLI filesystem plugin — interfaces, models, errors, and providers."""

from __future__ import annotations

#: The package's icon on the Qodalis Console's plugins page (``QdInstalledPlugin.icon``).
__plugin_icon__ = "📁"

from .errors import (
    FileStorageConflictError,
    FileStorageExistsError,
    FileStorageIsADirectoryError,
    FileStorageNameTooLongError,
    FileStorageNotADirectoryError,
    FileStorageNotFoundError,
    FileStoragePermissionError,
)
from .i_file_storage_provider import IFileStorageProvider
from .file_usage import (
    FileUsage,
    FileUsageProvider,
    FileUsageRegistry,
    get_file_usage_registry,
    register_file_usage_provider,
    usage_caller,
)
from .mime import DEFAULT_MIME, MIME_TABLE, kind_of_mime, mime_of
from .models import (
    FileEntry,
    FileRoot,
    FileStat,
    SearchHit,
    SearchOptions,
    SearchResult,
    WriteCondition,
    entry_dict,
)
from .provider_defaults import (
    StorageOps,
    default_etag,
    default_search,
    join_path,
    open_stream,
    storage_ops,
    with_path_lock,
)
from .read_only import ReadOnlyFileStorage, read_only_file_storage

__all__ = [
    "DEFAULT_MIME",
    "FileEntry",
    "FileRoot",
    "FileStat",
    "FileUsage",
    "FileUsageProvider",
    "FileUsageRegistry",
    "MIME_TABLE",
    "SearchHit",
    "SearchOptions",
    "SearchResult",
    "StorageOps",
    "WriteCondition",
    "default_etag",
    "default_search",
    "entry_dict",
    "get_file_usage_registry",
    "join_path",
    "open_stream",
    "kind_of_mime",
    "mime_of",
    "register_file_usage_provider",
    "usage_caller",
    "storage_ops",
    "with_path_lock",
    "FileStorageConflictError",
    "FileStorageExistsError",
    "FileStorageIsADirectoryError",
    "FileStorageNameTooLongError",
    "FileStorageNotADirectoryError",
    "FileStorageNotFoundError",
    "FileStoragePermissionError",
    "IFileStorageProvider",
    "ReadOnlyFileStorage",
    "read_only_file_storage",
]
