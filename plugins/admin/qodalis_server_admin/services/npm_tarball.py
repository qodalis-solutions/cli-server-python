"""The one reader of an npm tarball (gzip of a tar, every path under ``package/``) of Qodalis: a port of the Plugin store's and the Node
server's ``npm-tarball.ts`` (``plugins-store/server/src/marketplace/npm-tarball.ts``, commit 04c477b), checked by the shared corpus
``site-engine/vectors/npm-tarballs.json``.  A package that two readers could read differently is the attack (tar smuggling), so this
reader refuses everything that is open to interpretation instead of choosing one reading.  The standard library's ``tarfile`` is not
used on purpose.

The rules of the canonical reader, which a port must copy (everything works on BYTES, never on decoded text):

1. Gzip: all members back to back are one stream.  After the last member only zero bytes may follow, at most ``maxTrailingZeros``
   (1024); more, or a first zero byte followed by anything that is not zero: ``trailing_data``.  A first byte after a member that is not
   zero must start another valid member, else ``bad_gzip``.  CRC and size of every member are checked; a cut member is ``bad_gzip``.  The
   inflated tar is at most ``maxInflatedBytes`` (exactly that many is fine, one more is ``too_large``), checked while inflating.
2. Names are ASCII: every byte of the name and prefix fields is 0x20..0x7e and not a backslash, else ``bad_path``.
3. Case folding is ASCII only (``A``..``Z``).
4. After folding: the same path twice is ``duplicate`` (file/file, folder/folder) or ``conflict`` (file against folder); an entry below a
   file, or a file that has entries below it, is ``conflict`` in either order; a folder entry above existing files is fine.
5. A header is POSIX ustar (``ustar\\0`` + ``00``) for every entry, pax ones too; bytes 265..328 and 500..511 are not read.  Types: ``0``
   and ``5`` are entries, ``x``/``g`` pax, ``L``/``K`` ``gnu_long_name``, ``1``/``2`` ``link``, any other ``bad_type``.
6. Number fields are octal digits then only NUL or spaces; only the checksum and the size need digits.
7. Name and prefix end at the first NUL and nothing but NUL follows; the link name of an entry is all zero.
8. Pax headers (at most 64 KiB): well formed records, only mtime, atime, ctime, uid, gid, uname and gname, no repeated key.
9. Padding after a body is zero; the end is two zero blocks and then only zeros.  An archive with no entries is valid.
10. A root other than ``package/``, ``.``, ``..``, empty segments, a leading ``/``, a file named ``package``: refused.
11. Limits (a number equal to the limit is fine); ``options`` can only lower them.  ``maxGzipMembers`` (4): checked when a member would
    start, before its header is read (``too_many_members``).  ``maxEntries`` (1600): every tar entry counts (files, folders, pax
    headers, entries refused later), checked the moment a header block that is not all zero is read, before any other check of it
    (``too_many_entries``).  ``maxDepth`` (32): path segments below ``package/``, checked in the name check after the length,
    backslash, segment and root checks, before conflicts and file limits (``too_deep``).  Parent bookkeeping is linear: a path
    claims its ancestors by slicing the one path string at each ``/``.

``read_npm_tarball`` returns the files by their path inside the package and raises ``TarballError`` with a stable ``code``."""

from __future__ import annotations

import re
import struct
import zlib
from typing import Mapping, Optional

TARBALL_LIMITS: dict[str, int] = {
    #: The tar stream after inflating (the files and their headers and padding); checked while inflating.
    "maxInflatedBytes": 42 * 1024 * 1024,
    #: The bytes of all files.
    "maxTotalBytes": 40 * 1024 * 1024,
    "maxFiles": 400,
    "maxFileBytes": 5 * 1024 * 1024,
    #: A path inside the package, in bytes.
    "maxNameBytes": 200,
    #: Zero bytes allowed after the last gzip member.
    "maxTrailingZeros": 1024,
    #: Every tar entry: files, folder entries and pax headers (the two end blocks do not count).
    "maxEntries": 1600,
    #: Path segments below ``package/``.
    "maxDepth": 32,
    #: Gzip members; real ``npm pack`` output has exactly one.
    "maxGzipMembers": 4,
}


