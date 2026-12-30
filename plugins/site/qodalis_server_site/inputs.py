"""Reading and checking the JSON bodies and queries of the admin API (the Node plugin's ``validation.ts``)."""

from __future__ import annotations

import re
from typing import Any, Optional, Sequence
from urllib.parse import urlsplit

from .model import SiteError

Json = dict[str, Any]


def is_object(value: Any) -> bool:
    return isinstance(value, dict)


def code_points(value: str) -> int:
    return len(value)


def text(body: Json, field: str, max_length: int, *, required: bool = False, keep_whitespace: bool = False,
         allow_empty: bool = False) -> Optional[str]:
    """A string field: None when absent or null, else the trimmed text within ``max_length`` code points (400 naming the
    field).  NUL is dropped."""
    value = body.get(field)
    if value is None:
        if required:
            raise SiteError(f"{field} is required", 400, field)
        return None
    if not isinstance(value, str):
        raise SiteError(f"{field} must be a string", 400, field)
    clean = value.replace("\x00", "")
    result = clean if keep_whitespace else clean.strip()
    if required and result.strip() == "":
        raise SiteError(f"{field} is required", 400, field)
    if len(result) > max_length:
        raise SiteError(f"{field} is longer than {max_length} characters", 400, field)
    return result


def one_of(body: Json, field: str, allowed: Sequence[str]) -> Optional[str]:
    value = body.get(field)
    if value is None:
        return None
    if not isinstance(value, str) or value not in allowed:
        raise SiteError(f"{field} must be one of: {', '.join(allowed)}", 400, field)
    return value


def boolean(body: Json, field: str) -> Optional[bool]:
    value = body.get(field)
    if value is None:
        return None
    if not isinstance(value, bool):
        raise SiteError(f"{field} must be true or false", 400, field)
    return value


def integer(body: Json, field: str, minimum: int, maximum: int) -> Optional[int]:
    value = body.get(field)
    if value is None:
        return None
    if isinstance(value, float) and value.is_integer():
        value = int(value)
    if isinstance(value, bool) or not isinstance(value, int) or value < minimum or value > maximum:
        raise SiteError(f"{field} must be a whole number from {minimum} to {maximum}", 400, field)
    return value


_LANGUAGE = re.compile(r"[A-Za-z]{2,8}(-[A-Za-z0-9]{1,8})*", re.ASCII)


def language(value: Optional[str], field: str = "language") -> Optional[str]:
    if value is None:
        return None
    if not _LANGUAGE.fullmatch(value):
        raise SiteError(f"{field} must be a language tag such as en or pt-BR", 400, field)
    return value


_FORBIDDEN_HOST = re.compile(r"[\x00-\x20#%/:<>?@\[\\\]^|\x7f]")


def _ipv4_number(part: str) -> Optional[int]:
    if part == "":
        return None
    try:
        if part[:2].lower() == "0x":
            return int(part[2:] or "0", 16)
        if len(part) > 1 and part[0] == "0":
            return int(part[1:], 8)
        return int(part, 10) if part.isascii() and part.isdigit() else None
    except ValueError:
        return None


def is_absolute_http_url(value: str) -> bool:
    """An absolute http or https URL with a host, the verdicts of the WHATWG URL parser (what ``new URL(value)`` accepts in Node):
    leading and trailing control characters and spaces are dropped, tabs and line breaks removed, ``\\`` counts as ``/``, the slashes
    after the scheme are optional, the host has no forbidden character (after percent-decoding), the port is at most 65535, and
    a host that ends in a number is an IPv4 address."""
    from urllib.parse import unquote_to_bytes

    text = re.sub(r"[\t\n\r]", "", value.strip("".join(chr(c) for c in range(0x21))))
    m = re.match(r"([A-Za-z][A-Za-z0-9+.-]*):", text)
    if not m or m.group(1).lower() not in ("http", "https"):
        return False
    rest = text[m.end():]
    rest = re.sub(r"^[/\\]+", "", rest)
    authority = re.split(r"[/\\?#]", rest, maxsplit=1)[0]
    if "@" in authority:
        authority = authority.rsplit("@", 1)[1]
    if authority.startswith("["):
        end = authority.find("]")
        if end == -1:
            return False
        import ipaddress

        try:
            ipaddress.IPv6Address(authority[1:end])
        except ValueError:
            return False
        port = authority[end + 1:]
        return _port_ok(port)
    host, _, port = authority.partition(":")
    if not _port_ok(":" + port if ":" in authority else ""):
        return False
    if host == "":
        return False
    try:
        decoded = unquote_to_bytes(host).decode("utf-8")
    except UnicodeDecodeError:
        return False
    if decoded == "" or _FORBIDDEN_HOST.search(decoded):
        return False
    try:
        ascii_host = decoded.encode("idna").decode("ascii") if not decoded.isascii() else decoded.lower()
    except UnicodeError:
        return False
    labels = ascii_host.split(".")
    last = labels[-1] if labels[-1] != "" or len(labels) == 1 else (labels[-2] if len(labels) > 1 else "")
    if last != "" and (_ipv4_number(last) is not None or re.fullmatch(r"0[xX][0-9a-fA-F]*", last)):
        numbers = [_ipv4_number(x) for x in (labels[:-1] if labels[-1] == "" else labels)]
        if len(numbers) > 4 or any(n is None for n in numbers):
            return False
        if any(n > 255 for n in numbers[:-1]) or numbers[-1] >= 256 ** (5 - len(numbers)):
            return False
    return True


def _port_ok(port: str) -> bool:
    if port in ("", ":"):
        return True
    return port[0] == ":" and port[1:].isascii() and port[1:].isdigit() and int(port[1:]) <= 65535


def page_params(query: Any, max_size: int = 100, default_size: int = 20) -> dict[str, int]:
    """``page`` >= 1, ``size`` 1..100 (default 20); anything else is a 400, never clamped.  ``query``: a mapping of
    strings."""

    def read(name: str, fallback: int, maximum: int) -> int:
        if hasattr(query, "getlist") and len(query.getlist(name)) > 1:
            raise SiteError(f"{name} must be one value", 400, name)
        raw = query.get(name)
        if raw is None or raw == "":
            return fallback
        if not (isinstance(raw, str) and re.fullmatch(r"\d+", raw, re.ASCII)) or int(raw) < 1:
            raise SiteError(f"{name} must be a whole number of at least 1", 400, name)
        n = int(raw)
        if n > maximum and name == "size":
            raise SiteError(f"size must be between 1 and {maximum}", 400, name)
        return min(n, maximum)

    page = read("page", 1, 1_000_000)
    size = read("size", default_size, max_size)
    return {"page": page, "size": size, "skip": (page - 1) * size}


def query_string(query: Any, name: str) -> Optional[str]:
    """One query value as a string (a repeated parameter is a 400)."""
    if hasattr(query, "getlist"):
        values = query.getlist(name)
        if len(values) > 1:
            raise SiteError(f"{name} must be a single value", 400, name)
        raw = values[0] if values else None
    else:
        raw = query.get(name)
    if raw is None or raw == "":
        return None
    if not isinstance(raw, str):
        raise SiteError(f"{name} must be a single value", 400, name)
    return raw
