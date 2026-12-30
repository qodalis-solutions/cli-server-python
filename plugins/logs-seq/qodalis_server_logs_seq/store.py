"""The Console's log history from Seq (``/api/events``): every service that writes there, across restarts.  Seq does not count matches, so a page reports ``has_more``
instead of a total, and paging stops :data:`SEQ_MAX_DEPTH` entries back (narrow the filters or the time range to look further).  A request that fails raises
:class:`SeqLogsError` with the reason (Seq's own ``Error`` text when it sent one)."""

from __future__ import annotations

import json
import math
import re
import time
from datetime import datetime, timezone
from typing import Any, Optional
from urllib.parse import quote

import httpx

from qodalis_server_abstractions.logs import (
    QD_LOG_LEVELS,
    QD_LOG_MAX_LIMIT,
    QdLogFilter,
    QdLogHistogram,
    QdLogHistogramOptions,
    QdLogPage,
    QdLogQueryOptions,
    QdLogRecord,
    add_log_count,
    empty_log_counts,
    log_time,
    normalize_log_level,
    parse_log_time,
)

from .shipper import IN_SEQ_REQUEST, describe

#: How far back offset paging reaches.
SEQ_MAX_DEPTH = 10_000

SERVICES_CACHE_SECONDS = 60.0


class SeqLogsError(Exception):
    """Seq could not be reached or answered an error; the message says why."""


def seq_time(value: datetime) -> str:
    """A time as Seq writes it: ISO 8601 UTC with seven fraction digits (100 ns ticks)."""
    utc = (value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value).astimezone(timezone.utc)
    return utc.strftime("%Y-%m-%dT%H:%M:%S.") + f"{utc.microsecond // 1000:03d}0000Z"


def seq_literal(value: str) -> str:
    """A Seq string literal: single quotes, doubled inside."""
    return "'" + value.replace("'", "''") + "'"


_SEQ_LEVELS = {
    "DEBUG": ["Verbose", "Debug", "Trace", "verbose", "debug", "trace"],
    "INFO": ["Information", "Info", "information", "info"],
    "WARN": ["Warning", "Warn", "warning", "warn"],
    "ERROR": ["Error", "Fatal", "Critical", "error", "fatal", "critical"],
}


def seq_filter(options: QdLogFilter) -> Optional[str]:
    """The Seq filter expression for the filters; ``None`` when nothing is filtered."""
    clauses: list[str] = []
    levels = list(dict.fromkeys(name for name in (normalize_log_level(level) for level in options.levels) if name))
    if 0 < len(levels) < len(QD_LOG_LEVELS):
        clauses.append("@Level in [" + ", ".join(seq_literal(name) for level in levels for name in _SEQ_LEVELS[level]) + "]")
    if options.search:
        text = seq_literal(options.search)
        clauses.append(f"(Contains(@Message, {text}) ci or Contains(SourceContext, {text}) ci)")
    if options.service:
        clauses.append(f"Service = {seq_literal(options.service)}")
    return " and ".join(clauses) if clauses else None


def seq_histogram_query(options: QdLogHistogramOptions) -> str:
    """The Seq query counting the filters per level and column of ``[since, until)`` cut into ``buckets``."""
    since = seq_time(options.since)
    # @Timestamp and DateTime() are in 100-nanosecond ticks
    width = re.sub(r"\.?0+$", "", f"{(options.until.timestamp() * 1000 - options.since.timestamp() * 1000) / options.buckets * 10_000:.3f}")
    filter_ = seq_filter(options)
    where = f" where {filter_}" if filter_ else ""
    # Seq has no floor(): the column is (elapsed - elapsed % width) / width, elapsed >= 0 inside the range
    elapsed = f"(@Timestamp - DateTime('{since}'))"
    return f"select count(*) as count from stream{where} group by @Level, ({elapsed} - {elapsed} % {width}) / {width} limit 10000"


def _property(event: dict[str, Any], name: str) -> Optional[str]:
    for prop in event.get("Properties") or []:
        if isinstance(prop, dict) and prop.get("Name") == name and "Value" in prop:
            value = prop["Value"]
            if isinstance(value, str):
                return value
            return "" if value is None else json.dumps(value, ensure_ascii=False, separators=(",", ":"))
    return None


def _record(event: dict[str, Any]) -> QdLogRecord:
    """An event of Seq as the Console's entry."""
    exception = event.get("Exception")
    message = event.get("RenderedMessage")
    return QdLogRecord(
        timestamp=log_time(parse_log_time(str(event.get("Timestamp")))),
        level=normalize_log_level(event.get("Level") if isinstance(event.get("Level"), str) else None) or "INFO",
        message=message if isinstance(message, str) else "",
        source=_property(event, "SourceContext") or "",
        service=_property(event, "Service"),
        exception=exception if isinstance(exception, str) else None,
    )


