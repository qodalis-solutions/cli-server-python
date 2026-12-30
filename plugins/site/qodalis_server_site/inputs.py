"""Reading and checking the JSON bodies and queries of the admin API (the Node plugin's ``validation.ts``)."""

from __future__ import annotations

import re
from typing import Any, Optional, Sequence
from urllib.parse import urlsplit

import idna

from .model import SiteError

Json = dict[str, Any]


def is_object(value: Any) -> bool:
    return isinstance(value, dict)


# JavaScript's \s (what ``String.prototype.trim`` strips): not ``str.strip()``, which also strips U+001C..U+001F and U+0085 and keeps U+FEFF
JS_WS = (" \t\n\r\f\v\u00a0\u1680\u2000\u2001\u2002\u2003\u2004\u2005\u2006\u2007\u2008\u2009\u200a\u2028\u2029"
         "\u202f\u205f\u3000\ufeff")


def js_trim(value: str) -> str:
    return value.strip(JS_WS)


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
    result = clean if keep_whitespace else clean.strip(JS_WS)
    if required and result.strip(JS_WS) == "":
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
        ascii_host = _ascii_host(decoded)
    except Exception:  # noqa: BLE001 - idna raises its own errors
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


# -- the WHATWG serialisation of an absolute http(s) URL (``new URL(value).href`` in Node), for the Location of an external redirect

_C0_SPACE = "".join(chr(c) for c in range(0x21))
_C0 = {chr(c) for c in range(0x20)} | {"\x7f"}
_PATH_ENCODE = _C0 | set(" \"#<>?`{}")
_QUERY_ENCODE = _C0 | set(" \"#<>'")
_FRAGMENT_ENCODE = _C0 | set(" \"<>`")
_USERINFO_ENCODE = _PATH_ENCODE | set("/:;=@[\\]^|")
_DEFAULT_PORTS = {"http": "80", "https": "443"}


def _percent_encode(value: str, encode: set[str]) -> str:
    out: list[str] = []
    for ch in value:
        if ch in encode or ord(ch) > 0x7E:
            out.extend(f"%{b:02X}" for b in ch.encode("utf-8", "replace"))
        else:
            out.append(ch)
    return "".join(out)


def _ipv4_serialise(labels: list[str]) -> Optional[str]:
    numbers = [_ipv4_number(x) for x in labels]
    if len(numbers) > 4 or any(n is None for n in numbers):
        return None
    ints = [n for n in numbers if n is not None]
    if any(n > 255 for n in ints[:-1]) or ints[-1] >= 256 ** (5 - len(ints)):
        return None
    total = ints[-1]
    for i, n in enumerate(ints[:-1]):
        total += n * 256 ** (3 - i)
    return ".".join(str((total >> (8 * k)) & 255) for k in (3, 2, 1, 0))


def _serialise_host(host: str) -> Optional[str]:
    from urllib.parse import unquote_to_bytes

    try:
        decoded = unquote_to_bytes(host).decode("utf-8")
    except UnicodeDecodeError:
        return None
    if decoded == "" or _FORBIDDEN_HOST.search(decoded):
        return None
    try:
        ascii_host = _ascii_host(decoded)
    except Exception:  # noqa: BLE001 - idna raises its own errors
        return None
    labels = ascii_host.split(".")
    trailing_dot = labels[-1] == "" and len(labels) > 1
    last = labels[-2] if trailing_dot else labels[-1]
    if last != "" and (_ipv4_number(last) is not None or re.fullmatch(r"0[xX][0-9a-fA-F]*", last)):
        return _ipv4_serialise(labels[:-1] if trailing_dot else labels)
    return ascii_host


def _ascii_host(decoded: str) -> str:
    """The ASCII form of a host: lower case for ASCII, the UTS 46 mapping of the URL standard (idna, one code path) otherwise."""
    if decoded.isascii():
        return decoded.lower()
    # UTS 46 processing as the URL standard asks for it (no STD3 rules, not transitional), then Punycode per label: the IDNA 2008
    # registration rules of idna.encode are stricter than a URL host (a snowman is a valid host name there)
    mapped = idna.uts46_remap(decoded, std3_rules=False, transitional=False)
    labels = [label if label.isascii() else "xn--" + label.encode("punycode").decode("ascii") for label in mapped.replace("\u3002", ".").replace("\uff0e", ".").replace("\uff61", ".").split(".")]
    return ".".join(labels)


def _normalise_path(path: str) -> str:
    out: list[str] = []
    segments = path.replace("\\", "/").split("/")[1:]
    for i, seg in enumerate(segments):
        low = seg.lower()
        last = i == len(segments) - 1
        if low in ("..", ".%2e", "%2e.", "%2e%2e"):
            if out:
                out.pop()
            if last:
                out.append("")
        elif low in (".", "%2e"):
            if last:
                out.append("")
        else:
            out.append(seg)
    return "/" + "/".join(out)


def whatwg_href(value: str) -> Optional[str]:
    """``new URL(value).href`` for an absolute http or https URL: the lower-case scheme, the host in punycode (or the dotted IPv4 or the IPv6 address), no
    default port, dot segments resolved, and the path, query and fragment percent-encoded.  None when the URL parser would reject it."""
    if not is_absolute_http_url(value):
        return None
    text = re.sub(r"[\t\n\r]", "", value.strip(_C0_SPACE))
    m = re.match(r"([A-Za-z][A-Za-z0-9+.-]*):", text)
    assert m is not None
    scheme = m.group(1).lower()
    rest = re.sub(r"^[/\\]+", "", text[m.end():])
    split = re.search(r"[/\\?#]", rest)
    authority, tail = (rest, "") if split is None else (rest[:split.start()], rest[split.start():])
    userinfo = ""
    if "@" in authority:
        userinfo, authority = authority.rsplit("@", 1)
    if authority.startswith("["):
        import ipaddress

        end = authority.find("]")
        host = "[" + ipaddress.IPv6Address(authority[1:end]).compressed + "]"
        port = authority[end + 1:]
    else:
        raw_host, _, port = authority.partition(":")
        port = ":" + port if ":" in authority else ""
        serialised = _serialise_host(raw_host)
        if serialised is None:
            return None
        host = serialised
    port = port[1:] if port.startswith(":") else ""
    port = str(int(port)) if port else ""
    if port == _DEFAULT_PORTS[scheme]:
        port = ""
    fragment = ""
    if "#" in tail:
        tail, fragment = tail.split("#", 1)
    query: Optional[str] = None
    if "?" in tail:
        tail, query = tail.split("?", 1)
    path = _normalise_path(_percent_encode(tail, _PATH_ENCODE)) if tail else "/"
    out = f"{scheme}://"
    if userinfo:
        user, _, password = userinfo.partition(":")
        out += _percent_encode(user, _USERINFO_ENCODE) + (":" + _percent_encode(password, _USERINFO_ENCODE) if password else "") + "@"
    out += host + (":" + port if port else "") + path
    if query is not None:
        out += "?" + _percent_encode(query, _QUERY_ENCODE)
    if fragment:
        out += "#" + _percent_encode(fragment, _FRAGMENT_ENCODE)
    return out
