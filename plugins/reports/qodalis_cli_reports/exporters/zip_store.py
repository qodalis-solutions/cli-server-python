"""A minimal store-only (no compression) zip writer, enough for the CSV export of every dataset (decision 12)."""

from __future__ import annotations

import struct
import zlib
from datetime import datetime, timezone
from typing import List, Optional, Tuple


def crc32(data: bytes) -> int:
    return zlib.crc32(data) & 0xFFFFFFFF


def zip_store(files: List[Tuple[str, bytes]], date: Optional[datetime] = None) -> bytes:
    """Zips ``files`` (``(name, data)`` pairs; UTF-8 names, stored uncompressed) as of ``date`` (default: now, UTC)."""
    d = date or datetime.now(timezone.utc)
    if d.tzinfo is not None:
        d = d.astimezone(timezone.utc)
    dos_time = (d.hour << 11) | (d.minute << 5) | (d.second >> 1)
    dos_date = (max(d.year - 1980, 0) << 9) | (d.month << 5) | d.day
    chunks: List[bytes] = []
    central: List[bytes] = []
    offset = 0
    for name_text, data in files:
        name = name_text.encode("utf-8")
        crc = crc32(data)
        local = struct.pack("<IHHHHHIIIHH", 0x04034B50, 20, 0x0800, 0, dos_time, dos_date, crc, len(data), len(data), len(name), 0)
        chunks += [local, name, data]
        entry = struct.pack("<IHHHHHHIIIHHHHHII", 0x02014B50, 20, 20, 0x0800, 0, dos_time, dos_date, crc, len(data), len(data), len(name), 0, 0, 0, 0, 0, offset)
        central += [entry, name]
        offset += len(local) + len(name) + len(data)
    central_bytes = b"".join(central)
    end = struct.pack("<IHHHHIIH", 0x06054B50, 0, 0, len(files), len(files), len(central_bytes), offset, 0)
    return b"".join(chunks) + central_bytes + end


def unzip_store(zipped: bytes) -> List[Tuple[str, bytes]]:
    """Reads a zip made by :func:`zip_store` (stored entries only); used by tests."""
    end = zipped.rfind(b"PK\x05\x06")
    count = struct.unpack_from("<H", zipped, end + 10)[0]
    p = struct.unpack_from("<I", zipped, end + 16)[0]
    out = []
    for _ in range(count):
        crc = struct.unpack_from("<I", zipped, p + 16)[0]
        size = struct.unpack_from("<I", zipped, p + 20)[0]
        name_len, extra, comment = struct.unpack_from("<HHH", zipped, p + 28)
        local = struct.unpack_from("<I", zipped, p + 42)[0]
        name = zipped[p + 46:p + 46 + name_len].decode("utf-8")
        local_name, local_extra = struct.unpack_from("<HH", zipped, local + 26)
        start = local + 30 + local_name + local_extra
        data = zipped[start:start + size]
        if crc32(data) != crc:
            raise ValueError(f"bad crc for {name}")
        out.append((name, data))
        p += 46 + name_len + extra + comment
    return out
