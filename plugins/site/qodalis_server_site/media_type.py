"""The types a site accepts as uploads, recognised by their first bytes (the declared type and the extension are
ignored).  SVG is decided by its root element (:func:`is_svg`) and checked with ``svg_check.svg_problem``; it is always served sandboxed."""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Optional


@dataclass(frozen=True)
class MediaType:
    content_type: str
    extension: str
    image: bool


PNG = MediaType("image/png", "png", True)
JPEG = MediaType("image/jpeg", "jpg", True)
GIF = MediaType("image/gif", "gif", True)
WEBP = MediaType("image/webp", "webp", True)
AVIF = MediaType("image/avif", "avif", True)
SVG = MediaType("image/svg+xml", "svg", True)
WOFF2 = MediaType("font/woff2", "woff2", False)
PDF = MediaType("application/pdf", "pdf", False)

#: A font is at most this big.
MAX_FONT_BYTES = 2 * 1024 * 1024

#: The path a link of before the media lived in Files gets (migration step 6): a link that reads ``missing``; Files is never asked about it.
UNLINKED_MEDIA_FOLDER = "/.unlinked/"

#: Every accepted content type (``GET /info`` ``mediaTypes``).
MEDIA_TYPES = [t.content_type for t in (PNG, JPEG, GIF, WEBP, AVIF, SVG, PDF, WOFF2)]


# JavaScript's ``\s`` (what the Node plugin skips between the markup before the root element)
_JS_SPACE = frozenset("\t\n\x0b\x0c\r \xa0\u1680\u2000\u2001\u2002\u2003\u2004\u2005\u2006\u2007\u2008\u2009\u200a\u2028\u2029\u202f\u205f\u3000\ufeff")
_SVG_HEAD_BYTES = 64 * 1024


def is_svg(data: bytes) -> bool:
    """Whether the bytes are an SVG document: after an optional byte order mark, white space, an XML declaration, comments, processing instructions and
    a doctype, the root element is ``svg``.  Decided by content only (never by the name or the declared type)."""
    text = bytes(data[:_SVG_HEAD_BYTES]).decode("utf-8", "replace")
    if text[:1] == "\ufeff":
        text = text[1:]
    at = 0
    n = len(text)
    while True:
        while at < n and text[at] in _JS_SPACE:
            at += 1
        if text.startswith("<?", at):
            end = text.find("?>", at)
            if end < 0:
                return False
            at = end + 2
        elif text.startswith("<!--", at):
            end = text.find("-->", at)
            if end < 0:
                return False
            at = end + 3
        elif text[at:at + 9].lower() == "<!doctype":
            opened = text.find("[", at)
            closed = text.find(">", at)
            if closed < 0:
                return False
            if 0 <= opened < closed:
                end = text.find("]", opened)
                after = -1 if end < 0 else text.find(">", end)
                if after < 0:
                    return False
                at = after + 1
            else:
                at = closed + 1
        else:
            break
    following = text[at + 4:at + 5]
    return text.startswith("<svg", at) and following != "" and (following in _JS_SPACE or following in ">/")


def sniff_media_type(data: bytes) -> Optional[MediaType]:
    """The type of the bytes, or None when they are none of the accepted ones."""
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return PNG
    if data.startswith(b"\xff\xd8\xff"):
        return JPEG
    if data.startswith(b"GIF87a") or data.startswith(b"GIF89a"):
        return GIF
    if data.startswith(b"RIFF") and data[8:12] == b"WEBP":
        return WEBP
    if data.startswith(b"%PDF-"):
        return PDF
    # ``wOF2``: a WOFF2 font (a theme's custom font; at most 2 MB, checked at upload)
    if data.startswith(b"wOF2"):
        return WOFF2
    # ISO base media file: `....ftyp` then the major brand and the compatible brands; AVIF says avif or avis in one
    if len(data) >= 16 and data[4:8] == b"ftyp":
        box_end = min(int.from_bytes(data[0:4], "big"), len(data), 256)
        at = 8
        while at + 4 <= box_end:
            if at != 12 and data[at:at + 4] in (b"avif", b"avis"):  # 12 is the minor version
                return AVIF
            at += 4
    if is_svg(data):
        return SVG
    return None


def safe_file_name(original: str, media_type: MediaType) -> str:
    """``[A-Za-z0-9._-]``, at most 100 characters, with the extension of the recognised type."""
    base = re.sub(r"^.*[\\/]", "", original)
    base = re.sub(r"\.[A-Za-z0-9]{1,8}$", "", base)
    clean = re.sub(r"[^A-Za-z0-9._-]+", "-", base)
    clean = re.sub(r"^[-.]+|[-.]+$", "", clean)
    clean = re.sub(r"-{2,}", "-", clean)
    room = 100 - len(media_type.extension) - 1
    head = re.sub(r"[-.]+$", "", (clean or "file")[:room]) or "file"
    return f"{head}.{media_type.extension}"


_BY_CONTENT_TYPE = {t.content_type: t for t in (PNG, JPEG, GIF, WEBP, AVIF, SVG, PDF, WOFF2)}


def media_url(m: dict, versioned: bool = False) -> str:
    """The public address of a link: ``/api/qd/site/public/media/<id>/<address name>`` (the route ignores the name), with ``?v=<8 of the etag>``
    when ``versioned`` (published pages: the address changes when the file does)."""
    from .media_files import etag_prefix
    from .model import SITE_PUBLIC_PREFIX

    media_type = _BY_CONTENT_TYPE.get(m["contentType"])
    name = safe_file_name(m["fileName"], media_type) if media_type else re.sub(r"[^A-Za-z0-9._-]+", "-", m["fileName"])[:100] or "file"
    version = f"?v={etag_prefix(m['etag'])}" if versioned and m.get("etag") else ""
    return f"{SITE_PUBLIC_PREFIX}/media/{m['id']}/{name}{version}"
