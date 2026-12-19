"""The ``data-explorer`` service the server shares with plugins (``context.services.get("data-explorer")``)."""

from __future__ import annotations

import abc
import asyncio
from dataclasses import dataclass
from typing import Any

from .data_explorer_types import (
    DataExplorerCaller,
    DataExplorerDialect,
    DataExplorerLanguage,
    DataExplorerResult,
    DataExplorerSchemaResult,
)

#: The name the data explorer service is shared under (``context.services.get("data-explorer")``).
DATA_EXPLORER_SERVICE = "data-explorer"


@dataclass
class CliDataExplorerSource:
    """A data explorer source as plugins see it."""

    #: Source name, as ``execute`` and ``schema`` take it.
    name: str
    language: DataExplorerLanguage
    #: The SQL dialect, when the source's plugin says it.
    dialect: DataExplorerDialect | None = None
    #: The source only reads.  Always ``True`` for what this service runs: it never writes, whatever the source's own
    #: setting.
    read_only: bool = True
    description: str = ""


@dataclass
class CliDataExplorerRequest:
    """A query run through :meth:`ICliDataExplorerService.execute`."""

    #: The source's name.
    source: str
    #: The query (SQL sources: ``@name`` marks a parameter, see ``bind_named_parameters``).
    query: str
    #: Parameter values by name.
    parameters: dict[str, Any] | None = None
    #: At most this many rows.  Can only lower the source's own cap.
    max_rows: int | None = None
    #: Gives up after this long (milliseconds).  Can only lower the source's own timeout.
    timeout_ms: int | None = None
    #: Aborts the query when set (``signal.set()``); cancelling the awaiting task aborts it too.
    signal: asyncio.Event | None = None
    #: Who asks (permissions, rate limit, audit); absent for trusted code.
    caller: DataExplorerCaller | None = None
    #: Who runs it, for the audit entry's metadata (e.g. ``reports``).
    origin: str | None = None


class ICliDataExplorerService(abc.ABC):
    """What the server shares with plugins as the ``data-explorer`` service: the data explorer's sources and a
    read-only ``execute`` that goes through the same executor as the HTTP API (permissions, rate limit, read-only
    check, allowed objects, masking, row cap and audit).  Available to every plugin whatever its load order: the
    service exists from the start and reads the sources when called, so sources added later are seen."""

    @abc.abstractmethod
    def sources(self) -> list[CliDataExplorerSource]:
        """The sources now registered (every one, whatever the caller: see :meth:`can_query`)."""

    @abc.abstractmethod
    async def schema(self, name: str) -> DataExplorerSchemaResult:
        """The source's schema as its callers see it (allowed objects, without dropped columns).

        Raises ``ValueError`` when the source is unknown or has no schema support."""

    @abc.abstractmethod
    async def execute(self, request: CliDataExplorerRequest) -> DataExplorerResult:
        """Runs a query, read-only.  Never raises for a failed or refused query: the result says it (``success``,
        ``error``, ``error_code``: ``forbidden``, ``read_only``, ``missing_parameter``, ...)."""

    @abc.abstractmethod
    def can_query(self, caller: DataExplorerCaller | None, source: str) -> bool:
        """Whether the caller may query the source: the check the API makes (``data:query`` and the source's
        ``required_permissions``)."""
