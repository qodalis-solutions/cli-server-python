"""The run engine (ported from the Node reference tests)."""

import asyncio
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal

import pytest

from qodalis_server_reports import (
    ReportError,
    bind_params,
    infer_column_type,
    normalize_dataset,
    parse_instant,
    previous_range,
    run_report,
    wire_value,
)

NOW = parse_instant("2026-12-19T10:30:00Z", "UTC")


def definition():
    return {
        "id": "sales",
        "title": "Sales",
        "origin": "code",
        "version": 3,
        "parameters": [
            {"key": "range", "label": "Range", "type": "dateRange", "default": "last-7-days"},
            {"key": "channel", "label": "Channel", "type": "string"},
        ],
        "datasets": [
            {"id": "daily", "source": {"provider": "code", "source": "h"}},
            {"id": "top", "source": {"provider": "data-explorer", "source": "main", "query": "select ..."}, "params": {"start": "range.from", "end": "range.to"}},
        ],
        "blocks": [
            {"id": "total", "type": "stat", "dataset": "daily", "value": "amount", "aggregate": "sum", "compare": "previous-period", "sparkline": {"x": "day"}},
            {"id": "trend", "type": "chart", "dataset": "daily", "chart": {"kind": "bar", "x": "day", "bucket": "day", "series": [{"column": "amount"}]}},
            {"id": "note", "type": "text", "markdown": "Rows: {{ datasets.daily.rowCount }} on {{ run.startedAt | date:'yyyy-MM-dd' }} from {{ params.range.from | date:'yyyy-MM-dd' }}"},
        ],
    }


def rows_for(frm):
    t = parse_instant(frm, "UTC")
    from qodalis_server_reports import iso

    return [[iso(t + 3_600_000), 10], [iso(t + 86_400_000 + 3_600_000), 5]]


async def test_runs_datasets_computes_stats_previous_period_sparklines_charts_and_texts():
    calls = []

    def execute_dataset(ds, bound, signal, context):
        calls.append({"id": ds["id"], "bound": bound})
        if ds["id"] == "top":
            return {"columns": ["k", "v"], "rows": [["a", 1]]}
        frm = str(bound["range_from"])
        return {"columns": ["day", "amount"], "rows": [[r[0], r[1] / 2 if frm < "2026-12-13" else r[1]] for r in rows_for(frm)]}

    run = await run_report(definition=definition(), params={}, time_zone="UTC", user="ann", trigger="api", now=NOW, max_rows=100, timeout_ms=5000, execute_dataset=execute_dataset)

    assert run["status"] == "completed"
    assert run["reportId"] == "sales"
    assert run["reportVersion"] == 3
    assert run["user"] == "ann"
    assert run["trigger"] == "api"
    assert run["startedAt"] == "2026-12-19T10:30:00.000Z"
    assert run["params"] == {"range": {"from": "2026-12-13T00:00:00.000Z", "to": "2026-12-20T00:00:00.000Z"}, "channel": None}
    assert run["datasets"]["daily"]["columns"] == [{"key": "day", "type": "datetime"}, {"key": "amount", "type": "integer"}]
    assert run["stats"]["total"]["value"] == 15
    assert run["stats"]["total"]["previous"] == 7.5
    assert run["stats"]["total"]["change"] == 1
    assert run["stats"]["total"]["sparkline"] == [10, 5, 0, 0, 0, 0, 0]
    assert len(run["charts"]["trend"]["categories"]) == 7
    assert run["charts"]["trend"]["series"][0]["values"] == [10, 5, 0, 0, 0, 0, 0]
    assert run["texts"]["note"] == "Rows: 2 on 2026-12-19 from 2026-12-13"

    # the dateRange is bound as range_from/range_to, mapped names are added, the compare run uses the shifted range
    top = next(c for c in calls if c["id"] == "top")
    expected = {"range_from": "2026-12-13T00:00:00.000Z", "range_to": "2026-12-20T00:00:00.000Z", "start": "2026-12-13T00:00:00.000Z", "end": "2026-12-20T00:00:00.000Z", "channel": None}
    assert expected.items() <= top["bound"].items()
    daily = [c for c in calls if c["id"] == "daily"]
    assert len(daily) == 2
    assert daily[1]["bound"]["range_from"] == "2026-12-06T00:00:00.000Z"
    assert daily[1]["bound"]["range_to"] == "2026-12-13T00:00:00.000Z"


