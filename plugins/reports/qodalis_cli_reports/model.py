"""The model of the reports plugin: definitions, runs, chart data, exporters and the shared service types.

Contract: ``web-cli/docs/superpowers/specs/2026-12-19-reports-plugin-design.md`` (sections 2-8, 11). Definitions, runs and
chart data are plain JSON-shaped dicts with the camelCase keys of the wire (the Node reference's objects), described here
by TypedDicts; Python names (functions, arguments) are snake_case.
"""

from __future__ import annotations

import asyncio
import re
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable, Dict, List, Optional, Union

try:  # Python 3.11+
    from typing import NotRequired, TypedDict
except ImportError:  # pragma: no cover - 3.10
    from typing_extensions import NotRequired, TypedDict  # type: ignore[assignment]

BUCKETS = ("hour", "day", "week", "month", "quarter", "year")
COLUMN_TYPES = ("string", "number", "integer", "boolean", "date", "datetime", "duration")
COLUMN_FORMATS = ("number", "currency", "percent", "date", "datetime", "duration", "badge", "link", "bytes")
PARAMETER_TYPES = ("string", "number", "integer", "boolean", "date", "datetime", "dateRange", "enum", "multiEnum")
DIALECTS = ("postgres", "mssql", "mysql", "sqlite")
QUERY_OPS = ("=", "!=", "<", "<=", ">", ">=", "in", "notIn", "contains", "startsWith", "endsWith", "isNull", "isNotNull", "between", "inRange")

ID_PATTERN = re.compile(r"[a-z0-9][a-z0-9._-]{0,63}", re.ASCII)
PARAMETER_KEY_PATTERN = re.compile(r"[a-zA-Z][a-zA-Z0-9_]{0,63}", re.ASCII)
DATASET_ID_PATTERN = re.compile(r"[a-zA-Z][a-zA-Z0-9_]{0,63}", re.ASCII)
BLOCK_ID_PATTERN = re.compile(r"[a-zA-Z][a-zA-Z0-9_-]{0,63}", re.ASCII)


# --- Definition (section 3) -------------------------------------------------------------------------------------------

#: A definition, parameter, dataset, column, block or chart is a dict with the wire's camelCase keys.
Definition = Dict[str, Any]
ReportDefinition = Definition


class ReportColumn(TypedDict):
    key: str
    type: str
    label: NotRequired[str]
    format: NotRequired[str]
    decimals: NotRequired[int]
    currency: NotRequired[str]
    currencyColumn: NotRequired[str]
    hidden: NotRequired[bool]


class ReportChartData(TypedDict):
    kind: str
    categories: List[Union[str, int, float]]
    xType: str
    series: List[Dict[str, Any]]
    total: NotRequired[float]
    truncated: NotRequired[bool]


class ReportDatasetResult(TypedDict):
    columns: List[ReportColumn]
    rows: List[List[Any]]
    rowCount: int
    truncated: bool
    error: NotRequired[Dict[str, str]]


class ReportStat(TypedDict):
    value: Optional[float]
    previous: NotRequired[Optional[float]]
    change: NotRequired[Optional[float]]
    sparkline: NotRequired[List[float]]


ReportRun = Dict[str, Any]
SourceSchema = Dict[str, Any]


# --- Aborting ---------------------------------------------------------------------------------------------------------

class AbortSignal:
    """What a handler or executor watches to stop when the run times out or ends (the ``AbortSignal`` of the Node
    reference): ``aborted``, ``wait()`` and ``abort()``."""

    def __init__(self) -> None:
        self._event: Optional[asyncio.Event] = None
        self._aborted = False

    @property
    def aborted(self) -> bool:
        return self._aborted

    def abort(self) -> None:
        self._aborted = True
        if self._event is not None:
            self._event.set()

    async def wait(self) -> None:
        """Returns once the signal is aborted."""
        if self._aborted:
            return
        if self._event is None:
            self._event = asyncio.Event()
        await self._event.wait()


# --- Data sources and exporters (sections 2, 8) -----------------------------------------------------------------------

@dataclass
class ReportHandlerContext:
    """The context of a code data source: the ``user``, the ``signal`` (an :class:`AbortSignal`), ``max_rows``,
    ``time_zone`` and the ``services`` of the host."""

    signal: AbortSignal
    max_rows: int
    time_zone: str = "UTC"
    user: Optional[str] = None
    services: Dict[str, Any] = field(default_factory=dict)


#: ``(params, context) -> rows | {columns, rows}``, sync or async (``addDataSource``).
ReportDataSourceHandler = Callable[[Dict[str, Any], ReportHandlerContext], Union[Any, Awaitable[Any]]]


class IReportExporter:
    """An exporter: ``format``, ``title``, ``content_type``, ``extension`` and ``export(run, definition, options) -> bytes``.
    ``describe(run, options)`` answers the content type and extension of one export when they depend on the options
    (csv: a zip of every dataset)."""

    format: str = ""
    title: str = ""
    content_type: str = "application/octet-stream"
    extension: str = "bin"

    def describe(self, run: ReportRun, options: Dict[str, Any]) -> Dict[str, str]:
        return {"contentType": self.content_type, "extension": self.extension}

    def export(self, run: ReportRun, definition: ReportDefinition, options: Dict[str, Any]) -> Union[bytes, Awaitable[bytes]]:
        raise NotImplementedError


# --- Errors (section 11) ----------------------------------------------------------------------------------------------

STATUS: Dict[str, int] = {
    "not_found": 404,
    "invalid_definition": 400,
    "invalid_parameter": 400,
    "unknown_column": 400,
    "source_forbidden": 403,
    "parameters_unsupported": 400,
    "stale_version": 409,
    "code_report": 409,
    "source_error": 422,
    "not_reloadable": 409,
    "id_taken": 409,
    "jobs_unavailable": 409,
    "format_unavailable": 400,
    "timeout": 504,
    "interrupted": 500,
    "no_worker": 504,
    "schedule_running": 409,
    "file_unavailable": 500,
    "dataset_failed": 500,
    "unknown_source": 400,
    "schema_unsupported": 400,
    "builder_unsupported": 400,
    "query_unsupported": 400,
    "missing_parameter": 400,
    "forbidden": 403,
    "link_expired": 410,
    "conflict": 409,
    "read_only": 400,
    "rate_limited": 429,
}


class ReportError(Exception):
    """An error with an HTTP status and a code; ``extra`` is merged into the JSON body (``path``, ``parameter``, ``column``)."""

    def __init__(self, status: int, code: str, message: str, extra: Optional[Dict[str, Any]] = None) -> None:
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message
        self.extra: Dict[str, Any] = extra or {}

    @staticmethod
    def of(code: str, message: str, extra: Optional[Dict[str, Any]] = None) -> "ReportError":
        """The error with the status of its code."""
        return ReportError(STATUS.get(code, 400), code, message, extra)

    def to_body(self) -> Dict[str, Any]:
        """``{ error, code, ...extra }`` as the API answers."""
        return {"error": self.message, "code": self.code, **self.extra}
