"""The dates of the tasks plugin (spec section 17): due dates as typed, the calendar days of the tasks time zone, the bounds of the due filters
and of My work, and the windows of the daily reminders, judged at moments around midnight in four zones (New York, west of UTC; Chisinau; UTC;
Kiritimati, UTC+14).  Ports of the pure parts of Node's tasks-due-days and tasks-reminders tests."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from qodalis_server_tasks.when import (
    OVERDUE_DAYS,
    SOON_DAYS,
    add_days,
    day_bounds,
    day_marker,
    is_time_zone,
    iso_day,
    local_day,
    parse_due_text,
    reminder_kind,
    reminder_windows,
    reset_server_time_zone,
    server_time_zone,
    start_of_local_day,
)


def at(text: str) -> datetime:
    return datetime.fromisoformat(text.replace("Z", "+00:00"))


# The same stored day and the same instant, judged in four zones: (zone, instant, the day in that zone)
MOMENTS = [
    ("America/New_York", "2026-12-29T03:00:00.000Z", "2026-12-28"),
    ("America/New_York", "2026-12-29T06:00:00.000Z", "2026-12-29"),
    ("Europe/Chisinau", "2026-12-28T21:30:00.000Z", "2026-12-28"),
    ("Europe/Chisinau", "2026-12-28T22:30:00.000Z", "2026-12-29"),
    ("UTC", "2026-12-28T23:59:59.000Z", "2026-12-28"),
    ("UTC", "2026-12-29T00:00:00.000Z", "2026-12-29"),
    ("Pacific/Kiritimati", "2026-12-28T09:59:00.000Z", "2026-12-28"),
    ("Pacific/Kiritimati", "2026-12-28T10:00:00.000Z", "2026-12-29"),
]


def shifted(today: str, offset: int) -> str:
    return (datetime.fromisoformat(today) + timedelta(days=offset)).strftime("%Y-%m-%d")


@pytest.mark.parametrize("zone,now,today", MOMENTS)
def test_the_day_of_a_moment_is_the_day_in_the_zone_not_in_utc(zone, now, today):
    day = local_day(at(now), zone)
    assert iso_day(day) == today
    assert day_bounds(at(now), zone)["today"] == today
    assert reminder_windows(at(now), zone)["today"] == today


@pytest.mark.parametrize("zone,now,today", MOMENTS)
def test_overdue_today_week_and_my_work_count_the_day_of_the_zone(zone, now, today):
    """The classification of Node's tasks-due-days test: days -1, 0, 1, 3, 4, 6, 7 from today."""
    b = day_bounds(at(now), zone)
    stored = {offset: day_marker(shifted(today, offset)) for offset in (-1, 0, 1, 3, 4, 6, 7)}
    overdue = [o for o, d in stored.items() if d < b["startOfToday"]]
    due_today = [o for o, d in stored.items() if b["startOfToday"] <= d < b["endOfToday"]]
    week = [o for o, d in stored.items() if b["startOfToday"] <= d < b["endOfWeek"]]
    my_work = [o for o, d in stored.items() if d < b["dueBefore"]]
    assert overdue == [-1]
    assert due_today == [0]
    assert week == [0, 1, 3, 4, 6]
    assert my_work == [-1, 0, 1, 3]


@pytest.mark.parametrize("zone,now,today", MOMENTS)
def test_reminder_windows_and_kinds(zone, now, today):
    """Due tomorrow (day today+1) is a 'due' reminder; a day before today and at most 7 back is 'overdue'; today and later are none."""
    w = reminder_windows(at(now), zone)
    assert w["startOfToday"] == day_marker(today)
    assert w["startOfTomorrow"] == day_marker(shifted(today, 1))
    assert w["startOfDayAfter"] == day_marker(shifted(today, 2))
    assert w["overdueFrom"] == day_marker(shifted(today, -OVERDUE_DAYS))
    kinds = {offset: reminder_kind(day_marker(shifted(today, offset)), w) for offset in (-9, -8, -7, -6, -1, 0, 1, 2, 3)}
    assert kinds == {-9: None, -8: None, -7: "overdue", -6: "overdue", -1: "overdue", 0: None, 1: "due", 2: None, 3: None}


