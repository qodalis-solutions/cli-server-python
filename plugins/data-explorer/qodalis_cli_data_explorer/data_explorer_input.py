"""The input rules of the data explorer operations, shared by the REST routes, the ``data_*`` MCP tools and the ``data``
server command: the refusal of a bad request, the limits, and the readers of each argument (a JSON number or the digits
of a query string; a text argument is a bounded string).  One copy, so every caller refuses the same way."""

from __future__ import annotations

import math
import re
from typing import Any, Optional

from qodalis_cli_server_abstractions import DATA_EXPLORER_PARAMETER_TYPES, is_parameter_type

from ._http import BadRequest, is_record

#: The status a refusal of the caller or of the request's target has; every other refusal has none of its own.
#: ``/execute`` answers its own refusals with HTTP 200 (see its handler), ``query_too_long`` included.
REFUSAL_STATUS: dict[str, int] = {
    "forbidden": 403,
    "unknown_source": 404,
    "unknown_object": 404,
    "duplicate_request": 409,
    "rate_limited": 429,
    "query_too_long": 413,
}

#: Longest ``requestId`` a client may send.
MAX_REQUEST_ID_LENGTH = 128
#: Longest paging ``cursor`` (an opaque string the provider made).
MAX_CURSOR_LENGTH = 512
#: Most objects a page of ``GET /objects`` holds, and rows a page of browse holds.
MAX_OBJECTS_PAGE_SIZE = 100
MAX_BROWSE_PAGE_SIZE = 200
#: Most objects one ``GET /relations`` answer holds.
MAX_RELATIONS_LIMIT = 500
MAX_NAME_LENGTH = 1024

__all__ = [
    "BadRequest",
    "MAX_BROWSE_PAGE_SIZE",
    "MAX_CURSOR_LENGTH",
    "MAX_NAME_LENGTH",
    "MAX_OBJECTS_PAGE_SIZE",
    "MAX_RELATIONS_LIMIT",
    "MAX_REQUEST_ID_LENGTH",
    "REFUSAL_STATUS",
    "is_finite",
    "optional_integer",
    "optional_parameter_types",
    "optional_parameters",
    "optional_request_id",
    "optional_string",
    "require_string",
]


def require_string(value: Any, name: str, maximum: int = MAX_NAME_LENGTH) -> str:
    """A required, non-empty string field."""
    if not isinstance(value, str) or value == "":
        raise BadRequest(f'"{name}" is required and must be a non-empty string.')
    if len(value) > maximum:
        raise BadRequest(f'"{name}" is too long.')
    return value


def optional_string(value: Any, name: str, maximum: int = MAX_NAME_LENGTH) -> Optional[str]:
    """An optional string field (absent or empty counts as absent)."""
    if value is None or value == "":
        return None
    if not isinstance(value, str):
        raise BadRequest(f'"{name}" must be a string.')
    if len(value) > maximum:
        raise BadRequest(f'"{name}" is too long.')
    return value


def is_finite(number: float | int) -> bool:
    """Whether a JSON number is a finite value (``1e400`` reads as infinity in Python as in JavaScript)."""
    return not isinstance(number, float) or math.isfinite(number)


def optional_integer(value: Any, name: str, low: int, high: int) -> Optional[int]:
    """An optional whole number from ``low`` to ``high``, from a JSON number or the digits of a query string."""
    if value is None or value == "":
        return None
    number: float | int | None
    if isinstance(value, bool):
        number = None
    elif isinstance(value, (int, float)):
        number = value
    elif isinstance(value, str) and re.fullmatch(r"[0-9]{1,15}", value):
        # More digits than that are out of every range anyway (and a digit string of thousands of digits is refused by Python's int)
        number = int(value)
    else:
        number = None
    if number is None or not is_finite(number) or number != int(number) or number < low or number > high:
        raise BadRequest(f'"{name}" must be a whole number from {low} to {high}.')
    return int(number)


def optional_parameter_types(value: Any) -> Optional[dict[str, str]]:
    """The ``parameterTypes`` of a request: an object of parameter names and type names, or 400."""
    if value is None:
        return None
    if not is_record(value):
        raise BadRequest('"parameterTypes" must be an object.')
    for name, kind in value.items():
        if not is_parameter_type(kind):
            raise BadRequest(f'"parameterTypes.{name}" must be one of {", ".join(DATA_EXPLORER_PARAMETER_TYPES)}.')
    return value  # type: ignore[no-any-return]


def optional_request_id(value: Any) -> Optional[str]:
    return optional_string(value, "requestId", MAX_REQUEST_ID_LENGTH)


def optional_parameters(value: Any) -> Optional[dict[str, Any]]:
    if value is None:
        return None
    if not is_record(value):
        raise BadRequest('"parameters" must be an object.')
    return value  # type: ignore[no-any-return]
