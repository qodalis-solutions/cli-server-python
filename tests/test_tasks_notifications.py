"""Notifications of the tasks plugin (spec section 10): who is told for each kind of event, never the actor, never someone who cannot see the
project when it is sent, each kind switched off by its setting.  The daily reminders have their own file (``test_tasks_reminders.py``).
Port of tasks-notifications.test.ts."""

from __future__ import annotations

import pytest
from datetime import datetime, timedelta, timezone

from qodalis_server.notifications import QdNotificationViewer
from qodalis_server_tasks import DEFAULT_TASKS_SETTINGS

from .tasks_api_helpers import World, make_project, make_task, status_of, world

PEOPLE = {n: ["tasks:use"] for n in ("ann", "bob", "cy", "dee", "eve")}
STORES = ["memory", "sql"]


def members(*pairs):
    return {"members": [{"kind": "user", "subjectId": s, "role": r} for s, r in pairs]}


TEAM = members(("ann", "admin"), ("bob", "member"), ("cy", "member"), ("dee", "member"), ("eve", "member"))


def inbox(w: World, who: str):
    """What a person sees in the bell: tasks notifications, oldest first (the server's own notices are not ours)."""
    items = w.cli.notifications.list(QdNotificationViewer(w.ids[who], lambda p: True))["items"]
    return [n for n in reversed(items) if n["kind"].startswith("tasks.")]


def kinds(w: World, who: str):
    return [n["kind"] for n in inbox(w, who)]


def tick(w: World) -> World:
    """The bell lists newest first by the millisecond: a clock that moves one second per notification gives every one its own place."""
    counter = {"n": 0}

    def now():
        counter["n"] += 1
        return datetime(2026, 12, 20, tzinfo=timezone.utc) + timedelta(seconds=counter["n"])

    w.cli.notifications._now = now
    return w


def start(store, configure=None):
    from contextlib import contextmanager

    @contextmanager
    def cm():
        with world(store, PEOPLE, configure) as w:
            tick(w)
            make_project(w, "ann")
            assert w.api("put", "/projects/RB/members", "ann", TEAM).status_code == 200
            yield w

    return cm()


