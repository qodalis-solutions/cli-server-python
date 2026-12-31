"""The one reader of an npm tarball (gzip of a tar, every path under ``package/``) of Qodalis: a port of the Plugin store's and the Node
server's ``npm-tarball.ts`` (``plugins-store/server/src/marketplace/npm-tarball.ts``), checked by the shared corpus
``site-engine/vectors/npm-tarballs.json``.  A package that two readers could read differently is the attack (tar smuggling), so this
reader refuses everything that is open to interpretation instead of choosing one reading.  The standard library's ``tarfile`` is not
used on purpose: it is lenient (GNU extensions, pax paths, links, sparse files), which is what this reader exists to refuse.

- any magic but POSIX ``ustar\\0`` with version ``00`` (old GNU ``ustar  \\0`` reads bytes 345+ as times, not as a prefix: tools differ);
- GNU ``L``/``K`` entries at all; pax keys other than ``mtime``, ``atime``, ``ctime``, ``uid``, ``gid``, ``uname`` and ``gname`` (those are
  read for their form and ignored; ``path``, ``linkpath``, ``size``, ``GNU.sparse.*``, ``hdrcharset``, ``SCHILY.*``, ``LIBARCHIVE.*`` change
  what tools read); a repeated pax key;
- names that are not Unicode NFC (file systems fold them; duplicates are compared after NFC and case folding);
- links, devices, fifos, type ``7``, the old NUL type: only regular files (``0``) and directories (``5``);
- a number that is not octal digits followed by NUL or spaces, a bad header checksum, a truncated body, a name with anything after its NUL,
  padding that is not zero, data after the two end blocks other than zeros, a missing end;
- a root other than ``package/``, ``.``, ``..``, empty segments, a leading ``/``, backslashes, NUL and control characters in a name, names
  equal when compared without case, a file that is also a folder;
- more than the limits: inflated size (checked while inflating), files, one file, a name.

``read_npm_tarball`` returns the files by their path inside the package and raises ``TarballError`` with a stable ``code``."""

from __future__ import annotations

import re
import unicodedata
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
_PAX_LENGTH = re.compile(r"[1-9][0-9]{0,6}")
_BAD_NAME_CHARS = re.compile("[\\\\\u0000-\u001f\u007f-\u009f]")
_NUMBER_FIELDS = (
    (100, 108, "mode"), (108, 116, "uid"), (116, 124, "gid"), (136, 148, "mtime"), (329, 337, "devmajor"), (337, 345, "devminor"),
)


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
    """A header text field (NUL terminated, nothing but NUL after the terminator) as UTF-8."""
    stop = header.find(0, start, end)
    if stop < 0:
        stop = end
    if not _is_zero(header, stop, end):
        raise _fail("bad_header", f"the {what} field has data after its end")
    try:
        return header[start:stop].decode("utf-8")
    except UnicodeDecodeError:
        raise _fail("bad_path", f"the {what} field is not valid UTF-8") from None


def _pax_keys(data: bytes) -> list[str]:
    """The records of a pax header, which must be well formed (``<length> key=value\\n``, the length exact): the keys, for the checks."""
    keys: list[str] = []
    at = 0
    while at < len(data):
        space = data.find(b" ", at)
        length_text = "" if space < 0 else data[at:space].decode("latin-1")
        if _PAX_LENGTH.fullmatch(length_text) is None:
            raise _fail("bad_pax", "a pax record has no valid length")
        length = int(length_text)
        if at + length > len(data) or length < space - at + 4 or data[at + length - 1] != 0x0A:
            raise _fail("bad_pax", "a pax record is cut or its length is wrong")
        record = data[space + 1:at + length - 1].decode("utf-8", "replace")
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
    """The key names are compared by: NFC, then case folded."""
    return unicodedata.normalize("NFC", path).lower()


