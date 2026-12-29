"""The exporters (ported from the Node reference tests): csv, json, html, svg, zip and the markdown subset."""

import json
import re
import zipfile
import io
from datetime import datetime, timezone

import pytest

from qodalis_server_reports import (
    BUILTIN_EXPORTERS,
    ReportError,
    csv_exporter,
    csv_file_name,
    csv_text,
    export_file_name,
    guard_formula,
    html_exporter,
    json_exporter,
    parse_instant,
    render_markdown,
    run_report,
    svg_exporter,
    unzip_store,
    zip_store,
)
from qodalis_server_reports.exporters import crc32

NOW = parse_instant("2026-12-19T10:30:00Z", "UTC")

DEF = {
    "id": "ratebell.users",
    "title": "Users <report>",
    "description": "Who signs up",
    "origin": "code",
    "version": 1,
    "parameters": [{"key": "range", "label": "Range", "type": "dateRange", "default": "last-7-days"}],
    "datasets": [
        {"id": "signups", "source": {"provider": "code", "source": "h"}, "columns": [{"key": "day", "type": "datetime", "label": "Day"}, {"key": "n", "type": "integer", "label": "Sign-ups"}, {"key": "secret", "type": "string", "hidden": True}]},
        {"id": "plans", "source": {"provider": "code", "source": "h"}},
    ],
    "blocks": [
        {"id": "total", "type": "stat", "dataset": "signups", "value": "n", "aggregate": "sum", "title": "Total", "compare": "previous-period"},
        {"id": "trend", "type": "chart", "dataset": "signups", "title": "Sign-ups", "width": 8, "chart": {"kind": "line", "x": "day", "bucket": "day", "series": [{"column": "n"}]}},
        {"id": "plan", "type": "chart", "dataset": "plans", "chart": {"kind": "donut", "x": "plan", "series": [{"column": "count"}]}},
        {"id": "table", "type": "table", "dataset": "plans", "totals": ["count"], "sort": {"column": "count", "desc": True}},
        {"id": "note", "type": "text", "markdown": "# Notes\n\nSee [the docs](https://example.com/docs) for **bold** and *italic* with `code` <script>alert(1)</script>.\n\n- one\n- two"},
    ],
}


def _execute(ds, bound, signal, context):
    if ds["id"] == "signups":
        return {"columns": ["day", "n", "secret"], "rows": [["2026-12-14T08:00:00Z", 3, "x"], ["2026-12-16T08:00:00Z", 5, "y"]]}
    return {"columns": ["plan", "count"], "rows": [["free", 10], ['pro, "plus"', 4], ["team", 2]]}


async def make_run():
    return await run_report(definition=DEF, now=NOW, max_rows=100, timeout_ms=5000, execute_dataset=_execute)


async def test_file_names_are_report_id_stamp_ext_in_the_run_time_zone():
    r = await make_run()
    assert export_file_name(r, "csv") == "ratebell.users-2026-12-19-1030.csv"
    assert export_file_name({**r, "timeZone": "Europe/Chisinau"}, "html") == "ratebell.users-2026-12-19-1230.html"
    assert export_file_name(r, "svg", "trend") == "ratebell.users-trend-2026-12-19-1030.svg"
    assert csv_file_name(r, {}) == "ratebell.users-2026-12-19-1030.zip"
    assert csv_file_name(r, {"dataset": "plans"}) == "ratebell.users-plans-2026-12-19-1030.csv"


def test_builtin_exporters():
    assert [e.format for e in BUILTIN_EXPORTERS] == ["csv", "json", "html", "svg"]


async def test_csv_one_dataset_bom_header_of_labels_rfc4180_quoting_hidden_columns_skipped():
    r = await make_run()
    text = csv_exporter.export(r, DEF, {"dataset": "plans"}).decode("utf-8")
    assert text == '﻿plan,count\r\nfree,10\r\n"pro, ""plus""",4\r\nteam,2\r\n'
    signups = csv_exporter.export(r, DEF, {"dataset": "signups"}).decode("utf-8")
    assert signups == "﻿Day,Sign-ups\r\n2026-12-14T08:00:00Z,3\r\n2026-12-16T08:00:00Z,5\r\n"


