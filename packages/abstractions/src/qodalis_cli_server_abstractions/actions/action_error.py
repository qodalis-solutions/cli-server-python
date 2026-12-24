from __future__ import annotations

from typing import Any


class CliActionError(Exception):
    """An action failed: ``code`` is stable (``http_blocked``, ``http_status``, ``http_error``), ``output`` is what the action
    had so far."""

    def __init__(self, code: str, message: str, output: Any = None) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.output = output