class SeqLogStore:
    """The log store ``seq``; ``options`` is what :func:`resolve_options` gave (``server_url``, ``api_key``, ``request_timeout_seconds``, ``transport``)."""

    name = "seq"
    persistent = True

    def __init__(self, options: Any, service_name: str) -> None:
        self._options = options
        self._service_name = service_name
        self._services: Optional[tuple[float, list[str]]] = None

    async def query(self, options: QdLogQueryOptions) -> QdLogPage:
        limit = min(max(options.limit, 1), QD_LOG_MAX_LIMIT)
        offset = max(options.offset, 0)
        if offset >= SEQ_MAX_DEPTH:
            return QdLogPage(entries=[], total=None, has_more=False)
        count = min(offset + limit + 1, SEQ_MAX_DEPTH + 1)
        query = [f"count={count}", "render=true"]
        filter_ = seq_filter(options)
        if filter_:
            query.append(f"filter={_encode(filter_)}")
        if options.since is not None:
            query.append(f"fromDateUtc={_encode(seq_time(options.since))}")
        if options.until is not None:
            query.append(f"toDateUtc={_encode(seq_time(options.until))}")
        events = await self._get(f"api/events?{'&'.join(query)}")
        if not isinstance(events, list):
            raise SeqLogsError("Seq answered an unexpected body")
        return QdLogPage(
            entries=[_record(e) for e in events[offset:offset + limit]],
            total=None,
            has_more=len(events) > offset + limit and offset + limit < SEQ_MAX_DEPTH,
        )

    async def services(self) -> list[str]:
        if self._services is not None and time.monotonic() - self._services[0] < SERVICES_CACHE_SECONDS:
            return self._services[1]
        try:
            body = await self._get(f"api/data?q={_encode('select distinct(Service) as service from stream')}")
            found = [row[0] for row in body["Rows"] if isinstance(row, list) and row and isinstance(row[0], str)]
            services = sorted({*found, self._service_name}, key=lambda name: name.upper())
        except Exception:  # noqa: BLE001 - the list only fills the Console's service filter: without Seq's answer, offer this service
            return [self._service_name]
        self._services = (time.monotonic(), services)
        return services

    async def histogram(self, options: QdLogHistogramOptions) -> QdLogHistogram:
        """Asks Seq to count (``/api/data``: ``select count(*) ... group by @Level, <column of @Timestamp>`` over the range), so the counts come back without reading
        the events."""
        buckets = [empty_log_counts() for _ in range(options.buckets)]
        query = "&".join([
            f"q={_encode(seq_histogram_query(options))}",
            f"rangeStartUtc={_encode(seq_time(options.since))}",
            f"rangeEndUtc={_encode(seq_time(options.until))}",
        ])
        root = await self._get(f"api/data?{query}")
        if not isinstance(root, dict):
            raise SeqLogsError("Seq answered an unexpected body")
        if isinstance(root.get("Error"), str):
            raise SeqLogsError(f"Seq could not count the logs: {root['Error']}")
        rows = root.get("Rows")
        if not isinstance(rows, list):
            return QdLogHistogram(buckets=buckets)
        columns = root.get("Columns")
        count_column = next((i for i, c in enumerate(columns) if isinstance(c, str) and c.lower() == "count"), -1) if isinstance(columns, list) else -1
        for row in rows:
            if not isinstance(row, list) or not row:
                continue
            count_index = count_column if 0 <= count_column < len(row) else len(row) - 1
            count = row[count_index]
            if not _is_number(count) or not float(count).is_integer():
                continue
            level: Optional[str] = None
            bucket: Optional[float] = None
            for i, cell in enumerate(row):
                if i == count_index:
                    continue
                if isinstance(cell, str):
                    level = cell
                elif _is_number(cell):
                    bucket = cell
            # An integer in exact arithmetic; rounding absorbs floating-point error
            if bucket is not None:
                index = math.floor(bucket + 0.5)
                if 0 <= index < len(buckets):
                    add_log_count(buckets[index], level, int(count))
        return QdLogHistogram(buckets=buckets)

    async def _get(self, path: str) -> Any:
        """GETs a path of Seq and returns its JSON; Seq's error answers and network failures raise :class:`SeqLogsError` with a readable reason."""
        headers: dict[str, str] = {}
        if self._options.api_key:
            headers["X-Seq-ApiKey"] = self._options.api_key
        token = IN_SEQ_REQUEST.set(True)
        try:
            async with httpx.AsyncClient(transport=self._options.transport, timeout=self._options.request_timeout_seconds) as client:
                response = await client.get(f"{self._options.server_url}/{path}", headers=headers)
        except httpx.HTTPError as err:
            raise SeqLogsError(describe(err)) from err
        finally:
            IN_SEQ_REQUEST.reset(token)
        text = response.text
        if not response.is_success:
            detail = ""
            try:
                error = json.loads(text).get("Error")
                if isinstance(error, str):
                    detail = f": {error}"
            except (ValueError, AttributeError):
                pass  # not Seq's JSON error: the status says enough
            raise SeqLogsError(f"Seq answered {response.status_code} {response.reason_phrase}{detail}".replace("  ", " "))
        try:
            return json.loads(text)
        except ValueError as err:
            raise SeqLogsError(f"Seq answered an unexpected body: {err}") from err


def _is_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _encode(text: str) -> str:
    """``encodeURIComponent``: everything but letters, digits and ``- _ . ! ~ * ' ( )`` is percent-encoded."""
    return quote(text, safe="-_.!~*'()")
