"""``returnTo``: where a browser may be sent back to (contract 12, decisions 14, 15 and 36; review amendment A5).  The grammar is
explicit, not the platform's URL parser, and the shared vectors (``2026-12-23-identity-vectors.json``) pin it on every server."""

from __future__ import annotations

import re
from typing import Any, Iterable, Optional
from urllib.parse import quote

#: Where a sign-in returns to when the caller says nothing: the Console.
DEFAULT_RETURN_TO = "/qcli/admin/"
MAX_LENGTH = 2048
# Control characters (0x00-0x20, so the space too), DEL and the backslash
_UNSAFE = re.compile(r"[\x00-\x20\x7f\\]")
#: An absolute http(s) address: scheme, host (no userinfo, no colon), optional port, the rest (``.`` as JavaScript's: no line terminators).
_ABSOLUTE = re.compile(r"^(https?)://([^/?#@\\:]+)(?::([0-9]{1,5}))?([/?#][^\n\r\u2028\u2029]*)?\Z", re.IGNORECASE)
#: The query parameters a return address loses when the flow adds its own (compared as written).
_OWN_PARAMETERS = frozenset({"identityError", "provider", "identity", "code"})


def origin_of(value: str) -> Optional[str]:
    """``scheme://host[:port]`` of an absolute address, lower-cased, the default port dropped; ``None`` when it is not one."""
    m = _ABSOLUTE.match(value)
    if not m:
        return None
    scheme = m.group(1).lower()
    port = int(m.group(3)) if m.group(3) is not None else None
    if port is not None and (port < 1 or port > 65535):
        return None
    keep = port is not None and port != (443 if scheme == "https" else 80)
    return f"{scheme}://{m.group(2).lower()}{':' + str(port) if keep else ''}"


def normalize_origins(origins: Optional[Iterable[str]]) -> list[str]:
    """The origins of ``allowed_return_origins`` in their canonical form (a path, if any, is ignored); invalid entries are dropped."""
    out: list[str] = []
    for entry in origins or []:
        origin = origin_of(str(entry).strip())
        if origin:
            out.append(origin)
    return out


def _refused_path(path: str) -> bool:
    """A path that is ``/api`` or under it (case-insensitive), or has a ``.`` or ``..`` segment (also written ``%2e``)."""
    lower = path.lower()
    if lower == "/api" or lower.startswith("/api/"):
        return True
    return any(segment.lower().replace("%2e", ".") in (".", "..") for segment in path.split("/"))


def _path_of(rest: str) -> str:
    m = re.search(r"[?#]", rest)
    return rest[:m.start()] if m else rest


def _utf16_length(value: str) -> int:
    return len(value.encode("utf-16-le")) // 2


def validate_return_to(value: Any, allowed_origins: Iterable[str]) -> Optional[str]:
    """The value when it is a safe place to send a browser back to, else ``None``.  Valid: at most 2048 characters without control
    characters, spaces or backslashes, and either ``/`` followed by anything not starting with ``/`` (a root-relative path), or an
    absolute http(s) address whose origin is allowed.  Never a path under ``/api`` (a token fragment must not travel to an API route)
    nor one with ``.`` or ``..`` segments."""
    if not isinstance(value, str) or not value or _utf16_length(value) > MAX_LENGTH or _UNSAFE.search(value):
        return None
    if value.startswith("/"):
        return None if value.startswith("//") or _refused_path(_path_of(value)) else value
    origin = origin_of(value)
    if origin is None or origin not in list(allowed_origins):
        return None
    rest = _ABSOLUTE.match(value).group(4) or ""  # type: ignore[union-attr]
    return None if _refused_path(_path_of(rest)) else value


def _encode(value: str) -> str:
    # encodeURIComponent leaves A-Z a-z 0-9 - _ . ! ~ * ' ( )
    return quote(value, safe="-_.!~*'()")


def with_query(return_to: str, params: dict[str, str]) -> str:
    """Adds query parameters (values are encoded) before the fragment.  The parameters named ``identityError``, ``provider``,
    ``identity`` and ``code`` that were there are removed (names compared as written); every other one and the fragment are kept."""
    hash_at = return_to.find("#")
    fragment = return_to[hash_at:] if hash_at >= 0 else ""
    rest = return_to[:hash_at] if hash_at >= 0 else return_to
    q = rest.find("?")
    base = rest[:q] if q >= 0 else rest
    kept = [pair for pair in (rest[q + 1:] if q >= 0 else "").split("&") if pair and pair.split("=")[0] not in _OWN_PARAMETERS]
    added = [f"{k}={_encode(v)}" for k, v in params.items()]
    return f"{base}?{'&'.join(kept + added)}{fragment}"


def with_token(return_to: str, token: str) -> str:
    """The return address with the fragment ``#token=<session token>`` (any fragment of its own is replaced)."""
    hash_at = return_to.find("#")
    return f"{return_to[:hash_at] if hash_at >= 0 else return_to}#token={token}"
