"""A zip as a stream: entries stored without compression, each followed by its data descriptor (so nothing is buffered)."""

from __future__ import annotations

import struct
import zlib
from dataclasses import dataclass
from datetime import datetime
from typing import AsyncIterator, Awaitable, Callable


@dataclass
class ZipEntry:
    """One entry of a zip: ``name`` uses ``/``; a name ending in ``/`` is a folder (no ``open``)."""

    name: str
    modified: datetime
    #: Opens the file's bytes (files only).
    open: Callable[[], AsyncIterator[bytes]] | None = None
    #: The size the plan counted.
    size: int = 0


def _dos(date: datetime) -> tuple[int, int]:
    year = max(date.year, 1980)
    time = (date.hour << 11) | (date.minute << 5) | (date.second // 2)
    day = ((year - 1980) << 9) | (date.month << 5) | date.day
    return time, day


async def zip_stream(entries: list[ZipEntry], max_bytes: int) -> AsyncIterator[bytes]:
    """The zip of ``entries`` as chunks.  Limits of the format: 65 535 entries and 4 GiB, far above the API's own limits.
    ``max_bytes`` ends the stream with an error when the files read are larger than planned."""
    central: list[bytes] = []
    offset = 0
    total = 0
    for entry in entries:
        name = entry.name.encode("utf-8")
        time, date = _dos(entry.modified)
        is_folder = entry.name.endswith("/")
        # 0x0808: bit 3 (sizes follow in a data descriptor; none for a folder) and bit 11 (UTF-8 names)
        flags = 0x0800 if is_folder else 0x0808
        local = struct.pack("<IHHHHHIIIHH", 0x04034B50, 20, flags, 0, time, date, 0, 0, 0, len(name), 0)
        yield local
        yield name
        local_offset = offset
        offset += 30 + len(name)
        crc = 0
        size = 0
        if not is_folder and entry.open is not None:
            stream = entry.open()
            try:
                async for chunk in stream:
                    data = bytes(chunk)
                    total += len(data)
                    if total > max_bytes:
                        raise RuntimeError("the files are larger than planned")
                    crc = zlib.crc32(data, crc)
                    size += len(data)
                    offset += len(data)
                    yield data
            finally:
                close = getattr(stream, "aclose", None)
                if close is not None:
                    await close()
        if not is_folder:
            yield struct.pack("<IIII", 0x08074B50, crc, size, size)
            offset += 16
        header = struct.pack(
            "<IHHHHHHIIIHHHHHII", 0x02014B50, 20, 20, flags, 0, time, date, crc, size, size, len(name), 0, 0, 0, 0,
            0x10 if is_folder else 0, local_offset,
        )
        central.append(header + name)
    start = offset
    directory = b"".join(central)
    yield directory
    yield struct.pack("<IHHHHIIH", 0x06054B50, 0, 0, len(entries), len(entries), len(directory), start, 0)
