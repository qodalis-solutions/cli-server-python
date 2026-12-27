"""The daily reminders (spec section 17): one digest per person per day ("2 tasks are due tomorrow, 1 is overdue") over the calendar days of the
tasks time zone, a due task is never "overdue" on its own day, the job runs once per day per deployment (the day is claimed in
``QcliTasksReminderRuns``), and who is left out (deleted, done, archived, disabled, without ``tasks:use``, no longer a member).  The pure windows
are in ``test_tasks_when.py``.  Port of tasks-reminders.test.ts."""

from __future__ import annotations

import asyncio
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from qodalis_cli.notifications import CliNotificationViewer
from qodalis_cli_tasks import CLEANUP_JOB_ID, DEFAULT_TASKS_SETTINGS, REMINDERS_JOB_ID, REMINDERS_SCHEDULE, CliTasksBuilder
from qodalis_cli_tasks.when import server_time_zone

from .command_helpers import run_command
from .tasks_api_helpers import World, make_project, make_task, status_of, world

PEOPLE = {"ann": ["tasks:use", "commands:execute"], "bob": ["tasks:use"], "cy": ["tasks:use"], "dee": ["tasks:use"]}
STORES = ["memory", "sql"]


def members(*pairs):
    return {"members": [{"kind": "user", "subjectId": s, "role": r} for s, r in pairs]}


TEAM = members(("ann", "admin"), ("bob", "member"), ("cy", "member"), ("dee", "member"))


def at(text: str) -> datetime:
    return datetime.fromisoformat(text.replace("Z", "+00:00")).astimezone(timezone.utc)


def digests(w: World, who: str):
    """The digests of a person, oldest first."""
    items = w.cli.notifications.list(CliNotificationViewer(w.ids[who], lambda p: True))["items"]
    return [n for n in reversed(items) if n["kind"] == "tasks.reminders"]


def send(w: World):
    return w.call(w.tasks.send_reminders)


@contextmanager
def start(store, clock, time_zone="UTC", configure=None):
    def conf(b):
        b.set_clock(lambda: at(clock["now"])).set_time_zone(time_zone)
        if configure:
            configure(b)

    with world(store, PEOPLE, conf) as w:
        make_project(w, "ann")
        assert w.api("put", "/projects/RB/members", "ann", TEAM).status_code == 200
        yield w


