from __future__ import annotations

from dataclasses import dataclass, field, fields

#: Default cap for one ``POST /api/qd/fs/upload`` file and one ``PUT /write`` body (100 MiB).
DEFAULT_MAX_UPLOAD_BYTES = 100 * 1024 * 1024
#: Default largest text file ``GET /cat`` answers: 2 MiB.
DEFAULT_MAX_TEXT_BYTES = 2 * 1024 * 1024
#: Default most files in one ``POST /upload``.
DEFAULT_MAX_UPLOAD_FILES = 50
#: Default largest ``POST /upload`` request (all its files together): 1 GiB.
DEFAULT_MAX_UPLOAD_TOTAL_BYTES = 1024 * 1024 * 1024
#: Default most entries (files and folders) of one zip.
DEFAULT_MAX_ZIP_ENTRIES = 10_000
#: Default most bytes of one zip: 1 GiB.
DEFAULT_MAX_ZIP_BYTES = 1024 * 1024 * 1024
#: Default most entries one search looks at.
DEFAULT_MAX_VISITED = 20_000
#: Default longest search, in milliseconds.
DEFAULT_SEARCH_TIMEOUT_MS = 5_000


@dataclass
class FileSystemApiOptions:
    """The limits of the filesystem HTTP API (``/api/qd/fs``).  Read per request: the ``filesystem`` config provider changes them at
    runtime.

    Attributes:
        max_upload_bytes: Largest file accepted by ``POST /upload`` and ``PUT /write``; a bigger one is answered with 413 and
            never buffered beyond the cap.
        max_text_bytes: Largest text file ``GET /cat`` answers (413 above).
        max_upload_files: Most ``file`` parts in one upload (400 ``too_many_files`` above).
        max_upload_total_bytes: Largest upload, all files together, counted on the bytes as they stream (413 above).
        max_zip_entries: Most entries of one ``POST /zip`` (413 above, before the first byte).
        max_zip_bytes: Most file bytes of one zip (413 above, before the first byte).
        max_visited: Most entries one search looks at (then it stops with ``truncated``).
        search_timeout_ms: Longest search in milliseconds (then it stops with ``truncated``).
    """

    max_upload_bytes: int = DEFAULT_MAX_UPLOAD_BYTES
    max_text_bytes: int = DEFAULT_MAX_TEXT_BYTES
    max_upload_files: int = DEFAULT_MAX_UPLOAD_FILES
    max_upload_total_bytes: int = DEFAULT_MAX_UPLOAD_TOTAL_BYTES
    max_zip_entries: int = DEFAULT_MAX_ZIP_ENTRIES
    max_zip_bytes: int = DEFAULT_MAX_ZIP_BYTES
    max_visited: int = DEFAULT_MAX_VISITED
    search_timeout_ms: int = DEFAULT_SEARCH_TIMEOUT_MS

    def __call__(self) -> int:
        """The upload limit (the form an upload limit took before the API had more limits)."""
        return self.max_upload_bytes


@dataclass
class FileSystemOptions:
    """Configuration for the filesystem API (the OS storage).

    Attributes:
        allowed_paths: List of absolute directory paths that clients are
            permitted to access.  Every requested path is resolved and
            checked against this whitelist before any I/O is performed.
        max_upload_bytes, max_text_bytes, max_upload_files, max_upload_total_bytes, max_zip_entries, max_zip_bytes,
        max_visited, search_timeout_ms: the limits of :class:`FileSystemApiOptions`.
    """

    allowed_paths: list[str] = field(default_factory=list)
    max_upload_bytes: int = DEFAULT_MAX_UPLOAD_BYTES
    max_text_bytes: int = DEFAULT_MAX_TEXT_BYTES
    max_upload_files: int = DEFAULT_MAX_UPLOAD_FILES
    max_upload_total_bytes: int = DEFAULT_MAX_UPLOAD_TOTAL_BYTES
    max_zip_entries: int = DEFAULT_MAX_ZIP_ENTRIES
    max_zip_bytes: int = DEFAULT_MAX_ZIP_BYTES
    max_visited: int = DEFAULT_MAX_VISITED
    search_timeout_ms: int = DEFAULT_SEARCH_TIMEOUT_MS

    def api_options(self) -> FileSystemApiOptions:
        """The live limits object of the API, made from these options."""
        return FileSystemApiOptions(**{f.name: getattr(self, f.name) for f in fields(FileSystemApiOptions)})
