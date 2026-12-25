"""HTTP caching helpers (contract section 12): validators, ``Cache-Control`` values and conditional answers."""

from __future__ import annotations

import base64
import hashlib
from datetime import datetime, timezone
from email.utils import format_datetime, parsedate_to_datetime
from typing import Any, Awaitable, Callable, Mapping, Optional, Union


def cli_etag(body: Union[str, bytes]) -> str:
    """``"`` + base64url of the first 16 bytes of the SHA-256 of the body + ``"``."""
    data = body.encode("utf-8") if isinstance(body, str) else body
    return '"' + base64.urlsafe_b64encode(hashlib.sha256(data).digest()[:16]).decode("ascii").rstrip("=") + '"'


def cli_weak_etag(version: Union[str, int]) -> str:
    """``W/"<version>"``."""
    return f'W/"{version}"'


class CliCacheControl:
    #: For public content: a minute, then a revalidation in the background for five.
    PUBLIC_SHORT = "public, max-age=60, stale-while-revalidate=300"
    #: Every use revalidates (a 304 is cheap).
    REVALIDATE = "private, max-age=0, must-revalidate"
    NO_STORE = "private, no-store"
    IMMUTABLE = "public, max-age=31536000, immutable"


def _header(headers: Mapping[str, Any], name: str) -> Optional[str]:
    for k, v in headers.items():
        if k.lower() == name:
            return ", ".join(v) if isinstance(v, (list, tuple)) else v
    return None


def _strip_weak(tag: str) -> str:
    return tag[2:] if tag.startswith("W/") else tag


def _seconds(value: Any) -> Optional[int]:
    """Whole seconds since the epoch of a ``datetime``, epoch milliseconds or an HTTP date."""
    if value is None:
        return None
    try:
        if isinstance(value, datetime):
            return int((value if value.tzinfo else value.replace(tzinfo=timezone.utc)).timestamp())
        if isinstance(value, (int, float)):
            return int(value // 1000)
        text = str(value).strip()
        try:
            return int(parsedate_to_datetime(text).timestamp())
        except (TypeError, ValueError):
            # an ISO 8601 date (what ``Date.parse`` also reads)
            parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
            return int((parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)).timestamp())
    except (TypeError, ValueError):
        return None


def cli_not_modified(request_headers: Mapping[str, Any], validators: Mapping[str, Any]) -> bool:
    """True when the request's validators say the client has the current representation: ``If-None-Match`` matches (weak comparison, a list, or ``*``);
    ``If-Modified-Since`` is looked at only without ``If-None-Match``, in whole seconds.  ``validators``: ``etag`` and ``lastModified``."""
    none = _header(request_headers, "if-none-match")
    if none is not None:
        given = none.strip()
        if given == "*":
            return True
        etag = validators.get("etag")
        if not etag:
            return False
        mine = _strip_weak(etag)
        return any(_strip_weak(t.strip()) == mine for t in given.split(","))
    since = _header(request_headers, "if-modified-since")
    modified_at = validators.get("lastModified")
    if since is not None and modified_at is not None:
        asked, modified = _seconds(since), _seconds(modified_at)
        return asked is not None and modified is not None and modified <= asked
    return False


async def cli_send_cached(request: Any, response: Any, *, cache_control: str, etag: Optional[str] = None, last_modified: Any = None, vary: Optional[str] = None,
                          send: Callable[[], Union[Any, Awaitable[Any]]]) -> bool:
    """Sets ``ETag``, ``Last-Modified``, ``Cache-Control`` and ``Vary`` on a Starlette ``response`` (anything with ``headers``); answers 304 without a body to a
    matching conditional GET or HEAD, else calls ``send``.  Answers true when it is the 304 (``send`` is not called; the caller returns :func:`not_modified_response`)."""
    headers = response.headers
    if etag:
        headers["ETag"] = etag
    if last_modified is not None:
        seconds = _seconds(last_modified)
        if seconds is not None:
            headers["Last-Modified"] = format_datetime(datetime.fromtimestamp(seconds, tz=timezone.utc), usegmt=True)
    headers["Cache-Control"] = cache_control
    if vary:
        headers["Vary"] = vary
    if request.method in ("GET", "HEAD") and cli_not_modified(dict(request.headers), {"etag": etag, "lastModified": last_modified}):
        response.status_code = 304
        return True
    result = send()
    if hasattr(result, "__await__"):
        await result
    return False
