"""A due date is a calendar day (spec section 17): every input keeps only its date part, the value is ``YYYY-MM-DDT00:00:00.000Z`` for everyone, and
overdue, the due filters and My work judge it by "today" in the tasks time zone (a task due today is not overdue).  Four time zones: New York (west of
UTC), Chisinau, UTC and Kiritimati (UTC+14).  The routes' half of Node's tasks-due-days.test.ts (the pure date functions are in test_tasks_when.py)."""

from __future__ import annotations

from datetime import date, datetime, timedelta

import pytest

from qodalis_server_tasks.when import server_time_zone

from .tasks_api_helpers import expect, make_project, make_task, match, status_of, world

PEOPLE = {"ann": ["tasks:use"], "bob": ["tasks:use"]}
MEMBERS = {"members": [{"kind": "user", "subjectId": "ann", "role": "admin"}, {"kind": "user", "subjectId": "bob", "role": "member"}]}
pytestmark = pytest.mark.parametrize("store", ["memory", "sql"])


class Clock:
    def __init__(self, now: str) -> None:
        self.set(now)

    def set(self, now: str) -> None:
        self.now = datetime.fromisoformat(now.replace("Z", "+00:00"))

    def __call__(self) -> datetime:
        return self.now


def start(store, now, zone="UTC"):
    clock = Clock(now)
    ctx = world(store, PEOPLE, configure=lambda b: b.set_clock(clock).set_time_zone(zone))
    w = ctx.__enter__()
    make_project(w, "ann")
    expect(w.api("put", "/projects/RB/members", "ann", MEMBERS), 200)
    return ctx, w, clock


INPUTS = [
    ("2026-12-30", "2026-12-30T00:00:00.000Z"),
    ("2026-12-30T00:00:00.000Z", "2026-12-30T00:00:00.000Z"),
    ("2026-12-30T23:15-08:00", "2026-12-30T00:00:00.000Z"),
    ("2026-12-30T00:30:00+14:00", "2026-12-30T00:00:00.000Z"),
    ("2026-12-30 08:15:30", "2026-12-30T00:00:00.000Z"),
    ("2026-12-30T23:59:59.999Z", "2026-12-30T00:00:00.000Z"),
]


@pytest.mark.parametrize("input_,stored", INPUTS)
def test_every_input_keeps_only_the_date_part(store, input_, stored):
    ctx, w, _ = start(store, "2026-12-28T10:00:00.000Z")
    try:
        created = make_task(w, "ann", "RB", title="a", dueAt=input_)
        assert created["dueAt"] == stored
        other = make_task(w, "ann", "RB", title="b")
        put = expect(w.api("put", f"/tasks/{other['ref']}", "ann", {"expectedVersion": other["version"], "dueAt": input_}), 200)
        assert put.json()["dueAt"] == stored
        third = make_task(w, "ann", "RB", title="c")
        bulk = expect(w.api("post", "/tasks/bulk", "ann", {"refs": [third["ref"]], "set": {"dueAt": input_}}), 200)
        assert bulk.json()["results"][0]["task"]["dueAt"] == stored
        # the same answer wherever it is read
        assert w.api("get", f"/tasks/{third['ref']}", "bob").json()["dueAt"] == stored
        assert [t["dueAt"] for t in w.api("get", "/tasks?sort=due", "bob").json()["items"]] == [stored, stored, stored]
    finally:
        ctx.__exit__(None, None, None)


