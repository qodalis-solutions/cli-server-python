"""Qodalis CLI reports PDF and PNG export: the ``pdf`` and ``png`` exporters of the reports plugin, through headless Chromium
(Playwright)."""

from __future__ import annotations

#: The package's icon on the Qodalis Console's plugins page (``CliInstalledPlugin.icon``).
__plugin_icon__ = "📕"

from .browser import DEFAULT_SETTINGS, INSTALL_HELP, PAGE_SIZES, BrowserPool, PdfSettings
from .exporters import (
    PNG_HEIGHT, PNG_SCALE, PNG_WIDTH, PdfExporter, PngExporter, create_pdf_exporter, create_png_exporter, page_options,
)

__all__ = [
    "BrowserPool", "DEFAULT_SETTINGS", "INSTALL_HELP", "PAGE_SIZES", "PNG_HEIGHT", "PNG_SCALE", "PNG_WIDTH", "PdfExporter",
    "PdfSettings", "PngExporter", "create_pdf_exporter", "create_png_exporter", "page_options",
]
