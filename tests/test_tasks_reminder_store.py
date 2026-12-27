"""The two store calls of the second review round (spec section 17), on every store: the claim of a reminder day (one run per day per
deployment, rows older than 30 days removed) and marking mentions read (only the caller's own unread rows, only on tasks they see)."""

from __future__ import annotations

import asyncio

import pytest

from .tasks_helpers import KINDS, at, mention, new_task, open_store, seed, sql_store_class, activity, uuid, sqlite_adapter, close_db, Recording

import sqlite3


@pytest.fixture(params=KINDS)
async def ts(request):
    opened = await open_store(request.param)
    yield opened
    await opened.close()


async def test_the_first_claim_of_a_day_wins_the_second_another_copy_or_a_second_call_does_not(ts):
    assert await ts.store.claim_reminder_run("2026-12-28", at(0)) is True
    assert await ts.store.claim_reminder_run("2026-12-28", at(1)) is False
    assert await ts.store.claim_reminder_run("2026-12-29", at(2)) is True


async def test_two_claims_at_once_exactly_one_wins(ts):
    got = await asyncio.gather(*[ts.store.claim_reminder_run("2026-12-28", at(0)) for _ in range(6)])
    assert sum(1 for g in got if g) == 1


async def test_rows_started_before_a_time_are_removed_the_others_stay_claimed(ts):
    await ts.store.claim_reminder_run("2026-11-01", "2026-11-01T08:00:00.000Z")
    await ts.store.claim_reminder_run("2026-12-20", "2026-12-20T08:00:00.000Z")
    assert await ts.store.prune_reminder_runs("2026-12-01T00:00:00.000Z") == 1
    assert await ts.store.claim_reminder_run("2026-11-01", at(0)) is True
    assert await ts.store.claim_reminder_run("2026-12-20", at(0)) is False


async def test_the_reminder_runs_table_is_qcli_tasks_reminder_runs_with_day_and_started_at_made_by_its_own_migration_and_a_database_of_the_first_migration_gets_it():
    cls = sql_store_class()
    db = sqlite3.connect(":memory:", check_same_thread=False)
    try:
        store = cls(Recording(sqlite_adapter(db)))
        await store.ready()
        columns = list(db.execute("PRAGMA table_info(QcliTasksReminderRuns)"))
        assert {"Day", "StartedAt"} <= {c[1] for c in columns}
        assert next(c for c in columns if c[1] == "Day")[5] == 1
        # A database made by the first migration only (before this table existed) is completed on start
        db.execute("DROP TABLE QcliTasksReminderRuns")
        db.execute("DELETE FROM QcliMigrations WHERE Id = '2'")
        db.commit()
        again = cls(Recording(sqlite_adapter(db)))
        await again.ready()
        assert await again.claim_reminder_run("2026-12-28", at(0)) is True
    finally:
        await close_db(db)


# ------------------------------------------------------------------------------------------------------------------ marking mentions read


async def world(ts):
    store = ts.store
    pub = await seed(store, {"key": "PU"})
    priv = await seed(store, {"key": "PR", "private": True}, [{"kind": "user", "subjectId": "ann", "role": "member"}])

    async def mk(p):
        return await store.create_task(new_task(p.project["id"], p.statuses[0]["id"]), at(1))

    a, b, hidden = await mk(pub), await mk(pub), await mk(priv)
    # mentions are written with the task; give ann two on b, one on the private task, bob one on a
    for task, user in [(b, "ann"), (b, "ann"), (hidden, "ann"), (a, "bob")]:
        await store.update_task(task["id"], {"set": {}, "activity": [], "watchers": [], "mentions": [mention(task["id"], user, 5, by="bob")], "now": at(6)})
    return a, b, hidden


async def test_marking_answers_the_number_of_mention_rows_that_changed_only_the_callers_and_a_second_call_changes_none(ts):
    a, b, hidden = await world(ts)
    everyone = {"all": True}
    assert await ts.store.mark_mentions_read("ann", everyone, at(10), [b["id"]]) == 2
    assert await ts.store.mark_mentions_read("ann", everyone, at(11), [b["id"]]) == 0
    # bob's mention on a is untouched by ann's call
    assert await ts.store.mark_mentions_read("ann", everyone, at(12), [a["id"]]) == 0
    assert await ts.store.mark_mentions_read("bob", everyone, at(13), [a["id"]]) == 1


async def test_without_task_ids_it_marks_every_unread_mention_of_the_caller_in_the_tasks_the_scope_sees_and_not_the_ones_of_tasks_it_does_not_see(ts):
    a, b, hidden = await world(ts)
    # ann is a member of the private project; a person who is not sees no mention there
    outsider = {"userId": "zed", "groups": []}
    await ts.store.update_task(hidden["id"], {"set": {}, "activity": [], "watchers": [], "mentions": [mention(hidden["id"], "zed", 7, by="bob")], "now": at(7)})
    assert await ts.store.mark_mentions_read("zed", outsider, at(20)) == 0
    assert await ts.store.mark_mentions_read("ann", {"userId": "ann", "groups": []}, at(21)) == 3
    assert await ts.store.mark_mentions_read("ann", {"userId": "ann", "groups": []}, at(22)) == 0
    # zed's row on the private task is still unread: zed saw nothing, so nothing changed
    assert await ts.store.mark_mentions_read("zed", {"all": True}, at(23)) == 1


async def test_a_deleted_task_is_not_counted(ts):
    a, b, hidden = await world(ts)
    await ts.store.soft_delete_task(b["id"], None, activity(b["id"], "deleted", 30, actorId="x"), at(30))
    assert await ts.store.mark_mentions_read("ann", {"all": True}, at(31)) == 1
