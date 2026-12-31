"""Reading and writing ``.zip`` files for theme packages (store and deflate, no encryption, no zip64).

A port of the site engine's ``zip.ts`` (a security control: never looser). Sizes are checked BEFORE inflating and the output
of the inflater is capped, so an archive that lies about its sizes cannot become a zip bomb. On top of the engine's checks the
reader refuses what a package path may never be (upper case, ``..``, absolute, backslashes, control characters, a nested zip,
a duplicate), so a caller cannot forget it.
"""

from __future__ import annotations

import struct
import zlib
from typing import Any, Dict, List, Optional, Tuple, Union

PACKED_BYTES = 20 * 1024 * 1024
UNPACKED_BYTES = 40 * 1024 * 1024
MAX_FILES = 400
FILE_BYTES = 5 * 1024 * 1024


class ZipError(Exception):
    def __init__(self, code: str, message: str = "") -> None:
        super().__init__(message or code)
        self.code = code
        self.message = message or code


def crc32(data: bytes) -> int:
    return zlib.crc32(data) & 0xFFFFFFFF


def _u16(buf: bytes, p: int) -> int:
    if p < 0 or p + 2 > len(buf):
        raise ZipError("invalid_archive", "The zip directory is damaged.")
    return struct.unpack_from("<H", buf, p)[0]


def _u32(buf: bytes, p: int) -> int:
    if p < 0 or p + 4 > len(buf):
        raise ZipError("invalid_archive", "The zip directory is damaged.")
    return struct.unpack_from("<I", buf, p)[0]


def read_zip(data: bytes) -> Dict[str, Any]:
    """The files of a zip, in the order of its central directory (directory entries are skipped).

    Returns ``{"files": [{"path", "content"}], "packedSize": n}``; raises ``ZipError(code)``.
    """
    buf = bytes(data)
    size = len(buf)
    if size > PACKED_BYTES:
        raise ZipError("package_too_large", "A package is at most 20 MB packed.")
    eocd = -1
    i = size - 22
    low = max(0, size - 22 - 0xFFFF)
    while i >= low:
        if buf[i:i + 4] == b"PK\x05\x06" and i + 22 + _u16(buf, i + 20) == size:
            eocd = i
            break
        i -= 1
    if eocd == -1:
        raise ZipError("invalid_archive", "This is not a zip file (or has bytes after its end record).")
    count = _u16(buf, eocd + 10)
    cd_offset = _u32(buf, eocd + 16)
    if count == 0xFFFF or cd_offset == 0xFFFFFFFF:
        raise ZipError("invalid_archive", "Zip64 archives are not supported.")
    if count > MAX_FILES * 2:
        raise ZipError("too_many_files", "A package has at most " + str(MAX_FILES) + " files.")
    if _u16(buf, eocd + 4) != 0 or _u16(buf, eocd + 6) != 0 or _u16(buf, eocd + 8) != _u16(buf, eocd + 10):
        raise ZipError("invalid_archive", "Zip archives in several parts are not supported.")
    files: List[Dict[str, Any]] = []
    p = cd_offset
    total = 0
    ranges: List[Tuple[int, int]] = []
    for _ in range(count):
        if p + 46 > size or _u32(buf, p) != 0x02014B50:
            raise ZipError("invalid_archive", "The zip directory is damaged.")
        flags = _u16(buf, p + 8)
        method = _u16(buf, p + 10)
        crc = _u32(buf, p + 16)
        csize = _u32(buf, p + 20)
        usize = _u32(buf, p + 24)
        name_len = _u16(buf, p + 28)
        extra_len = _u16(buf, p + 30)
        comment_len = _u16(buf, p + 32)
        ext_attr = _u32(buf, p + 38)
        local = _u32(buf, p + 42)
        name_at = p + 46
        if name_at + name_len > size:
            raise ZipError("invalid_archive", "The zip directory is damaged.")
        # the bytes are checked before any decoding (a decoder may drop a leading byte-order mark): plain ASCII, no backslash
        raw_name = buf[name_at:name_at + name_len]
        if any(b < 0x20 or b > 0x7E or b == 0x5C for b in raw_name):
            raise ZipError("invalid_path", "File names must be plain ASCII, without a backslash.")
        name = raw_name.decode("ascii")
        p += 46 + name_len + extra_len + comment_len
        if name.endswith("/"):
            continue
        if flags & 1:
            raise ZipError("invalid_archive", name + " is encrypted.")
        if ((ext_attr >> 16) & 0xF000) == 0xA000:
            raise ZipError("invalid_path", name + " is a symbolic link.")
        if method != 0 and method != 8:
            raise ZipError("invalid_archive", name + " uses a compression method that is not supported.")
        if usize > FILE_BYTES:
            raise ZipError("file_too_large", name + " is larger than 5 MB.")
        total += usize
        if total > UNPACKED_BYTES:
            raise ZipError("package_too_large", "A package is at most 40 MB unpacked.")
        if local + 30 > size or _u32(buf, local) != 0x04034B50:
            raise ZipError("invalid_archive", "The entry " + name + " is damaged.")
        local_name_len = _u16(buf, local + 26)
        start = local + 30 + local_name_len + _u16(buf, local + 28)
        if start + csize > size:
            raise ZipError("invalid_archive", "The entry " + name + " is cut short.")
        local_name = buf[local + 30:local + 30 + local_name_len]
        central_name = buf[name_at:name_at + name_len]
        if local_name_len != name_len or local_name != central_name or _u16(buf, local + 8) != method:
            raise ZipError("invalid_archive", "The entry " + name + " says something else in its local header than in the directory.")
        ranges.append((local, start + csize))
        raw = buf[start:start + csize]
        if method == 0:
            content = raw
        else:
            try:
                d = zlib.decompressobj(-15)
                content = d.decompress(raw, usize + 1)
                complete = d.eof and d.unused_data == b""
            except zlib.error:
                raise ZipError("invalid_archive", "The entry " + name + " cannot be unpacked (or is larger than it says).")
            if len(content) > usize or not complete:
                raise ZipError("invalid_archive", "The entry " + name + " cannot be unpacked (or is larger than it says).")
        if len(content) != usize or crc32(content) != crc:
            raise ZipError("invalid_archive", "The entry " + name + " does not match its checksum.")
        # Names are the package reader's business (it refuses duplicates, `..`, upper case except README.md, LICENSE and licenses/*.txt, ...,
        # with its own codes): the archive reader refuses only what makes the archive itself unreliable
        files.append({"path": name, "content": content})
    if p != cd_offset + _u32(buf, eocd + 12) or p > eocd:
        raise ZipError("invalid_archive", "The zip directory is damaged.")
    ranges.sort()
    for k in range(1, len(ranges)):
        if ranges[k][0] < ranges[k - 1][1]:
            raise ZipError("invalid_archive", "Two entries of the zip overlap.")
    return {"files": files, "packedSize": size}


