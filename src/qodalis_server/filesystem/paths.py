"""Path helpers of the filesystem API (``/``-separated paths in every storage) and the name rules (CONTRACT.md section 1)."""

from __future__ import annotations

import re
from typing import Any

from .fs_errors import FsApiError

_RUNS = re.compile(r"/+")
_CONTROL = re.compile("[/\\\\\x00-\x1f\x7f-\x9f]")


def normalize_path(path: str) -> str:
    """Collapses ``//`` and drops a trailing ``/`` (the root stays ``/``)."""
    collapsed = _RUNS.sub("/", path)
    return collapsed.rstrip("/") or "/" if len(collapsed) > 1 else collapsed


def clean_path(path: str) -> str:
    """``normalize_path`` for a path a caller sent: a ``.`` or ``..`` segment is refused (400 ``invalid_path``) on every storage, so no
    storage ever sees one and a destination can always be compared with its source."""
    if not isinstance(path, str):
        raise FsApiError(400, "invalid_request", "path must be text", {"field": "path"})
    segments = path.split("/")
    if any(seg in (".", "..") for seg in segments):
        if segments[-1] in (".", ".."):  # the name rule (write-8, mkdir): a file or folder cannot be named . or ..
            raise FsApiError(400, "invalid_name", "Invalid name: it is . or ..")
        raise FsApiError(400, "invalid_path", "A path cannot have a . or .. segment")
    return normalize_path(path)


def parent_of(path: str) -> str:
    """The folder of a path (``/`` for a top-level entry)."""
    normalized = normalize_path(path)
    at = normalized.rfind("/")
    return "/" if at <= 0 else normalized[:at]


def base_name_of(path: str) -> str:
    """The last segment of a path."""
    normalized = normalize_path(path)
    return normalized[normalized.rfind("/") + 1:]


def join_paths(folder: str, *names: str) -> str:
    """``folder`` + ``names`` with one ``/``."""
    result = normalize_path(folder or "/")
    for name in names:
        result = f"/{name}" if result == "/" else f"{result}/{name}"
    return result


def is_same_or_inside(parent: str, child: str) -> bool:
    """True when ``child`` is ``parent`` itself or below it."""
    p = normalize_path(parent)
    c = normalize_path(child)
    return c == p or p == "/" or c.startswith(p + "/")


def numbered_name(name: str, n: int, is_file: bool = True) -> str:
    """``name`` -> ``name (2)``, ``photo.png`` -> ``photo (2).png`` (a leading dot is not an extension: ``.env`` -> ``.env (2)``)."""
    dot = name.rfind(".") if is_file else -1
    return f"{name[:dot]} ({n}){name[dot:]}" if dot > 0 else f"{name} ({n})"


def assert_valid_name(name: Any) -> None:
    """The name rules of ``rename``, ``mkdir``, uploads and ``write``: 1 to 255 code points, no ``/``, ``\\``, NUL or control
    character, not ``.`` or ``..``, no leading or trailing space, no trailing dot.  Raises 400 ``invalid_name``."""

    def reject(why: str) -> None:
        raise FsApiError(400, "invalid_name", f"Invalid name: {why}")

    if not isinstance(name, str) or len(name) == 0:
        reject("it is empty")
    if len(name) > 255:
        reject("it is longer than 255 characters")
    if name in (".", ".."):
        reject("it is . or ..")
    if _CONTROL.search(name):
        reject("it has a slash, a backslash or a control character")
    if name.startswith(" ") or name.endswith(" "):
        reject("it starts or ends with a space")
    if name.endswith("."):
        reject("it ends with a dot")


def split_relative_path(relative_path: str) -> list[str]:
    """The relative path of a folder upload: ``a/b/c``, each segment under the name rules (no empty, ``.`` or ``..`` segment, no
    leading ``/``)."""
    if relative_path.startswith("/") or relative_path.endswith("/") or "\\" in relative_path:
        raise FsApiError(400, "invalid_name", "Invalid relativePath: it must be segments joined by /")
    segments = relative_path.split("/")
    for segment in segments:
        assert_valid_name(segment)
    return segments
