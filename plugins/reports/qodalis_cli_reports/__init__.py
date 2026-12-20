"""Qodalis CLI reports plugin: the plugin entry, data providers, API, storage, schedules, commands and MCP on top of the engine: report definitions (validation, parameters and presets), the visual query
builder's compiler for four SQL dialects, the run engine (datasets in parallel, stats, comparison, sparklines, chart data,
text blocks), the server-side SVG renderer and the csv, json, html and svg exporters. The plugin entry, API, storage,
schedules and commands come on top of this. Contract: ``web-cli/docs/superpowers/specs/2026-12-19-reports-plugin-design.md``;
the output is pinned by the shared vectors ``2026-12-19-reports-vectors.json`` (the same file runs on the three servers)."""

from __future__ import annotations

#: The package's icon on the Qodalis Console's plugins page (``CliInstalledPlugin.icon``).
__plugin_icon__ = "📊"

from .chart_data import EMPTY_LABEL, MAX_BUCKETS, OTHER_LABEL, aggregate, compute_chart_data, to_number
from .exporters import (
    BUILTIN_EXPORTERS,
    csv_exporter,
    csv_field,
    csv_file_name,
    csv_text,
    export_file_name,
    guard_formula,
    html_exporter,
    json_exporter,
    svg_exporter,
    unzip_store,
    zip_store,
)
from .formatting import compact_number, format_stat, stat_column, format_bytes, format_date_value, format_duration, format_number, format_value
from .markdown import render_markdown
from .model import (
    BUCKETS,
    COLUMN_FORMATS,
    COLUMN_TYPES,
    DIALECTS,
    PARAMETER_TYPES,
    AbortSignal,
    IReportExporter,
    ReportError,
    ReportHandlerContext,
)
from .query_builder import bucket_sql, compile_query, output_name, quote_identifier, referenced_params
from .run_engine import (
    ExecuteContext,
    bind_params,
    infer_column_type,
    normalize_dataset,
    previous_range,
    run_report,
    wire_value,
)
from .scale import nice_range, nice_scale, spread_ticks
from .svg import OTHER_COLOR, PALETTE, render_chart_svg
from .template import TemplateSyntaxError, compile_template, render_template
from .times import (
    DATE_RANGE_PRESETS,
    bucket_start,
    file_stamp,
    is_date_only,
    is_valid_time_zone,
    iso,
    local_parts,
    next_bucket,
    parse_instant,
    resolve_preset,
    start_of_local_day,
    zoned_time_to_instant,
)
from .builder import REPORTS_DEFINITIONS_PREFIX, REPORTS_PROVIDERS_PREFIX, REPORTS_SOURCES_PREFIX, CliReportsBuilder, CliReportsPlugin
from .definition_sources import (
    ConfigurationSource,
    DefinitionSourceManager,
    DirectorySource,
    FilesSource,
    LoadedDefinition,
    PackageSource,
    ReportDefinitionLoadContext,
    ReportDefinitionSource,
    ReportSourceError,
    UrlSource,
)
from .commands import CliReportsCommandProcessor
from .console_page import REPORTS_CONSOLE_PAGE, REPORTS_CONSOLE_PREFIX, reports_page
from .controller import REPORTS_FILES_PREFIX, REPORTS_PERMISSION_ENTRIES, REPORTS_PREFIX, create_files_router, create_reports_router
from .memory_store import MemoryReportsStore
from .providers import CodeProvider, DataExplorerProvider, IReportDataProvider, ReportDataRequest, Services
from .records import SYSTEM_CALLER, DeliveredFile, ICliReportDelivery, ReportsCaller, ReportsPermissions
from .service import EXPORT_FAILED_EVENT, EXPORT_READY_EVENT, WORKER_ALIVE_MS, QueuedWork, ReportsService, ReportsSettings
from .store import ReportsStore
from .validation import RESERVED_IDS, coerce_parameter, resolve_params, validate_definition


def __getattr__(name: str):  # the database store needs the databases plugin: imported when asked for
    if name in ("SqlReportsStore", "reports_migrations", "table_names"):
        from . import migrations, sql_store

        return getattr(sql_store, name, None) or getattr(migrations, name)
    raise AttributeError(name)
