"""Notifications never fail or delay a write (spec section 17): they are sent after the write was committed and answered, the audience reads and
the user directory sit inside that step, each notification has its own guard, and a bulk request tells each person once.
Port of tasks-notify-after-write.test.ts."""

from __future__ import annotations

import asyncio
import time
from contextlib import contextmanager

import pytest

from qodalis_cli.notifications import CliNotificationViewer

from .tasks_api_helpers import World, make_project, make_task, status_of, world

PEOPLE = {n: ["tasks:use"] for n in ("ann", "bob", "cy", "dee")}
TEAM = {"members": [{"kind": "user", "subjectId": s, "role": r} for s, r in [("ann", "admin"), ("bob", "member"), ("cy", "member"), ("dee", "member")]]}
STORES = ["memory", "sql"]


def inbox(w: World, who: str):
    items = w.cli.notifications.list(CliNotificationViewer(w.ids[who], lambda p: True))["items"]
    return [n for n in reversed(items) if n["kind"].startswith("tasks.")]


def kinds(w: World, who: str):
    return [n["kind"] for n in inbox(w, who)]


@contextmanager
def start(store, configure=None):
    with world(store, PEOPLE, configure) as w:
        make_project(w, "ann")
        assert w.api("put", "/projects/RB/members", "ann", TEAM).status_code == 200
        yield w


class Log:
    def __init__(self):
        self.warnings: list[str] = []

    def warning(self, message, *args):
        self.warnings.append(message % args if args else message)

    info = error = debug = lambda self, *a, **k: None


