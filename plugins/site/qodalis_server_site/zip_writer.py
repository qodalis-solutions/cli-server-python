"""A minimal ZIP writer: stored entries (no compression), UTF-8 names, a fixed timestamp so the same input gives the same
bytes."""

from __future__ import annotations

import io
import zipfile
from typing import Iterable, Tuple

_FIXED = (1980, 1, 1, 0, 0, 0)


def make_zip(entries: Iterable[Tuple[str, bytes]]) -> bytes:
    """The archive as bytes; ``entries``: ``(name, data)`` with forward slashes and no leading slash."""
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_STORED) as archive:
        for name, data in entries:
            info = zipfile.ZipInfo(name, _FIXED)
            info.compress_type = zipfile.ZIP_STORED
            info.external_attr = 0o644 << 16
            archive.writestr(info, data)
    return out.getvalue()


def read_zip(archive: bytes) -> list[Tuple[str, bytes]]:
    """Name and bytes of every entry (tests); raises on a bad checksum."""
    with zipfile.ZipFile(io.BytesIO(archive)) as z:
        bad = z.testzip()
        if bad is not None:
            raise ValueError(f"bad checksum: {bad}")
        return [(i.filename, z.read(i)) for i in z.infolist()]
