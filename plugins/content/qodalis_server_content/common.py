"""Shared pieces of the content plugin: constants, ids, times, slugs, text helpers and the error type."""

from __future__ import annotations

import os
import re
import secrets
import time
import unicodedata
from datetime import datetime, timezone
from typing import Any, Optional
from urllib.parse import urlsplit, urlunsplit

#: Permissions (registered in the server's catalog when mounted).
CONTENT_READ = "content:read"
CONTENT_WRITE = "content:write"
CONTENT_PUBLISH = "content:publish"
CONTENT_SOURCES = "content:sources"
COMMENTS_MODERATE = "comments:moderate"
CONTENT_ADMIN = "content:admin"

CONTENT_PERMISSION_ENTRIES: list[dict[str, str]] = [
    {"name": CONTENT_READ, "description": "See articles of every status, sources and settings", "group": "Content"},
    {"name": CONTENT_WRITE, "description": "Create, edit and hide articles", "group": "Content"},
    {"name": CONTENT_PUBLISH, "description": "Publish and schedule articles, restore revisions", "group": "Content"},
    {"name": CONTENT_SOURCES, "description": "Manage feed sources and fetch them", "group": "Content"},
    {"name": COMMENTS_MODERATE, "description": "Moderate comments (queue, approve, spam, delete, reports)", "group": "Content"},
    {"name": CONTENT_ADMIN, "description": "Content settings, delete articles and sources", "group": "Content"},
]

CONTENT_PREFIX = "/api/v1/qd/content"
CONTENT_PUBLIC_PREFIX = "/api/qd/content/public"

KINDS = ("article", "link")
STATUSES = ("draft", "scheduled", "published", "hidden", "archived")
COMMENTS_MODES = ("open", "closed", "hidden")
COMMENT_STATUSES = ("pending", "approved", "spam", "deleted")

#: How many revisions an article keeps.
MAX_REVISIONS = 50
#: ``SourceUrl`` is indexed unique: the same limit in every dialect (SQL Server nonclustered keys: 1700 bytes).
MAX_SOURCE_URL = 700

DEFAULT_SETTINGS: dict[str, Any] = {
    "allowGuests": False,
    "autoApproveUsers": False,
    "wordFilter": [],
    "maxLinks": 2,
    "guestRateLimitPerHour": 5,
    "editWindowMinutes": 15,
    "reportThreshold": 3,
    "defaultCommentsMode": "open",
}

#: The migration source id of the plugin's tables (a ``code`` source of the databases plugin).
CONTENT_MIGRATION_SOURCE = "qd-content"


_DEFAULT_CODES = {400: "invalid", 401: "sign_in_required", 403: "forbidden", 404: "not_found", 409: "conflict", 429: "too_many_requests"}


class ContentError(Exception):
    """A refused request: ``status`` (400 invalid, 404 unknown, 409 conflict, 429 too many), ``message``, the ``field`` it is
    about and a stable snake_case ``code`` clients translate by (defaults per status: ``invalid``, ``not_found``,
    ``forbidden``, ``conflict``, ``too_many_requests``).  Answered as ``{"error": message, "code": code, "field": field}``."""

    def __init__(self, status: int, message: str, field: Optional[str] = None, code: Optional[str] = None) -> None:
        super().__init__(message)
        self.status = status
        self.message = message
        self.field = field
        self.code = code or _DEFAULT_CODES.get(status, "invalid")

    def body(self) -> dict[str, Any]:
        out: dict[str, Any] = {"error": self.message, "code": self.code}
        if self.field:
            out["field"] = self.field
        return out


def bad(message: str, field: Optional[str] = None, code: Optional[str] = None) -> ContentError:
    return ContentError(400, message, field, code)


def not_found(message: str = "not found", code: Optional[str] = None) -> ContentError:
    return ContentError(404, message, None, code)


# -- ids and times --------------------------------------------------------------------------------------------------

_CROCKFORD = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"


_last_ulid = [0, 0]  # milliseconds and random part of the last id: ids made in one millisecond keep increasing


def new_id() -> str:
    """A ULID: 48 bits of milliseconds then 80 random bits, 26 characters of Crockford base32.  Ids sort by creation, also
    within one millisecond (the random part then counts up)."""
    millis = int(time.time() * 1000)
    if millis <= _last_ulid[0]:
        millis, rand = _last_ulid[0], _last_ulid[1] + 1
    else:
        rand = int.from_bytes(secrets.token_bytes(10), "big") >> 1  # leaves room to count up
    _last_ulid[0], _last_ulid[1] = millis, rand
    value = (millis << 80) | rand
    chars = []
    for _ in range(26):
        chars.append(_CROCKFORD[value & 31])
        value >>= 5
    return "".join(reversed(chars))


