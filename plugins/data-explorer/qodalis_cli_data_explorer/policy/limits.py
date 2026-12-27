"""The source options that keep data from leaking: the length bound, permissions, the rate limiter and shared messages.

Spec: web-cli ``docs/superpowers/specs/2026-11-12-data-explorer-hardening-design.md``.
Options are read with ``getattr`` and defaults, so this package works with older versions of the
abstractions package (whose options have no such fields).
"""

from __future__ import annotations

import re
import time
from dataclasses import dataclass
from typing import Any, Callable, Sequence

#: The longest query text the policy reads, in characters (UTF-16 code units, as in the Node reference).  Far
#: above anything written by hand; a longer text is refused outright, so no check can be driven with megabytes.
MAX_QUERY_LENGTH = 100000

_QUERY_TOO_LONG = "The query is longer than 100,000 characters"


def js_length(text: str) -> int:
    """The length of ``text`` in UTF-16 code units, which is what ``String.length`` counts in JavaScript."""
    if text.isascii():
        return len(text)
    return len(text.encode("utf-16-le", "surrogatepass")) // 2


def query_too_long(query: Any) -> bool:
    """Whether the text is over :data:`MAX_QUERY_LENGTH`."""
    return isinstance(query, str) and (len(query) > MAX_QUERY_LENGTH or (len(query) > MAX_QUERY_LENGTH // 2 and js_length(query) > MAX_QUERY_LENGTH))


def query_length_error(query: Any) -> str | None:
    """Why a query text is refused for its length, or ``None``: "The query is longer than 100,000 characters".

    The executor calls it before anything else; every exported check also answers with it (or with the safe
    value of its kind: ``split_sql_statements`` returns the text as one statement, ``statement_kind`` says
    ``other-write``, ``write_estimate_query`` says ``None``) for a longer text."""
    return _QUERY_TOO_LONG if query_too_long(query) else None


# ── Options ──────────────────────────────────────────────────────────


def language_of(options: Any) -> str:
    """The language of a source's options as its plain name (``sql``, ``json``, ...)."""
    language = getattr(options, "language", "sql")
    return str(getattr(language, "value", language))


def language_name(language: Any) -> str:
    """A language given as an enum or as text, as its plain name."""
    return str(getattr(language, "value", language))


def is_read_only(options: Any) -> bool:
    """Whether a source only reads (``read_only`` defaults to ``True``)."""
    return getattr(options, "read_only", True) is not False


def patterns_of(options: Any, name: str) -> list[str]:
    """The list option ``name`` of the options, empty when absent."""
    return list(getattr(options, name, None) or [])


def rate_limit_of(options: Any) -> tuple[int, float] | None:
    """``(max_queries, window_seconds)`` of the source, or ``None``.  Accepts
    a ``DataExplorerRateLimit`` or a dict (snake_case or camelCase keys)."""
    limit = getattr(options, "rate_limit", None)
    if limit is None:
        return None
    if isinstance(limit, dict):
        max_queries = limit.get("max_queries", limit.get("maxQueries"))
        window = limit.get("window_seconds", limit.get("windowSeconds"))
    else:
        max_queries = getattr(limit, "max_queries", None)
        window = getattr(limit, "window_seconds", None)
    if not max_queries or not window or max_queries <= 0 or window <= 0:
        return None
    return int(max_queries), float(window)


def missing_permissions(permissions: Sequence[str] | None, caller: Any) -> list[str]:
    """The ``permissions`` the caller lacks (none on an open server, i.e.
    without a caller or without ``has_permission``)."""
    has_permission = getattr(caller, "has_permission", None) if caller is not None else None
    if not permissions or has_permission is None:
        return []
    return [p for p in permissions if not has_permission(p)]


def can_use_source(options: Any, caller: Any) -> bool:
    """Whether the caller may use the source."""
    return not missing_permissions(patterns_of(options, "required_permissions"), caller)


def can_export(options: Any, caller: Any) -> bool:
    """Whether the caller may export results of the source (advisory)."""
    return not missing_permissions(patterns_of(options, "export_permissions"), caller)


# ── Messages ─────────────────────────────────────────────────────────

UNICODE_IDENTIFIER_MESSAGE = 'This source masks columns: write names without Unicode escapes (U&"...")'


def masked_column_message(name: str) -> str:
    """The refusal for a masked column read under another name than its own."""
    return f"Masked column '{name}' can only be selected by its own name"


def whole_row_message(name: str) -> str:
    """The refusal for a whole row used as a value on a source that masks columns."""
    return f"'{name}' is a whole row and this source masks columns: select its columns by name"


def masked_refusal(what: str) -> str:
    """The refusal for something a source that masks columns does not allow."""
    return f"This source masks columns: {what} is not allowed"


_JSON_ESCAPE = re.compile(r"\\u([0-9a-fA-F]{4})")


def decode_json_escapes(text: str) -> str:
    """``\\uXXXX`` escapes decoded, as the driver reads them (``"\\u0024out"`` is ``$out``)."""
    return _JSON_ESCAPE.sub(lambda m: chr(int(m.group(1), 16)), text)


def is_plain_object(value: Any) -> bool:
    """Whether the value is a JSON object (a ``dict``)."""
    return isinstance(value, dict)


#: The depth a parsed value may nest to when it is walked for masked fields (deeper is refused, never walked).
MAX_MASK_WALK_DEPTH = 200


@dataclass
class DataExplorerWriteEstimate:
    """What a write is counted by before it runs (the confirmation shows the count)."""

    #: The table or collection, without quotes.
    object: str
    #: A query that counts the rows or documents the write touches, in the source's own language.
    count_query: str


# ── Rate limit ───────────────────────────────────────────────────────

#: Source and caller pairs kept at most before the ones whose window has passed are dropped.
MAX_TRACKED_CALLERS = 10_000


class DataExplorerRateLimiter:
    """Sliding-window counter of executes per source and caller."""

    def __init__(self, now: Callable[[], float] = time.monotonic) -> None:
        self._now = now
        self._hits: dict[tuple[str, str], tuple[list[float], float]] = {}

    def try_acquire(self, options: Any, caller: Any) -> bool:
        """Records an execute; ``False`` when the caller is over the source's
        limit (not recorded then)."""
        limit = rate_limit_of(options)
        if limit is None:
            return True
        max_queries, window = limit
        who = (
            (getattr(caller, "user_id", None) or getattr(caller, "remote_address", None) or "anonymous")
            if caller is not None
            else "anonymous"
        )
        key = (str(getattr(options, "name", "")), str(who))
        now = self._now()
        since = now - window
        recent = [t for t in self._hits.get(key, ([], window))[0] if t > since]
        if len(recent) >= max_queries:
            self._hits[key] = (recent, window)
            return False
        recent.append(now)
        self._hits[key] = (recent, window)
        if len(self._hits) > MAX_TRACKED_CALLERS:
            self._sweep(now)
        return True

    def _sweep(self, now: float) -> None:
        """Drops the callers whose last query is out of the window (remote addresses seen once)."""
        for key in [k for k, (times, window) in self._hits.items() if not times or times[-1] <= now - window]:
            del self._hits[key]
