"""Due words in the API (spec section 18): ``dueAt`` takes ``today``, ``tomorrow``, ``yesterday``, a weekday and ``+3d``/``-2d``/``+2w`` besides ISO
dates, from ``POST /tasks``, ``PUT /tasks/{ref}``, bulk and the MCP tools, resolved by one function of the service from today in the tasks time zone.
The shared vectors (``dueTexts``) run through that function; the routes and tools answer the resolved day; ``GET /my-work/count`` names the zone and
today (Node: tasks-due-words.test.ts)."""

from __future__ import annotations

import json
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

import pytest

from qodalis_server_tasks.errors import TasksError

from .tasks_api_helpers import expect, make_project, make_task, match, world

VECTORS = json.loads((Path(__file__).parent / "fixtures" / "2026-12-26-tasks-vectors.json").read_text(encoding="utf-8"))["dueTexts"]
CASES = VECTORS["cases"]


def marker(day: str) -> str:
    return f"{day}T00:00:00.000Z"


def moment(iso: str) -> datetime:
    return datetime.fromisoformat(iso.replace("Z", "+00:00")).astimezone(timezone.utc)


class Clock:
    def __init__(self, now: str) -> None:
        self.now = now

    def __call__(self) -> datetime:
        return moment(self.now)


def configured(clock: Clock, zone: str):
    return lambda b: b.set_clock(clock).set_time_zone(zone)


def test_the_vectors_have_the_cases_the_spec_names():
    assert len(CASES) > 250
    assert {c["timeZone"] for c in CASES} == {"UTC", "Pacific/Kiritimati", "Pacific/Pago_Pago", "America/New_York", "Europe/Chisinau", "Australia/Sydney"}
    assert any(c.get("error") for c in CASES)
    assert any(c.get("day") and c["text"].strip() == "+0d" for c in CASES)


def test_the_vectors_run_through_the_service_function_one_clock_and_one_time_zone_at_a_time():
    for zone in sorted({c["timeZone"] for c in CASES}):
        clock = Clock("2026-12-27T10:00:00.000Z")
        with world("memory", {"ann": ["tasks:use"]}, configured(clock, zone)) as w:
            service = w.tasks.service
            for c in (x for x in CASES if x["timeZone"] == zone):
                clock.now = c["now"]
                label = f"{c['timeZone']} {c['now']} {c['text']!r}"
                if c.get("error"):
                    with pytest.raises(TasksError) as caught:
                        service.resolve_due_at(c["text"], "dueAt")
                    assert caught.value.code == "invalid_field" and caught.value.field == "dueAt", label
                else:
                    assert service.resolve_due_at(c["text"], "dueAt") == marker(c["day"]), label


def test_none_clears_and_a_value_that_is_not_text_is_refused():
    with world("memory", {"ann": ["tasks:use"]}) as w:
        assert w.tasks.service.resolve_due_at(None) is None
        for v in (5, True, {}, []):
            with pytest.raises(TasksError):
                w.tasks.service.resolve_due_at(v)


# 2026-12-27 is a Sunday in UTC; in Kiritimati (+14) it is already Monday 28th at 10:00 UTC
@pytest.fixture(params=["memory", "sql"])
def store(request):
    return request.param


@contextmanager
def start(store, zone="UTC", now="2026-12-27T10:00:00.000Z"):
    clock = Clock(now)
    with world(store, {"ann": ["commands:execute", "tasks:use"]}, configured(clock, zone)) as w:
        make_project(w, "ann")
        yield w, clock


def test_post_put_and_bulk_take_a_word_and_answer_the_resolved_day(store):
    with start(store) as (w, _):
        created = expect(w.api("post", "/tasks", "ann", {"project": "RB", "title": "a", "dueAt": "Tomorrow"}), 201).json()
        assert created["dueAt"] == marker("2026-12-28")
        put = expect(w.api("put", f"/tasks/{created['ref']}", "ann", {"expectedVersion": created["version"], "dueAt": " FRI "}), 200).json()
        assert put["dueAt"] == marker("2027-01-01")
        other = make_task(w, "ann", "RB", title="b")
        bulk = expect(w.api("post", "/tasks/bulk", "ann", {"refs": [other["ref"], created["ref"]], "set": {"dueAt": "+2w"}}), 200).json()
        assert [r["task"]["dueAt"] for r in bulk["results"]] == [marker("2027-01-10"), marker("2027-01-10")]
        assert w.api("get", f"/tasks/{other['ref']}", "ann").json()["dueAt"] == marker("2027-01-10")


def test_words_count_from_today_in_the_tasks_time_zone(store):
    with start(store, "Pacific/Kiritimati") as (w, _):
        t = expect(w.api("post", "/tasks", "ann", {"project": "RB", "title": "a", "dueAt": "today"}), 201).json()
        assert t["dueAt"] == marker("2026-12-28")
        assert expect(w.api("post", "/tasks", "ann", {"project": "RB", "title": "b", "dueAt": "-1d"}), 201).json()["dueAt"] == marker("2026-12-27")


