"""The ``pdf`` and ``png`` exporters: the HTML export printed by Chromium, and one chart block's SVG screenshotted."""

from __future__ import annotations

from typing import Any, Callable, Dict, Tuple

from qodalis_server_reports import IReportExporter, ReportError, format_value, html_exporter, render_chart_svg
from qodalis_server_reports.markdown import esc as escape_xml

from .browser import DEFAULT_SETTINGS, PAGE_SIZES, BrowserPool, PdfSettings

PNG_WIDTH = 800
PNG_HEIGHT = 420
#: The PNG is drawn at this device scale (a 1600 x 840 image of the 800 x 420 chart).
PNG_SCALE = 2


def _truthy(v: Any) -> bool:
    return v is True or v == "true" or v == "1"


def page_options(settings: PdfSettings, options: Dict[str, Any]) -> Tuple[str, bool]:
    """Page size and orientation: the settings, overridden per export by ``pageSize=`` and ``landscape=``."""
    size = settings.page_size
    if options.get("pageSize") is not None:
        found = next((s for s in PAGE_SIZES if s.lower() == str(options["pageSize"]).lower()), None)
        if found is None:
            raise ReportError.of("invalid_parameter", f"pageSize must be one of {', '.join(PAGE_SIZES)}", {"parameter": "pageSize"})
        size = found
    landscape = _truthy(options["landscape"]) if options.get("landscape") is not None else settings.landscape
    return size, landscape


_FONT = "system-ui,-apple-system,'Segoe UI',Roboto,sans-serif"


def header_template(title: str) -> str:
    return f'<div style="width:100%;padding:0 12mm;font:8px {_FONT};color:#6b7280;white-space:nowrap;overflow:hidden;text-overflow:ellipsis">{escape_xml(title)}</div>'


def footer_template(run: Dict[str, Any]) -> str:
    when = f"{format_value(run['startedAt'], 'datetime', None, run['timeZone'])} ({run['timeZone']})"
    return (
        f'<div style="width:100%;padding:0 12mm;font:8px {_FONT};color:#6b7280;display:flex;justify-content:space-between">'
        f'<span>Run {escape_xml(when)}</span><span>Page <span class="pageNumber"></span> of <span class="totalPages"></span></span></div>'
    )


class PdfExporter(IReportExporter):
    """``pdf``: the HTML export printed by Chromium (page size, orientation, a header with the title, a footer with the run
    time and page numbers)."""

    format = "pdf"
    title = "PDF"
    content_type = "application/pdf"
    extension = "pdf"

    def __init__(self, pool: BrowserPool, settings: Callable[[], PdfSettings] = lambda: DEFAULT_SETTINGS) -> None:
        self._pool = pool
        self._settings = settings

    async def export(self, run: Dict[str, Any], definition: Dict[str, Any], options: Dict[str, Any]) -> bytes:
        size, landscape = page_options(self._settings(), options)
        html = html_exporter.export(run, definition, options).decode("utf-8")

        async def work(page: Any) -> bytes:
            await page.set_content(html, wait_until="load")
            return await page.pdf(
                format=size, landscape=landscape, print_background=True, display_header_footer=True,
                header_template=header_template(run["reportTitle"]), footer_template=footer_template(run),
                margin={"top": "18mm", "bottom": "16mm", "left": "12mm", "right": "12mm"},
            )

        return await self._pool.with_page(work)


def chart_block(definition: Dict[str, Any], options: Dict[str, Any]) -> Dict[str, Any]:
    id_ = str(options["block"]) if options.get("block") else None
    chart_blocks = [b for b in definition["blocks"] if b["type"] == "chart"]
    block = next((b for b in definition["blocks"] if b["id"] == id_), None) if id_ else chart_blocks[0] if len(chart_blocks) == 1 else None
    if block is None or block["type"] != "chart":
        raise ReportError.of(
            "not_found" if id_ else "invalid_parameter",
            f'the chart block "{id_}" does not exist' if id_ else "block= is required: the report has several chart blocks",
            {"parameter": "block"},
        )
    return block


class PngExporter(IReportExporter):
    """``png``: one chart block (``block=``), its SVG screenshotted by Chromium at 2x."""

    format = "png"
    title = "PNG"
    content_type = "image/png"
    extension = "png"

    def __init__(self, pool: BrowserPool) -> None:
        self._pool = pool

    async def export(self, run: Dict[str, Any], definition: Dict[str, Any], options: Dict[str, Any]) -> bytes:
        block = chart_block(definition, options)
        data = run["charts"].get(block["id"])
        if data is None:
            raise ReportError.of("not_found", f'the chart "{block["id"]}" has no data in this run')
        c = block["chart"]
        svg = render_chart_svg(
            data, width=PNG_WIDTH, height=PNG_HEIGHT, title=block.get("title"), format=c.get("yFormat"), format2=c.get("y2Format"),
            stacked=c.get("stacked"), horizontal=c.get("horizontal"), percent=c.get("percent"), time_zone=run["timeZone"],
        )
        html = f'<!doctype html><html><head><meta charset="utf-8"><style>html,body{{margin:0;padding:0;background:#fff}}svg{{display:block}}</style></head><body>{svg}</body></html>'

        async def work(page: Any) -> bytes:
            await page.set_content(html, wait_until="load")
            return await page.screenshot(type="png", omit_background=False, clip={"x": 0, "y": 0, "width": PNG_WIDTH, "height": PNG_HEIGHT})

        return await self._pool.with_page(work, {"width": PNG_WIDTH, "height": PNG_HEIGHT}, PNG_SCALE)


def create_pdf_exporter(pool: BrowserPool, settings: Callable[[], PdfSettings] = lambda: DEFAULT_SETTINGS) -> PdfExporter:
    return PdfExporter(pool, settings)


def create_png_exporter(pool: BrowserPool) -> PngExporter:
    return PngExporter(pool)