def test_a_reminder_kind_reads_the_day_of_any_iso_text_and_nothing_else():
    w = reminder_windows(at("2026-12-28T10:00:00.000Z"), "UTC")
    assert reminder_kind("2026-12-29", w) == "due"
    assert reminder_kind("2026-12-29T23:59:59.999Z", w) == "due"
    assert reminder_kind("2026-12-27T00:00:00.000Z", w) == "overdue"
    for bad in ("", "tomorrow", "29/12/2026", None, 5):
        assert reminder_kind(bad, w) is None


def test_day_arithmetic_crosses_months_years_and_leap_days():
    assert iso_day(add_days({"year": 2026, "month": 12, "day": 31}, 1)) == "2027-01-01"
    assert iso_day(add_days({"year": 2027, "month": 1, "day": 1}, -1)) == "2026-12-31"
    assert iso_day(add_days({"year": 2028, "month": 2, "day": 28}, 1)) == "2028-02-29"
    assert iso_day(add_days({"year": 2027, "month": 2, "day": 28}, 1)) == "2027-03-01"
    assert iso_day(add_days({"year": 2026, "month": 12, "day": 28}, 7)) == "2027-01-04"
    # the weekday: 0 is Sunday
    assert local_day(at("2026-12-27T10:00:00Z"), "UTC")["weekday"] == 0
    assert add_days({"year": 2026, "month": 12, "day": 27}, 1)["weekday"] == 1
    assert add_days({"year": 2026, "month": 12, "day": 27}, -1)["weekday"] == 6


def test_day_markers_and_bounds_constants():
    assert day_marker("2026-12-30") == "2026-12-30T00:00:00.000Z"
    assert day_marker("2026-12-30T23:15:00-08:00") == "2026-12-30T00:00:00.000Z"
    assert day_marker({"year": 2026, "month": 1, "day": 5}) == "2026-01-05T00:00:00.000Z"
    assert iso_day({"year": 5, "month": 1, "day": 2}) == "0005-01-02"
    assert (SOON_DAYS, OVERDUE_DAYS) == (3, 7)


def test_the_day_rolls_over_in_the_tasks_zone():
    """22:00 on the 28th in New York is still the 28th (a task due on the 28th is due today, not overdue); one hour past midnight it is the 29th."""
    before = day_bounds(at("2026-12-29T03:00:00.000Z"), "America/New_York")
    after = day_bounds(at("2026-12-29T06:00:00.000Z"), "America/New_York")
    due = day_marker("2026-12-28")
    assert before["startOfToday"] <= due < before["endOfToday"]
    assert not due < before["startOfToday"]
    assert due < after["startOfToday"]


def test_start_of_local_day_is_the_instant_the_day_starts_in_the_zone():
    day = {"year": 2026, "month": 12, "day": 29}
    assert start_of_local_day(day, "UTC") == at("2026-12-29T00:00:00Z")
    assert start_of_local_day(day, "America/New_York") == at("2026-12-29T05:00:00Z")
    assert start_of_local_day(day, "Europe/Chisinau") == at("2026-12-28T22:00:00Z")
    assert start_of_local_day(day, "Pacific/Kiritimati") == at("2026-12-28T10:00:00Z")
    # Havana's clocks jump from 00:00 to 01:00 on 8 March 2026: the day starts at the first instant that exists
    assert start_of_local_day({"year": 2026, "month": 3, "day": 8}, "America/Havana") == at("2026-03-08T05:00:00Z")


def test_the_clock_may_be_naive_text_or_aware():
    assert iso_day(local_day(datetime(2026, 12, 28, 23, 0), "UTC")) == "2026-12-28"
    assert iso_day(local_day("2026-12-28T23:00:00Z", "Europe/Chisinau")) == "2026-12-29"
    assert iso_day(local_day(datetime(2026, 12, 28, 23, 0, tzinfo=timezone(timedelta(hours=-5))), "UTC")) == "2026-12-29"


