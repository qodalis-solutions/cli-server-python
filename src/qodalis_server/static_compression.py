"""Compressed static files (see :mod:`qodalis_server_abstractions.static_compression`): the helper the Console, the
Console modules and the portal send their files through."""

from qodalis_server_abstractions.static_compression import (  # noqa: F401
    QD_COMPRESSIBLE_EXTENSIONS,
    QD_COMPRESS_MAX_CACHE_BYTES,
    QD_COMPRESS_MAX_FILE_SIZE,
    QD_COMPRESS_MIN_SIZE,
    QdCompressedStaticFiles,
    QdStaticCompression,
    qd_accepted_encoding,
    qd_is_compressible,
    qd_static_compression,
    qd_static_file_response,
)

__all__ = [
    "QD_COMPRESSIBLE_EXTENSIONS",
    "QD_COMPRESS_MAX_CACHE_BYTES",
    "QD_COMPRESS_MAX_FILE_SIZE",
    "QD_COMPRESS_MIN_SIZE",
    "QdCompressedStaticFiles",
    "QdStaticCompression",
    "qd_accepted_encoding",
    "qd_is_compressible",
    "qd_static_compression",
    "qd_static_file_response",
]
