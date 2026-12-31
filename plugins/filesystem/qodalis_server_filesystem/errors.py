"""File storage error types."""

from __future__ import annotations


class FileStorageNotFoundError(Exception):
    """Raised when a path does not exist."""

    def __init__(self, path: str) -> None:
        super().__init__(f"Path not found: {path}")
        self.path = path


class FileStoragePermissionError(Exception):
    """Raised when access to a path is denied."""

    def __init__(self, path: str) -> None:
        super().__init__(f"Access denied: {path}")
        self.path = path


class FileStorageExistsError(Exception):
    """Raised when a path already exists and should not."""

    def __init__(self, path: str) -> None:
        super().__init__(f"Path already exists: {path}")
        self.path = path


class FileStorageNotADirectoryError(Exception):
    """Raised when a path is not a directory but should be."""

    def __init__(self, path: str) -> None:
        super().__init__(f"Not a directory: {path}")
        self.path = path


class FileStorageIsADirectoryError(Exception):
    """Raised when a path is a directory but should not be."""

    def __init__(self, path: str) -> None:
        super().__init__(f"Is a directory: {path}")
        self.path = path


class FileStorageConflictError(Exception):
    """Raised by ``write_file_if`` when ``if_match`` differs from the current etag or the file is gone (412 ``conflict``)."""

    def __init__(self, path: str, etag: str | None) -> None:
        super().__init__(f"The file changed or is gone: {path}")
        self.path = path
        #: The current etag, ``None`` when the file is gone.
        self.etag = etag


class FileStorageNameTooLongError(Exception):
    """Raised when the storage cannot hold a name or path this long (``ENAMETOOLONG``): the Files API answers 400 ``invalid_name``."""

    def __init__(self, path: str) -> None:
        super().__init__(f"The storage does not take a name this long: {path}")
        self.path = path
