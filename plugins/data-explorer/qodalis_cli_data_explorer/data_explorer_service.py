"""The ``data-explorer`` service plugins get from ``context.services``: the sources, their schemas and a read-only
``execute`` through the API's executor."""

from __future__ import annotations

from typing import Any, Callable, Optional

from qodalis_cli_server_abstractions import (
    CliDataExplorerRequest,
    CliDataExplorerSource,
    DataExplorerCaller,
    DataExplorerResult,
    DataExplorerSchemaResult,
    ICliDataExplorerService,
)

from .data_explorer_executor import DataExplorerExecutor, DataExplorerRunOptions
from .data_explorer_policy import filter_schema, missing_permissions
from .data_explorer_registry import DataExplorerRegistry

#: Where the service finds what the server builds: read on every call, so it works before the sources are added.
#: Returns the sources' registry and the executor the API uses, or ``None`` until the data explorer is enabled or a
#: source is added.
DataExplorerServiceHost = Callable[[], Optional["tuple[DataExplorerRegistry, DataExplorerExecutor]"]]

#: The permission the API asks for besides a source's own (an open server has no caller permissions to check).
QUERY_PERMISSION = "data:query"


class DataExplorerService(ICliDataExplorerService):
    """The ``data-explorer`` service: the sources, their schemas and a read-only ``execute``."""

    def __init__(self, host: DataExplorerServiceHost) -> None:
        self._host = host

    def sources(self) -> list[CliDataExplorerSource]:
        shared = self._host()
        if shared is None:
            return []
        return [
            CliDataExplorerSource(
                name=info["name"],
                language=info["language"],
                dialect=info.get("dialect"),
                read_only=True,
                description=info.get("description", ""),
            )
            # Every source, whatever the caller: ``can_query`` is the permission check
            for info in shared[0].get_sources()
        ]

    async def schema(self, name: str) -> DataExplorerSchemaResult:
        shared = self._host()
        entry = shared[0].get(name) if shared is not None else None
        if entry is None:
            raise ValueError(f"Unknown data source: '{name}'")
        provider, options = entry
        schema = await provider.get_schema_async(options)
        if schema is None:
            raise ValueError(f"Data source '{name}' has no schema support")
        return filter_schema(schema, options)

    async def execute(self, request: CliDataExplorerRequest) -> DataExplorerResult:
        shared = self._host()
        if shared is None:
            return DataExplorerResult(
                success=False,
                source=request.source,
                language="sql",  # type: ignore[arg-type]
                default_output_format="table",  # type: ignore[arg-type]
                execution_time=0,
                columns=None,
                rows=[],
                row_count=0,
                truncated=False,
                error=f"Unknown data source: '{request.source}'",
                error_code="unknown_source",
            )
        run = DataExplorerRunOptions(
            read_only=True,
            max_rows=request.max_rows,
            timeout_ms=request.timeout_ms,
            signal=request.signal,
            origin=request.origin,
            trusted=request.caller is None,
        )
        query: dict[str, Any] = {"source": request.source, "query": request.query, "parameters": request.parameters}
        return await shared[1].execute_async(query, request.caller, run)

    def can_query(self, caller: DataExplorerCaller | None, source: str) -> bool:
        shared = self._host()
        entry = shared[0].get(source) if shared is not None else None
        if entry is None:
            return False
        has_permission = getattr(caller, "has_permission", None) if caller is not None else None
        if has_permission is not None and not has_permission(QUERY_PERMISSION):
            return False
        return not missing_permissions(getattr(entry[1], "required_permissions", None), caller)
