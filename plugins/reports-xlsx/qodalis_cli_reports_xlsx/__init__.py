"""Qodalis CLI reports Excel export: the ``xlsx`` exporter of the reports plugin (a Summary sheet and a sheet per dataset
with typed cells, number formats, a frozen header, an autofilter and column widths)."""

from __future__ import annotations

#: The package's icon on the Qodalis Console's plugins page (``CliInstalledPlugin.icon``).
__plugin_icon__ = "📗"

from .exporter import XLSX_CONTENT_TYPE, XlsxExporter, build_workbook, number_format, sheet_name, xlsx_exporter

__all__ = ["XLSX_CONTENT_TYPE", "XlsxExporter", "build_workbook", "number_format", "sheet_name", "xlsx_exporter"]