@pytest.mark.parametrize("store", STORES)
class TestDailyReminders:
    def test_one_digest_per_person_the_tasks_due_tomorrow_and_the_overdue_ones_of_the_last_7_days(self, store):
        clock = {"now": "2026-12-28T08:00:00.000Z"}
        with start(store, clock) as w:
            done = status_of(w.api("get", "/projects/RB", "ann").json(), "Done")

            def due(title, due_at, **extra):
                body = {"title": title, "assignees": ["bob"], **extra}
                if due_at:
                    body["dueAt"] = due_at
                return make_task(w, "ann", "RB", **body)

            due("tomorrow", "2026-12-29", assignees=["bob", "cy"])
            due("overdue", "2026-12-27")
            due("overdue a week ago", "2026-12-21")
            due("today", "2026-12-28")
            due("later", "2026-12-30")
            due("old", "2026-12-20")
            due("done", "2026-12-29", statusId=done)
            due("nodue", None)
            due("unassigned", "2026-12-29", assignees=[])
            make_project(w, "ann", key="AR", name="Archived")
            make_task(w, "ann", "AR", title="archived", assignees=["bob"], dueAt="2026-12-29")
            assert w.api("post", "/projects/AR/archive", "ann").status_code == 200

            result = send(w)
            assert (result["due"], result["overdue"], result["notified"], result["skipped"]) == (1, 2, 2, False)
            bob = digests(w, "bob")
            assert len(bob) == 1
            n = bob[0]
            assert n["key"] == f"tasks.reminders:{w.ids['bob']}:2026-12-28"
            assert (n["title"], n["severity"], n["link"], n["audienceUsers"]) == ("1 task is due tomorrow, 2 are overdue", "warning", "/x/tasks", [w.ids["bob"]])
            # the oldest first
            assert n["message"] == "Overdue: RB-3 overdue a week ago; RB-2 overdue. Due tomorrow: RB-1 tomorrow"
            assert n["data"] == {"day": "2026-12-28", "due": 1, "overdue": 2, "refs": ["RB-3", "RB-2", "RB-1"]}
            cy = digests(w, "cy")[0]
            assert (cy["title"], cy["severity"]) == ("1 task is due tomorrow", "info")
            assert digests(w, "dee") == []
            assert digests(w, "ann") == []
            # there is no notification per task any more
            viewer = CliNotificationViewer(w.ids["bob"], lambda p: True)
            assert [x for x in w.cli.notifications.list(viewer)["items"] if x["kind"] in ("tasks.due", "tasks.overdue")] == []

    def test_a_day_is_run_once_the_second_run_of_the_same_day_is_skipped_and_what_was_read_stays_read(self, store):
        clock = {"now": "2026-12-28T08:00:00.000Z"}
        with start(store, clock) as w:
            make_task(w, "ann", "RB", title="Soon", assignees=["bob"], dueAt="2026-12-29")
            first = send(w)
            assert (first["due"], first["notified"], first["skipped"]) == (1, 1, False)
            viewer = CliNotificationViewer(w.ids["bob"], lambda p: True)
            w.cli.notifications.mark_read(viewer, digests(w, "bob")[0]["id"])
            assert send(w) == {"checked": 0, "due": 0, "overdue": 0, "notified": 0, "skipped": True}
            assert len(digests(w, "bob")) == 1
            assert digests(w, "bob")[0]["read"] is True

    def test_the_next_day_the_digest_of_the_day_before_is_resolved_with_nothing_left_to_say_a_person_has_no_digest(self, store):
        clock = {"now": "2026-12-28T08:00:00.000Z"}
        with start(store, clock) as w:
            make_task(w, "ann", "RB", title="Soon", assignees=["bob"], dueAt="2026-12-29")
            make_task(w, "ann", "RB", title="Later", assignees=["cy"], dueAt="2026-12-29")
            send(w)
            assert [n["title"] for n in digests(w, "bob")] == ["1 task is due tomorrow"]
            # 29 December: the task is due today, which is neither "tomorrow" nor "overdue": bob is told nothing and the old digest is gone
            clock["now"] = "2026-12-29T08:00:00.000Z"
            make_task(w, "ann", "RB", title="Next", assignees=["cy"], dueAt="2026-12-30")
            send(w)
            assert digests(w, "bob") == []
            assert [[n["key"], n["title"]] for n in digests(w, "cy")] == [[f"tasks.reminders:{w.ids['cy']}:2026-12-29", "1 task is due tomorrow"]]
            # 30 December: both became overdue
            clock["now"] = "2026-12-30T08:00:00.000Z"
            send(w)
            assert [n["title"] for n in digests(w, "bob")] == ["1 task is overdue"]
            assert [n["title"] for n in digests(w, "cy")] == ["1 task is overdue"]
            # after 7 days nobody is told again and the digest goes
            clock["now"] = "2027-01-06T08:00:00.000Z"
            send(w)
            assert digests(w, "bob") == []

    def test_a_task_typed_as_todo_add_due_tomorrow_in_new_york_is_due_tomorrow_the_morning_before_not_overdue_on_its_own_day(self, store):
        # 08:00 in New York on the 28th is 13:00 UTC
        clock = {"now": "2026-12-28T13:00:00.000Z"}
        with start(store, clock, "America/New_York") as w:
            assert w.api("put", "/projects/RB/members", "ann", members(("ann", "admin"), ("bob", "member"))).status_code == 200
            added = run_command(w.client, w.cli, 'todo add "Ship it" -p RB -a @bob --due tomorrow --json', w.tokens["ann"], 2)
            assert added.exit_code == 0
            import json

            assert json.loads(added.text)["dueAt"] == "2026-12-29T00:00:00.000Z"
            send(w)
            assert [n["title"] for n in digests(w, "bob")] == ["1 task is due tomorrow"]
            # the due day: nothing is overdue yet
            clock["now"] = "2026-12-29T13:00:00.000Z"
            send(w)
            assert digests(w, "bob") == []
            assert w.api("get", "/tasks?due=overdue", "bob").json()["total"] == 0
            assert w.api("get", "/tasks?due=today", "bob").json()["total"] == 1
            # the day after it is
            clock["now"] = "2026-12-30T13:00:00.000Z"
            send(w)
            assert [n["title"] for n in digests(w, "bob")] == ["1 task is overdue"]
            assert w.api("get", "/tasks?due=overdue", "bob").json()["total"] == 1

    # A task due on the 29th: what each zone says at a moment (the day in the zone is not always the day in UTC)
    @pytest.mark.parametrize("zone,now,expected,what", [
        ("America/New_York", "2026-12-29T03:00:00.000Z", "due", "22:00 on the 28th in New York (already the 29th in UTC)"),
        ("UTC", "2026-12-29T03:00:00.000Z", None, "the 29th in UTC: due today"),
        ("Europe/Chisinau", "2026-12-28T21:30:00.000Z", "due", "23:30 on the 28th in Chisinau"),
        ("Europe/Chisinau", "2026-12-28T22:30:00.000Z", None, "00:30 on the 29th in Chisinau: due today"),
        ("Pacific/Kiritimati", "2026-12-28T09:59:00.000Z", "due", "23:59 on the 28th in Kiritimati"),
        ("Pacific/Kiritimati", "2026-12-28T10:00:00.000Z", None, "00:00 on the 29th in Kiritimati: due today"),
        ("Pacific/Kiritimati", "2026-12-29T10:00:00.000Z", "overdue", "the 30th in Kiritimati: overdue"),
        ("America/New_York", "2026-12-30T04:59:00.000Z", None, "23:59 on the 29th in New York: still due today"),
        ("America/New_York", "2026-12-30T05:00:00.000Z", "overdue", "00:00 on the 30th in New York: overdue"),
    ])
    def test_the_day_in_four_time_zones(self, store, zone, now, expected, what):
        with start(store, {"now": now}, zone) as w:
            make_task(w, "ann", "RB", title="edge", assignees=["bob"], dueAt="2026-12-29")
            result = send(w)
            assert [result["due"], result["overdue"]] == [1 if expected == "due" else 0, 1 if expected == "overdue" else 0], f"{zone} at {now}"
            assert len(digests(w, "bob")) == (1 if expected else 0)

    def test_left_out_a_person_who_cannot_see_the_project_now_a_kind_that_is_off_a_deleted_task_a_disabled_account(self, store):
        clock = {"now": "2026-12-28T08:00:00.000Z"}
        settings = {"value": {**DEFAULT_TASKS_SETTINGS}}
        with start(store, clock, "UTC", lambda b: b.set_settings(lambda: settings["value"])) as w:
            make_project(w, "ann", key="PR", name="Private", private=True)
            assert w.api("put", "/projects/PR/members", "ann", members(("ann", "admin"), ("bob", "member"), ("cy", "member"), ("dee", "member"))).status_code == 200
            make_task(w, "ann", "PR", title="Secret", assignees=["bob", "cy", "dee"], dueAt="2026-12-29")
            gone = make_task(w, "ann", "PR", title="Gone", assignees=["cy"], dueAt="2026-12-29")
            assert w.api("delete", f"/tasks/{gone['ref']}?expectedVersion={gone['version']}", "ann").status_code == 204
            # bob is removed from the private project, dee's account is disabled
            assert w.api("put", "/projects/PR/members", "ann", members(("ann", "admin"), ("cy", "member"), ("dee", "member"))).status_code == 200
            res = w.client.put("/api/v1/qcli/users/dee", headers=w.headers("root"), json={"disabled": True})
            assert res.status_code == 200, res.text
            w.call(w.tasks.service.cache.local.delete_by_tag, "directory")
            result = send(w)
            assert result["notified"] == 1
            assert [len(digests(w, x)) for x in ("bob", "cy", "dee")] == [0, 1, 0]
            # cy's digest names the one task they still have, not the deleted one
            data = digests(w, "cy")[0]["data"]
            assert data["due"] == 1 and data["refs"] == ["PR-1"]

            # both reminder kinds switched off: no run, and the day is not used up
            settings["value"] = {**DEFAULT_TASKS_SETTINGS, "notify": {"due": False, "overdue": False}}
            clock["now"] = "2026-12-29T08:00:00.000Z"
            assert send(w) == {"checked": 0, "due": 0, "overdue": 0, "notified": 0, "skipped": False}
            settings["value"] = {**DEFAULT_TASKS_SETTINGS}
            assert send(w)["skipped"] is False

    def test_an_account_whose_group_lost_tasks_use_is_not_told(self, store):
        clock = {"now": "2026-12-28T08:00:00.000Z"}
        with start(store, clock) as w:
            make_task(w, "ann", "RB", title="Soon", assignees=["bob", "cy"], dueAt="2026-12-29")
            res = w.client.put("/api/v1/qcli/groups/bobs", headers=w.headers("root"), json={"permissions": ["commands:execute"]})
            assert res.status_code == 200, res.text
            w.call(w.tasks.service.cache.local.delete_by_tag, "directory")
            send(w)
            assert [len(digests(w, "bob")), len(digests(w, "cy"))] == [0, 1]

    def test_a_kind_that_is_off_is_left_out_of_the_digest(self, store):
        clock = {"now": "2026-12-28T08:00:00.000Z"}
        settings = {**DEFAULT_TASKS_SETTINGS, "notify": {"overdue": False}}
        with start(store, clock, "UTC", lambda b: b.set_settings(lambda: settings)) as w:
            make_task(w, "ann", "RB", title="Soon", assignees=["bob"], dueAt="2026-12-29")
            make_task(w, "ann", "RB", title="Late", assignees=["bob"], dueAt="2026-12-26")
            send(w)
            assert [[n["title"], n["severity"]] for n in digests(w, "bob")] == [["1 task is due tomorrow", "info"]]