async def test_csv_semicolon_separator():
    r = await make_run()
    text = csv_exporter.export(r, DEF, {"dataset": "plans", "separator": "semicolon"}).decode("utf-8")
    assert text == '﻿plan;count\r\nfree;10\r\n"pro, ""plus""";4\r\nteam;2\r\n'


async def test_csv_every_dataset_a_zip_with_one_csv_each():
    r = await make_run()
    data = csv_exporter.export(r, DEF, {})
    files = unzip_store(data)
    assert [n for n, _ in files] == ["signups.csv", "plans.csv"]
    assert "team,2" in files[1][1].decode("utf-8")
    assert csv_exporter.describe(r, {})["extension"] == "zip"
    # a real zip reader opens it too
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        assert z.namelist() == ["signups.csv", "plans.csv"]
        assert z.testzip() is None


async def test_csv_skips_failed_datasets_in_the_zip():
    async def execute(ds, bound, signal, context):
        if ds["id"] == "plans":
            raise RuntimeError("down")
        return _execute(ds, bound, signal, context)

    r = await run_report(definition=DEF, now=NOW, max_rows=10, timeout_ms=1000, execute_dataset=execute)
    # one usable dataset left: a plain CSV
    assert csv_exporter.describe(r, {})["extension"] == "csv"
    assert csv_exporter.export(r, DEF, {}).decode("utf-8").startswith("﻿Day,Sign-ups")


async def test_csv_rejects_an_unknown_dataset_and_a_bad_separator():
    r = await make_run()
    with pytest.raises(ReportError):
        csv_exporter.export(r, DEF, {"dataset": "nope"})
    with pytest.raises(ReportError) as info:
        csv_exporter.export(r, DEF, {"dataset": "plans", "separator": "tab"})
    assert info.value.code == "invalid_parameter"


def test_csv_formula_injection_guard():
    cols = [{"key": "t", "type": "string"}, {"key": "n", "type": "number"}]
    rows = [["=1+1", -5], ["+x", 1], ["-y", 2], ["@s", 3], ["\tx", 4], ["\rx", 5], ["safe", 6], ["a=b", 7]]
    lines = csv_text(cols, rows).split("\r\n")
    assert lines[1:] == ["'=1+1,-5", "'+x,1", "'-y,2", "'@s,3", "'\tx,4", "\"'\rx\",5", "safe,6", "a=b,7", ""]
    assert guard_formula("-5", "number") == "-5"
    assert guard_formula("-5", "string") == "'-5"
    assert guard_formula(-5, "string") == -5


def test_csv_values_print_like_javascript():
    cols = [{"key": "a", "type": "number"}, {"key": "b", "type": "boolean"}, {"key": "c", "type": "string"}]
    assert csv_text(cols, [[5.0, True, None], [0.1, False, {"k": [1, 2]}]]) == 'a,b,c\r\n5,true,\r\n0.1,false,"{""k"":[1,2]}"\r\n'


def test_zip_round_trips_files_with_the_right_crc_and_utf8_names():
    files = [("a.txt", b"hello"), ("țară/日本.csv", "x,y\r\n1,2".encode()), ("empty", b"")]
    out = unzip_store(zip_store(files))
    assert out == files
    assert crc32(b"123456789") == 0xCBF43926


def test_zip_dos_time_is_the_given_date():
    z = zip_store([("a", b"x")], datetime(2026, 12, 19, 10, 30, 12, tzinfo=timezone.utc))
    with zipfile.ZipFile(io.BytesIO(z)) as zf:
        assert zf.infolist()[0].date_time == (2026, 12, 19, 10, 30, 12)


async def test_json_is_the_run():
    r = await make_run()
    assert json.loads(json_exporter.export(r, DEF, {}).decode()) == json.loads(json.dumps(r))