def test_a_date_that_is_not_real_is_refused(store):
    ctx, w, _ = start(store, "2026-12-28T10:00:00.000Z")
    try:
        for due in ["2026-02-31", "2026-12-30T24:00", "someday", "30/12/2026", 5]:
            res = w.api("post", "/tasks", "ann", {"project": "RB", "title": "x", "dueAt": due})
            assert res.status_code == 400, str(due)
            match(res.json(), {"error": "invalid_field", "field": "dueAt"})
        match(w.api("post", "/tasks/bulk", "ann", {"refs": ["RB-1"], "set": {"dueAt": "someday"}}).json(), {"error": "invalid_field", "field": "set.dueAt"})
        t = make_task(w, "ann", "RB", title="x", dueAt="2026-12-30")
        assert expect(w.api("put", f"/tasks/{t['ref']}", "ann", {"expectedVersion": t["version"], "dueAt": None}), 200).json()["dueAt"] is None
        # the start of the 30th (any time of it) is not after the 30th
        same = w.api("post", "/tasks", "ann", {"project": "RB", "title": "same day", "startAt": "2026-12-30T18:00:00Z", "dueAt": "2026-12-30"})
        assert same.status_code == 201
        after = w.api("post", "/tasks", "ann", {"project": "RB", "title": "after", "startAt": "2026-12-31T00:00:00Z", "dueAt": "2026-12-30"})
        assert after.status_code == 400
        assert after.json()["field"] == "startAt"
    finally:
        ctx.__exit__(None, None, None)


# The same stored day and the same instant, judged in four zones. (zone, instant, the day in that zone)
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


@pytest.mark.parametrize("zone,now,today", MOMENTS)
def test_overdue_today_week_and_my_work_count_the_day_of_the_zone(store, zone, now, today):
    ctx, w, _ = start(store, now, zone)
    try:
        def day(offset):
            return (date.fromisoformat(today) + timedelta(days=offset)).isoformat()

        refs = {}
        for offset in [-1, 0, 1, 3, 4, 6, 7]:
            refs[offset] = make_task(w, "ann", "RB", title=f"day {offset}", dueAt=day(offset), assignees=["bob"])["ref"]
        done = status_of(w.api("get", "/projects/RB", "ann").json(), "Done")
        make_task(w, "ann", "RB", title="done and late", dueAt=day(-1), assignees=["bob"], statusId=done)

        def refs_of(query):
            return [t["ref"] for t in w.api("get", f"/tasks?{query}&sort=number", "bob").json()["items"]]

        # a day before today and not done; a task due today is not overdue
        assert refs_of("due=overdue") == [refs[-1]]
        assert refs_of("due=today") == [refs[0]]
        # today up to today plus 6
        assert refs_of("due=week") == [refs[0], refs[1], refs[3], refs[4], refs[6]]
        # My work's "due": today plus 3 and every overdue one (not the done task)
        mine = w.api("get", "/my-work?kind=due", "bob").json()
        assert sorted(i["id"] for i in mine["items"]) == sorted([refs[-1], refs[0], refs[1], refs[3]])
        assert mine["totals"]["due"] == 4
        assert w.api("get", "/my-work/count", "bob").json()["totals"]["due"] == 4
    finally:
        ctx.__exit__(None, None, None)


def test_the_day_rolls_over_in_the_tasks_zone(store):
    ctx, w, clock = start(store, "2026-12-29T03:00:00.000Z", "America/New_York")
    try:
        make_task(w, "ann", "RB", title="edge", dueAt="2026-12-28", assignees=["bob"])
        # 22:00 on the 28th in New York: due today, not overdue (it was "overdue" for everyone west of UTC before)
        assert w.api("get", "/tasks?due=today", "bob").json()["total"] == 1
        assert w.api("get", "/tasks?due=overdue", "bob").json()["total"] == 0
        # 01:00 on the 29th: the same question has another answer at once (the cached answer is for the other day)
        clock.set("2026-12-29T06:00:00.000Z")
        assert w.api("get", "/tasks?due=today", "bob").json()["total"] == 0
        assert w.api("get", "/tasks?due=overdue", "bob").json()["total"] == 1
    finally:
        ctx.__exit__(None, None, None)


def test_the_tasks_time_zone_is_the_option_else_the_zone_of_the_server(store):
    ctx, w, _ = start(store, "2026-12-28T10:00:00.000Z", "Europe/Chisinau")
    try:
        assert w.tasks.service.time_zone == "Europe/Chisinau"
    finally:
        ctx.__exit__(None, None, None)
    with world(store, PEOPLE) as plain:
        assert plain.tasks.service.time_zone == server_time_zone()