def _path_of(raw: str, directory: bool, limits: Mapping[str, int]) -> str:
    """The path of a ustar header (``prefix/name``), checked: under ``package/`` and made of plain segments; returns it without ``package/``."""
    name = raw[:-1] if directory and raw.endswith("/") else raw
    if len(name.encode("utf-8")) > limits["maxNameBytes"]:
        raise _fail("name_too_long", "a name is longer than 200 bytes")
    if _BAD_NAME_CHARS.search(name):
        raise _fail("bad_path", "a name has a backslash, NUL or a control character")
    if name != unicodedata.normalize("NFC", name):
        raise _fail("bad_path", "a name is not Unicode NFC")
    if name.startswith("/"):
        raise _fail("bad_path", "a name is absolute")
    segments = name.split("/")
    if any(s in ("", ".", "..") for s in segments):
        raise _fail("bad_path", "a name has an empty, `.` or `..` segment")
    if segments[0] != "package":
        raise _fail("bad_root", "every entry must be under package/")
    return "/".join(segments[1:])


def _inflate(data: bytes, limit: int) -> bytes:
    """The gunzipped bytes (every member, as Node's ``gunzipSync``), at most ``limit``: ``too_large`` is raised while inflating, not after."""
    out: list[bytes] = []
    total = 0
    rest = bytes(data)
    members = 0
    while True:
        if members and (not rest or rest[0] == 0):
            # trailing zero bytes are padding some tools add; nothing but zeros may follow
            if not _is_zero(rest, 0, len(rest)):
                raise _fail("bad_gzip", "the package is not valid gzip")
            break
        if not rest:
            raise _fail("bad_gzip", "the package is not valid gzip")
        decompressor = zlib.decompressobj(31)
        pending = rest
        try:
            while pending and not decompressor.eof:
                chunk = decompressor.decompress(pending, 1024 * 1024)
                total += len(chunk)
                if total > limit:
                    raise _fail("too_large", "the package is too large unpacked")
                out.append(chunk)
                pending = decompressor.unconsumed_tail
        except zlib.error:
            raise _fail("bad_gzip", "the package is not valid gzip") from None
        if not decompressor.eof:
            raise _fail("bad_gzip", "the package is not valid gzip")
        members += 1
        rest = decompressor.unused_data
    return b"".join(out)


def read_npm_tarball(data: bytes, options: Optional[Mapping[str, int]] = None) -> dict[str, bytes]:
    """The files of an npm tarball, by path inside the package (without ``package/``).  Raises ``TarballError``.
    ``options`` can only lower the limits (the keys of ``TARBALL_LIMITS``)."""
    limits = dict(TARBALL_LIMITS)
    for key in limits:
        value = (options or {}).get(key)
        if isinstance(value, int) and not isinstance(value, bool) and 0 < value < limits[key]:
            limits[key] = value
    tar = _inflate(data, limits["maxInflatedBytes"])

    files: dict[str, bytes] = {}
    seen: dict[str, str] = {}
    #: every folder a seen entry lies in (its keys), so "a file that is also a folder" is one lookup
    parents: set[str] = set()
    total = 0
    at = 0
    after_pax = False
    ended = False
    size_of_tar = len(tar)

    def remember(key: str, kind: str) -> None:
        seen[key] = kind
        parts = key.split("/")
        for i in range(1, len(parts)):
            parents.add("/".join(parts[:i]))

    def inside_a_file(key: str) -> bool:
        parts = key.split("/")
        return any(seen.get("/".join(parts[:i])) == "file" for i in range(1, len(parts)))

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

        if header[257:265] != b"ustar\x0000":
            raise _fail("bad_header", "a header is not POSIX ustar (magic ustar NUL, version 00)")
        prefix = _text(header, 345, 500, "prefix")
        raw = (prefix + "/" if prefix else "") + _text(header, 0, 100, "name")
        path = _path_of(raw, type_ == "5", limits)
        if type_ == "5":
            if size != 0:
                raise _fail("bad_header", "a folder has a body")
            if path != "":
                key = _folded(path)
                if key in seen:
                    raise _fail("duplicate" if seen[key] == "dir" else "conflict", "a folder repeats a name")
                if inside_a_file(key):
                    raise _fail("conflict", f"{path} is inside a file")
                remember(key, "dir")
            at = data_start + padded
            continue
        if path == "":
            raise _fail("bad_path", "a file is named package")
        key = _folded(path)
        if key in seen:
            raise _fail("duplicate" if seen[key] == "file" else "conflict", f"{path} appears twice")
        # a file may not be a folder of another file
        if inside_a_file(key):
            raise _fail("conflict", f"{path} is inside a file")
        if key in parents:
            raise _fail("conflict", f"{path} is also a folder")
        remember(key, "file")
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
