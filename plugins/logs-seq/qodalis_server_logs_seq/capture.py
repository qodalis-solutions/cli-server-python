"""Captures the process's ``logging`` records: a handler on the root logger, with the admin plugin's log buffer's rules (the level names ``DEBUG``, ``INFO``, ``WARN``,
``ERROR``; the source is the logger's name; a record flagged ``qd_sensitive`` is skipped).  It works without the admin plugin, and an entry another copy of the server
forwards to the admin buffer (``logs.remote``) never passes through ``logging``, so it is not shipped: each copy ships its own."""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Callable, Optional

from qodalis_server_abstractions.logs import normalize_log_level

from .shipper import IN_SEQ_REQUEST


@dataclass
class CapturedLog:
    """One ``logging`` record."""

    timestamp: datetime
    #: ``DEBUG``, ``INFO``, ``WARN`` or ``ERROR``.
    level: str
    message: str
    #: The logger's name.
    source: str
    #: The traceback of the record's ``exc_info``.
    exception: Optional[str] = None


class _CaptureHandler(logging.Handler):
    def __init__(self, on_log: Callable[[CapturedLog], None]) -> None:
        super().__init__()
        self._on_log = on_log
        self._formatter = logging.Formatter()

    def emit(self, record: logging.LogRecord) -> None:
        try:
            # What this plugin's own requests to Seq make ``httpx`` write is not shipped (it would feed itself)
            if getattr(record, "qd_sensitive", False) or IN_SEQ_REQUEST.get():
                return
            exception = None
            if record.exc_info and record.exc_info[0] is not None:
                exception = self._formatter.formatException(record.exc_info)
            elif record.exc_text:
                exception = record.exc_text
            self._on_log(CapturedLog(
                timestamp=datetime.fromtimestamp(record.created, timezone.utc),
                level=normalize_log_level(record.levelname) or "INFO",
                message=record.getMessage(),
                source=record.name,
                exception=exception,
            ))
        except Exception:  # noqa: BLE001 - a log line that cannot be captured must not break the caller (and must not be logged: it would come back here)
            pass


def capture_logging(on_log: Callable[[CapturedLog], None], logger_name: str = "") -> Callable[[], None]:
    """Hands every record of the logger (default the root: all of them) to ``on_log``; returns what takes the handler off again."""
    handler = _CaptureHandler(on_log)
    logging.getLogger(logger_name).addHandler(handler)

    def release() -> None:
        logging.getLogger(logger_name).removeHandler(handler)

    return release
