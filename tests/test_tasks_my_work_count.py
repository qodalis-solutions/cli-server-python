"""The menu badge and the mentions of My work: ``GET /my-work/count`` (counts only, cached for a moment, dropped by what changes them),
``POST /my-work/mentions/read`` (task refs or all), and the registry of My work providers as a service another plugin resolves
(Node: tasks-my-work-count.test.ts)."""

from __future__ import annotations

import asyncio
import re
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import ANY

import pytest

from qodalis_server_tasks.service import TasksService

from .tasks_api_helpers import expect, make_project, make_task, match, world

DAY = {"timeZone": ANY, "today": ANY}
USERS = {"ann": ["tasks:use"], "bob": ["tasks:use"], "none": []}

pytestmark = pytest.mark.parametrize("store", ["memory", "sql"])


def start(store, w_ctx):
    w = w_ctx
    make_project(w, "ann")
    expect(w.api("put", "/projects/RB/members", "ann", {"members": [{"kind": "user", "subjectId": "ann", "role": "admin"}, {"kind": "user", "subjectId": "bob", "role": "member"}]}), 200)
    return w


def count(w, who):
    return w.api("get", "/my-work/count", who).json()


def test_answers_the_counts_per_kind_and_the_total(store):
    with world(store, USERS) as ctx:
        w = start(store, ctx)
        assert count(w, "bob") == {"total": 0, "totals": {"assigned": 0, "due": 0, "mentioned": 0, "watching": 0}, "unavailable": [], **DAY}
        tomorrow = (datetime.now(timezone.utc) + timedelta(days=1)).strftime("%Y-%m-%dT%H:%M:%S.000Z")
        make_task(w, "ann", "RB", title="One", assignees=["bob"], dueAt=tomorrow)
        make_task(w, "ann", "RB", title="Two", description="ping @bob")
        make_task(w, "bob", "RB", title="Three")
        assert count(w, "bob") == {"total": 2, "totals": {"assigned": 1, "due": 1, "mentioned": 1, "watching": 2}, "unavailable": [], **DAY}
        assert count(w, "ann")["totals"] == {"assigned": 0, "due": 0, "mentioned": 0, "watching": 2}
        assert w.api("get", "/my-work/count", "none").status_code == 403
        assert w.api("get", "/my-work/count").status_code == 401


def test_it_is_counts_only_and_cached_for_a_moment(store):
    with world(store, USERS) as ctx:
        w = start(store, ctx)
        make_task(w, "ann", "RB", title="One", assignees=["bob"])
        count(w, "bob")
        if store == "sql":
            w.statements.clear()
            w.call(w.tasks.service.cache.delete_by_tag, "lists")
            count(w, "bob")
            sql = [s for s in w.statements if re.search(r"Tasks", s)]
            assert len(sql) > 0
            # every statement on the tasks is a COUNT: a badge never loads rows
            for s in sql:
                assert re.search(r"COUNT\(\*\)", s), s
            before = len(w.statements)
            count(w, "bob")
            assert len(w.statements) == before
        # any task write drops it: the next ask sees it at once
        assert count(w, "bob")["totals"]["assigned"] == 1
        make_task(w, "ann", "RB", title="Two", assignees=["bob"])
        assert count(w, "bob")["totals"]["assigned"] == 2
        make_task(w, "ann", "RB", title="Three", assignees=["ann"])
        # the counts of one person are not another's
        assert [count(w, "bob")["totals"]["assigned"], count(w, "ann")["totals"]["assigned"]] == [2, 1]


