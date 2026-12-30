"""The options of the logs-seq plugin: where and how the logs are sent to Seq and read back (``start_seq_logs(options)``; the plugin's settings are the first five)."""

from __future__ import annotations

import os
import re
import sys
from dataclasses import dataclass
from typing import Any, Optional
from urllib.parse import urlsplit

from qodalis_server_abstractions.logs import normalize_log_level

#: The name used when the host's project has no name.
FALLBACK_SERVICE_NAME = "qodalis-server"


@dataclass
class SeqLogsOptions:
    """What :func:`start_seq_logs` takes.  Only ``server_url`` is required."""

    #: The Seq server, an absolute http(s) URL, e.g. ``http://seq:5341``.
    server_url: str = ""
    #: Sent as ``X-Seq-ApiKey``; needs the Ingest permission, and Read too when ``read_history`` is on.  Without one the server must accept requests without a key.
    api_key: Optional[str] = None
    #: The ``Service`` property of every entry, so services that write to one Seq can be told apart.  Default: the host project's name (see :func:`default_service_name`).
    service_name: Optional[str] = None
    #: The lowest level sent (``DEBUG``, ``INFO``, ``WARN``, ``ERROR``; default ``INFO``).
    minimum_level: Optional[str] = None
    #: Whether the Console's Logs page reads its history from Seq (default true).  Turn it off in a service that only writes.
    read_history: bool = True
    #: How many entries wait at most while Seq is slow or down; the oldest are dropped beyond it (default 10000).
    queue_limit: int = 10_000
    #: The most entries sent in one request (default 500).
    batch_size: int = 500
    #: How long entries wait to be sent together, in seconds (default 2).
    flush_interval_seconds: float = 2.0
    #: The timeout of a request to Seq, in seconds (default 10).
    request_timeout_seconds: float = 10.0
    #: The ``httpx`` transport (default: the network): a test's own ``httpx.MockTransport``.
    transport: Any = None


@dataclass
class ResolvedSeqLogsOptions:
    """The options with every default filled in and checked."""

    #: The server URL without a trailing slash.
    server_url: str
    service_name: str
    minimum_level: str
    read_history: bool
    queue_limit: int
    batch_size: int
    flush_interval_seconds: float
    request_timeout_seconds: float
    api_key: Optional[str] = None
    transport: Any = None


def _project_name(directory: str) -> Optional[str]:
    """``[project] name`` of the ``pyproject.toml`` in ``directory``; ``None`` when there is none or it has no name."""
    path = os.path.join(directory, "pyproject.toml")
    if not os.path.isfile(path):
        return None
    try:
        with open(path, "rb") as handle:
            raw = handle.read()
        try:
            import tomllib  # Python 3.11+

            name = (tomllib.loads(raw.decode("utf-8")).get("project") or {}).get("name")
        except ImportError:
            section = re.search(r"(?ms)^\[project\]\s*$(.*?)(?=^\[|\Z)", raw.decode("utf-8"))
            found = re.search(r'(?m)^name\s*=\s*["\']([^"\']+)["\']', section.group(1)) if section else None
            name = found.group(1) if found else None
    except Exception:  # noqa: BLE001 - an unreadable pyproject.toml: look further up
        return None
    return name.strip() if isinstance(name, str) and name.strip() else None


def default_service_name(main_file: Optional[str] = None, cwd: Optional[str] = None) -> str:
    """The host's name: ``[project] name`` of the nearest ``pyproject.toml`` above the program's main script (``__main__``), else above the working directory;
    :data:`FALLBACK_SERVICE_NAME` when there is none (a host that is not a project, e.g. an installed script)."""
    if main_file is None:  # "" says there is none
        main_file = getattr(sys.modules.get("__main__"), "__file__", None)
    starts = [os.path.dirname(os.path.abspath(main_file)) if main_file else None, os.path.abspath(cwd if cwd is not None else os.getcwd())]
    for start in starts:
        directory = start
        while directory:
            name = _project_name(directory)
            if name:
                return name
            parent = os.path.dirname(directory)
            directory = parent if parent != directory else None
    return FALLBACK_SERVICE_NAME


def resolve_options(options: SeqLogsOptions) -> ResolvedSeqLogsOptions:
    """Fills in the defaults; ``ValueError`` when an option is invalid."""
    parts = urlsplit(options.server_url or "")
    if parts.scheme not in ("http", "https") or not parts.netloc:
        raise ValueError("SeqLogsOptions.server_url must be an absolute http(s) URL.")
    minimum = "INFO" if options.minimum_level is None or options.minimum_level == "" else normalize_log_level(options.minimum_level)
    if not minimum:
        raise ValueError("SeqLogsOptions.minimum_level must be DEBUG, INFO, WARN or ERROR.")
    if not isinstance(options.queue_limit, int) or isinstance(options.queue_limit, bool) or options.queue_limit < 1:
        raise ValueError("SeqLogsOptions.queue_limit must be at least 1.")
    if not isinstance(options.batch_size, int) or isinstance(options.batch_size, bool) or options.batch_size < 1:
        raise ValueError("SeqLogsOptions.batch_size must be at least 1.")
    if not options.flush_interval_seconds >= 0:
        raise ValueError("SeqLogsOptions.flush_interval_seconds may not be negative.")
    if not options.request_timeout_seconds > 0:
        raise ValueError("SeqLogsOptions.request_timeout_seconds must be positive.")
    return ResolvedSeqLogsOptions(
        server_url=options.server_url.rstrip("/"),
        api_key=(options.api_key or "").strip() or None,
        service_name=(options.service_name or "").strip() or default_service_name(),
        minimum_level=minimum,
        read_history=options.read_history,
        queue_limit=options.queue_limit,
        batch_size=options.batch_size,
        flush_interval_seconds=float(options.flush_interval_seconds),
        request_timeout_seconds=float(options.request_timeout_seconds),
        transport=options.transport,
    )
