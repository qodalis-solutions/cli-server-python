from __future__ import annotations

import json
from typing import Any, Dict

from ..model import IReportExporter


class JsonExporter(IReportExporter):
    """The run as JSON (datasets, charts, stats, texts)."""

    format = "json"
    title = "JSON"
    content_type = "application/json; charset=utf-8"
    extension = "json"

    def export(self, run: Dict[str, Any], definition: Dict[str, Any], options: Dict[str, Any]) -> bytes:
        return json.dumps(run, indent=2, ensure_ascii=False).encode("utf-8")


json_exporter = JsonExporter()
