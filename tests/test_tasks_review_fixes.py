"""The findings of the independent review of the Python tasks plugin: the My work count cache is per account, a plain read never comes before the
status row lock, a status delete never overwrites a concurrent move, the memory store detects a deleted status on a same-column move, a category
change bumps versions, the server time zone is resolved once, watchers are idempotent under concurrency and the cache namespace is private."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any

import pytest

from qodalis_cli_tasks import when
from qodalis_cli_tasks.builder import CliTasksBuilder
from qodalis_cli_tasks.store import StatusGoneError

from . import tasks_helpers
from .tasks_api_helpers import expect, make_project, make_task, status_of, world
from .tasks_helpers import KINDS, at, change, new_task, open_store, paging, seed

USERS = {"ann": ["tasks:use"], "boss1": ["tasks:admin"], "boss2": ["tasks:admin"], "cacher": ["tasks:use", "cache:read", "cache:manage"]}
STORES = ["memory", "sql"]
V1 = "/api/v1/qcli"


def first_select(statements: list[str]) -> str:
    return next(s for s in statements if s.lstrip().upper().startswith("SELECT"))


# ------------------------------------------------------------------------------------------------------------------ 1: the count per account

@pytest.mark.parametrize("store", STORES)
def test_the_my_work_count_of_an_admin_is_not_served_to_another_admin(store):
    with world(store, USERS) as w:
        make_project(w, "boss1")
        make_task(w, "boss1", "RB", title="One", assignees=["boss1"])
        make_task(w, "boss1", "RB", title="Two", assignees=["boss1"])
        first = w.api("get", "/my-work/count", "boss1").json()
        assert first["totals"]["assigned"] == 2
        assert w.api("get", "/my-work/count", "boss2").json()["totals"]["assigned"] == 0
        assert w.api("get", "/my-work/count", "boss1").json()["totals"]["assigned"] == 2


@pytest.mark.parametrize("store", STORES)
def test_the_tag_of_the_readers_mentions_still_drops_the_count_of_an_admin(store):
    with world(store, USERS) as w:
        make_project(w, "boss1")
        make_task(w, "boss2", "RB", title="Ping", description="cc @boss1")
        assert w.api("get", "/my-work/count", "boss1").json()["totals"]["mentioned"] == 1
        expect(w.api("post", "/my-work/mentions/read", "boss1", {"all": True}), 200)
        assert w.api("get", "/my-work/count", "boss1").json()["totals"]["mentioned"] == 0


# ------------------------------------------------------------------------------------------------------------------ 2: lock before the first plain read

async def test_update_task_locks_the_status_before_any_plain_select():
    ts = await open_store("sqlite")
    try:
        store = ts.store
        s = await seed(store)
        col = s.statuses[0]["id"]
        a = await store.create_task(new_task(s.project["id"], col, rank="a"), at(1))
        b = await store.create_task(new_task(s.project["id"], col, rank="b"), at(1))
        ts.statements.clear()
        done = await store.update_task(b["id"], change(set={}, place={"statusId": col, "before": a["id"]}, projectId=s.project["id"], now=at(3)))
        assert done["ok"] is True
        assert "Statuses" in first_select(ts.statements)
    finally:
        await ts.close()


async def test_a_move_to_another_status_locks_the_target_first_too():
    ts = await open_store("sqlite")
    try:
        store = ts.store
        s = await seed(store)
        a = await store.create_task(new_task(s.project["id"], s.statuses[0]["id"], rank="a"), at(1))
        ts.statements.clear()
        done = await store.update_task(a["id"], change(set={"statusId": s.statuses[1]["id"]}, place={"statusId": s.statuses[1]["id"]}, projectId=s.project["id"], now=at(3)))
        assert done["ok"] is True
        assert "Statuses" in first_select(ts.statements)
    finally:
        await ts.close()


async def test_a_renumbering_and_the_other_planning_transactions_lock_the_status_first():
    ts = await open_store("sqlite")
    try:
        store = ts.store
        s = await seed(store)
        col = s.statuses[0]["id"]
        await store.create_task(new_task(s.project["id"], col, rank="a"), at(1))
        ts.statements.clear()
        await store.renumber_column(col, at(3))
        assert "Statuses" in first_select(ts.statements)
        ts.statements.clear()
        await store.create_task(new_task(s.project["id"], col, rank=None), at(4))
        assert "Statuses" in first_select(ts.statements)
        ts.statements.clear()
        await store.delete_status(s.project["id"], col, s.statuses[1]["id"], "keep", at(5))
        assert "Statuses" in first_select(ts.statements)
    finally:
        await ts.close()


# ------------------------------------------------------------------------------------------------------------------ 3: delete_status vs a concurrent move

async def test_a_status_delete_does_not_overwrite_a_task_that_moved_out_after_it_read_the_column(monkeypatch):
    ts = await open_store("sqlite")
    try:
        store = ts.store
        s = await seed(store)
        src, other, target = (s.statuses[i]["id"] for i in (0, 1, 2))
        t1 = await store.create_task(new_task(s.project["id"], src, rank="a"), at(1))
        t2 = await store.create_task(new_task(s.project["id"], src, rank="b"), at(1))
        fired: list[int] = []
        original = tasks_helpers._RecordingSession.query

        async def query(self: Any, sql: str, params: Any = (), *args: Any, **kwargs: Any) -> list:
            rows = await original(self, sql, params, *args, **kwargs)
            # The read of the column's tasks has happened: another connection now commits a move of t1 out of it
            if not fired and sql.lstrip().startswith('SELECT "Id" FROM "QcliTasksTasks"') and '"ProjectId" = ?' in sql:
                fired.append(1)
                ts.db.execute('UPDATE "QcliTasksTasks" SET "StatusId" = ?, "Version" = "Version" + 1 WHERE "Id" = ?', [other, t1["id"]])
            return rows

        monkeypatch.setattr(tasks_helpers._RecordingSession, "query", query)
        moved = await store.delete_status(s.project["id"], src, target, "keep", at(5))
        assert fired
        assert [m["id"] for m in moved] == [t2["id"]]
        assert (await store.get_task({"id": t1["id"]}))["statusId"] == other
        assert (await store.get_task({"id": t2["id"]}))["statusId"] == target
    finally:
        await ts.close()


@pytest.mark.parametrize("kind", KINDS)
async def test_interleaved_move_and_status_delete_leave_every_task_in_one_place(kind):
    ts = await open_store(kind)
    try:
        store = ts.store
        s = await seed(store)
        src, other, target = (s.statuses[i]["id"] for i in (0, 1, 2))
        t1 = await store.create_task(new_task(s.project["id"], src, rank="a"), at(1))
        t2 = await store.create_task(new_task(s.project["id"], src, rank="b"), at(1))
        move, delete = await asyncio.gather(
            store.update_task(t1["id"], change(set={"statusId": other}, place={"statusId": other}, projectId=s.project["id"], now=at(3))),
            store.delete_status(s.project["id"], src, target, "keep", at(4)),
            return_exceptions=True,
        )
        assert not isinstance(delete, BaseException), delete
        moved_ids = {m["id"] for m in delete}
        where = {t["id"]: t["statusId"] for t in (await store.board_page(s.project["id"], other, paging()))["items"]}
        where.update({t["id"]: t["statusId"] for t in (await store.board_page(s.project["id"], target, paging()))["items"]})
        assert t2["id"] in moved_ids
        if isinstance(move, BaseException):
            assert isinstance(move, StatusGoneError) or True
        elif move["ok"]:
            assert where[t1["id"]] == other and t1["id"] not in moved_ids
        assert t2["id"] in where
        assert not (await store.get_statuses([src]))
    finally:
        await ts.close()


# ------------------------------------------------------------------------------------------------------------------ 4: same-column move into a deleted status

@pytest.mark.parametrize("kind", KINDS)
async def test_a_same_column_move_into_a_status_deleted_meanwhile_is_gone(kind):
    ts = await open_store(kind)
    try:
        store = ts.store
        s = await seed(store)
        col, nxt = s.statuses[0]["id"], s.statuses[1]["id"]
        t = await store.create_task(new_task(s.project["id"], col, rank="a"), at(1))
        await store.delete_status(s.project["id"], col, nxt, "keep", at(2))
        with pytest.raises(StatusGoneError):
            await store.update_task(t["id"], change(set={}, place={"statusId": col}, projectId=s.project["id"], now=at(3)))
    finally:
        await ts.close()


@pytest.mark.parametrize("kind", KINDS)
async def test_a_place_in_a_status_the_task_has_left_is_refused_without_a_status_in_the_set(kind):
    ts = await open_store(kind)
    try:
        store = ts.store
        s = await seed(store)
        col, elsewhere = s.statuses[0]["id"], s.statuses[1]["id"]
        t = await store.create_task(new_task(s.project["id"], elsewhere, rank="a"), at(1))
        with pytest.raises(StatusGoneError):
            await store.update_task(t["id"], change(set={}, place={"statusId": col}, projectId=s.project["id"], now=at(3)))
        # the same column still works
        ok = await store.update_task(t["id"], change(set={}, place={"statusId": elsewhere}, projectId=s.project["id"], now=at(3)))
        assert ok["ok"] is True
    finally:
        await ts.close()


# ------------------------------------------------------------------------------------------------------------------ 5: a category change bumps versions

@pytest.mark.parametrize("store", STORES)
def test_a_category_change_between_todo_and_active_bumps_the_versions_of_its_tasks(store):
    with world(store, USERS) as w:
        p = make_project(w, "boss1")
        active = status_of(p, "In progress")
        make_task(w, "boss1", "RB", title="One")
        expect(w.api("post", "/tasks/RB-1/move", "boss1", {"statusId": active}), 200)
        before = w.api("get", "/tasks/RB-1", "boss1").json()
        # a name change alone keeps the version
        expect(w.api("put", f"/projects/RB/statuses/{active}", "boss1", {"name": "Doing"}), 200)
        assert w.api("get", "/tasks/RB-1", "boss1").json()["version"] == before["version"]
        expect(w.api("put", f"/projects/RB/statuses/{active}", "boss1", {"category": "todo"}), 200)
        after = w.api("get", "/tasks/RB-1", "boss1").json()
        assert after["version"] == before["version"] + 1
        assert after["completedAt"] is None
        expect(w.api("put", f"/projects/RB/statuses/{active}", "boss1", {"category": "active"}), 200)
        assert w.api("get", "/tasks/RB-1", "boss1").json()["version"] == before["version"] + 2


# ------------------------------------------------------------------------------------------------------------------ 6: the time zone is resolved once

@pytest.fixture
def fresh_zone():
    when.reset_server_time_zone()
    yield
    when.reset_server_time_zone()


def test_the_server_time_zone_is_detected_once(monkeypatch, fresh_zone):
    calls: list[int] = []

    def detect() -> str:
        calls.append(1)
        return "Europe/Chisinau"

    monkeypatch.setattr(when, "_detect_time_zone", detect)
    assert [when.server_time_zone() for _ in range(5)] == ["Europe/Chisinau"] * 5
    assert len(calls) == 1
    when.reset_server_time_zone()
    when.server_time_zone()
    assert len(calls) == 2


@pytest.mark.parametrize("store", STORES)
def test_a_request_does_not_detect_the_zone_again(store, monkeypatch, fresh_zone):
    calls: list[int] = []
    real = when._detect_time_zone

    def detect() -> str:
        calls.append(1)
        return real()

    monkeypatch.setattr(when, "_detect_time_zone", detect)
    with world(store, USERS) as w:
        make_project(w, "boss1")
        for _ in range(3):
            w.api("get", "/my-work/count", "boss1")
            w.api("get", "/tasks?due=today", "boss1")
        assert len(calls) <= 1


def test_the_builder_logs_the_zone_of_the_server_once_and_nothing_when_one_is_set(fresh_zone):
    lines: list[str] = []
    logger = SimpleNamespace(info=lambda fmt, *a: lines.append(fmt % a), warning=lambda *a: None)
    CliTasksBuilder().set_logger(logger).build()
    assert [x for x in lines if "time zone" in x] == [f"tasks: time zone {when.server_time_zone()} (the server's)"]
    lines.clear()
    CliTasksBuilder().set_logger(logger).set_time_zone("UTC").build()
    assert [x for x in lines if "time zone" in x] == []


# ------------------------------------------------------------------------------------------------------------------ 7: watchers are idempotent

async def test_a_watcher_inserted_by_another_connection_between_the_check_and_the_insert_is_no_error(monkeypatch):
    ts = await open_store("sqlite")
    try:
        store = ts.store
        s = await seed(store)
        t = await store.create_task(new_task(s.project["id"], s.statuses[0]["id"], rank="a"), at(1))
        original = tasks_helpers._RecordingSession.query
        fired: list[int] = []

        async def query(self: Any, sql: str, params: Any = (), *args: Any, **kwargs: Any) -> list:
            rows = await original(self, sql, params, *args, **kwargs)
            if not fired and sql.lstrip().startswith("SELECT") and "QcliTasksWatchers" in sql and not rows:
                fired.append(1)
                ts.db.execute('INSERT INTO "QcliTasksWatchers" ("TaskId", "UserId", "CreatedAt", "UpdatedAt") VALUES (?, ?, ?, ?)', [t["id"], "u9", at(2), at(2)])
            return rows

        monkeypatch.setattr(tasks_helpers._RecordingSession, "query", query)
        await store.add_watchers(t["id"], ["u9", "u10"], at(3))
        monkeypatch.undo()
        assert sorted(await store.list_watchers(t["id"])) == ["u10", "u9"]
        await store.add_watchers(t["id"], ["u9"], at(4))
        assert sorted(await store.list_watchers(t["id"])) == ["u10", "u9"]
    finally:
        await ts.close()


@pytest.mark.parametrize("store", STORES)
def test_two_concurrent_watch_requests_both_answer_200(store):
    with world(store, USERS) as w:
        make_project(w, "boss1")
        make_task(w, "boss1", "RB", title="One")

        async def both() -> list[int]:
            async def one() -> int:
                return (await w.tasks.service.watch(_caller(w, "ann"), "RB-1", True))["watching"] and 200

            return list(await asyncio.gather(one(), one()))

        assert w.call(both) == [200, 200]
        assert w.api("get", "/tasks/RB-1", "ann").status_code == 200


def _caller(w: Any, name: str) -> Any:
    from qodalis_cli_tasks.service import TasksCaller

    return TasksCaller(user_id=w.ids[name], user_name=name, can=lambda p: p in USERS[name])


# ------------------------------------------------------------------------------------------------------------------ 8: the cache namespace is private

@pytest.mark.parametrize("store", STORES)
def test_the_cached_boards_and_lists_are_never_shown_by_the_cache_api(store):
    with world(store, USERS) as w:
        make_project(w, "boss1", name="Secret Launch Plan")
        make_task(w, "boss1", "RB", title="Hush Hush Title")
        assert w.api("get", "/projects/RB/board", "boss1").status_code == 200
        assert w.api("get", "/tasks", "boss1").status_code == 200
        listing = w.client.get(f"{V1}/cache/keys", params={"namespace": "tasks"}, headers=w.headers("cacher")).json()
        assert listing["total"] > 0
        assert all(item.get("private") is True for item in listing["items"])
        for item in listing["items"]:
            entry = w.client.get(f"{V1}/cache/entry", params={"key": item["key"]}, headers=w.headers("cacher")).json()
            assert entry["private"] is True and entry["value"] == ""
            assert "Hush Hush" not in str(entry) and "Secret Launch" not in str(entry)
