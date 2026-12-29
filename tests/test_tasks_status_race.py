"""A status deleted while a task is written into it: the write is refused (409 conflict) on both stores, and no task points at a missing status
(Node: tasks-status-race.test.ts; here at the service, where a held write and a delete can run at the same time)."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from qodalis_server_tasks.errors import TasksError
from qodalis_server_tasks.service import SYSTEM_CALLER, TasksService

from .tasks_helpers import open_store


class Gated:
    """A store whose next task write (``create_task`` or ``update_task``) is held just before it runs, until ``release()``: everything the service
    checked before stays as it was."""

    def __init__(self, inner: Any) -> None:
        self.inner = inner
        self.armed = False
        self.hit = asyncio.Event()
        self.gate = asyncio.Event()

    def arm(self) -> None:
        self.armed = True

    def release(self) -> None:
        self.gate.set()

    def __getattr__(self, name: str) -> Any:
        value = getattr(self.inner, name)
        if name in ("create_task", "update_task"):
            async def held(*args: Any, **kwargs: Any) -> Any:
                if self.armed:
                    self.armed = False
                    self.hit.set()
                    await self.gate.wait()
                return await value(*args, **kwargs)

            return held
        return value


class Setup:
    pass


async def setup(kind: str) -> Setup:
    s = Setup()
    s.made = await open_store(kind)
    s.gate = Gated(s.made.store)
    s.service = TasksService(store=s.gate)
    p = await s.service.create_project(SYSTEM_CALLER, {"key": "RB", "name": "RateBell"})
    s.review = next(x["id"] for x in p["statuses"] if x["name"] == "Review")
    s.done = next(x["id"] for x in p["statuses"] if x["name"] == "Done")
    s.task = await s.service.create_task(SYSTEM_CALLER, {"project": "RB", "title": "A task"})
    return s


async def delete_review(s: Setup) -> None:
    """Deletes Review (moving its tasks to Done) while the held write waits."""
    await s.gate.hit.wait()
    await s.service.delete_status(SYSTEM_CALLER, "RB", s.review, s.done)


async def consistent(s: Setup, expected: int) -> None:
    listed = await s.service.list_tasks(SYSTEM_CALLER, {"project": "RB"})
    assert listed["total"] == expected
    board = await s.service.board(SYSTEM_CALLER, "RB")
    assert sum(len(c["items"]) for c in board["statuses"]) == expected
    project = (await s.service.list_projects(SYSTEM_CALLER))["items"][0]
    assert project["taskCount"] == expected
    for item in listed["items"]:
        assert item["status"]["name"] != ""


@pytest.fixture(params=["memory", "sqlite"])
def kind(request):
    return request.param


async def test_refuses_a_move_into_it(kind):
    s = await setup(kind)
    try:
        s.gate.arm()
        pending = asyncio.ensure_future(s.service.move_task(SYSTEM_CALLER, s.task["ref"], {"statusId": s.review}))
        await delete_review(s)
        s.gate.release()
        with pytest.raises(TasksError) as err:
            await pending
        assert err.value.status == 409
        assert err.value.code == "conflict"
        await consistent(s, 1)
        assert (await s.service.get_task(SYSTEM_CALLER, s.task["ref"]))["status"]["id"] != s.review
    finally:
        await s.made.close()


async def test_refuses_a_put_with_status_id_into_it(kind):
    s = await setup(kind)
    try:
        s.gate.arm()
        pending = asyncio.ensure_future(s.service.update_task(SYSTEM_CALLER, s.task["ref"], {"expectedVersion": s.task["version"], "statusId": s.review}))
        await delete_review(s)
        s.gate.release()
        with pytest.raises(TasksError) as err:
            await pending
        assert err.value.status == 409
        assert err.value.code == "conflict"
        await consistent(s, 1)
    finally:
        await s.made.close()


async def test_refuses_a_create_into_it(kind):
    s = await setup(kind)
    try:
        s.gate.arm()
        pending = asyncio.ensure_future(s.service.create_task(SYSTEM_CALLER, {"project": "RB", "title": "late", "statusId": s.review}))
        await delete_review(s)
        s.gate.release()
        with pytest.raises(TasksError) as err:
            await pending
        assert err.value.status == 409
        assert err.value.code == "conflict"
        await consistent(s, 1)
    finally:
        await s.made.close()


async def test_a_bulk_status_change_into_it_is_read_again_and_refused_as_the_status_it_is_now_gone(kind):
    s = await setup(kind)
    try:
        s.gate.arm()
        pending = asyncio.ensure_future(s.service.bulk(SYSTEM_CALLER, {"refs": [s.task["ref"]], "set": {"statusId": s.review}}))
        await delete_review(s)
        s.gate.release()
        res = await pending
        first = res["results"][0]
        assert first["ok"] is False and first["error"] == "invalid_field" and first["field"] == "statusId"
        await consistent(s, 1)
    finally:
        await s.made.close()