def test_none_clear_dash_and_garbage_are_400_invalid_field_on_due_at_and_null_clears(store):
    with start(store) as (w, _):
        for due in ["none", "clear", "-", "None", "", "   ", "someday", "+12345d", "2026-02-31"]:
            res = w.api("post", "/tasks", "ann", {"project": "RB", "title": "x", "dueAt": due})
            assert res.status_code == 400, repr(due)
            match(res.json(), {"error": "invalid_field", "field": "dueAt"})
        t = make_task(w, "ann", "RB", title="x", dueAt="today")
        put = w.api("put", f"/tasks/{t['ref']}", "ann", {"expectedVersion": t["version"], "dueAt": "none"})
        assert put.status_code == 400
        match(put.json(), {"error": "invalid_field", "field": "dueAt"})
        bulk = w.api("post", "/tasks/bulk", "ann", {"refs": [t["ref"]], "set": {"dueAt": "clear"}})
        assert bulk.status_code == 400
        match(bulk.json(), {"error": "invalid_field", "field": "set.dueAt"})
        assert expect(w.api("put", f"/tasks/{t['ref']}", "ann", {"expectedVersion": t["version"], "dueAt": None}), 200).json()["dueAt"] is None


def test_the_bulk_request_resolves_the_word_once_so_every_task_gets_the_same_day(store):
    with start(store) as (w, _):
        refs = [make_task(w, "ann", "RB", title="a")["ref"], make_task(w, "ann", "RB", title="b")["ref"]]
        bulk = expect(w.api("post", "/tasks/bulk", "ann", {"refs": refs, "set": {"dueAt": "monday"}}), 200).json()
        assert [r["task"]["dueAt"] for r in bulk["results"]] == [marker("2026-12-28")] * 2


def test_the_bulk_request_resolves_the_word_before_any_task_so_a_midnight_in_between_changes_nothing(store):
    with start(store, now="2026-12-27T23:59:59.000Z") as (w, clock):
        refs = [make_task(w, "ann", "RB", title=t)["ref"] for t in "abc"]
        service = w.tasks.service
        original = service._update_input
        calls = {"n": 0}

        async def moving(*args, **kwargs):
            calls["n"] += 1
            clock.now = "2026-12-28T00:00:01.000Z"
            return await original(*args, **kwargs)

        service._update_input = moving
        try:
            bulk = expect(w.api("post", "/tasks/bulk", "ann", {"refs": refs, "set": {"dueAt": "today"}}), 200).json()
        finally:
            service._update_input = original
        assert calls["n"] == 3
        assert [r["task"]["dueAt"] for r in bulk["results"]] == [marker("2026-12-27")] * 3


def test_tasks_create_and_tasks_update_take_a_word_null_clears_and_none_is_refused(store):
    from .test_tasks_mcp import Rig

    clock = Clock("2026-12-28T03:00:00.000Z")
    with world(store, {"ann": ["commands:execute", "tasks:use"]}, configured(clock, "America/New_York"), mcp=True) as w:
        make_project(w, "ann")
        rig = Rig(w)
        # in New York it is still Sunday the 27th
        created = rig.call("tasks_create", {"project": "RB", "title": "a", "dueAt": "Tomorrow"}, "ann")
        assert created["isError"] is False
        assert created["structuredContent"]["dueAt"] == marker("2026-12-28")
        ref = created["structuredContent"]["ref"]
        updated = rig.call("tasks_update", {"ref": ref, "dueAt": "+3d"}, "ann")
        assert updated["structuredContent"]["dueAt"] == marker("2026-12-30")
        versioned = rig.call("tasks_update", {"ref": ref, "dueAt": "sat", "expectedVersion": updated["structuredContent"]["version"]}, "ann")
        assert versioned["structuredContent"]["dueAt"] == marker("2027-01-02")
        for args in ({"dueAt": "none"}, {"dueAt": "someday"}, {"dueAt": "none", "expectedVersion": versioned["structuredContent"]["version"]}):
            bad = rig.call("tasks_update", {"ref": ref, **args}, "ann")
            assert bad["isError"] is True, args
            match(bad["structuredContent"], {"error": "invalid_field", "field": "dueAt"})
        cleared = rig.call("tasks_update", {"ref": ref, "dueAt": None}, "ann")
        assert cleared["structuredContent"]["dueAt"] is None
        again = rig.call("tasks_update", {"ref": ref, "dueAt": "2026-12-31", "expectedVersion": cleared["structuredContent"]["version"]}, "ann")
        assert again["structuredContent"]["dueAt"] == marker("2026-12-31")
        cleared_versioned = rig.call("tasks_update", {"ref": ref, "dueAt": None, "expectedVersion": again["structuredContent"]["version"]}, "ann")
        assert cleared_versioned["structuredContent"]["dueAt"] is None


@pytest.mark.parametrize("zone,now,today", [
    ("Pacific/Kiritimati", "2026-12-27T10:00:00.000Z", "2026-12-28"),
    ("Pacific/Pago_Pago", "2026-12-27T10:00:00.000Z", "2026-12-26"),
    ("UTC", "2026-12-27T23:59:00.000Z", "2026-12-27"),
])
def test_my_work_count_names_the_time_zone_and_today(store, zone, now, today):
    with world(store, {"ann": ["tasks:use"]}, configured(Clock(now), zone)) as w:
        match(expect(w.api("get", "/my-work/count", "ann"), 200).json(), {"timeZone": zone, "today": today})


def test_today_is_not_cached_a_cached_count_answers_the_new_day_after_midnight(store):
    clock = Clock("2026-12-27T23:59:00.000Z")
    with world(store, {"ann": ["tasks:use"]}, configured(clock, "UTC")) as w:
        first = expect(w.api("get", "/my-work/count", "ann"), 200).json()
        assert first["today"] == "2026-12-27"
        # nothing changed, so the second answer comes from the cache; the day is the new one
        clock.now = "2026-12-28T00:01:00.000Z"
        second = expect(w.api("get", "/my-work/count", "ann"), 200).json()
        assert second["today"] == "2026-12-28"
        assert second["timeZone"] == "UTC"
        assert second["totals"] == first["totals"]
