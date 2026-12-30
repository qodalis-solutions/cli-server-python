"""What the site plugin uses of the filesystem plugin's file service (``filesystem.files``): the media of a site are files of Files.

The service is the server's ``FileService`` (``roots()``, ``stat(path)``, ``read_bytes(path, max)``, ``mkdir(path)``,
``upload(folder, files, 'rename')``, ``ops.read_range(path, start, end)``), called in process."""

from __future__ import annotations

import re
from typing import Any, Optional


def base_name(path: str) -> str:
    """The last segment of a path of Files."""
    return path[path.rfind("/") + 1:]


def normalize_file_path(path: str) -> str:
    """A path as Files holds it: a leading ``/``, no trailing ``/`` (except the root), ``//`` collapsed, ``.`` segments dropped."""
    parts = [p for p in path.replace("\\", "/").split("/") if p not in ("", ".")]
    return "/" + "/".join(parts)


def etag_prefix(etag: str) -> str:
    """The ``v`` of a media address: the first 8 letters and digits of the file's etag."""
    return re.sub(r"[^A-Za-z0-9]", "", etag or "")[:8]


def error_kind(err: BaseException) -> Optional[str]:
    """``not_found``, ``forbidden`` or ``not_a_file`` for the errors of the file service that say so, else None."""
    name = type(err).__name__
    if name == "FileStorageNotFoundError":
        return "not_found"
    if name == "FileStoragePermissionError":
        return "forbidden"
    if name in ("FileStorageNotADirectoryError", "FileStorageIsADirectoryError"):
        return "not_a_file"
    return None


def file_error_info(err: BaseException) -> Optional[tuple[int, str, str]]:
    """``(status, code, message)`` of an error of the file service (an ``FsApiError`` says its own), else None."""
    status, code = getattr(err, "status", None), getattr(err, "code", None)
    if isinstance(status, int) and isinstance(code, str) and type(err).__name__ == "FsApiError":
        return status, code, str(getattr(err, "message", "") or err)
    return None


def stat_of(service: Any, path: str) -> Any:
    return service.stat(path)