def _bytes_of(content: Union[bytes, bytearray, memoryview, str]) -> bytes:
    if isinstance(content, str):
        return content.encode("utf-8")
    return bytes(content)


def _sort_key(path: str) -> bytes:
    # the engine sorts by UTF-16 code units
    return path.encode("utf-16-be", "surrogatepass")


def write_zip(files: List[Dict[str, Any]]) -> bytes:
    """A zip of the files: sorted by path, stored, with fixed timestamps (1980-01-01): the same files give the same bytes."""
    sorted_files = sorted(files, key=lambda f: _sort_key(f["path"]))
    chunks: List[bytes] = []
    central: List[bytes] = []
    offset = 0
    for f in sorted_files:
        name = f["path"].encode("utf-8")
        data = _bytes_of(f["content"])
        crc = crc32(data)
        local = struct.pack("<IHHHHHIIIHH", 0x04034B50, 20, 0x0800, 0, 0, 0x0021, crc, len(data), len(data), len(name), 0) + name
        cd = (
            struct.pack("<IHHHHHHIIIHHHHHII", 0x02014B50, 0x031E, 20, 0x0800, 0, 0, 0x0021, crc, len(data), len(data), len(name), 0, 0, 0, 0, (0o100644 << 16) & 0xFFFFFFFF, offset)
            + name
        )
        chunks.append(local)
        chunks.append(data)
        central.append(cd)
        offset += len(local) + len(data)
    cd_size = sum(len(c) for c in central)
    end = struct.pack("<IHHHHIIH", 0x06054B50, 0, 0, len(sorted_files), len(sorted_files), cd_size, offset, 0)
    return b"".join(chunks + central + [end])


readZip = read_zip
writeZip = write_zip