@pytest.mark.parametrize("store", STORES)
class TestNotifyAfterWrite:
    def test_a_notification_that_throws_does_not_fail_the_write_and_the_others_are_still_told(self, store):
        with start(store) as w:
            real = w.cli.notifications.notify
            calls = {"n": 0}

            def notify(n):
                calls["n"] += 1
                if calls["n"] == 1:
                    raise RuntimeError("the key is longer than 200 characters")
                return real(n)

            w.cli.notifications.notify = notify
            res = w.api("post", "/tasks", "ann", {"project": "RB", "title": "Fix", "assignees": ["bob", "cy", "dee"]})
            assert res.status_code == 201
            assert calls["n"] == 3
            # the first one failed, the other two arrived
            assert sorted(len(kinds(w, who)) for who in ("bob", "cy", "dee")) == [0, 1, 1]

    def test_the_watchers_cannot_be_read_the_comment_is_written_once_the_answer_is_201_and_a_move_is_200(self, store):
        log = Log()
        with start(store, lambda b: b.set_logger(log)) as w:
            t = make_task(w, "ann", "RB", title="Fix", assignees=["bob"])

            async def broken(*args, **kwargs):
                raise RuntimeError("database blip")

            w.tasks.store.list_watchers = broken
            assert w.api("post", f"/tasks/{t['ref']}/comments", "ann", {"body": "hello"}).status_code == 201
            project = w.api("get", "/projects/RB", "ann").json()
            assert w.api("post", f"/tasks/{t['ref']}/move", "ann", {"statusId": status_of(project, "In progress")}).status_code == 200
            moved = w.api("get", f"/tasks?q={t['ref']}", "ann").json()["items"][0]
            edit = w.api("put", f"/tasks/{t['ref']}", "ann", {"expectedVersion": moved["version"], "statusId": status_of(project, "Done")})
            assert edit.status_code == 200
            # the comment exists once: nothing made the client retry
            assert w.api("get", f"/tasks/{t['ref']}/comments", "ann").json()["total"] == 1
            assert any("database blip" in m for m in log.warnings)

    def test_a_slow_user_directory_does_not_delay_the_write_the_notification_arrives_when_the_directory_answers(self, store):
        with start(store) as w:
            t = make_task(w, "ann", "RB", title="Fix", assignees=["bob"])
            # The directory the notifier reads (the events of the write read theirs from the cache, which is warm): a cold cache and a slow users plugin
            notifier = w.tasks.service.notifier
            real = notifier._users

            async def slow():
                await asyncio.sleep(1.5)
                return await real()

            notifier._users = slow
            started = time.monotonic()
            res = w.client.post(f"/api/v1/qcli/tasks/tasks/{t['ref']}/comments", headers=w.headers("ann"), json={"body": "any news?"})
            took = time.monotonic() - started
            assert res.status_code == 201
            assert took < 0.7
            assert kinds(w, "bob") == ["tasks.assigned"]
            w.run(w.tasks.when_notified())
            assert kinds(w, "bob") == ["tasks.assigned", "tasks.comment"]

    def test_a_bulk_request_tells_each_person_once(self, store):
        with start(store) as w:
            refs = [make_task(w, "ann", "RB", title=f"Task {i + 1}")["ref"] for i in range(30)]
            res = w.api("post", "/tasks/bulk", "ann", {"refs": refs, "set": {"addAssignees": ["bob", "cy"]}})
            assert res.status_code == 200
            assert res.json()["succeeded"] == 30
            for who in ("bob", "cy"):
                mine = inbox(w, who)
                assert len(mine) == 1, who
                n = mine[0]
                assert (n["kind"], n["title"], n["link"], n["audienceUsers"]) == ("tasks.assigned", "ann assigned you 30 tasks", "/x/tasks", [w.ids[who]])
                assert n["message"] == "RB-1 Task 1; RB-2 Task 2; RB-3 Task 3; RB-4 Task 4; RB-5 Task 5; and 25 more"
                assert n["data"]["kind"] == "assigned" and n["data"]["count"] == 30
            assert inbox(w, "ann") == []

    def test_a_bulk_of_one_task_reads_like_a_single_write_and_a_person_assigned_and_watching_is_told_once(self, store):
        with start(store) as w:
            a = make_task(w, "ann", "RB", title="A", assignees=["cy"])
            b = make_task(w, "ann", "RB", title="B", assignees=["cy"])
            c = make_task(w, "ann", "RB", title="C", assignees=["cy"])
            assert w.api("post", "/tasks/bulk", "ann", {"refs": [a["ref"]], "set": {"addAssignees": ["bob"]}}).status_code == 200
            assert [n["title"] for n in inbox(w, "bob")] == ["ann assigned RB-1 to you"]
            doing = status_of(w.api("get", "/projects/RB", "ann").json(), "In progress")
            before = len(inbox(w, "cy"))
            assert w.api("post", "/tasks/bulk", "ann", {"refs": [a["ref"], b["ref"], c["ref"]], "set": {"statusId": doing, "addAssignees": ["bob"]}}).status_code == 200
            # cy watches the three tasks (assigned): one notification for the request
            cy = inbox(w, "cy")[before:]
            assert len(cy) == 1
            assert cy[0]["kind"] == "tasks.status" and cy[0]["title"] == "ann moved 3 tasks to In progress"
            # bob: assigned to two more tasks (RB-1 already had him), told once, by the first kind
            bob = inbox(w, "bob")
            assert [n for n in bob if "bulk" in n["title"]] == []
            assert len(bob) == 2
            assert bob[1]["kind"] == "tasks.assigned" and bob[1]["title"] == "ann assigned you 2 tasks"

    def test_a_bulk_that_fails_for_some_tasks_tells_only_about_the_ones_that_changed(self, store):
        with start(store) as w:
            a = make_task(w, "ann", "RB", title="A")
            b = make_task(w, "ann", "RB", title="B")
            res = w.api("post", "/tasks/bulk", "ann", {"refs": [a["ref"], "RB-99", b["ref"]], "set": {"addAssignees": ["bob"]}})
            assert res.status_code == 200
            body = res.json()
            assert [body["succeeded"], body["failed"]] == [2, 1]
            assert [n["title"] for n in inbox(w, "bob")] == ["ann assigned you 2 tasks"]
