"""The one media type table of the filesystem API (the same table, row for row, in the Node, Python and .NET servers).

Lookup: the lower-cased extension after the last ``.`` of the name (a name without a dot, or only a leading dot, has none);
unknown: ``application/octet-stream``."""

from __future__ import annotations

MIME_TABLE: dict[str, str] = {
    # text and code
    "txt": "text/plain", "log": "text/plain", "md": "text/markdown", "markdown": "text/markdown", "csv": "text/csv",
    "tsv": "text/tab-separated-values", "html": "text/html", "htm": "text/html", "css": "text/css", "js": "text/javascript",
    "mjs": "text/javascript", "json": "application/json", "xml": "application/xml", "yaml": "application/yaml",
    "yml": "application/yaml", "toml": "application/toml", "ini": "text/plain", "ts": "text/typescript",
    "tsx": "text/typescript", "jsx": "text/javascript", "py": "text/x-python", "cs": "text/x-csharp", "java": "text/x-java",
    "c": "text/x-c", "h": "text/x-c", "cpp": "text/x-c++", "go": "text/x-go", "rs": "text/x-rust", "rb": "text/x-ruby",
    "php": "text/x-php", "sh": "text/x-shellscript", "sql": "application/sql", "ics": "text/calendar",
    # images
    "png": "image/png", "jpg": "image/jpeg", "jpeg": "image/jpeg", "gif": "image/gif", "webp": "image/webp",
    "avif": "image/avif", "bmp": "image/bmp", "ico": "image/x-icon", "svg": "image/svg+xml", "tif": "image/tiff",
    "tiff": "image/tiff", "heic": "image/heic",
    # audio
    "mp3": "audio/mpeg", "wav": "audio/wav", "ogg": "audio/ogg", "oga": "audio/ogg", "m4a": "audio/mp4",
    "aac": "audio/aac", "flac": "audio/flac", "opus": "audio/opus",
    # video
    "mp4": "video/mp4", "m4v": "video/mp4", "webm": "video/webm", "mov": "video/quicktime", "mkv": "video/x-matroska",
    "avi": "video/x-msvideo", "ogv": "video/ogg",
    # fonts
    "woff": "font/woff", "woff2": "font/woff2", "ttf": "font/ttf", "otf": "font/otf", "eot": "application/vnd.ms-fontobject",
    # documents
    "pdf": "application/pdf", "rtf": "application/rtf", "doc": "application/msword",
    "docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    "xls": "application/vnd.ms-excel", "xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    "ppt": "application/vnd.ms-powerpoint",
    "pptx": "application/vnd.openxmlformats-officedocument.presentationml.presentation",
    "odt": "application/vnd.oasis.opendocument.text", "ods": "application/vnd.oasis.opendocument.spreadsheet",
    "odp": "application/vnd.oasis.opendocument.presentation",
    # archives and other
    "zip": "application/zip", "gz": "application/gzip", "tar": "application/x-tar", "7z": "application/x-7z-compressed",
    "rar": "application/vnd.rar", "wasm": "application/wasm", "bin": "application/octet-stream",
}

#: Media type for an unknown extension.
DEFAULT_MIME = "application/octet-stream"


def mime_of(name: str) -> str:
    """The media type of a file name (see :data:`MIME_TABLE`)."""
    dot = name.rfind(".")
    if dot <= 0 or dot == len(name) - 1:
        return DEFAULT_MIME
    return MIME_TABLE.get(name[dot + 1:].lower(), DEFAULT_MIME)


_DOCUMENT_MIMES = frozenset({
    "application/pdf", "application/rtf", "application/msword", "application/vnd.ms-excel",
    "application/vnd.ms-powerpoint", "text/plain", "text/markdown", "text/csv",
})


def kind_of_mime(mime: str) -> str | None:
    """The group of a media type: ``image`` (``image/*``, SVG included), ``video``, ``audio``, ``font`` (``font/*`` and
    ``application/vnd.ms-fontobject``) or ``document``; anything else: ``None``."""
    if mime.startswith("image/"):
        return "image"
    if mime.startswith("video/"):
        return "video"
    if mime.startswith("audio/"):
        return "audio"
    if mime.startswith("font/") or mime == "application/vnd.ms-fontobject":
        return "font"
    if (
        mime in _DOCUMENT_MIMES
        or mime.startswith("application/vnd.openxmlformats-officedocument.")
        or mime.startswith("application/vnd.oasis.opendocument.")
    ):
        return "document"
    return None
