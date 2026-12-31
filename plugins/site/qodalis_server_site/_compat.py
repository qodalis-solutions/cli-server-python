"""What the site plugin takes from other packages that an older release of them does not have yet (the plugin declares ``qodalis-server-abstractions>=3.1.0``).

Each name is imported from its package when it is there and defined here with the same behaviour when it is not, so the plugin loads with the released
packages.  A feature that needs more than a name (the media of a site need the file service of this release, ``FILES_API``) is simply off, with one log line
(``builder.py``).  Never import these names from the other packages directly in the site plugin."""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, AsyncIterator, Callable, Optional

try:  # abstractions of this release (``site_data.py``)
    from qodalis_server_abstractions import (
        SITE_COLLECTION_ID_PATTERN, SITE_DATA_CHANGED_EVENT, SITE_FIELD_NAME_PATTERN, SITE_KEY_PATTERN, SITE_SOURCE_ID_PATTERN, SITE_SOURCES_PREFIX)
except ImportError:  # pragma: no cover - exercised by a test that hides the names
    SITE_SOURCES_PREFIX = "site.sources:"
    SITE_DATA_CHANGED_EVENT = "site:data-changed"
    SITE_SOURCE_ID_PATTERN = re.compile(r"[a-z][a-z0-9-]{0,31}", re.ASCII)
    SITE_COLLECTION_ID_PATTERN = re.compile(r"[a-z0-9][a-z0-9-]{0,63}", re.ASCII)
    SITE_FIELD_NAME_PATTERN = re.compile(r"[A-Za-z][A-Za-z0-9_]{0,63}", re.ASCII)
    SITE_KEY_PATTERN = re.compile(r"[A-Za-z0-9._~-]{1,200}", re.ASCII)

try:  # abstractions of this release (``client_address.py``)
    from qodalis_server_abstractions.client_address import ip_key, ip_wide_key
except ImportError:  # pragma: no cover
    _MAPPED = re.compile(r"::ffff:(\d+\.\d+\.\d+\.\d+)", re.IGNORECASE)
    _HEX_PREFIX = re.compile(r"[0-9a-fA-F]+")

    def _parse_hex(group: str) -> int:
        found = _HEX_PREFIX.match(group or "0")
        return int(found.group(0), 16) if found else 0

    def _v6_prefix(ip: Optional[str], bits: int) -> Optional[str]:
        if not ip:
            return ip
        mapped = _MAPPED.fullmatch(ip)
        if mapped:
            return mapped.group(1)
        if ":" not in ip:
            return ip
        head = ip.split("%")[0]
        left, _, right = head.partition("::")
        groups = left.split(":") if left else []
        tail = right.split(":") if right else []
        full = [*groups, *(["0"] * max(0, 8 - len(groups) - len(tail))), *tail] if "::" in head else groups
        numbers = [_parse_hex(g) for g in full]
        keep = [(g & 0xFF00 if bits == 56 and i == 3 else g) for i, g in enumerate(numbers[: 3 if bits == 48 else 4])]
        return ":".join(format(g, "x") for g in keep) + f"::/{bits}"

    def ip_key(ip: Optional[str]) -> Optional[str]:
        return _v6_prefix(ip, 56)

    def ip_wide_key(ip: Optional[str]) -> Optional[str]:
        return _v6_prefix(ip, 48) if ip and ":" in ip and not _MAPPED.fullmatch(ip) else None

try:  # the filesystem API helpers of this release (``qodalis_server.filesystem.http_helpers``)
    from qodalis_server.filesystem.http_helpers import RangeResult, etag_matches, parse_range
except ImportError:  # pragma: no cover
    @dataclass
    class RangeResult:  # type: ignore[no-redef]
        kind: str
        start: int = 0
        end: int = 0

    _BOUNDED = re.compile(r"^([0-9]{1,15})-([0-9]{0,15})$")
    _SUFFIX = re.compile(r"^-([0-9]{1,15})$")

    def parse_range(header: Optional[str], size: int) -> "RangeResult":  # type: ignore[misc]
        """Strict single-range parsing (``bytes=a-b``, ``a-``, ``-n``); anything else is ``unsatisfiable``, another unit is ``none``."""
        if header is None:
            return RangeResult("none")
        eq = header.find("=")
        if eq < 0:
            return RangeResult("unsatisfiable")
        if header[:eq].lower() != "bytes":
            return RangeResult("none")
        spec = header[eq + 1:]
        bounded = _BOUNDED.match(spec)
        suffix = _SUFFIX.match(spec)
        if size == 0 or (not bounded and not suffix):
            return RangeResult("unsatisfiable")
        if suffix:
            n = int(suffix.group(1))
            return RangeResult("unsatisfiable") if n == 0 else RangeResult("range", max(size - n, 0), size - 1)
        start = int(bounded.group(1))  # type: ignore[union-attr]
        end = size - 1 if bounded.group(2) == "" else int(bounded.group(2))  # type: ignore[union-attr]
        if start >= size or end < start:
            return RangeResult("unsatisfiable")
        return RangeResult("range", start, min(end, size - 1))

    def etag_matches(header: Optional[str], etag: str) -> bool:  # type: ignore[misc]
        """True when an ``If-None-Match`` value names ``etag`` or is ``*``."""
        if header is None:
            return False
        for part in header.split(","):
            tag = part.strip()
            if tag.startswith("W/"):
                tag = tag[2:]
            if tag.startswith('"'):
                tag = tag[1:]
            if tag.endswith('"'):
                tag = tag[:-1]
            if tag and (tag == "*" or tag == etag):
                return True
        return False

try:  # the file service of this release (``qodalis_server.filesystem.file_service``)
    from qodalis_server.filesystem.file_service import UploadFile
except ImportError:  # pragma: no cover
    @dataclass
    class UploadFile:  # type: ignore[no-redef]
        name: str
        size: int
        stream: Callable[[], AsyncIterator[bytes]]

try:  # the file usage registry of this release (the filesystem plugin)
    from qodalis_server_filesystem import get_file_usage_registry
except ImportError:  # pragma: no cover
    get_file_usage_registry = None  # type: ignore[assignment]

#: What the media of a site need from ``filesystem.files`` (the file service of this release).
FILES_API_MEMBERS = ("stat", "read_bytes", "mkdir", "upload", "remove")


def has_files_api(files: Any) -> bool:
    """Whether a ``filesystem.files`` service can do what the media of a site need (an older release has no ``read_bytes`` or ``upload``)."""
    return files is not None and all(callable(getattr(files, name, None)) for name in FILES_API_MEMBERS)