def test_time_zone_names():
    assert is_time_zone("Europe/Chisinau") and is_time_zone("UTC") and is_time_zone("Pacific/Kiritimati")
    for bad in ("", "  ", "Mars/Olympus", "../etc/passwd", None, 5):
        assert not is_time_zone(bad), bad
    assert is_time_zone(server_time_zone())


def test_the_tasks_zone_defaults_to_the_zone_of_the_server(monkeypatch):
    # The zone is detected once per process: forget the one of an earlier test, and what this one detects
    reset_server_time_zone()
    monkeypatch.setenv("TZ", "Europe/Chisinau")
    try:
        assert server_time_zone() == "Europe/Chisinau"
        _zone_defaults()
    finally:
        reset_server_time_zone()


def _zone_defaults():
    assert iso_day(local_day(at("2026-12-28T22:30:00Z"))) == "2026-12-29"
    assert day_bounds(at("2026-12-28T22:30:00Z"))["today"] == "2026-12-29"


# ------------------------------------------------------------------------------------------------------------ due dates as typed

NOW = at("2026-12-27T10:00:00.000Z")  # a Sunday


def due(text, **kw):
    return parse_due_text(text, NOW, time_zone=kw.pop("time_zone", "UTC"), **kw)


def test_words_are_counted_from_today():
    assert due("today") == {"ok": True, "value": "2026-12-27"}
    assert due("Tomorrow") == {"ok": True, "value": "2026-12-28"}
    assert due(" yesterday ") == {"ok": True, "value": "2026-12-26"}
    assert due("+3d")["value"] == "2026-12-30"
    assert due("-1d")["value"] == "2026-12-26"
    assert due("+0d")["value"] == "2026-12-27"
    assert due("+2w")["value"] == "2027-01-10"


def test_a_weekday_is_the_next_one_after_today_so_today_is_in_seven_days():
    assert due("sunday")["value"] == "2027-01-03"
    assert due("MON")["value"] == "2026-12-28"
    assert due("fri")["value"] == "2027-01-01"
    assert due("saturday")["value"] == "2027-01-02"


def test_a_word_uses_the_day_of_the_zone():
    # 23:30 UTC on the 27th is already the 28th in Chisinau and still the 27th in New York
    late = at("2026-12-27T23:30:00Z")
    assert parse_due_text("today", late, time_zone="Europe/Chisinau")["value"] == "2026-12-28"
    assert parse_due_text("today", late, time_zone="America/New_York")["value"] == "2026-12-27"
    assert parse_due_text("tomorrow", late, time_zone="Pacific/Kiritimati")["value"] == "2026-12-29"


def test_an_iso_text_passes_through_as_typed_when_it_is_a_real_date():
    assert due("2026-12-30") == {"ok": True, "value": "2026-12-30"}
    assert due("2026-12-30T23:15-08:00")["value"] == "2026-12-30T23:15-08:00"
    result = due("2026-02-31")
    assert result["ok"] is False and "not a real date" in result["message"]
    assert due("2026-12-30T24:00")["ok"] is False


def test_none_clear_and_dash_clear_only_where_allowed():
    for word in ("none", "CLEAR", "-"):
        assert due(word, allow_clear=True) == {"ok": True, "value": None}
        assert due(word)["ok"] is False


def test_what_is_not_a_date_says_what_to_type():
    assert due("")["message"] == "a date is empty"
    assert due(None)["message"] == "a date is empty"
    assert due("soon") == {"ok": False, "message": "soon is not a date: use 2026-12-30, today, tomorrow, a weekday (fri) or +3d"}
    for bad in ("30/12/2026", "+3x", "+d", "+12345d", "next friday"):
        assert due(bad)["ok"] is False, bad
