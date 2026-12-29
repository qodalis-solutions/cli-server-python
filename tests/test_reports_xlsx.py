"""The xlsx exporter of the reports Excel plugin (ported from the Node reference tests)."""

import io
from datetime import datetime, timedelta

import pytest
from openpyxl import load_workbook

from qodalis_server_reports import export_file_name
from qodalis_server_reports_xlsx import XLSX_CONTENT_TYPE, number_format, sheet_name, xlsx_exporter
from qodalis_server_reports_xlsx import plugin as xlsx_plugin

DEF = {
    "id": "sales",
    "title": "Sales report",
    "description": "Per plan",
    "origin": "code",
    "version": 1,
    "parameters": [
        {"key": "range", "label": "Range", "type": "dateRange"},
        {"key": "plan", "label": "Plan", "type": "string"},
    ],
    "datasets": [
        {"id": "orders", "source": {"provider": "code", "source": "h"}},
        {"id": "a/b:c*d?[e]\\f-this-name-is-far-too-long", "source": {"provider": "code", "source": "h"}},
        {"id": "Summary", "source": {"provider": "code", "source": "h"}},
        {"id": "broken", "source": {"provider": "code", "source": "h"}},
    ],
    "blocks": [
        {"id": "total", "type": "stat", "dataset": "orders", "value": "amount", "aggregate": "sum", "label": "Revenue"},
        {"id": "trend", "type": "chart", "dataset": "orders", "title": "Revenue per day", "chart": {"kind": "line", "x": "at", "series": [{"column": "amount"}]}},
    ],
}

RUN = {
    "id": "r1",
    "reportId": "sales",
    "reportVersion": 1,
    "reportTitle": "Sales report",
    "params": {"range": {"from": "2026-12-01T00:00:00Z", "to": "2026-12-08T00:00:00Z"}, "plan": "pro"},
    "timeZone": "Europe/Chisinau",
    "status": "partial",
    "startedAt": "2026-12-19T10:30:00Z",
    "duration": 12,
    "trigger": "manual",
    "datasets": {
        # Deliberately not the definition's order: the workbook follows the definition
        "broken": {"columns": [], "rows": [], "rowCount": 0, "truncated": False, "error": {"code": "dataset_failed", "message": 'relation "x" does not exist'}},
        "Summary": {"columns": [{"key": "x", "type": "string"}], "rows": [], "rowCount": 0, "truncated": False},
        "a/b:c*d?[e]\\f-this-name-is-far-too-long": {"columns": [{"key": "x", "type": "string"}], "rows": [["v"]], "rowCount": 1, "truncated": False},
        "orders": {
            "columns": [
                {"key": "id", "label": "Id", "type": "integer"},
                {"key": "note", "label": "Note", "type": "string"},
                {"key": "amount", "label": "Amount", "type": "number", "format": "currency", "currency": "EUR"},
                {"key": "fee", "label": "Fee", "type": "number", "format": "currency", "currencyColumn": "cur"},
                {"key": "cur", "type": "string", "hidden": True},
                {"key": "rate", "label": "Rate", "type": "number", "format": "percent"},
                {"key": "paid", "label": "Paid", "type": "boolean"},
                {"key": "day", "label": "Day", "type": "date"},
                {"key": "at", "label": "At", "type": "datetime"},
                {"key": "took", "label": "Took", "type": "duration"},
                {"key": "size", "label": "Size", "type": "integer", "format": "bytes"},
            ],
            "rows": [
                [1, "=1+1", 12.5, 3, "USD", 25, True, "2026-12-14", "2026-12-14T22:30:00Z", 3_723_000, 2048],
                [2, None, None, 1.25, "SEK", None, False, None, None, None, None],
            ],
            "rowCount": 2,
            "truncated": False,
        },
    },
    "charts": {},
    "stats": {"total": {"value": 12.5, "previous": 10, "change": 0.25}},
    "texts": {},
    "files": [],
}


async def open_book(run=RUN, definition=DEF):
    data = await xlsx_exporter.export(run, definition, {})
    return load_workbook(io.BytesIO(data))


def test_describes_itself():
    assert xlsx_exporter.format == "xlsx"
    assert xlsx_exporter.extension == "xlsx"
    assert xlsx_exporter.content_type == XLSX_CONTENT_TYPE
    assert export_file_name(RUN, xlsx_exporter.extension) == "sales-2026-12-19-1230.xlsx"


async def test_summary_first_then_a_sheet_per_dataset_in_definition_order_with_unique_names():
    wb = await open_book()
    names = wb.sheetnames
    assert names[0] == "Summary"
    assert names[1] == "orders"
    assert names[2] == "a_b_c_d__e__f-this-name-is-far-"
    assert len(names[2]) <= 31
    assert names[3] == "Summary_2"
    assert names[4] == "broken"


def test_sheet_name_rules():
    used = set()
    assert sheet_name("'x[1]:y*z?/\\'", used) == "x_1__y_z___"
    assert sheet_name("ABC", used) == "ABC"
    assert sheet_name("abc", used) == "abc_2"
    assert sheet_name("", used) == "Sheet"
    assert len(sheet_name("x" * 40, used)) == 31
    assert len(sheet_name("x" * 40, used)) == 31
    assert len(used) == 6


