"""The shared vectors of the reports plugin (2026-12-19-reports-vectors.json): the same file runs on the three servers."""

import json
from pathlib import Path

import pytest

from qodalis_server_reports import (
    ReportError,
    compile_query,
    compute_chart_data,
    csv_text,
    nice_range,
    nice_scale,
    parse_instant,
    resolve_params,
    resolve_preset,
)

VECTORS = json.loads((Path(__file__).parent / "fixtures" / "reports" / "2026-12-19-reports-vectors.json").read_text("utf-8"))
SECTIONS = ["presets", "dateRanges", "chartData", "builder", "csv", "niceScale", "niceRange"]


def test_has_at_least_80_cases():
    assert sum(len(VECTORS[k]) for k in SECTIONS) >= 80


@pytest.mark.parametrize("case", VECTORS["dateRanges"], ids=lambda c: c["name"])
def test_date_ranges(case):
    definition = {"parameters": [{"key": "range", "label": "Range", "type": "dateRange"}]}
    now = parse_instant("2026-12-19T10:30:00Z", "UTC")
    assert resolve_params(definition, {"range": case["value"]}, case["timeZone"], now)["range"] == case["expected"]


@pytest.mark.parametrize("case", VECTORS["presets"], ids=lambda c: c["name"])
def test_presets(case):
    assert resolve_preset(case["preset"], parse_instant(case["now"], "UTC"), case["timeZone"]) == case["expected"]


@pytest.mark.parametrize("case", VECTORS["chartData"], ids=lambda c: c["name"])
def test_chart_data(case):
    got = compute_chart_data(case["chart"], {"columns": case["columns"], "rows": case["rows"]}, case["timeZone"], case.get("range"))
    assert got == case["expected"]


@pytest.mark.parametrize("case", VECTORS["builder"], ids=lambda c: c["name"])
def test_builder(case):
    def run():
        return compile_query(case["model"], case["dialect"], VECTORS["schemas"][case["schema"]], case.get("params") or {}, **({"max_rows": case["maxRows"]} if "maxRows" in case else {}))

    expected = case["expected"]
    if "error" in expected:
        with pytest.raises(ReportError) as info:
            run()
        e = info.value
        assert e.code == expected["error"]["code"]
        if expected["error"].get("column"):
            assert e.extra["column"] == expected["error"]["column"]
        if expected["error"].get("parameter"):
            assert e.extra["parameter"] == expected["error"]["parameter"]
    else:
        assert run() == expected


@pytest.mark.parametrize("case", VECTORS["csv"], ids=lambda c: c["name"])
def test_csv(case):
    assert csv_text(case["columns"], case["rows"], ";" if case.get("separator") == "semicolon" else ",") == case["expected"]


@pytest.mark.parametrize("case", VECTORS["niceScale"], ids=lambda c: f"niceScale({c['value']}{', integer' if c['integer'] else ''})")
def test_nice_scale(case):
    assert nice_scale(case["value"], case["integer"]) == case["expected"]


@pytest.mark.parametrize("case", VECTORS["niceRange"], ids=lambda c: f"niceRange({c['min']}, {c['max']}{', integer' if c['integer'] else ''})")
def test_nice_range(case):
    assert nice_range(case["min"], case["max"], case["integer"]) == case["expected"]