async def test_a_failing_dataset_makes_the_run_partial_all_failing_makes_it_failed():
    def execute(ds, bound, signal, context):
        if ds["id"] == "top":
            raise ReportError(400, "unknown_column", "no such column", {})
        return {"columns": ["day", "amount"], "rows": []}

    partial = await run_report(definition=definition(), now=NOW, max_rows=10, timeout_ms=5000, execute_dataset=execute)
    assert partial["status"] == "partial"
    assert partial["datasets"]["top"]["error"] == {"code": "unknown_column", "message": "no such column"}
    assert "error" not in partial["datasets"]["daily"]

    async def boom(ds, bound, signal, context):
        raise RuntimeError("boom")

    failed = await run_report(definition=definition(), now=NOW, max_rows=10, timeout_ms=5000, execute_dataset=boom)
    assert failed["status"] == "failed"
    assert failed["datasets"]["daily"]["error"] == {"code": "dataset_failed", "message": "boom"}
    assert failed["stats"]["total"] == {"value": None}
    assert "trend" not in failed["charts"]


async def test_runs_at_most_4_datasets_at_once():
    d = definition()
    d["datasets"] = [{"id": f"d{i}", "source": {"provider": "code", "source": "h"}} for i in range(10)]
    d["blocks"] = []
    state = {"active": 0, "peak": 0}

    async def execute(ds, bound, signal, context):
        state["active"] += 1
        state["peak"] = max(state["peak"], state["active"])
        await asyncio.sleep(0.01)
        state["active"] -= 1
        return {"columns": ["a"], "rows": [[1]]}

    await run_report(definition=d, now=NOW, max_rows=10, timeout_ms=5000, execute_dataset=execute)
    assert state["peak"] == 4


async def test_the_overall_timeout_aborts_the_datasets_that_did_not_finish():
    d = definition()
    d["blocks"] = []
    seen = {"aborted": False}

    async def execute(ds, bound, signal, context):
        try:
            await asyncio.sleep(2)
        finally:
            seen["aborted"] = signal.aborted
        return {"columns": ["a"], "rows": []}

    run = await run_report(definition=d, now=NOW, max_rows=10, timeout_ms=40, execute_dataset=execute)
    await asyncio.sleep(0)
    assert seen["aborted"] is True
    assert run["status"] == "failed"
    assert run["datasets"]["daily"]["error"]["code"] == "timeout"
    assert run["datasets"]["top"]["error"]["code"] == "timeout"


async def test_a_handler_can_watch_the_signal():
    d = definition()
    d["blocks"] = []
    seen = []

    async def execute(ds, bound, signal, context):
        await signal.wait()
        seen.append(ds["id"])
        return {"columns": ["a"], "rows": []}

    run = await run_report(definition=d, now=NOW, max_rows=10, timeout_ms=30, execute_dataset=execute)
    assert run["status"] == "failed"
    await asyncio.sleep(0.01)
    assert sorted(seen) == ["daily", "top"]


async def test_caps_rows_at_max_rows_and_marks_the_dataset_truncated():
    d = definition()
    d["blocks"] = []
    run = await run_report(definition=d, now=NOW, max_rows=3, timeout_ms=5000, execute_dataset=lambda *a: {"columns": ["n"], "rows": [[1], [2], [3], [4], [5]]})
    assert run["datasets"]["daily"]["rows"] == [[1], [2], [3]]
    assert run["datasets"]["daily"]["rowCount"] == 3
    assert run["datasets"]["daily"]["truncated"] is True


