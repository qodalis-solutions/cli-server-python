"""HTTP details of the filesystem API: ranges, entity tags and download headers (CONTRACT.md section 3)."""

from __future__ import annotations

import re
from dataclasses import dataclass
from urllib.parse import quote


@dataclass
class RangeResult:
    """The outcome of reading a ``Range`` header against a file: ``none``, ``range`` (with ``start`` and ``end``) or
    ``unsatisfiable``."""

    kind: str
    start: int = 0
    end: int = 0


_BOUNDED = re.compile(r"^([0-9]{1,15})-([0-9]{0,15})$")
_SUFFIX = re.compile(r"^-([0-9]{1,15})$")


def parse_range(header: str | None, size: int) -> RangeResult:
    """Strict single-range parsing: ``bytes=a-b``, ``bytes=a-``, ``bytes=-n`` (digits only, up to 15 of them, no spaces).  A unit
    other than ``bytes`` is ignored (``none``); anything else that is not exactly one satisfiable range (several ranges, ``a-b``
    with ``a > b``, a start at or past the end, ``-0``, any range of an empty file, a malformed value) is ``unsatisfiable`` (416)."""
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
    assert bounded is not None
    start = int(bounded.group(1))
    end = size - 1 if bounded.group(2) == "" else int(bounded.group(2))
    if start >= size or end < start:
        return RangeResult("unsatisfiable")
    return RangeResult("range", start, min(end, size - 1))


def etag_list(header: str | None) -> list[str]:
    """The entity tags of an ``If-Match`` / ``If-None-Match`` value (without ``W/`` and quotes); ``*`` stays ``*``."""
    if header is None:
        return []
    out: list[str] = []
    for part in header.split(","):
        tag = part.strip()
        if tag.startswith("W/"):
            tag = tag[2:]
        if len(tag) >= 1 and tag.startswith('"'):
            tag = tag[1:]
        if tag.endswith('"'):
            tag = tag[:-1]
        if tag:
            out.append(tag)
    return out


def etag_matches(header: str | None, etag: str) -> bool:
    """True when the header (``If-None-Match``) names ``etag`` or is ``*``."""
    return any(t == "*" or t == etag for t in etag_list(header))


_PRINTABLE = re.compile(r"^[\x20-\x7e]*$")


def attachment_header(name: str) -> str:
    """A ``Content-Disposition`` value: ``attachment; filename="a.txt"``, with ``filename*`` when the name is not plain ASCII."""
    if _PRINTABLE.match(name) and '"' not in name and "\\" not in name:
        return f'attachment; filename="{name}"'
    # one underscore per UTF-16 unit, as the Node and .NET servers do
    fallback = "".join(
        c if (0x20 <= ord(c) <= 0x7E and c not in '"\\') else ("__" if ord(c) > 0xFFFF else "_") for c in name
    )
    return f"attachment; filename=\"{fallback}\"; filename*=UTF-8''{quote(name, safe='-_.!~')}"


def content_type_of(mime: str) -> str:
    """The ``Content-Type`` of a download: the media type, with ``charset=utf-8`` for ``text/*``."""
    return f"{mime}; charset=utf-8" if mime.startswith("text/") else mime


INLINE_HEADERS = {
    "Content-Disposition": "inline",
    "X-Content-Type-Options": "nosniff",
    "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; sandbox",
}


def inline_headers_for(mime: str) -> dict[str, str]:
    """The headers of an ``inline=1`` download of a file of media type ``mime``: it can be shown, but nothing in it can run or load
    anything.  A PDF is sent without the ``sandbox`` directive (browsers' PDF viewers refuse to show a sandboxed document)."""
    headers = dict(INLINE_HEADERS)
    if mime.lower() == "application/pdf":
        headers["Content-Security-Policy"] = "default-src 'none'; style-src 'unsafe-inline'"
    return headers