async def test_html_is_one_self_contained_page():
    html = html_exporter.export(await make_run(), DEF, {}).decode("utf-8")
    assert not re.search(r"""(?:src|href)\s*=\s*["']?\s*(?:https?:)?//""", html, re.I)
    assert not re.search(r"(?:src|href)\s*=", html, re.I)
    assert not re.search(r"<link\b|<script\b|@import|url\(", html, re.I)
    assert "xmlns" not in html
    assert html.startswith("<!doctype html>")


async def test_html_shows_the_title_parameters_run_time_stats_tables_charts_and_text():
    html = html_exporter.export(await make_run(), DEF, {}).decode("utf-8")
    assert "<title>Users &lt;report&gt;</title>" in html
    assert "<h1>Users &lt;report&gt;</h1>" in html
    assert "<b>Range:</b>" in html
    assert "2026-12-19 10:30 (UTC)" in html
    assert 'class="value">8<' in html
    assert len(re.findall(r"<svg", html)) == 2
    assert "<table>" in html
    assert "pro, &quot;plus&quot;" in html
    assert "<tfoot>" in html
    assert ">16<" in html
    assert "@media print" in html
    assert "grid-column:span 8" in html
    assert html.index(">free<") < html.index(">team<")


async def test_html_hides_hidden_columns_in_tables():
    d = {**DEF, "blocks": [{"id": "all", "type": "table", "dataset": "signups"}]}
    html = html_exporter.export(await make_run(), d, {}).decode("utf-8")
    assert "Sign-ups" in html
    assert ">secret<" not in html
    assert ">x<" not in html


async def test_html_renders_markdown_safely():
    html = html_exporter.export(await make_run(), DEF, {}).decode("utf-8")
    assert "<h1>Notes</h1>" in html
    assert "<strong>bold</strong>" in html
    assert "<em>italic</em>" in html
    assert "<code>code</code>" in html
    assert "<li>one</li>" in html
    assert "the docs (https://example.com/docs)" in html
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in html
    assert "<script" not in html


async def test_html_shows_dataset_errors_and_still_renders():
    async def execute(ds, bound, signal, context):
        if ds["id"] == "plans":
            raise RuntimeError("db down <x>")
        return {"columns": ["day", "n", "secret"], "rows": []}

    r = await run_report(definition=DEF, now=NOW, max_rows=10, timeout_ms=1000, execute_dataset=execute)
    html = html_exporter.export(r, DEF, {}).decode("utf-8")
    assert "db down &lt;x&gt;" in html
    assert r["status"] == "partial"


async def test_svg_exports_one_chart_block():
    svg = svg_exporter.export(await make_run(), DEF, {"block": "trend"}).decode("utf-8")
    assert svg.startswith("<?xml")
    assert "<svg xmlns=" in svg
    assert ">Sign-ups</text>" in svg


async def test_svg_needs_a_block_when_there_are_several_charts_and_a_chart_block():
    r = await make_run()
    with pytest.raises(ReportError) as a:
        svg_exporter.export(r, DEF, {})
    assert a.value.code == "invalid_parameter"
    with pytest.raises(ReportError) as b:
        svg_exporter.export(r, DEF, {"block": "table"})
    assert b.value.code == "not_found"
    with pytest.raises(ReportError) as c:
        svg_exporter.export(r, DEF, {"block": "zzz"})
    assert c.value.code == "not_found"


def test_markdown_paragraphs_ordered_lists_fences_and_headings():
    assert render_markdown("a\nb\n\n1. x\n2. y\n\n```\n<b>\n```\n\n### H") == "<p>a b</p>\n<ol><li>x</li><li>y</li></ol>\n<pre><code>&lt;b&gt;</code></pre>\n<h3>H</h3>"


def test_markdown_does_not_treat_intra_word_underscores_as_emphasis():
    assert render_markdown("snake_case_name") == "<p>snake_case_name</p>"