def utcnow() -> datetime:
    """Now, UTC, with millisecond precision (what every store keeps)."""
    now = datetime.now(timezone.utc)
    return now.replace(microsecond=now.microsecond // 1000 * 1000)


def iso(value: Optional[datetime]) -> Optional[str]:
    """``2026-12-14T10:00:00.000Z``; ``None`` stays ``None``."""
    if value is None:
        return None
    value = value.astimezone(timezone.utc) if value.tzinfo else value.replace(tzinfo=timezone.utc)
    return value.strftime("%Y-%m-%dT%H:%M:%S.") + f"{value.microsecond // 1000:03d}Z"


def parse_time(value: Any) -> Optional[datetime]:
    """A time as UTC from a ``datetime`` (naive: UTC), an ISO 8601 text (``Z`` or an offset) or ``None``."""
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        dt = value
    elif isinstance(value, str):
        text = value.strip()
        if text.endswith(("Z", "z")):
            text = text[:-1] + "+00:00"
        try:
            dt = datetime.fromisoformat(text.replace(" ", "T", 1) if " " in text and "T" not in text else text)
        except ValueError:
            return None
    else:
        return None
    return dt.astimezone(timezone.utc) if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


# -- slugs ----------------------------------------------------------------------------------------------------------

_SLUG_OK = re.compile(r"^[a-z0-9-]{1,200}$")
_FOLD = str.maketrans({"ß": "ss", "æ": "ae", "Æ": "ae", "œ": "oe", "Œ": "oe", "ø": "o", "Ø": "o", "đ": "d", "Đ": "d",
                       "ł": "l", "Ł": "l", "ð": "d", "þ": "th", "ı": "i"})


def is_slug(value: Any) -> bool:
    return isinstance(value, str) and _SLUG_OK.match(value) is not None


def slugify(text: str) -> str:
    """A slug from a title: ASCII-folded (``ț`` becomes ``t``, ``ä`` becomes ``a``), lowercase, ``[a-z0-9-]``, at most 200
    characters.  Empty when the title has no letter or digit."""
    folded = unicodedata.normalize("NFKD", (text or "").translate(_FOLD))
    ascii_text = "".join(c for c in folded if not unicodedata.combining(c)).lower()
    slug = re.sub(r"[^a-z0-9]+", "-", ascii_text).strip("-")
    return slug[:200].strip("-")


# -- text -----------------------------------------------------------------------------------------------------------

_TAGS = re.compile(r"<[^>]*>")
_SCRIPT = re.compile(r"<(script|style)\b[^>]*>.*?</\1\s*>", re.IGNORECASE | re.DOTALL)
_SPACES = re.compile(r"\s+")
_LINK = re.compile(r"(https?://|www\.)", re.IGNORECASE)


def strip_html(text: str) -> str:
    """Text without tags, entities decoded, whitespace collapsed."""
    import html

    without = _TAGS.sub(" ", _SCRIPT.sub(" ", text or ""))
    return _SPACES.sub(" ", html.unescape(without)).strip()


def cut_summary(text: str, length: int) -> str:
    """``text`` cut to at most ``length`` characters at a word boundary, ending with ``…`` when cut."""
    text = text.strip()
    if length <= 0 or len(text) <= length:
        return text
    head = text[:length]
    if not text[length].isspace():
        space = head.rfind(" ")
        if space > 0:
            head = head[:space]
    return head.rstrip(" ,.;:-–—") + "…"


def count_links(text: str) -> int:
    return len(_LINK.findall(text or ""))


def normalize_tags(values: Any) -> list[str]:
    """Tags trimmed and lowercased, without blanks and duplicates, sorted."""
    if values is not None and not isinstance(values, list):
        raise bad("tags must be a list of texts", "tags")
    out: list[str] = []
    for value in values or []:
        if not isinstance(value, str):
            raise bad("tags must be texts", "tags")
        tag = value.strip().lower()
        if not tag:
            continue
        if len(tag) > 100:
            raise bad("a tag is at most 100 characters", "tags")
        if tag not in out:
            out.append(tag)
    return sorted(out)


def hash_ip(ip: Optional[str], salt: str) -> Optional[str]:
    """A keyed hash of an address (rate limits only; never returned)."""
    if not ip:
        return None
    import hashlib

    return hashlib.sha256(f"{salt}|{ip}".encode("utf-8")).hexdigest()[:40]


#: FROZEN (rename to qd, 3.1.0): the default of ``QD_CONTENT_SALT``.  It salts the hashes of stored content (comment and reaction
#: authors), so a server that never set the variable keeps its stored hashes only if this default stays.  Allow-listed in scripts/check-names.allow.
_DEFAULT_CONTENT_SALT = "qcli-content"


def server_salt() -> str:
    return os.environ.get("QD_CONTENT_SALT", _DEFAULT_CONTENT_SALT)


def canonical_source_url(url: str) -> str:
    """The one address of an article: ``https``, lower-case host without the default port, runs of ``/`` in the path
    collapsed (an empty path is ``/``), query kept, fragment dropped.  Anything that is not an absolute http(s) URL is
    returned unchanged."""
    try:
        parts = urlsplit(url)
        if parts.scheme.lower() not in ("http", "https") or not parts.hostname:
            return url
        port = parts.port
    except ValueError:
        return url
    host = parts.hostname.lower()
    if ":" in host:
        host = f"[{host}]"
    if port is not None and port != (80 if parts.scheme.lower() == "http" else 443):
        host = f"{host}:{port}"
    if parts.username is not None:
        host = f"{parts.username}{':' + parts.password if parts.password is not None else ''}@{host}"
    path = re.sub(r"/{2,}", "/", parts.path) or "/"
    return urlunsplit(("https", host, path, parts.query, ""))


async def find_article_by_source_url(store: Any, url: str) -> Optional[Any]:
    """The article whose ``sourceUrl`` is ``url`` in any form: canonical, as given, or the ``http``/``https`` twin of either
    (rows stored before canonical addresses)."""
    canonical = canonical_source_url(url)
    candidates = [canonical, url]
    for u in (canonical, url):
        if u.startswith("https://"):
            candidates.append("http://" + u[8:])
        elif u.startswith("http://"):
            candidates.append("https://" + u[7:])
    seen: set[str] = set()
    for candidate in candidates:
        if candidate in seen:
            continue
        seen.add(candidate)
        found = await store.get_article_by_source_url(candidate)
        if found is not None:
            return found
    return None
