"""The errors of the filesystem API: HTTP status, stable ``code`` and message (CONTRACT.md section 1)."""

from __future__ import annotations

import logging
from typing import Any

from qodalis_server_filesystem import (
    FileStorageConflictError,
    FileStorageExistsError,
    FileStorageIsADirectoryError,
    FileStorageNameTooLongError,
    FileStorageNotADirectoryError,
    FileStorageNotFoundError,
    FileStoragePermissionError,
)

from ..paging import PagingError

logger = logging.getLogger("qodalis_server.filesystem")


class FsApiError(Exception):
    """An error of the filesystem API with its HTTP status and stable ``code``; ``extra`` is merged into the JSON body."""

    def __init__(self, status: int, code: str, message: str, extra: dict[str, Any] | None = None) -> None:
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message
        self.extra = extra or {}


def describe_error(err: BaseException) -> tuple[int, str, str, dict[str, Any]]:
    """``(status, code, message, extra)`` of any error the services can raise."""
    if isinstance(err, FsApiError):
        return err.status, err.code, err.message, err.extra
    message = str(err) or type(err).__name__
    if isinstance(err, FileStorageNotFoundError):
        return 404, "not_found", message, {}
    if isinstance(err, FileStoragePermissionError):
        return 403, "forbidden", message, {}
    if isinstance(err, FileStorageNotADirectoryError):
        return 400, "not_a_directory", message, {}
    if isinstance(err, FileStorageIsADirectoryError):
        return 400, "is_a_directory", message, {}
    if isinstance(err, FileStorageNameTooLongError):
        return 400, "invalid_name", "Invalid name: the storage does not take a name this long", {}
    if isinstance(err, FileStorageExistsError):
        return 409, "exists", message, {}
    if isinstance(err, FileStorageConflictError):
        return 412, "conflict", message, {"etag": err.etag}
    if isinstance(err, PagingError):
        return 400, "invalid_request", getattr(err, "message", message), {"field": getattr(err, "field", None)}
    # The detail (paths, SQL, SDK messages) is logged, never answered
    logger.error("filesystem: %s: %s", type(err).__name__, message)
    return 500, "internal", "Internal server error", {}


def is_client_error(err: BaseException) -> bool:
    """True for the errors that are the caller's doing (logged as a warning, not an error)."""
    return describe_error(err)[0] < 500