class TarballError(Exception):
    """A tarball the reader refuses; ``code`` is stable (``bad_gzip``, ``too_large``, ``pax_path``, ``bad_path``, ...)."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


def _fail(code: str, message: str) -> TarballError:
    return TarballError(code, message)


_BLOCK = 512
_PAX_KEYS_FORBIDDEN_FIRST = frozenset(("path", "linkpath", "size"))
_PAX_KEYS_ALLOWED = frozenset(("mtime", "atime", "ctime", "uid", "gid", "uname", "gname"))
_MAX_PAX_BYTES = 64 * 1024
_OCTAL = re.compile(rb"([0-7]*)[\x00 ]*")
_PAX_LENGTH = re.compile(rb"[1-9][0-9]{0,6}")
_NUMBER_FIELDS = (
    (100, 108, "mode"), (108, 116, "uid"), (116, 124, "gid"), (136, 148, "mtime"), (329, 337, "devmajor"), (337, 345, "devminor"),
)
_LOWER = {c: c + 32 for c in range(0x41, 0x5B)}
_CHUNK = 1024 * 1024
#: the input handed to zlib at a time
_FEED = 64 * 1024


def _octal(header: bytes, start: int, end: int, what: str, empty: bool) -> int:
    """A field of octal digits, then only NUL or spaces; ``empty`` says whether a field without digits is allowed."""
    match = _OCTAL.fullmatch(header[start:end])
    if match is None or (match.group(1) == b"" and not empty):
        raise _fail("bad_number", f"the {what} field is not an octal number")
    return 0 if match.group(1) == b"" else int(match.group(1), 8)


def _checksum_of(header: bytes) -> int:
    return sum(header[:148]) + 0x20 * 8 + sum(header[156:_BLOCK])


def _is_zero(buf: bytes, start: int, end: int) -> bool:
    return buf.count(0, start, end) == end - start


def _text(header: bytes, start: int, end: int, what: str) -> str:
    """A header text field (NUL terminated, nothing but NUL after the terminator): printable ASCII bytes only, as a string."""
    stop = header.find(0, start, end)
    if stop < 0:
        stop = end
    if not _is_zero(header, stop, end):
        raise _fail("bad_header", f"the {what} field has data after its end")
    for b in header[start:stop]:
        if b < 0x20 or b > 0x7E:
            raise _fail("bad_path", f"the {what} field has a byte that is not printable ASCII")
    return header[start:stop].decode("latin-1")


def _pax_keys(data: bytes) -> list[str]:
    """The records of a pax header, which must be well formed (``<length> key=value\\n``, the length exact): the keys, for the checks."""
    keys: list[str] = []
    at = 0
    while at < len(data):
        space = data.find(b" ", at)
        if space < 0 or _PAX_LENGTH.fullmatch(data[at:space]) is None:
            raise _fail("bad_pax", "a pax record has no valid length")
        length = int(data[at:space])
        if at + length > len(data) or length < space - at + 4 or data[at + length - 1] != 0x0A:
            raise _fail("bad_pax", "a pax record is cut or its length is wrong")
        record = data[space + 1:at + length - 1].decode("latin-1")
        eq = record.find("=")
        if eq < 1:
            raise _fail("bad_pax", "a pax record has no key")
        key = record[:eq]
        if key in _PAX_KEYS_FORBIDDEN_FIRST:
            raise _fail("pax_path", f"a pax header sets {key}: the reader takes names and sizes from the ustar header only")
        if key in keys:
            raise _fail("pax_repeated", f"a pax key ({key}) is repeated")
        if key not in _PAX_KEYS_ALLOWED:
            raise _fail("pax_key", f"a pax header sets {key[:40]!r}: only mtime, atime, ctime, uid, gid, uname and gname are allowed")
        keys.append(key)
        at += length
    return keys


def _folded(path: str) -> str:
    """The key paths are compared by: ``A``..``Z`` to ``a``..``z`` and nothing else (names are ASCII)."""
    return path.translate(_LOWER)


def _path_of(raw: str, directory: bool, limits: Mapping[str, int]) -> str:
    """The path of a ustar header (``prefix/name``), checked: under ``package/`` and made of plain segments; returns it without ``package/``."""
    name = raw[:-1] if directory and raw.endswith("/") else raw
    if len(name) > limits["maxNameBytes"]:
        raise _fail("name_too_long", "a name is longer than 200 bytes")
    if "\\" in name:
        raise _fail("bad_path", "a name has a backslash")
    if name.startswith("/"):
        raise _fail("bad_path", "a name is absolute")
    segments = name.split("/")
    if any(s in ("", ".", "..") for s in segments):
        raise _fail("bad_path", "a name has an empty, `.` or `..` segment")
    if segments[0] != "package":
        raise _fail("bad_root", "every entry must be under package/")
    if len(segments) - 1 > limits["maxDepth"]:
        raise _fail("too_deep", f"a path is deeper than {limits['maxDepth']} folders")
    return "/".join(segments[1:])


def _member_header_end(data: bytes, start: int = 0) -> int:
    """The offset after the header of the gzip member at ``start`` in ``data`` (magic, method 8, flags, extra, name, comment, header CRC)."""
    bad = _fail("bad_gzip", "the package is not valid gzip")
    size = len(data)
    if start + 10 > size or data[start] != 0x1F or data[start + 1] != 0x8B or data[start + 2] != 8:
        raise bad
    flags = data[start + 3]
    if flags & 0xE0:
        raise bad
    at = start + 10
    if flags & 4:
        if at + 2 > size:
            raise bad
        at += 2 + data[at] + (data[at + 1] << 8)
        if at > size:
            raise bad
    for bit in (8, 16):
        if flags & bit:
            stop = data.find(0, at)
            if stop < 0:
                raise bad
            at = stop + 1
    if flags & 2:
        if at + 2 > size or struct.unpack("<H", data[at:at + 2])[0] != (zlib.crc32(data[start:at]) & 0xFFFF):
            raise bad
        at += 2
    return at


def _inflate(data: bytes, limits: Mapping[str, int]) -> bytearray:
    """The gunzipped bytes (every member is one stream), at most ``maxInflatedBytes``: ``too_large`` is raised while inflating.
    Works on an offset into one buffer and feeds zlib in bounded chunks, so the time is linear in the number of members."""
    limit = limits["maxInflatedBytes"]
    bad = _fail("bad_gzip", "the package is not valid gzip")
    out = bytearray()
    total = 0
    data = bytes(data)
    size_of_data = len(data)
    at = 0
    members = 0
    while True:
        if members and at >= size_of_data:
            break
        if members and data[at] == 0:
            if size_of_data - at > limits["maxTrailingZeros"] or not _is_zero(data, at, size_of_data):
                raise _fail("trailing_data", "bytes after the gzip stream are not a few zero bytes")
            break
        if members + 1 > limits["maxGzipMembers"]:
            raise _fail("too_many_members", f"the package has more than {limits['maxGzipMembers']} gzip members")
        pos = _member_header_end(data, at)
        decompressor = zlib.decompressobj(-15)
        crc = 0
        size = 0
        pending = b""
        try:
            while not decompressor.eof:
                if not pending:
                    pending = data[pos:pos + _FEED]
                    if not pending:
                        raise bad
                    pos += len(pending)
                chunk = decompressor.decompress(pending, int(min(_CHUNK, limit - total + 1)))
                total += len(chunk)
                if total > limit:
                    raise _fail("too_large", "the package is too large unpacked")
                crc = zlib.crc32(chunk, crc)
                size += len(chunk)
                out += chunk
                pending = decompressor.unconsumed_tail
        except zlib.error:
            raise bad from None
        end = pos - len(decompressor.unused_data)
        if end + 8 > size_of_data:
            raise bad
        want_crc, want_size = struct.unpack_from("<II", data, end)
        if want_crc != (crc & 0xFFFFFFFF) or want_size != (size & 0xFFFFFFFF):
            raise bad
        members += 1
        at = end + 8
    return out


def read_npm_tarball(data: bytes, options: Optional[Mapping[str, float]] = None) -> dict[str, bytes]:
    """The files of an npm tarball, by path inside the package (without ``package/``).  Raises ``TarballError``.
    ``options`` can only lower the limits (the keys of ``TARBALL_LIMITS``): a number (float too, never a bool) above 0 and below the default, as in TS (NaN, infinity, 0 and negatives are ignored; a fraction is compared as it is)."""
    limits = dict(TARBALL_LIMITS)
    for key in limits:
        value = (options or {}).get(key)
        if isinstance(value, (int, float)) and not isinstance(value, bool) and 0 < value < limits[key]:
            limits[key] = value
    tar = _inflate(data, limits)

    files: dict[str, bytes] = {}
    seen: dict[str, str] = {}
    #: every folder a seen entry lies in (its keys), so "a file that is also a folder" is one lookup
    parents: set[str] = set()
    total = 0
    at = 0
    after_pax = False
    ended = False
    entries = 0
    size_of_tar = len(tar)

    def claim(key: str, kind: str) -> None:
        same = seen.get(key)
        if same is not None:
            raise _fail("duplicate" if same == kind else "conflict", f"{key} appears twice")
        if kind == "file" and key in parents:
            raise _fail("conflict", f"{key} is also a folder")
        # the proper ancestors are slices of this one string, at most maxDepth of them (checked before the claim)
        slash = key.find("/")
        while slash >= 0:
            if seen.get(key[:slash]) == "file":
                raise _fail("conflict", f"{key} is inside a file")
            slash = key.find("/", slash + 1)
        slash = key.find("/")
        while slash >= 0:
            parents.add(key[:slash])
            slash = key.find("/", slash + 1)
        seen[key] = kind

    while at < size_of_tar:
        if at + _BLOCK > size_of_tar:
            raise _fail("truncated", "the archive ends inside a header")
        header = tar[at:at + _BLOCK]
        if _is_zero(header, 0, _BLOCK):
            # the end: two zero blocks, then nothing but zeros
            if after_pax:
                raise _fail("bad_pax", "a pax header is not followed by an entry")
            if at + 2 * _BLOCK > size_of_tar or not _is_zero(tar, at, size_of_tar):
                raise _fail("truncated" if at + 2 * _BLOCK > size_of_tar else "trailing_data", "the end of the archive is not two zero blocks and zeros")
            ended = True
            break
        entries += 1
        if entries > limits["maxEntries"]:
            raise _fail("too_many_entries", f"the package has more than {limits['maxEntries']} tar entries")
        if _octal(header, 148, 156, "checksum", False) != _checksum_of(header):
            raise _fail("bad_checksum", "a header checksum is wrong")
        type_ = chr(header[156])
        size = _octal(header, 124, 136, "size", False)
        for start, end, what in _NUMBER_FIELDS:
            _octal(header, start, end, what, True)
        data_start = at + _BLOCK
        if data_start + size > size_of_tar:
            raise _fail("truncated", "a body is cut")
        padded = -(-size // _BLOCK) * _BLOCK
        if data_start + padded > size_of_tar:
            raise _fail("truncated", "the padding of a body is cut")
        if not _is_zero(tar, data_start + size, data_start + padded):
            raise _fail("bad_padding", "the padding after a body is not zero")

        if header[257:265] != b"ustar\x0000":
            raise _fail("bad_header", "a header is not POSIX ustar (magic ustar NUL, version 00)")

        if type_ in ("L", "K"):
            raise _fail("gnu_long_name", "GNU long names and links are not allowed")
        if type_ in ("x", "g"):
            if size > _MAX_PAX_BYTES:
                raise _fail("bad_pax", "a pax header is too large")
            _pax_keys(tar[data_start:data_start + size])
            after_pax = type_ == "x"
            at = data_start + padded
            continue
        after_pax = False
        if type_ in ("1", "2"):
            raise _fail("link", "links are not allowed")
        if type_ not in ("0", "5"):
            shown = type_ if 0x20 <= ord(type_) <= 0x7E else "?"
            raise _fail("bad_type", f"an entry of type {shown!r} is not allowed: only files and folders")
        if not _is_zero(header, 157, 257):
            raise _fail("bad_header", "a file or folder has a link name")

        prefix = _text(header, 345, 500, "prefix")
        raw = (prefix + "/" if prefix else "") + _text(header, 0, 100, "name")
        path = _path_of(raw, type_ == "5", limits)
        if type_ == "5":
            if size != 0:
                raise _fail("bad_header", "a folder has a body")
            if path != "":
                claim(_folded(path), "dir")
            at = data_start + padded
            continue
        if path == "":
            raise _fail("bad_path", "a file is named package")
        claim(_folded(path), "file")
        if len(files) + 1 > limits["maxFiles"]:
            raise _fail("too_many_files", "the package has too many files")
        if size > limits["maxFileBytes"]:
            raise _fail("file_too_large", f"{path} is too large")
        total += size
        if total > limits["maxTotalBytes"]:
            raise _fail("too_large", "the package is too large unpacked")
        files[path] = bytes(tar[data_start:data_start + size])
        at = data_start + padded
    if not ended:
        raise _fail("truncated", "the archive has no end")
    return files
