"""The body of ``POST /export``: rows written as CSV, JSON or NDJSON, one chunk at a time.  Each format has countable
records (a CSV line, an element of the JSON array, an NDJSON line), so a client that received exactly the limit can tell
the export may have been cut."""

from __future__ import annotations

import json
import re
from typing import Any, Literal

from qodalis_cli_server_abstractions.data_explorer_js import js_number_to_string

#: The formats an export can have.
DataExplorerExportFormat = Literal["csv", "json", "ndjson"]

#: The formats as a list, for validating a request.
DATA_EXPLORER_EXPORT_FORMATS: tuple[str, ...] = ("csv", "json", "ndjson")

#: File extension and content type of each format.
DATA_EXPLORER_EXPORT_TYPES: dict[str, dict[str, str]] = {
    "csv": {"extension": "csv", "content_type": "text/csv; charset=utf-8"},
    "json": {"extension": "json", "content_type": "application/json"},
    "ndjson": {"extension": "ndjson", "content_type": "application/x-ndjson"},
}

UTF8_BOM = "﻿"

#: A number as text (bigint and decimal values travel as strings): such a string is not a formula.
_NUMBER_TEXT = re.compile(r"^[+-]?\d+(\.\d+)?([eE][+-]?\d+)?\Z", re.ASCII)
_FORMULA_START = re.compile("^\\s*[=+\\-@\t\r\uff1d\uff0b\uff0d\uff20]")
_NEEDS_QUOTES = re.compile(r'[",\r\n]')


def guard_csv_text(text: str) -> str:
    """Spreadsheet-injection guard for CSV: a text cell that starts (after blanks) with ``=``, ``+``, ``-``, ``@``, their
    full-width forms, a tab or a carriage return is written with a single quote in front (``'=1+1``), which makes a spreadsheet show it as text instead of
    running it.  A string that is a plain number (a 64-bit integer or a decimal, which travel as strings) is left as it
    is."""
    if text == "" or _NUMBER_TEXT.match(text):
        return text
    return f"'{text}" if _FORMULA_START.match(text) else text


def _json_text(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), default=str)


def _csv_text(value: Any) -> str:
    """One value as CSV text before quoting: null is empty, bytes their base64 text, objects and arrays JSON text."""
    if value is None:
        return ""
    if isinstance(value, str):
        return guard_csv_text(value)
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return js_number_to_string(value)
    if isinstance(value, dict):
        binary = value.get("$binary")
        if isinstance(binary, str):
            return guard_csv_text(binary)
        return _json_text(value)
    if isinstance(value, (list, tuple)):
        return _json_text(list(value))
    return str(value)


def _csv_field(text: str) -> str:
    """One CSV field, quoted when it holds a comma, a quote or a line break (RFC 4180)."""
    return '"' + text.replace('"', '""') + '"' if _NEEDS_QUOTES.search(text) else text


def unique_names(columns: list[str]) -> list[str]:
    """Column names made unique for an object per row: a repeated name gets the suffix ``_2``, ``_3``."""
    used: set[str] = set()
    seen: dict[str, int] = {}
    out: list[str] = []
    for name in columns:
        candidate = name
        n = seen.get(name, 1)
        while candidate in used:
            n += 1
            candidate = f"{name}_{n}"
        seen[name] = n
        used.add(candidate)
        out.append(candidate)
    return out


def _positions_under(header: list[str], columns: list[str]) -> list[int]:
    """Where each column of ``header`` is in ``columns`` (-1: not there).  A repeated name takes its occurrences in order,
    so two columns that share a name (two columns of a SQL result) keep their own cells."""
    nxt: dict[str, int] = {}
    out: list[int] = []
    for name in header:
        try:
            at = columns.index(name, nxt.get(name, 0))
        except ValueError:
            at = -1
        if at >= 0:
            nxt[name] = at + 1
        out.append(at)
    return out


class DataExplorerExportWriter:
    """Formats an export chunk by chunk.  :meth:`on_rows` gives the text of a chunk, :meth:`end` the text that closes the
    file.

    - CSV: a UTF-8 byte order mark, a header row, ``\\r\\n`` line ends, RFC 4180 quoting; null is an empty field, objects
      and arrays are JSON text, ``{"$binary"}`` values their base64 text, and text that could run as a formula gets a
      leading quote (:func:`guard_csv_text`).  Rows that are objects use the keys of the first row as the header when no
      columns are given.  A result with no rows writes only the byte order mark, because its columns are not known.
      CSV cannot change its columns midway: the header comes from the first chunk, and a later chunk is lined up under
      it by column name (a value for a column the header lacks is dropped, a missing one is empty).
    - JSON: one array with one object per line.  Rows that are arrays become objects keyed by their chunk's column names
      (a repeated name gets ``_2``, ``_3``); there is no fixed column list, so a field that first appears in a later
      chunk is exported.
    - NDJSON: one such object per line.
    """

    def __init__(self, format: str) -> None:
        self.format = format
        self._started = False
        self._records = 0
        self._csv_columns: list[str] | None = None

    @staticmethod
    def _object_of(names: list[str] | None, row: Any) -> dict[str, Any]:
        """The object of a row: its own keys when it is an object, else its chunk's column names (made unique)."""
        if isinstance(row, dict):
            return row
        keys = names if names is not None else unique_names([f"column{i + 1}" for i in range(len(row))])
        return {key: row[i] for i, key in enumerate(keys) if i < len(row)}

    def _csv_chunk(self, columns: list[str] | None, rows: list[Any]) -> str:
        out: list[str] = []
        header = False
        if self._csv_columns is None:
            first = rows[0] if rows else None
            if columns is not None:
                self._csv_columns = list(columns)
            elif isinstance(first, dict):
                self._csv_columns = list(first.keys())
            else:
                self._csv_columns = []
            header = True
            out.append(",".join(_csv_field(guard_csv_text(c)) for c in self._csv_columns) + "\r\n")
        names = self._csv_columns
        # CSV cannot change its columns midway: a later chunk is lined up under the first chunk's header by column name.
        # A column the header lacks is dropped, a column the chunk lacks is empty.
        positions = _positions_under(names, columns) if not header and columns is not None and list(columns) != names else None
        for row in rows:
            if isinstance(row, (list, tuple)):
                if positions is not None:
                    cells = [None if at < 0 or at >= len(row) else row[at] for at in positions]
                else:
                    cells = list(row)
            else:
                cells = [row.get(name) for name in names]
            out.append(",".join(_csv_field(_csv_text(cell)) for cell in cells) + "\r\n")
            self._records += 1
        return "".join(out)

    def on_rows(self, columns: list[str] | None, rows: list[Any]) -> str:
        """The text of a chunk of rows (array rows go with ``columns``, object rows carry their own keys)."""
        if len(rows) == 0:
            return ""
        keys = unique_names(columns) if columns is not None else None
        text = ""
        if self.format == "csv":
            if not self._started:
                text += UTF8_BOM
            self._started = True
            text += self._csv_chunk(columns, rows)
        elif self.format == "ndjson":
            self._started = True
            for row in rows:
                text += _json_text(self._object_of(keys, row)) + "\n"
                self._records += 1
        else:
            if not self._started:
                text += "["
            self._started = True
            for row in rows:
                text += ("\n" if self._records == 0 else ",\n") + _json_text(self._object_of(keys, row))
                self._records += 1
        return text

    def end(self) -> str:
        """The text that closes the file (the ``]`` of a JSON array; the byte order mark of an empty CSV)."""
        if self.format == "csv" and not self._started:
            return UTF8_BOM
        if self.format == "json":
            return "\n]\n" if self._started else "[]\n"
        return ""