def test_mentions_read_by_ref_by_id_all(store):
    with world(store, USERS) as ctx:
        w = start(store, ctx)
        t1 = make_task(w, "ann", "RB", title="One", description="cc @bob")
        make_task(w, "ann", "RB", title="Two", description="cc @bob")
        make_task(w, "ann", "RB", title="Three", description="cc @bob")
        make_project(w, "ann", key="PR", name="Private", private=True)
        hidden = make_task(w, "ann", "PR", title="Hidden")
        assert count(w, "bob")["totals"]["mentioned"] == 3

        some = expect(w.api("post", "/my-work/mentions/read", "bob", {"refs": ["RB-1", hidden["ref"], "RB-99", t1["id"]]}), 200)
        # marked counts the caller's mention rows that changed: the one on RB-1 (named twice, by ref and by id), none for what cannot be seen
        assert some.json() == {"marked": 1, "mentioned": 2}
        assert count(w, "bob")["totals"]["mentioned"] == 2
        assert sorted(i["id"] for i in w.api("get", "/my-work?kind=mentioned", "bob").json()["items"]) == ["RB-2", "RB-3"]
        read = [e for e in w.events if e.type == "task:mentions-read"]
        assert len(read) == 1
        match(read[0].data, {"actor": {"name": "bob"}, "marked": 1})

        assert expect(w.api("post", "/my-work/mentions/read", "bob", {"all": True}), 200).json() == {"marked": 2, "mentioned": 0}
        # nothing unread: nothing changed, and the person's other windows are not told again
        assert expect(w.api("post", "/my-work/mentions/read", "bob", {"all": True}), 200).json() == {"marked": 0, "mentioned": 0}
        assert expect(w.api("post", "/my-work/mentions/read", "bob", {"refs": ["RB-1"]}), 200).json() == {"marked": 0, "mentioned": 0}
        assert len([e for e in w.events if e.type == "task:mentions-read"]) == 2
        make_task(w, "ann", "RB", title="Four", description="cc @bob")
        # ``ids`` is the old name of ``refs``, and ``ids: 'all'`` of ``all: true``
        assert expect(w.api("post", "/my-work/mentions/read", "bob", {"ids": "all"}), 200).json() == {"marked": 1, "mentioned": 0}
        make_task(w, "ann", "RB", title="Four b", description="cc @bob")
        assert expect(w.api("post", "/my-work/mentions/read", "bob", {"ids": ["RB-5"]}), 200).json() == {"marked": 1, "mentioned": 0}
        # another person's mentions are not touched
        make_task(w, "bob", "RB", title="Five", description="cc @ann")
        expect(w.api("post", "/my-work/mentions/read", "bob", {"all": True}), 200)
        assert count(w, "ann")["totals"]["mentioned"] == 1


def test_opening_a_task_does_not_read_its_mentions(store):
    with world(store, USERS) as ctx:
        w = start(store, ctx)
        make_task(w, "ann", "RB", title="One", description="cc @bob")
        assert count(w, "bob")["totals"]["mentioned"] == 1
        expect(w.api("get", "/tasks/RB-1", "bob"), 200)
        assert count(w, "bob")["totals"]["mentioned"] == 1
        expect(w.api("post", "/my-work/mentions/read", "bob", {"refs": ["RB-1"]}), 200)
        assert count(w, "bob")["totals"]["mentioned"] == 0
        for body in [{}, {"refs": []}, {"refs": "some"}, {"refs": [1]}, {"refs": [f"RB-{i + 1}" for i in range(201)]}]:
            res = w.api("post", "/my-work/mentions/read", "bob", body)
            assert res.status_code == 400, str(body)[:40]
            match(res.json(), {"error": "invalid_field", "field": "refs"})
        assert w.api("post", "/my-work/mentions/read", "none", {"all": True}).status_code == 403
    with world(store, anonymous=True) as alone:
        assert alone.api("post", "/my-work/mentions/read", None, {"all": True}).status_code == 400


def test_the_providers_of_other_plugins_are_counted_too(store):
    with world(store, USERS) as ctx:
        w = start(store, ctx)
        tasks = w.cli.builder.plugin_services.get("tasks")
        assert tasks is w.tasks.service and isinstance(tasks, TasksService)

        async def lst(_u, _q):
            return []

        async def cnt(_u):
            return {"approval": 3}

        off = tasks.my_work.register(SimpleNamespace(source="flows", kinds=["approval"], list=lst, count=cnt))
        assert count(w, "bob") == {"total": 3, "totals": {"assigned": 0, "due": 0, "mentioned": 0, "watching": 0, "approval": 3}, "unavailable": [], **DAY}
        off()
    with world(store, USERS, configure=lambda b: b.set_my_work_timeout(50)) as w2:
        async def forever(_u):
            await asyncio.sleep(60)

        w2.cli.builder.plugin_services.get("tasks").my_work.register(SimpleNamespace(source="slow", kinds=["slow"], list=lst, count=forever))
        answer = w2.api("get", "/my-work/count", "bob").json()
        match(answer, {"total": 0, "unavailable": ["slow"]})
        assert "slow" not in answer["totals"]
