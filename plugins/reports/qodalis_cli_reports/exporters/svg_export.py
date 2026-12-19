from __future__ import annotations

from typing import Any, Dict

from ..model import IReportExporter, ReportError
from ..svg import render_chart_svg


class SvgExporter(IReportExporter):
    """One chart block (``block=``) as a standalone SVG file."""

    format = "svg"
    title = "SVG"
    content_type = "image/svg+xml; charset=utf-8"
    extension = "svg"

    def export(self, run: Dict[str, Any], definition: Dict[str, Any], options: Dict[str, Any]) -> bytes:
        id_ = str(options["block"]) if options.get("block") else None
        chart_blocks = [b for b in definition["blocks"] if b["type"] == "chart"]
        block = next((b for b in definition["blocks"] if b["id"] == id_), None) if id_ else chart_blocks[0] if len(chart_blocks) == 1 else None
        if block is None or block["type"] != "chart":
            raise ReportError.of(
                "not_found" if id_ else "invalid_parameter",
                f'the chart block "{id_}" does not exist' if id_ else "block= is required: the report has several chart blocks",
                {"parameter": "block"},
            )
        data = run["charts"].get(block["id"])
        if data is None:
            raise ReportError.of("not_found", f'the chart "{block["id"]}" has no data in this run')
        c = block["chart"]
        svg = render_chart_svg(
            data, width=800, height=420, title=block.get("title"), format=c.get("yFormat"), format2=c.get("y2Format"),
            stacked=c.get("stacked"), horizontal=c.get("horizontal"), percent=c.get("percent"), time_zone=run["timeZone"],
        )
        return f'<?xml version="1.0" encoding="UTF-8"?>\n{svg}\n'.encode("utf-8")


svg_exporter = SvgExporter()