@pytest.mark.parametrize("store", STORES)
def test_only_one_of_two_copies_on_one_database_sends_the_reminders_of_a_day_and_the_claim_is_kept_30_days(store):
    clock = {"now": "2026-12-28T08:00:00.000Z"}
    with start(store, clock) as w:
        make_task(w, "ann", "RB", title="Soon", assignees=["bob"], dueAt="2026-12-29")
        notes: list[str] = []
        fake = SimpleNamespace(notify=lambda n: (notes.append(n["key"]), {})[1], resolve=lambda k: False, resolve_missing=lambda p, keep: 0, get=lambda k: None)

        async def second_copy():
            # a second copy: its own service and notifications, the same store
            second = CliTasksBuilder().background(False).use_store(w.tasks.store).set_clock(lambda: at(clock["now"])).set_time_zone("UTC").set_directory(lambda: None).set_notifications(fake).build()
            return second, await asyncio.gather(w.tasks.send_reminders(), second.send_reminders())

        second, (a, b) = w.call(second_copy)
        # the second copy has no users directory, so it would tell nobody anyway: the claim is what is checked
        assert sorted([a["skipped"], b["skipped"]]) == [False, True]
        # thirty days later the old rows are removed by the job
        clock["now"] = "2027-02-02T08:00:00.000Z"
        send(w)
        clock["now"] = "2026-12-28T08:00:00.000Z"
        assert w.call(w.tasks.store.claim_reminder_run, "2026-12-28", "2026-12-28T08:00:00.000Z") is True


