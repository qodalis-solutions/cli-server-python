"""The texts, keys and guards of the tasks notifications without a server: the notification of one kind, the bulk one, the daily digest, and the
notifier that plans for the people who can see the project and sends each notification in its own guard."""

from __future__ import annotations

import pytest

from qodalis_cli_server_abstractions.notifications import normalize_cli_notification_input
from qodalis_cli_tasks.notifications import (
    DEFAULT_NOTIFY_SETTINGS,
    NOTIFY_KINDS,
    REMINDERS_KEY_PREFIX,
    TasksNotifier,
    bulk_notification_input,
    notification_input,
    reminder_digest_input,
    reminder_key,
    task_link,
)

CONTENT = {"ref": "RB-1", "taskId": "t1", "projectKey": "RB", "taskTitle": "Fix the login", "actorName": "ann"}


def test_the_kinds_and_their_defaults():
    assert list(DEFAULT_NOTIFY_SETTINGS) == list(NOTIFY_KINDS)
    assert all(DEFAULT_NOTIFY_SETTINGS.values())


def test_a_notification_of_each_kind_has_its_key_text_and_link():
    n = notification_input("assigned", "u1", CONTENT, "v1")
    assert n == {
        "key": "tasks.assigned:t1:u1:v1", "kind": "tasks.assigned", "severity": "info", "title": "ann assigned RB-1 to you", "message": "Fix the login",
        "link": "/x/tasks?task=RB-1", "audienceUsers": ["u1"], "data": {"ref": "RB-1", "taskId": "t1", "projectKey": "RB", "kind": "assigned"},
    }
    assert task_link("RB-1") == "/x/tasks?task=RB-1"
    mention = notification_input("mentioned", "u1", {**CONTENT, "excerpt": "ask   @eve\nplease"}, "v2")
    assert mention["title"] == "ann mentioned you in RB-1" and mention["message"] == "ask @eve please"
    assert notification_input("comment", "u1", CONTENT, "c1")["message"] == "Fix the login"
    assert notification_input("status", "u1", {**CONTENT, "statusName": "Done"}, "s")["title"] == "ann moved RB-1 to Done"
    assert notification_input("status", "u1", CONTENT, "s")["title"] == "ann moved RB-1 to another status"
    assert notification_input("assigned", "u1", {k: v for k, v in CONTENT.items() if k != "actorName"}, "v")["title"] == "Someone assigned RB-1 to you"


def test_due_and_overdue_texts_and_severity():
    assert notification_input("due", "u1", CONTENT, "d")["title"] == "RB-1 is due tomorrow"
    overdue = notification_input("overdue", "u1", {**CONTENT, "dueAt": "2026-12-27T00:00:00.000Z"}, "d")
    assert (overdue["severity"], overdue["title"], overdue["message"]) == ("warning", "RB-1 is overdue", "Fix the login (was due 2026-12-27)")


def test_long_texts_are_clipped_and_the_result_is_a_valid_server_notification():
    n = notification_input("comment", "u1", {**CONTENT, "excerpt": "x" * 400, "taskTitle": "t" * 500}, "c")
    assert len(n["message"]) == 300 and n["message"].endswith("…")
    normalize_cli_notification_input(n)
    for kind in NOTIFY_KINDS:
        normalize_cli_notification_input(notification_input(kind, "u1", CONTENT, "v1"))


def test_a_bulk_notification_is_one_per_person_with_the_first_refs():
    tasks = [{"ref": f"RB-{i}", "taskId": f"t{i}", "title": f"Task {i}"} for i in range(1, 31)]
    n = bulk_notification_input("assigned", "u1", tasks, "ann", "req1")
    assert n["key"] == "tasks.assigned:bulk:u1:req1"
    assert n["title"] == "ann assigned you 30 tasks"
    assert n["message"] == "RB-1 Task 1; RB-2 Task 2; RB-3 Task 3; RB-4 Task 4; RB-5 Task 5; and 25 more"
    assert n["link"] == "/x/tasks" and n["data"]["count"] == 30 and len(n["data"]["refs"]) == 20
    assert bulk_notification_input("status", "u1", tasks[:3], "ann", "r", "In progress")["title"] == "ann moved 3 tasks to In progress"
    assert bulk_notification_input("status", "u1", tasks[:3], "ann", "r")["title"] == "ann changed the status of 3 tasks"
    assert bulk_notification_input("mentioned", "u1", tasks[:1], "ann", "r")["title"] == "ann mentioned you in 1 task"
    assert bulk_notification_input("comment", "u1", tasks[:2], "ann", "r")["title"] == "ann commented on 2 tasks"
    assert bulk_notification_input("due", "u1", tasks[:1], "ann", "r")["title"] == "1 task is due tomorrow"
    assert bulk_notification_input("overdue", "u1", tasks[:2], "ann", "r")["title"] == "2 tasks are overdue"
    assert bulk_notification_input("assigned", "u1", tasks[:2], "ann", "r")["message"] == "RB-1 Task 1; RB-2 Task 2"


