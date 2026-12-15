"""The list endpoints' paging rules (``page`` >= 1, ``size`` 1..100 default 20, else 400; ``{ items, total }``).

Taken from ``qodalis_cli_server_abstractions.paging`` when the installed abstractions package has it; otherwise the same rules
below (a plugin must work with an older abstractions package).  In that case an invalid ``page`` or ``size`` is an
``HTTPException`` 400 with ``{ "error", "field" }`` as its detail."""

from __future__ import annotations

try:
    from qodalis_cli_server_abstractions.paging import (  # noqa: F401
        DEFAULT_SIZE, MAX_PAGE, MAX_SIZE, PagingError, install_paging_error_handler, matches, paging_error_response, parse_page,
        parse_page_required, slice_page,
    )
except ImportError:  # an older abstractions package
    from typing import Any, Mapping, Optional, Sequence, TypeVar

    from fastapi import HTTPException

    T = TypeVar("T")

    DEFAULT_SIZE = 20
    MAX_SIZE = 100
    #: The highest ``page`` (a larger one would overflow a database offset): 400 above it.
    MAX_PAGE = 1_000_000

    class PagingError(HTTPException):
        """An invalid ``page`` or ``size``: a 400 (here an ``HTTPException``, since an older server has no handler for it)."""

        def __init__(self, message: str, field: str) -> None:
            super().__init__(status_code=400, detail={"error": message, "field": field})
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

