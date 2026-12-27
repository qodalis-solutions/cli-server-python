"""What a trusted caller adds to a request, and the audit sink type: kept apart so the executor and the operations can
both use them."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from typing import Awaitable, Callable

from qodalis_cli_server_abstractions import DataExplorerAuditEntry

#: Writes an audit entry (the server's audit log).
DataExplorerAuditSink = Callable[[DataExplorerAuditEntry], Awaitable[None]]

#: Longest query text kept in an audit entry.
AUDIT_QUERY_MAX_LENGTH = 2000


@dataclass
class DataExplorerRunOptions:
    """What a trusted caller (a plugin, through the ``data-explorer`` service) adds to a request: it can only make the
    run stricter than the source's own rules, never looser.  Kept apart from the request, which the API takes from a
    client."""

    #: Refuse writes whatever the source's own ``read_only``.
    read_only: bool = False
    #: At most this many rows (lowers the source's ``max_rows``).
    max_rows: int | None = None
    #: Gives up after this long, in milliseconds (lowers the source's ``timeout``).
    timeout_ms: int | None = None
    #: Aborts the query when set.
    signal: asyncio.Event | None = None
    #: Trusted code with no caller (a plugin's own access): not rate-limited, so it neither shares the anonymous bucket
    #: with API callers nor starves on it.  Set by the ``data-explorer`` service only, never from an API request.
    trusted: bool = False
    #: Who runs it: ``origin`` in the audit entry's metadata.
    origin: str | None = None