async def test_rejects_an_invalid_parameter_before_running_anything():
    ran = []

    def execute(*a):
        ran.append(1)
        return {"rows": []}

    with pytest.raises(ReportError) as info:
        await run_report(definition=definition(), params={"range": "someday"}, now=NOW, max_rows=10, timeout_ms=1000, execute_dataset=execute)
    assert info.value.code == "invalid_parameter"
    assert ran == []


async def test_a_template_error_in_a_text_block_does_not_fail_the_run():
    d = definition()
    d["blocks"] = [{"id": "note", "type": "text", "markdown": "{{ broken"}]
    run = await run_report(definition=d, now=NOW, max_rows=10, timeout_ms=1000, execute_dataset=lambda *a: {"columns": ["a"], "rows": []})
    assert run["status"] == "completed"
    assert run["texts"]["note"].startswith("[template error")


async def test_accepts_a_datetime_for_now_and_a_run_id():
    d = definition()
    d["blocks"] = []
    run = await run_report(definition=d, now=datetime(2026, 12, 19, 10, 30, tzinfo=timezone.utc), run_id="r1", max_rows=10, timeout_ms=1000, execute_dataset=lambda *a: {"columns": ["a"], "rows": []})
    assert run["id"] == "r1"
    assert run["startedAt"] == "2026-12-19T10:30:00.000Z"
    assert "user" not in run


def test_bind_params_flattens_ranges_and_applies_mappings():
    resolved = {"range": {"from": "A", "to": "B"}, "channel": "web"}
    assert bind_params(definition(), {"params": {"s": "range.from", "c": "channel"}}, resolved) == {"range_from": "A", "range_to": "B", "channel": "web", "s": "A", "c": "web"}


def test_previous_range_shifts_back_by_its_own_length():
    assert previous_range({"from": "2026-12-08T00:00:00.000Z", "to": "2026-12-10T00:00:00.000Z"}) == {"from": "2026-12-06T00:00:00.000Z", "to": "2026-12-08T00:00:00.000Z"}


def test_infers_column_types_from_the_first_values():
    assert infer_column_type([1, 2, None]) == "integer"
    assert infer_column_type([1, 2.5]) == "number"
    assert infer_column_type([3.0, 4]) == "integer"
    assert infer_column_type([True, False]) == "boolean"
    assert infer_column_type(["2026-12-01", "2026-12-02"]) == "date"
    assert infer_column_type(["2026-12-01T10:00:00Z"]) == "datetime"
    assert infer_column_type(["2026-12-01", "x"]) == "string"
    assert infer_column_type(["1", "2"]) == "string"
    assert infer_column_type([None, None]) == "string"


def test_normalizes_object_rows_declared_types_win_wire_values():
    ds = {"id": "d", "source": {"provider": "code", "source": "h"}, "columns": [{"key": "n", "type": "number", "label": "N", "format": "currency"}]}
    r = normalize_dataset(ds, {"rows": [{"n": 1, "when": datetime(2026, 12, 1, tzinfo=timezone.utc), "big": 2**60, "none": None}]}, 10)
    assert r["columns"] == [{"key": "n", "type": "number", "label": "N", "format": "currency"}, {"key": "when", "type": "datetime"}, {"key": "big", "type": "string"}, {"key": "none", "type": "string"}]
    assert r["rows"] == [[1, "2026-12-01T00:00:00.000Z", "1152921504606846976", None]]
    assert wire_value(float("nan")) is None
    assert wire_value(float("inf")) is None


def test_wire_values_of_python_types():
    assert wire_value(Decimal("12.50")) == 12.5
    assert wire_value(Decimal("5.00")) == 5
    assert type(wire_value(Decimal("5.00"))) is int
    assert wire_value(date(2026, 12, 1)) == "2026-12-01"
    assert wire_value(datetime(2026, 12, 1, 10, 30, 15, 123456)) == "2026-12-01T10:30:15.123Z"
    assert wire_value(datetime(2026, 12, 1, 12, 0, tzinfo=timezone(timedelta(hours=2)))) == "2026-12-01T10:00:00.000Z"
    assert wire_value(b"hi") == "aGk="
    assert wire_value(True) is True
    assert wire_value(3.0) == 3 and type(wire_value(3.0)) is int
