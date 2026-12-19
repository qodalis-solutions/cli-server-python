"""Qodalis CLI Data Explorer plugin — registry, executor, and controller."""

#: The package's icon on the Qodalis Console's plugins page (``CliInstalledPlugin.icon``).
__plugin_icon__ = "📊"

from .data_explorer_registry import DataExplorerRegistry
from .data_explorer_executor import (
    AUDIT_QUERY_MAX_LENGTH,
    DataExplorerAuditSink,
    DataExplorerExecutor,
    DataExplorerRunOptions,
    result_to_dict,
)
from .data_explorer_service import DataExplorerService, DataExplorerServiceHost
from .data_explorer_controller import create_data_explorer_router
from .data_explorer_policy import (
    MASK,
    DataExplorerRateLimiter,
    apply_column_policy,
    can_export,
    can_use_source,
    filter_listing,
    filter_schema,
    fix_name_case,
    name_case_hint,
    quote_name_ansi,
    glob_to_regex,
    is_object_allowed,
    is_read_only,
    masked_column_error,
    masked_result_error,
    matches_any,
    missing_permissions,
    objects_error,
    query_objects,
    read_only_error,
    sql_objects,
)

__all__ = [
    "AUDIT_QUERY_MAX_LENGTH",
    "DataExplorerAuditSink",
    "DataExplorerExecutor",
    "DataExplorerRateLimiter",
    "DataExplorerRegistry",
    "DataExplorerRunOptions",
    "DataExplorerService",
    "DataExplorerServiceHost",
    "MASK",
    "apply_column_policy",
    "can_export",
    "can_use_source",
    "create_data_explorer_router",
    "filter_listing",
    "filter_schema",
    "fix_name_case",
    "name_case_hint",
    "quote_name_ansi",
    "glob_to_regex",
    "is_object_allowed",
    "is_read_only",
    "masked_column_error",
    "masked_result_error",
    "matches_any",
    "missing_permissions",
    "objects_error",
    "query_objects",
    "read_only_error",
    "result_to_dict",
    "sql_objects",
]
