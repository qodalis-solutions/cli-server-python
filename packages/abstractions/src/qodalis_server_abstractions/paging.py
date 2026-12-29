"""Shared paging rules of the list endpoints (spec 2026-12-15 "Pagination on every list").

A paged endpoint takes ``page`` (>= 1) and ``size`` (1..100, default 20) and answers ``{ items, total }``; anything else is a 400
``{ error, field }``.  An endpoint that existed before keeps its current answer when ``page`` is absent (:func:`parse_page`
returns ``None``); a new endpoint always pages (:func:`parse_page_required`)."""

from __future__ import annotations

from typing import Any, Callable, Mapping, Optional, Sequence, TypeVar

T = TypeVar("T")

DEFAULT_SIZE = 20
MAX_SIZE = 100
#: The highest ``page`` (a larger one would overflow a database offset): 400 above it.
MAX_PAGE = 1_000_000


class PagingError(Exception):
    """An invalid ``page`` or ``size``: answer 400 ``{ error, field }`` (see :func:`paging_error_response`)."""

    status = 400

    def __init__(self, message: str, field: str) -> None:
        super().__init__(message)
        self.message = message
        self.field = field

    def body(self) -> dict[str, str]:
        return {"error": self.message, "field": self.field}


def _whole(value: Any, name: str, low: int, high: Optional[int], default: int) -> int:
    if value is None or value == "":
        return default
    try:
        number = int(value)
    except (TypeError, ValueError, OverflowError):
        raise PagingError(f"{name} must be a whole number", name) from None
    if isinstance(value, bool) or number < low or (high is not None and number > high):
        raise PagingError(f"{name} must be a whole number from {low}" + (f" to {high}" if high else ""), name)
    return number


def parse_page(query: Mapping[str, Any]) -> Optional[tuple[int, int]]:
    """``(page, size)`` when the request has ``page``; ``None`` when it has not (the endpoint's earlier answer).  Raises
    :class:`PagingError` for a ``page`` below 1 or a ``size`` outside 1..100 (``size`` alone is validated too)."""
    size = _whole(query.get("size"), "size", 1, MAX_SIZE, DEFAULT_SIZE)
    if query.get("page") in (None, ""):  # an empty ``page=`` counts as absent
        return None
    return _whole(query.get("page"), "page", 1, MAX_PAGE, 1), size


def parse_page_required(query: Mapping[str, Any]) -> tuple[int, int]:
    """``(page, size)`` for an endpoint that always pages (page defaults to 1)."""
    return _whole(query.get("page"), "page", 1, MAX_PAGE, 1), _whole(query.get("size"), "size", 1, MAX_SIZE, DEFAULT_SIZE)


def slice_page(rows: Sequence[T], page: int, size: int) -> dict[str, Any]:
    """``{ items, total }`` of an already filtered and ordered list."""
    start = (page - 1) * size
    return {"items": list(rows[start:start + size]), "total": len(rows)}


def matches(q: Optional[str], *texts: Optional[str]) -> bool:
    """Case-insensitive ``q`` over any of the texts (an empty ``q`` matches everything)."""
    needle = (q or "").strip().lower()
    return not needle or any(needle in (t or "").lower() for t in texts)


def paging_error_response(exc: PagingError) -> Any:
    """A FastAPI 400 response for a :class:`PagingError`."""
    from fastapi.responses import JSONResponse

    return JSONResponse(exc.body(), status_code=400)


def install_paging_error_handler(app: Any) -> None:
    """Makes any :class:`PagingError` raised in a route answer 400 ``{ error, field }`` (on a FastAPI app)."""
    app.add_exception_handler(PagingError, lambda request, exc: paging_error_response(exc))
