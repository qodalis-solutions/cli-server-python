"""Starts shipping this process's ``logging`` output to Seq (:func:`start_seq_logs`) and the CLEF event of one entry (:func:`to_clef`)."""

from __future__ import annotations

import json
import threading
from dataclasses import dataclass
from typing import Optional

from qodalis_server_abstractions.logs import QD_LOG_LEVELS, log_time, redact_log_message

from .capture import CapturedLog, capture_logging
from .options import ResolvedSeqLogsOptions, SeqLogsOptions, resolve_options
from .shipper import SeqLogShipper
from .store import SeqLogStore

#: Seq's names for the levels.
SEQ_LEVEL = {"DEBUG": "Debug", "INFO": "Information", "WARN": "Warning", "ERROR": "Error"}


def to_clef(log: CapturedLog, service_name: str) -> str:
    """The CLEF event for one entry: ``@t``, ``@m``, ``@l``, ``@x`` (the traceback), ``SourceContext`` and ``Service``; the message and traceback are redacted as the admin
    buffer redacts a message."""
    event: dict[str, object] = {"@t": log_time(log.timestamp), "@m": redact_log_message(log.message), "@l": SEQ_LEVEL[log.level]}
    if log.exception:
        event["@x"] = redact_log_message(log.exception)
    event["SourceContext"] = log.source
    event["Service"] = service_name
    return json.dumps(event, ensure_ascii=False, separators=(",", ":"))


@dataclass
class SeqLogsHandle:
    """What :func:`start_seq_logs` started."""

    #: The options with their defaults.
    options: ResolvedSeqLogsOptions
    shipper: SeqLogShipper
    #: The Console's log history from Seq; ``None`` when ``read_history`` is off.
    store: Optional[SeqLogStore]
    _release: object
    _lock: threading.Lock

    def stop(self) -> None:
        """Takes the logging handler off and sends what is queued (at most 5 seconds).  Calling it again does nothing."""
        with self._lock:
            release, self._release = self._release, None
        if callable(release):
            release()
        self.shipper.stop()


def start_seq_logs(options: SeqLogsOptions, *, logger_name: str = "") -> SeqLogsHandle:
    """Starts shipping this process's ``logging`` records to Seq: a handler on the root logger (``logger_name``) hands each record of the minimum level or above to the
    shipper, which sends it from a background daemon thread.  It works without the admin plugin and needs no server.  Raises ``ValueError`` when an option is invalid.
    Publish ``handle.store`` as the plugin service ``logs.store`` to make Seq the Console's log history (the ``logs-seq`` plugin does)."""
    resolved = resolve_options(options)
    shipper = SeqLogShipper(
        resolved.server_url, resolved.api_key, queue_limit=resolved.queue_limit, batch_size=resolved.batch_size,
        flush_interval_seconds=resolved.flush_interval_seconds, request_timeout_seconds=resolved.request_timeout_seconds, transport=resolved.transport,
    )
    minimum = QD_LOG_LEVELS.index(resolved.minimum_level)

    def on_log(log: CapturedLog) -> None:
        if QD_LOG_LEVELS.index(log.level) >= minimum:
            shipper.enqueue(to_clef(log, resolved.service_name))

    release = capture_logging(on_log, logger_name)
    return SeqLogsHandle(
        options=resolved, shipper=shipper, store=SeqLogStore(resolved, resolved.service_name) if resolved.read_history else None, _release=release, _lock=threading.Lock(),
    )