def test_the_daily_digest_of_a_person():
    ref = lambda n, title: {"ref": f"RB-{n}", "taskId": f"t{n}", "title": title}  # noqa: E731
    both = reminder_digest_input("u1", "2026-12-28", {"due": [ref(1, "tomorrow")], "overdue": [ref(3, "late a week"), ref(2, "late")]})
    assert both["key"] == f"{REMINDERS_KEY_PREFIX}u1:2026-12-28" == reminder_key("u1", "2026-12-28")
    assert both["title"] == "1 task is due tomorrow, 2 are overdue"
    assert both["severity"] == "warning"
    assert both["message"] == "Overdue: RB-3 late a week; RB-2 late. Due tomorrow: RB-1 tomorrow"
    assert both["data"] == {"day": "2026-12-28", "due": 1, "overdue": 2, "refs": ["RB-3", "RB-2", "RB-1"]}
    only_due = reminder_digest_input("u1", "d", {"due": [ref(1, "a"), ref(2, "b")], "overdue": []})
    assert (only_due["title"], only_due["severity"]) == ("2 tasks are due tomorrow", "info")
    only_late = reminder_digest_input("u1", "d", {"due": [], "overdue": [ref(1, "a")]})
    assert only_late["title"] == "1 task is overdue"
    mixed = reminder_digest_input("u1", "d", {"due": [ref(1, "a")], "overdue": [ref(2, "b")]})
    assert mixed["title"] == "1 task is due tomorrow, 1 is overdue"
    normalize_cli_notification_input(both)


class _Notes:
    def __init__(self, fail_on=None):
        self.sent = []
        self.fail_on = fail_on

    def notify(self, n):
        if self.fail_on and self.fail_on in n["key"]:
            raise RuntimeError("the key is longer than 200 characters")
        self.sent.append(n)
        return {}


class _Log:
    def __init__(self):
        self.warnings = []

    def warning(self, m):
        self.warnings.append(m)


def _user(uid, perms=("tasks:use",), disabled=False, groups=()):
    return {"id": uid, "name": uid, "disabled": disabled, "groups": list(groups), "permissions": list(perms)}


def _notifier(notes, users, settings=None, log=None):
    async def directory():
        return users

    return TasksNotifier(notifications=lambda: notes, users=directory, settings=lambda: {**DEFAULT_NOTIFY_SETTINGS, **(settings or {})}, logger=log)


PUBLIC = {"private": False}
PRIVATE = {"private": True}


@pytest.mark.asyncio
async def test_the_notifier_tells_only_the_people_who_can_see_the_project():
    notes = _Notes()
    users = [_user("ann"), _user("bob"), _user("cy"), _user("dee", disabled=True), _user("eve", perms=("commands:execute",)), _user("tad", perms=("tasks:admin",))]
    n = _notifier(notes, users)
    told = await n.deliver(PUBLIC, [], {"actorId": "ann", "assigned": ["ann", "bob", "dee", "eve", "tad", "ghost"]}, CONTENT, "v1")
    assert [(t["userId"], t["kind"]) for t in told] == [("bob", "assigned"), ("tad", "assigned")]
    assert [x["audienceUsers"] for x in notes.sent] == [["bob"], ["tad"]]
    # a private project: only its members (and tasks:admin)
    notes.sent.clear()
    members = [{"kind": "user", "subjectId": "bob", "role": "member"}]
    told = await n.deliver(PRIVATE, members, {"actorId": "ann", "assigned": ["bob", "cy", "tad"]}, CONTENT, "v1")
    assert [t["userId"] for t in told] == ["bob", "tad"]
    # a member by group
    told = await _notifier(notes, [_user("gil", groups=["Devs"])]).deliver(PRIVATE, [{"kind": "group", "subjectId": "devs", "role": "viewer"}], {"assigned": ["gil"]}, CONTENT, "v1")
    assert [t["userId"] for t in told] == ["gil"]


@pytest.mark.asyncio
async def test_a_kind_that_is_off_is_not_sent_and_the_next_kind_names_the_person():
    notes = _Notes()
    n = _notifier(notes, [_user("bob")], {"assigned": False})
    assert n.enabled("assigned") is False and n.enabled("comment") is True
    told = await n.deliver(PUBLIC, [], {"actorId": "ann", "assigned": ["bob"], "mentioned": ["bob"]}, CONTENT, "v1")
    assert [(t["userId"], t["kind"]) for t in told] == [("bob", "mentioned")]


@pytest.mark.asyncio
async def test_a_notification_that_throws_is_logged_and_the_others_are_still_sent():
    notes, log = _Notes(fail_on=":bob:"), _Log()
    n = _notifier(notes, [_user("bob"), _user("cy"), _user("dee")], log=log)
    told = await n.deliver(PUBLIC, [], {"actorId": "ann", "assigned": ["bob", "cy", "dee"]}, CONTENT, "v1")
    assert [t["userId"] for t in told] == ["cy", "dee"]
    assert len(log.warnings) == 1 and "longer than 200" in log.warnings[0]


@pytest.mark.asyncio
async def test_nothing_is_sent_without_the_notifications_service_and_a_failing_directory_never_raises():
    quiet = TasksNotifier(notifications=lambda: None, users=lambda: None, settings=lambda: {})
    assert not quiet.available and quiet.available() is False
    assert await quiet.deliver(PUBLIC, [], {"assigned": ["bob"]}, CONTENT, "v") == []
    assert quiet.send({"key": "k"}) is False
    log = _Log()

    async def broken():
        raise RuntimeError("database blip")

    n = TasksNotifier(notifications=lambda: _Notes(), users=broken, settings=lambda: {}, logger=log)
    assert n.available and n.available() is True
    assert await n.deliver(PUBLIC, [], {"assigned": ["bob"]}, CONTENT, "v") == []
    assert any("database blip" in m for m in log.warnings)
    # nobody named: the directory is not even read
    assert await n.plan(PUBLIC, [], {}) == []