async def test_header_is_bold_frozen_and_filtered_hidden_columns_skipped():
    ws = (await open_book())["orders"]
    header = [c.value for c in ws[1]]
    assert header == ["Id", "Note", "Amount", "Fee", "Rate", "Paid", "Day", "At", "Took", "Size"]
    assert ws.cell(row=1, column=1).font.bold is True
    assert ws.freeze_panes == "A2"
    assert ws.auto_filter.ref == "A1:J1"
    assert ws.max_column == 10
    assert ws.column_dimensions["B"].width >= 8


async def test_typed_cells():
    ws = (await open_book())["orders"]
    r = {c.column: c for c in ws[2]}
    assert r[1].value == 1 and r[1].data_type == "n"
    # A string starting with "=" is text, never a formula
    assert r[2].value == "=1+1" and r[2].data_type == "s"
    assert r[3].value == 12.5
    assert r[5].value == 25
    assert r[6].value is True and r[6].data_type == "b"
    # A date: the day; a datetime: the wall clock of Europe/Chisinau (UTC+2 in December)
    assert r[7].value == datetime(2026, 12, 14)
    assert r[8].value == datetime(2026, 12, 15, 0, 30)
    # 1h 2m 3s as a day fraction with [h]:mm:ss
    assert r[9].value == timedelta(hours=1, minutes=2, seconds=3)
    assert r[10].value == 2048
    empty = {c.column: c for c in ws[3]}
    assert empty[3].value is None
    assert empty[6].value is False


async def test_number_formats_follow_the_column_format():
    ws = (await open_book())["orders"]
    r = {c.column: c for c in ws[2]}
    assert r[1].number_format == "#,##0"
    assert r[3].number_format == '#,##0.00 "EUR"'
    assert r[4].number_format == '#,##0.00 "USD"'
    assert ws.cell(row=3, column=4).number_format == '#,##0.00 "SEK"'
    assert r[5].number_format == '#,##0.0"%"'
    assert r[7].number_format == "yyyy-mm-dd"
    assert r[8].number_format == "yyyy-mm-dd hh:mm"
    assert r[9].number_format == "[h]:mm:ss"
    assert r[10].number_format == "#,##0"
    assert number_format({"type": "number", "decimals": 3}) == "#,##0.000"
    assert number_format({"type": "number"}) == "General"
    assert number_format({"type": "string"}) is None


async def test_a_failed_dataset_is_a_sheet_with_its_error():
    ws = (await open_book())["broken"]
    assert ws["A2"].value == 'relation "x" does not exist'
    assert ws["B2"].value == "dataset_failed"


async def test_summary_has_title_run_time_parameters_stats_and_the_charts_note():
    ws = (await open_book())["Summary"]
    rows = {str(row[0].value): row for row in ws.iter_rows() if row[0].value is not None}
    assert ws["A1"].value == "Sales report"
    assert rows["Run time"][1].value == datetime(2026, 12, 19, 12, 30)
    assert rows["Time zone"][1].value == "Europe/Chisinau"
    assert rows["Status"][1].value == "partial"
    assert rows["Range"][1].value == "2026-12-01 02:00 → 2026-12-08 02:00"
    assert rows["Plan"][1].value == "pro"
    assert rows["Revenue"][1].value == 12.5
    assert rows["Revenue"][2].value == 0.25
    assert rows["Revenue"][2].number_format == "0.0%"
    note = next(k for k in rows if k.startswith("The chart is not drawn"))
    assert "Revenue per day" in note


async def test_integers_sent_as_text_above_2_pow_53_stay_text():
    run = {**RUN, "datasets": {"t": {"columns": [{"key": "n", "type": "integer"}], "rows": [["9007199254740993"], ["42"]], "rowCount": 2, "truncated": False}}}
    definition = {**DEF, "datasets": [{"id": "t", "source": {"provider": "code", "source": "h"}}]}
    ws = (await open_book(run, definition))["t"]
    assert ws["A2"].value == "9007199254740993" and ws["A2"].data_type == "s"
    assert ws["A3"].value == 42


async def test_a_formula_string_in_a_title_parameter_or_header_stays_text():
    run = {**RUN, "reportTitle": "=HYPERLINK(1)", "params": {"plan": "=1+1"}, "datasets": {"t": {"columns": [{"key": "=x", "type": "string"}], "rows": [], "rowCount": 0, "truncated": False}}}
    definition = {**DEF, "datasets": [{"id": "t", "source": {"provider": "code", "source": "h"}}]}
    wb = await open_book(run, definition)
    assert wb["Summary"]["A1"].data_type == "s"
    assert wb["t"]["A1"].data_type == "s" and wb["t"]["A1"].value == "=x"


class FakeReports:
    def __init__(self):
        self.added = []

    def add_exporter(self, exporter):
        self.added.append(exporter)


class FakeServices:
    def __init__(self, reports=None):
        self._reports = reports

    def get(self, name):
        return self._reports if name == "reports" else None


class FakeContext:
    def __init__(self, reports=None):
        self.services = FakeServices(reports)


async def test_the_plugin_entry_adds_its_exporter_to_the_reports_service():
    reports = FakeReports()
    await xlsx_plugin.create_plugin(FakeContext(reports))
    assert reports.added == [xlsx_exporter]
    assert xlsx_plugin.order == 71
    assert xlsx_plugin.plugin.id == "reports-xlsx"
    assert xlsx_plugin.plugin.requires == {"reports": "*"}


async def test_the_plugin_entry_fails_clearly_without_the_reports_service():
    with pytest.raises(RuntimeError, match="reports plugin is not loaded"):
        await xlsx_plugin.create_plugin(FakeContext())