class Scheduler:
    def __init__(self):
        self.registered: list[SimpleNamespace] = []
        self.unregistered: list[str] = []

    def register(self, job, options):
        async def run(properties):
            await job.execute_async(SimpleNamespace(properties=properties, logger=SimpleNamespace(info=lambda *a, **k: None)), None)

        self.registered.append(SimpleNamespace(id=options.id, schedule=options.schedule, time_zone=options.time_zone, run=run))
        return options.id

    def unregister(self, job_id):
        self.unregistered.append(job_id)
        return True


def wait_for(predicate, seconds=3.0):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        if predicate():
            return True
        time.sleep(0.02)
    return predicate()


def test_the_reminders_job_is_one_job_at_0800_in_the_tasks_time_zone_next_to_the_cleanup_run_with_the_counts_as_its_result():
    jobs = Scheduler()
    with world("memory", PEOPLE, lambda b: b.background(True).set_scheduler(jobs).set_clock(lambda: at("2026-12-28T06:00:00.000Z")).set_time_zone("Europe/Chisinau")) as w:
        assert wait_for(lambda: len(jobs.registered) == 2)
        assert [[j.id, j.schedule, j.time_zone] for j in jobs.registered] == [[CLEANUP_JOB_ID, "30 3 * * *", None], [REMINDERS_JOB_ID, "0 8 * * *", "Europe/Chisinau"]]
        assert REMINDERS_SCHEDULE == "0 8 * * *"
        make_project(w, "ann")
        assert w.api("put", "/projects/RB/members", "ann", TEAM).status_code == 200
        make_task(w, "ann", "RB", title="Soon", assignees=["bob"], dueAt="2026-12-29")
        properties: dict = {}
        w.call(jobs.registered[1].run, properties)
        assert properties == {"checked": 1, "due": 1, "overdue": 0, "notified": 1, "skipped": False}
    assert sorted(jobs.unregistered) == sorted([CLEANUP_JOB_ID, REMINDERS_JOB_ID])


def test_without_a_time_zone_the_job_takes_the_zone_of_the_server():
    jobs = Scheduler()
    with world("memory", PEOPLE, lambda b: b.background(True).set_scheduler(jobs)):
        assert wait_for(lambda: len(jobs.registered) == 2)
        assert next(j for j in jobs.registered if j.id == REMINDERS_JOB_ID).time_zone == server_time_zone()


def test_without_the_jobs_plugin_there_is_no_reminder_at_all_and_nothing_else_breaks():
    with world("memory", PEOPLE, lambda b: b.background(True)) as w:
        make_project(w, "ann")
        assert w.api("put", "/projects/RB/members", "ann", TEAM).status_code == 200
        make_task(w, "ann", "RB", title="Soon", assignees=["bob"], dueAt="2026-12-29")
        viewer = CliNotificationViewer(w.ids["bob"], lambda p: True)
        assert [n["kind"] for n in w.cli.notifications.list(viewer)["items"] if n["kind"].startswith("tasks.")] == ["tasks.assigned"]
