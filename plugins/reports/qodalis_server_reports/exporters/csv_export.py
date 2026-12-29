from __future__ import annotations

import json
import re
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

from ..jsutil import js_str
from ..model import IReportExporter, ReportError
from ..times import parse_instant
from .common import export_file_name, require_dataset, visible_columns
from .zip_store import zip_store

_BOM = "﻿"
_QUOTE = re.compile(r'["\r\n]')


def csv_field(v: Any, separator: str = ",") -> str:
    """One CSV field (RFC 4180): quoted when it holds the separator, a quote, CR or LF; quotes doubled."""
    if v is None:
        return ""
    s = json.dumps(v, separators=(",", ":"), ensure_ascii=False) if isinstance(v, (dict, list)) else js_str(v)
    return '"' + s.replace('"', '""') + '"' if separator in s or _QUOTE.search(s) else s


def guard_formula(v: Any, type_: str) -> Any:
    """Formula injection guard (decision 10): a value of a text column (not number, integer or boolean; never a number or
    boolean value) whose text starts with ``=``, ``+``, ``-``, ``@``, a tab or a carriage return gets a leading ``'``, so a
    spreadsheet shows it as text."""
    if not isinstance(v, str) or type_ in ("number", "integer", "boolean"):
        return v
    return "'" + v if v[:1] in ("=", "+", "-", "@", "\t", "\r") else v


def csv_text(columns: List[Dict[str, Any]], rows: List[List[Any]], separator: str = ",") -> str:
    """The CSV text of rows: a header of labels (or keys), CRLF line ends, no BOM."""
    shown = visible_columns(columns)
    lines = [separator.join(csv_field(c["label"] if c.get("label") is not None else c["key"], separator) for c, _ in shown)]
    for r in rows:
        lines.append(separator.join(csv_field(guard_formula(r[i] if i < len(r) else None, c["type"]), separator) for c, i in shown))
    return "\r\n".join(lines) + "\r\n"


def _separator_of(options: Dict[str, Any]) -> str:
    s = options.get("separator")
    if s is None or s in ("comma", ","):
        return ","
    if s in ("semicolon", ";"):
        return ";"
    raise ReportError.of("invalid_parameter", "separator is comma or semicolon", {"parameter": "separator"})


def _usable(ds: Dict[str, Any]) -> bool:
    return not ds.get("error")


class CsvExporter(IReportExporter):
    """One dataset (or ``dataset=``) as UTF-8 CSV with a BOM, else a zip with one CSV per dataset (the failed ones left out)."""

    format = "csv"
    title = "CSV"
    content_type = "text/csv; charset=utf-8"
    extension = "csv"

    def describe(self, run: Dict[str, Any], options: Dict[str, Any]) -> Dict[str, str]:
        if options.get("dataset") or sum(1 for d in run["datasets"].values() if _usable(d)) == 1:
            return {"contentType": "text/csv; charset=utf-8", "extension": "csv"}
        return {"contentType": "application/zip", "extension": "zip"}

    def export(self, run: Dict[str, Any], definition: Dict[str, Any], options: Dict[str, Any]) -> bytes:
        sep = _separator_of(options)
        ids = [i for i, d in run["datasets"].items() if _usable(d)]
        one = str(options["dataset"]) if options.get("dataset") else ids[0] if len(ids) == 1 else None
        if one:
            ds = require_dataset(run, one)
            if ds.get("error"):
                raise ReportError.of("not_found", f'the dataset "{one}" failed: {ds["error"]["message"]}')
            return (_BOM + csv_text(ds["columns"], ds["rows"], sep)).encode("utf-8")
        started = datetime.fromtimestamp(parse_instant(run["startedAt"], "UTC") / 1000, tz=timezone.utc)
        return zip_store([(f"{i}.csv", (_BOM + csv_text(run["datasets"][i]["columns"], run["datasets"][i]["rows"], sep)).encode("utf-8")) for i in ids], started)


csv_exporter = CsvExporter()


def csv_file_name(run: Dict[str, Any], options: Optional[Dict[str, Any]] = None) -> str:
    """The file name of a CSV export (a zip when every dataset is exported)."""
    opts = options or {}
    return export_file_name(run, csv_exporter.describe(run, opts)["extension"], opts.get("dataset"))
