"""Logs controller — query the log ring buffer, or the log store a plugin published (``logs.store``).

The store is looked up at each request (``store()``), so the order the plugins load in does not matter.  With one, both routes answer from it with the JSON of the
.NET and Node servers (``store`` its name, ``total`` null when it cannot count, ``limit`` at most 500, an unknown ``level`` is 400, a store that cannot be reached
is 502 ``{"error": ...}``); without one they answer from the buffer exactly as before."""

from __future__ import annotations

from datetime import timedelta
from typing import Any, Callable, Optional

from fastapi import APIRouter, Depends, Query
from fastapi.responses import JSONResponse

from qodalis_server_abstractions.logs import (
    QD_LOG_LEVELS,
    QD_LOG_MAX_LIMIT,
    QdLogHistogramOptions,
    QdLogQueryOptions,
    count_log_histogram,
)

from ..services.log_ring_buffer import HISTOGRAM_LEVELS, LogRingBuffer, histogram_level, iso_ms
from ..services.time_range import RangeError, parse_buckets, parse_time, resolve_range


def _levels(level: str | None) -> list[str]:
    """The histogram levels named in ``level`` (comma-separated);
    :class:`RangeError` for an unknown one."""
    levels: list[str] = []
    for name in (level or "").split(","):
        if not name.strip():
            continue
        normalized = histogram_level(name)
        if normalized is None:
            raise RangeError(f"Unknown level '{name.strip()}': use {', '.join(HISTOGRAM_LEVELS)}.")
        if normalized not in levels:
            levels.append(normalized)
    return levels


def _text(value: Optional[str]) -> Optional[str]:
    """A query text as given; ``None`` when absent or blank."""
    return value if value is not None and value.strip() else None


def _unavailable(store: Any, err: Exception) -> JSONResponse:
    return JSONResponse(status_code=502, content={"error": f"The log store ({store.name}) is unavailable: {str(err) or type(err).__name__}"})


def create_logs_router(
    log_buffer: LogRingBuffer,
    auth_dependency: Any,
    store: Optional[Callable[[], Any]] = None,
) -> APIRouter:
    """Create a router with ``GET /logs`` and ``GET /logs/histogram``.  ``store()`` returns the log store a plugin published, or ``None``."""
    router = APIRouter()
    find_store = store or (lambda: None)

    @router.get("/logs")
    async def get_logs(
        _user: dict[str, Any] = Depends(auth_dependency),
        level: str | None = Query(None),
        search: str | None = Query(None),
        service: str | None = Query(None),
        from_: str | None = Query(None, alias="from"),
        to: str | None = Query(None),
        limit: int = Query(100, le=1000),
        offset: int = Query(0, ge=0),
    ) -> Any:
        """Buffered entries filtered by level, search, service and the time
        range ``[from, to)`` (ISO 8601, no offset = UTC)."""
        log_store = find_store()
        if log_store is not None:
            return await _store_logs(log_store, level, search, service, from_, to, limit, offset)
        try:
            since = parse_time(from_, "from")
            until = parse_time(to, "to")
        except RangeError as exc:
            return JSONResponse(status_code=400, content={"error": str(exc)})
        items, total = log_buffer.query(
            level=level,
            search=search,
            service=service.strip() if service and service.strip() else None,
            since=since,
            until=until,
            limit=limit,
            offset=offset,
        )
        return {
            "entries": items,
            "total": total,
            "limit": limit,
            "offset": offset,
            "hasMore": offset + len(items) < total,
            # The Console filters on the server when it names its store.
            "store": "memory",
            "persistent": False,
            "services": [],
        }

    @router.get("/logs/histogram")
    async def get_logs_histogram(
        _user: dict[str, Any] = Depends(auth_dependency),
        from_: str | None = Query(None, alias="from"),
        to: str | None = Query(None),
        buckets: str | None = Query(None),
        level: str | None = Query(None),
        search: str | None = Query(None),
        service: str | None = Query(None),
    ) -> Any:
        """Log entries per level in equal time columns of ``[from, to)``
        (default: the last 24 hours), with the filters of ``GET /logs``."""
        log_store = find_store()
        if log_store is not None:
            return await _store_histogram(log_store, from_, to, buckets, level, search, service)
        try:
            since, until = resolve_range(from_, to)
            count = parse_buckets(buckets)
            levels = _levels(level)
        except RangeError as exc:
            return JSONResponse(status_code=400, content={"error": str(exc)})
        return log_buffer.histogram(
            since,
            until,
            count,
            levels=levels or None,
            search=search or None,
            service=service.strip() if service and service.strip() else None,
        )

    return router


async def _store_logs(
    store: Any, level: Optional[str], search: Optional[str], service: Optional[str], from_: Optional[str], to: Optional[str], limit: int, offset: int,
) -> Any:
    """``GET /logs`` answered from a store (the JSON of the .NET server)."""
    try:
        levels = _levels(level)
        since = parse_time(from_, "from")
        until = parse_time(to, "to")
    except RangeError as exc:
        return JSONResponse(status_code=400, content={"error": str(exc)})
    options = QdLogQueryOptions(
        levels=levels, search=_text(search), service=_text(service), since=since, until=until,
        limit=min(limit if limit > 0 else 100, QD_LOG_MAX_LIMIT), offset=max(offset, 0),
    )
    try:
        page = await store.query(options)
        services = await store.services()
    except Exception as exc:  # noqa: BLE001 - a store that cannot be reached is a 502
        return _unavailable(store, exc)
    return {
        "entries": [entry.to_dict() for entry in page.entries],
        "total": page.total,
        "limit": options.limit,
        "offset": options.offset,
        "hasMore": page.has_more,
        "store": store.name,
        "persistent": store.persistent,
        "services": list(services),
    }


async def _store_histogram(
    store: Any, from_: Optional[str], to: Optional[str], buckets: Optional[str], level: Optional[str], search: Optional[str], service: Optional[str],
) -> Any:
    """``GET /logs/histogram`` answered from a store: its own counting when it has one, else by paging through ``query``."""
    try:
        levels = _levels(level)
        since, until = resolve_range(from_, to)
        count = parse_buckets(buckets)
    except RangeError as exc:
        return JSONResponse(status_code=400, content={"error": str(exc)})
    options = QdLogHistogramOptions(levels=levels, search=_text(search), service=_text(service), since=since, until=until, buckets=count)
    try:
        own = getattr(store, "histogram", None)
        counts = await (own(options) if callable(own) else count_log_histogram(store, options))
    except Exception as exc:  # noqa: BLE001 - a store that cannot be reached is a 502
        return _unavailable(store, exc)
    bucket_ms = (until.timestamp() * 1000 - since.timestamp() * 1000) / count
    totals = {name: 0 for name in QD_LOG_LEVELS}
    for column in counts.buckets:
        for name in QD_LOG_LEVELS:
            totals[name] += column[name]
    return {
        "from": iso_ms(since),
        "to": iso_ms(until),
        "bucketMs": int(bucket_ms) if float(bucket_ms).is_integer() else bucket_ms,
        "buckets": [
            {"start": iso_ms(since + timedelta(milliseconds=round(i * bucket_ms))), **{name: column[name] for name in QD_LOG_LEVELS}}
            for i, column in enumerate(counts.buckets)
        ],
        "totals": totals,
        "store": store.name,
    }
