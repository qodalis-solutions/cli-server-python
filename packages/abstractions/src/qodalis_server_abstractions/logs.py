"""The log store: where the Console's Logs page (``GET /api/v1/qd/logs``) and ``admin logs`` read their history from.

The admin plugin keeps the latest entries of this process in memory; a plugin (``logs-seq``) that publishes a store as the plugin service
:data:`LOGS_STORE_SERVICE` replaces it with a persistent one.  The same contract as the Node server's ``QdLogStore`` and the .NET server's ``ILogStore``.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Optional, Protocol, runtime_checkable

from .secrets import redact_secret_values

#: The plugin service a log store is published under.
LOGS_STORE_SERVICE = "logs.store"

#: The levels of a log entry, lowest first.
QD_LOG_LEVELS = ("DEBUG", "INFO", "WARN", "ERROR")

#: The most entries a page of a store holds.
QD_LOG_MAX_LIMIT = 500

_LEVEL_NAMES = {
    "DEBUG": "DEBUG", "TRACE": "DEBUG", "VERBOSE": "DEBUG",
    "INFO": "INFO", "INFORMATION": "INFO",
    "WARN": "WARN", "WARNING": "WARN",
    "ERROR": "ERROR", "CRITICAL": "ERROR", "FATAL": "ERROR",
}


def normalize_log_level(level: Optional[str]) -> Optional[str]:
    """The level for a name such as ``Information``, ``warn`` or ``Fatal``; ``None`` when unknown."""
    return _LEVEL_NAMES.get((level or "").strip().upper())


def log_time(value: datetime) -> str:
    """``2026-11-05T21:00:00.000Z``: a time in ISO 8601 UTC with milliseconds (an entry's ``timestamp``)."""
    utc = (value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value).astimezone(timezone.utc)
    return utc.strftime("%Y-%m-%dT%H:%M:%S.") + f"{utc.microsecond // 1000:03d}Z"


@dataclass
class QdLogRecord:
    """One entry of a log store, as the Console shows it."""

    #: When it was written (ISO 8601, UTC, milliseconds).
    timestamp: str
    #: ``DEBUG``, ``INFO``, ``WARN`` or ``ERROR``.
    level: str
    message: str
    #: Where it came from: a logger's name.
    source: str = ""
    #: The service that wrote it (``ratebell-api``); ``None`` when the store holds only this process's entries.
    service: Optional[str] = None
    #: The exception (stack) when one was logged.
    exception: Optional[str] = None
    #: The name of the copy that wrote it, for a line forwarded from another copy of the server; ``None`` for this copy's own.
    copy: Optional[str] = None
    #: That copy's instance id.
    instance_id: Optional[str] = None

    def to_dict(self) -> dict[str, Any]:
        """The JSON of an entry as the .NET server answers it: ``service`` and ``exception`` are ``null`` when absent, ``copy`` and ``instanceId`` only when set."""
        out: dict[str, Any] = {
            "timestamp": self.timestamp, "level": self.level, "message": self.message, "source": self.source,
            "service": self.service, "exception": self.exception,
        }
        if self.copy is not None:
            out["copy"] = self.copy
        if self.instance_id is not None:
            out["instanceId"] = self.instance_id
        return out


@dataclass
class QdLogFilter:
    """The filters of a query; unset ones match everything."""

    #: The levels to return (``DEBUG``, ``INFO``, ``WARN``, ``ERROR``); empty for all.
    levels: list[str] = field(default_factory=list)
    #: Text the message or the source contains, ignoring case.
    search: Optional[str] = None
    #: The service that wrote the entries, exactly.
    service: Optional[str] = None


@dataclass
class QdLogQueryOptions(QdLogFilter):
    """What :meth:`QdLogStore.query` takes."""

    #: Entries written at or after this time.
    since: Optional[datetime] = None
    #: Entries written before this time.
    until: Optional[datetime] = None
    #: How many entries to return, 1 to :data:`QD_LOG_MAX_LIMIT`.
    limit: int = 100
    #: How many of the newest matching entries to skip.
    offset: int = 0


@dataclass
class QdLogPage:
    """A page of entries, newest first."""

    entries: list[QdLogRecord] = field(default_factory=list)
    #: How many entries match, or ``None`` when the store cannot count them (see ``has_more``).
    total: Optional[int] = None
    #: Whether older matching entries follow this page.
    has_more: bool = False


@dataclass
class QdLogHistogramOptions(QdLogFilter):
    """What :meth:`QdLogStore.histogram` counts: the filters over ``buckets`` equal columns of ``[since, until)``."""

    since: datetime = field(default_factory=lambda: datetime.fromtimestamp(0, timezone.utc))
    until: datetime = field(default_factory=lambda: datetime.fromtimestamp(0, timezone.utc))
    #: The number of columns (1..200).
    buckets: int = 24


@dataclass
class QdLogHistogram:
    """The counts of each column of a histogram, oldest first: ``{"DEBUG": n, "INFO": n, "WARN": n, "ERROR": n}`` each."""

    buckets: list[dict[str, int]] = field(default_factory=list)


@runtime_checkable
class QdLogStore(Protocol):
    """A source of the log history.  ``histogram(options)`` (async, returns a :class:`QdLogHistogram`) is optional: without it the admin plugin counts
    by paging through ``query`` (:func:`count_log_histogram`)."""

    #: A short name for the Console: ``memory``, ``seq``.
    name: str
    #: Whether entries outlive the process.
    persistent: bool

    async def query(self, options: QdLogQueryOptions) -> QdLogPage:
        """Entries newest first, filtered by ``options``.  Raises when the store cannot be reached."""
        ...

    async def services(self) -> list[str]:
        """The services whose entries the store holds; empty when it holds only this process's."""
        ...


def empty_log_counts() -> dict[str, int]:
    """An empty set of counts."""
    return {"DEBUG": 0, "INFO": 0, "WARN": 0, "ERROR": 0}


def log_bucket_ms(since: datetime, until: datetime, buckets: int) -> float:
    """The width in milliseconds of a column of ``[since, until)`` cut into ``buckets``."""
    return (until.timestamp() * 1000 - since.timestamp() * 1000) / buckets


def log_bucket_index(time_ms: float, since: datetime, until: datetime, buckets: int) -> int:
    """The column of ``time_ms`` (epoch milliseconds) in ``[since, until)`` cut into ``buckets``, or -1 outside the range."""
    start = since.timestamp() * 1000
    if not (start <= time_ms < until.timestamp() * 1000):
        return -1
    return min(buckets - 1, int((time_ms - start) // log_bucket_ms(since, until, buckets)))


def add_log_count(counts: dict[str, int], level: Optional[str], count: int = 1) -> None:
    """Adds ``count`` entries of ``level`` (a level not known counts as ``INFO``) to the counts."""
    counts[normalize_log_level(level) or "INFO"] += count


def parse_log_time(value: str) -> datetime:
    """An ISO 8601 time (``Z`` or an offset, any number of fraction digits; none = UTC) as aware UTC; ``ValueError`` when it is not one."""
    match = re.fullmatch(r"(\d{4}-\d\d-\d\d[T ]\d\d:\d\d:\d\d)(?:[.,](\d+))?\s*(Z|z|[+-]\d\d:?\d\d)?", value.strip())
    if match is None:
        raise ValueError(f"not an ISO 8601 time: {value!r}")
    base, fraction, zone = match.groups()
    text = base.replace(" ", "T") + "." + ((fraction or "0") + "000000")[:6]
    if zone and zone not in ("Z", "z"):
        text += zone if ":" in zone else zone[:3] + ":" + zone[3:]
    else:
        text += "+00:00"
    return datetime.fromisoformat(text).astimezone(timezone.utc)


async def count_log_histogram(store: Any, options: QdLogHistogramOptions) -> QdLogHistogram:
    """Counts the entries matching ``options`` by paging through ``store.query`` (what a store without ``histogram`` gets): pages of the most entries,
    newest first, until a page is empty or has no more."""
    buckets = [empty_log_counts() for _ in range(options.buckets)]
    offset = 0
    while True:
        page = await store.query(QdLogQueryOptions(
            levels=list(options.levels), search=options.search, service=options.service, since=options.since, until=options.until,
            limit=QD_LOG_MAX_LIMIT, offset=offset,
        ))
        for entry in page.entries:
            try:
                stamp = parse_log_time(entry.timestamp).timestamp() * 1000
            except ValueError:
                continue
            index = log_bucket_index(stamp, options.since, options.until, options.buckets)
            if index >= 0:
                add_log_count(buckets[index], entry.level)
        offset += len(page.entries)
        if not page.entries or not page.has_more or (page.total is not None and offset >= page.total):
            break
    return QdLogHistogram(buckets=buckets)


_REDACTIONS = [
    # Also the URL-encoded ``Bearer%20<token>`` form (``_header_Authorization`` query).
    (re.compile(r"(?i)(bearer(?:\s+|%20))[A-Za-z0-9._~+/=%-]+"), r"\1[redacted]"),
    (re.compile(r"(?i)\b(token|ticket|password|secret|cmd)=([^&\s]+)"), r"\1=[redacted]"),
    (re.compile(r'(?i)"(token|ticket|password|currentPassword|newPassword)"\s*:\s*"[^"]*"'), r'"\1": "[redacted]"'),
]


def redact_log_message(message: str) -> str:
    """Masks bearer tokens, tickets, passwords and the values of the stored secrets in a log message: what the admin plugin's log buffer does to every entry
    before it is kept or broadcast, and what the plugins that ship logs elsewhere do before an entry leaves the process."""
    for pattern, repl in _REDACTIONS:
        message = pattern.sub(repl, message)
    # The values of the secrets in the vault (``secrets``), wherever they are in the text
    return redact_secret_values(message)


__all__ = [
    "LOGS_STORE_SERVICE", "QD_LOG_LEVELS", "QD_LOG_MAX_LIMIT", "QdLogFilter", "QdLogHistogram", "QdLogHistogramOptions", "QdLogPage", "QdLogQueryOptions", "QdLogRecord",
    "QdLogStore", "add_log_count", "count_log_histogram", "empty_log_counts", "log_bucket_index", "log_bucket_ms", "log_time", "normalize_log_level", "parse_log_time",
    "redact_log_message",
]
