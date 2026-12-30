"""The types a site accepts as uploads, recognised by their first bytes (the declared type and the extension are
ignored).  SVG is refused."""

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
PDF = MediaType("application/pdf", "pdf", False)

#: Every accepted content type (``GET /info`` ``mediaTypes``).
MEDIA_TYPES = [t.content_type for t in (PNG, JPEG, GIF, WEBP, AVIF, PDF)]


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
    # ISO base media file: `....ftyp` then the major brand and the compatible brands; AVIF says avif or avis in one
    if len(data) >= 16 and data[4:8] == b"ftyp":
        box_end = min(int.from_bytes(data[0:4], "big"), len(data), 256)
        at = 8
        while at + 4 <= box_end:
            if at != 12 and data[at:at + 4] in (b"avif", b"avis"):  # 12 is the minor version
                return AVIF
            at += 4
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
