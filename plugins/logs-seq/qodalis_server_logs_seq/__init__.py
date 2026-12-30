"""Qodalis CLI logs-seq plugin: the server's logs shipped to Seq, and the Console's Logs page reading its history from there."""

#: The package's icon on the Qodalis Console's plugins page.
__plugin_icon__ = "📜"

from .capture import CapturedLog, capture_logging
from .options import FALLBACK_SERVICE_NAME, ResolvedSeqLogsOptions, SeqLogsOptions, default_service_name, resolve_options
from .seq_logs import SeqLogsHandle, start_seq_logs, to_clef
from .shipper import SeqLogShipper
from .store import SEQ_MAX_DEPTH, SeqLogsError, SeqLogStore, seq_filter, seq_histogram_query, seq_literal, seq_time

__all__ = [
    "CapturedLog", "FALLBACK_SERVICE_NAME", "ResolvedSeqLogsOptions", "SEQ_MAX_DEPTH", "SeqLogShipper", "SeqLogStore", "SeqLogsError", "SeqLogsHandle", "SeqLogsOptions",
    "capture_logging", "default_service_name", "resolve_options", "seq_filter", "seq_histogram_query", "seq_literal", "seq_time", "start_seq_logs", "to_clef",
]
