"""What a description or error text in the health list says about a URL (contract 37): the scheme, host, port and path; never user info, the query or the
fragment.  The same results as the Node server's ``redactUrl`` (the shared vectors ``2026-12-26-health-redaction-vectors.json`` judge)."""

from __future__ import annotations

import re
from typing import Any
from urllib.parse import urlsplit

__all__ = ["REDACTED_URL", "redact_url", "redact_urls_in_text"]

#: What the health list shows for a value that is not a URL with a scheme.
REDACTED_URL = "configured"

_SCHEME = re.compile(r"^[a-zA-Z][a-zA-Z0-9+.-]*://")
_URL_IN_TEXT = re.compile(r"""[a-zA-Z][a-zA-Z0-9+.-]*://[^\s"'<>`]+""")
_TAIL = re.compile(r"[.,;:)\]}]+$")
#: Default ports a URL does not show, as a browser's URL class drops them.
_DEFAULT_PORTS = {"http": 80, "https": 443, "ws": 80, "wss": 443, "ftp": 21}
#: Schemes whose host is lower-cased (the others keep it as written).
_SPECIAL = {"http", "https", "ws", "wss", "ftp", "file"}


def redact_url(value: Any) -> str:
    """``https://user:token@host:8080/a/b?key=v#x`` shows ``https://host:8080/a/b``.  A value that is not text, is empty, or is not ``scheme://...`` (``user:pw@host``
    has no ``://``) or cannot be parsed shows ``configured``.  ``unix:///var/run/docker.sock`` and ``ssh://user@host`` work the same."""
    if not isinstance(value, str):
        return REDACTED_URL
    raw = value.strip()
    if not _SCHEME.match(raw):
        return REDACTED_URL
    try:
        parts = urlsplit(raw)
        port = parts.port
    except ValueError:
        return REDACTED_URL
    scheme = parts.scheme.lower()
    host_port = parts.netloc.rpartition("@")[2]
    if host_port.startswith("["):
        end = host_port.find("]")
        if end < 0:
            return REDACTED_URL
        host = host_port[: end + 1]
    else:
        host = host_port.rpartition(":")[0] if ":" in host_port else host_port
    if scheme in _SPECIAL:
        host = host.lower()
    shown_port = "" if port is None or _DEFAULT_PORTS.get(scheme) == port else f":{port}"
    path = "" if parts.path == "/" else parts.path
    return f"{scheme}://{host}{shown_port}{path}"


def redact_urls_in_text(text: str) -> str:
    """An error text with every ``scheme://...`` in it redacted by :func:`redact_url` (trailing sentence punctuation stays outside the URL)."""

    def one(match: "re.Match[str]") -> str:
        found = match.group(0)
        tail = _TAIL.search(found)
        suffix = tail.group(0) if tail else ""
        return redact_url(found[: len(found) - len(suffix)] if suffix else found) + suffix

    return _URL_IN_TEXT.sub(one, text)
