"""A failure of a request, with the HTTP status and the code of the API."""

from __future__ import annotations

from typing import Any, Optional


class AiError(Exception):
    def __init__(self, code: str, message: str, status: int, extra: Optional[dict[str, Any]] = None) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.status = status
        self.extra = extra