@pytest.mark.parametrize("store", STORES)
class TestNotifications:
    def test_assigned_the_people_named_are_told_the_actor_never(self, store):
        with start(store) as w:
            t = make_task(w, "ann", "RB", title="Fix the login", assignees=["ann", "bob", "cy"])
            assert kinds(w, "ann") == []
            assert kinds(w, "bob") == ["tasks.assigned"]
            assert kinds(w, "cy") == ["tasks.assigned"]
            assert kinds(w, "dee") == []
            n = inbox(w, "bob")[0]
            assert (n["title"], n["message"], n["severity"], n["link"], n["audienceUsers"]) == ("ann assigned RB-1 to you", "Fix the login", "info", "/x/tasks?task=RB-1", [w.ids["bob"]])
            assert n["key"] == f"tasks.assigned:{t['id']}:{w.ids['bob']}:v1"
            assert n["data"] == {"ref": "RB-1", "taskId": t["id"], "projectKey": "RB", "kind": "assigned"}
            # an update that adds one person tells that person only; removing and the self-assignment tell nobody
            assert w.api("put", f"/tasks/{t['ref']}", "ann", {"expectedVersion": t["version"], "assignees": ["bob", "cy", "dee"]}).status_code == 200
            assert [kinds(w, "bob"), kinds(w, "cy"), kinds(w, "dee")] == [["tasks.assigned"], ["tasks.assigned"], ["tasks.assigned"]]
            v = w.api("get", f"/tasks/{t['ref']}", "ann").json()["version"]
            assert w.api("put", f"/tasks/{t['ref']}", "ann", {"expectedVersion": v, "assignees": ["ann", "dee"]}).status_code == 200
            assert [kinds(w, "ann"), kinds(w, "dee")] == [[], ["tasks.assigned"]]

    def test_mentioned_the_people_a_description_or_a_comment_names_are_told_and_the_mention_is_unread_in_my_work(self, store):
        with start(store) as w:
            t = make_task(w, "ann", "RB", title="Docs", description="ask @eve and @bob", assignees=["bob"])
            assert kinds(w, "eve") == ["tasks.mentioned"]
            # bob is assigned and mentioned: the first kind that names him, assigned
            assert kinds(w, "bob") == ["tasks.assigned"]
            n = inbox(w, "eve")[0]
            assert (n["title"], n["message"]) == ("ann mentioned you in RB-1", "ask @eve and @bob")
            mine = w.api("get", "/my-work?kind=mentioned", "eve").json()
            assert [i["id"] for i in mine["items"]] == ["RB-1"]
            # a comment mentions cy, tells the assignee bob and watcher ann is the author (not told)
            assert w.api("post", f"/tasks/{t['ref']}/comments", "ann", {"body": "thanks @cy, bob please check"}).status_code == 201
            assert kinds(w, "cy") == ["tasks.mentioned"]
            assert kinds(w, "bob") == ["tasks.assigned", "tasks.comment"]
            assert kinds(w, "ann") == []
            # an edit that keeps the mention tells nobody again; one that adds a mention tells that person
            comments = w.api("get", f"/tasks/{t['ref']}/comments", "ann").json()["items"]
            assert w.api("put", f"/tasks/{t['ref']}/comments/{comments[0]['id']}", "ann", {"body": "thanks @cy and @dee, bob please check"}).status_code == 200
            assert [kinds(w, "cy"), kinds(w, "dee")] == [["tasks.mentioned"], ["tasks.mentioned"]]

    def test_a_comment_tells_the_assignees_and_the_watchers_not_its_author_status_changes_tell_the_watchers_not_who_moved_it(self, store):
        with start(store) as w:
            t = make_task(w, "ann", "RB", title="Ship it", assignees=["bob"])
            assert w.api("put", f"/tasks/{t['ref']}/watch", "cy").status_code == 200
            # ann (author, a watcher as the reporter), bob (assigned: a watcher) and cy watch it
            assert w.api("post", f"/tasks/{t['ref']}/comments", "bob", {"body": "on it"}).status_code == 201
            assert [kinds(w, "ann"), kinds(w, "bob"), kinds(w, "cy"), kinds(w, "dee")] == [["tasks.comment"], ["tasks.assigned"], ["tasks.comment"], []]
            doing = status_of(w.api("get", "/projects/RB", "ann").json(), "In progress")
            assert w.api("post", f"/tasks/{t['ref']}/move", "bob", {"statusId": doing}).status_code == 200
            assert kinds(w, "ann") == ["tasks.comment", "tasks.status"]
            assert inbox(w, "ann")[1]["title"] == "bob moved RB-1 to In progress"
            assert kinds(w, "cy") == ["tasks.comment", "tasks.status"]
            # bob moved it himself: not told
            assert kinds(w, "bob") == ["tasks.assigned"]
            # a comment is a new notification each time, a repeat of the same text too
            assert w.api("post", f"/tasks/{t['ref']}/comments", "bob", {"body": "on it"}).status_code == 201
            assert len([k for k in kinds(w, "ann") if k == "tasks.comment"]) == 2

    def test_never_to_someone_who_cannot_see_the_project_when_it_is_sent(self, store):
        with start(store) as w:
            make_project(w, "ann", key="PR", name="Private", private=True)
            assert w.api("put", "/projects/PR/members", "ann", members(("ann", "admin"), ("bob", "member"), ("cy", "member"))).status_code == 200
            t = make_task(w, "ann", "PR", title="Secret", assignees=["bob", "cy"])
            assert kinds(w, "bob") == ["tasks.assigned"]
            assert w.api("put", "/projects/PR/members", "ann", members(("ann", "admin"), ("cy", "member"))).status_code == 200
            assert w.api("post", f"/tasks/{t['ref']}/comments", "ann", {"body": "still on?"}).status_code == 201
            assert kinds(w, "bob") == ["tasks.assigned"]
            assert kinds(w, "cy") == ["tasks.assigned", "tasks.comment"]
            # a person who left and was mentioned before is not told about later mentions either: naming one now is refused
            assert w.api("post", f"/tasks/{t['ref']}/comments", "ann", {"body": "hello @bob"}).status_code == 400

    def test_each_kind_is_switched_off_by_its_setting_live(self, store):
        settings = {**DEFAULT_TASKS_SETTINGS, "notify": {"comment": False, "status": False}}
        with start(store, lambda b: b.set_settings(lambda: settings)) as w:
            t = make_task(w, "ann", "RB", title="Quiet", assignees=["bob"])
            assert w.api("post", f"/tasks/{t['ref']}/comments", "ann", {"body": "hi"}).status_code == 201
            doing = status_of(w.api("get", "/projects/RB", "ann").json(), "In progress")
            assert w.api("post", f"/tasks/{t['ref']}/move", "ann", {"statusId": doing}).status_code == 200
            assert kinds(w, "bob") == ["tasks.assigned"]
            settings = {**DEFAULT_TASKS_SETTINGS, "notify": {"assigned": False}}
            make_task(w, "ann", "RB", title="Another", assignees=["bob"])
            assert kinds(w, "bob") == ["tasks.assigned"]
            assert w.api("post", f"/tasks/{t['ref']}/comments", "ann", {"body": "now on"}).status_code == 201
            assert kinds(w, "bob") == ["tasks.assigned", "tasks.comment"]

    def test_without_a_notifications_service_or_without_the_users_plugin_nothing_fails_and_nobody_is_told(self, store):
        with start(store, lambda b: b.set_notifications(None)) as quiet:
            make_task(quiet, "ann", "RB", title="A", assignees=["bob"])
            assert kinds(quiet, "bob") == []
        with world(store, anonymous=True) as alone:
            assert alone.api("post", "/projects", None, {"key": "RB", "name": "RateBell"}).status_code == 201
            assert alone.api("post", "/tasks", None, {"project": "RB", "title": "A", "assignees": ["bob"]}).status_code == 201
            viewer = QdNotificationViewer("anonymous", lambda p: True)
            assert [n for n in alone.cli.notifications.list(viewer)["items"] if n["kind"].startswith("tasks.")] == []
