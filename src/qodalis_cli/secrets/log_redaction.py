"""Log lines without the values of the secrets in the vault: every log record of the process (the server's and the plugins') is redacted when it is
formatted, its message and the text of its exception (``redact_secret_values``: values of 8 or more characters become ``••••``)."""

from __future__ import annotations

import logging
from typing import Any, Optional

from qodalis_cli_server_abstractions import has_secret_redactions, redact_secret_values


class _RedactingRecord(logging.LogRecord):
    def getMessage(self) -> str:  # noqa: N802 - the name of the standard library's method
        message = super().getMessage()
        return redact_secret_values(message) if has_secret_redactions() else message

    @property
    def exc_text(self) -> Optional[str]:  # type: ignore[override]
        text = self.__dict__.get("exc_text")
        return redact_secret_values(text) if text and has_secret_redactions() else text

    @exc_text.setter
    def exc_text(self, value: Optional[str]) -> None:
        self.__dict__["exc_text"] = value


_INSTALLED = "_qcli_redacting"


def install_log_redaction() -> None:
    """Wraps the log record factory once (calling it again does nothing)."""
    current = logging.getLogRecordFactory()
    if getattr(current, _INSTALLED, False):
        return

    def factory(*args: Any, **kwargs: Any) -> logging.LogRecord:
        record = current(*args, **kwargs)
        if type(record) is logging.LogRecord:
            record.__class__ = _RedactingRecord
        return record

    setattr(factory, _INSTALLED, True)
    logging.setLogRecordFactory(factory)
