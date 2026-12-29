"""Bulk applies each item to the task as it is now: one conflict is absorbed, two in a row give that item ``conflict``, a throwing item is ``internal`` and the
rest go on; the digest is sent once, after the loop (Node: tasks-bulk-current-version.test.ts)."""

from __future__ import annotations

import itertools
import logging
from typing import Any

import pytest

from qodalis_server.notifications import QdNotificationViewer
from qodalis_server_tasks.service import SYSTEM_CALLER

from .tasks_api_helpers import expect, make_project, make_task, match, world


def setup_world(w: Any) -> tuple[dict, dict, dict]:
    make_project(w, "ann", members=[{"kind": "user", "subjectId": "ann", "role": "admin"}, {"kind": "user", "subjectId": "bob", "role": "member"}])
    return make_task(w, "ann", "RB", title="a"), make_task(w, "ann", "RB", title="b"), make_task(w, "ann", "RB", title="c")


def bell(w: Any) -> list[Any]:
    return [n for n in w.cli.notifications.list(QdNotificationViewer(w.ids["bob"], lambda p: True))["items"] if str(n["kind"]).startswith("tasks.")]


_RACERS = itertools.count(1)


class Interceptor:
    """Runs a concurrent write in front of a write of the bulk (someone else writing between its read and its write)."""

    def __init__(self, w: Any, on_write: Any) -> None:
        self.w, self.on_write, self.calls, self.busy = w, on_write, {}, False
        store = w.tasks.service.store
        self.original = store.update_task
        store.update_task = self.update_task

    async def update_task(self, id_: str, change: dict) -> Any:
        if self.busy:
            return await self.original(id_, change)
        self.calls[id_] = self.calls.get(id_, 0) + 1
        override = await self.on_write(self, id_, self.calls[id_], change)
        return override if override is not None else await self.original(id_, change)

    async def someone_else(self, ref: str) -> None:
        self.busy = True
        try:
            await self.w.tasks.service.update_task_latest(SYSTEM_CALLER, ref, {"title": f"racer {next(_RACERS)}"})
        finally:
            self.busy = False


@pytest.mark.parametrize("store", ["memory", "sql"])
def test_a_write_between_the_read_and_the_write_of_one_item_is_absorbed(store):
    with world(store=store, users={"ann": ["tasks:use"], "bob": ["tasks:use"]}) as w:
        a, b, _c = setup_world(w)
        done = {"bumped": False}

        async def on_write(i: Interceptor, id_: str, n: int, change: dict) -> Any:
            if n == 1 and id_ == a["id"] and not done["bumped"]:
                done["bumped"] = True
                i.busy = True
                try:
                    await i.w.tasks.service.update_task_latest(SYSTEM_CALLER, a["ref"], {"title": "someone else"})
                finally:
                    i.busy = False
            return None

        i = Interceptor(w, on_write)
        res = expect(w.api("post", "/tasks/bulk", "ann", {"refs": [a["ref"], b["ref"]], "set": {"priority": "high"}}), 200).json()
        assert [(r["ref"], r["ok"]) for r in res["results"]] == [(a["ref"], True), (b["ref"], True)]
        match(res["results"][0]["task"], {"priority": "high", "title": "someone else"})
        assert i.calls[a["id"]] == 2 + 1 - 1 or i.calls[a["id"]] == 2
        match(res, {"succeeded": 2, "failed": 0})


@pytest.mark.parametrize("store", ["memory", "sql"])
def test_two_conflicts_in_a_row_give_that_item_conflict_and_no_other(store):
    with world(store=store, users={"ann": ["tasks:use"], "bob": ["tasks:use"]}) as w:
        a, b, _c = setup_world(w)

        async def on_write(i: Interceptor, id_: str, n: int, change: dict) -> Any:
            if id_ == a["id"]:
                await i.someone_else(a["ref"])
            return None

        Interceptor(w, on_write)
        res = expect(w.api("post", "/tasks/bulk", "ann", {"refs": [a["ref"], b["ref"]], "set": {"priority": "high"}}), 200).json()
        match(res["results"][0], {"ref": a["ref"], "ok": False, "error": "conflict"})
        match(res["results"][1], {"ref": b["ref"], "ok": True})
        match(res, {"succeeded": 1, "failed": 1})


@pytest.mark.parametrize("store", ["memory", "sql"])
def test_a_throwing_item_is_internal_and_the_others_continue_the_digest_is_sent_once_after_the_loop(store):
    with world(store=store, users={"ann": ["tasks:use"], "bob": ["tasks:use"]}) as w:
        a, b, c = setup_world(w)
        warned: list[str] = []

        class Capture(logging.Handler):
            def emit(self, record: logging.LogRecord) -> None:
                warned.append(record.getMessage())

        logger = logging.getLogger("bulk-internal-test")
        logger.addHandler(Capture())
        w.tasks.service.logger = logger

        async def on_write(i: Interceptor, id_: str, n: int, change: dict) -> Any:
            if id_ == b["id"]:
                raise RuntimeError("the database went away")
            return None

        Interceptor(w, on_write)
        res = expect(w.api("post", "/tasks/bulk", "ann", {"refs": [a["ref"], b["ref"], c["ref"]], "set": {"addAssignees": ["bob"]}}), 200).json()
        assert [(r["ref"], r["ok"], r.get("error")) for r in res["results"]] == [(a["ref"], True, None), (b["ref"], False, "internal"), (c["ref"], True, None)]
        assert "stack" not in res["results"][1] and "database went away" not in str(res["results"][1])
        match(res, {"succeeded": 2, "failed": 1})
        w.run(w.tasks.when_notified())
        told = bell(w)
        assert len(told) == 1
        assert a["ref"] in str(told[0]) and c["ref"] in str(told[0])
        assert "database went away" in "\n".join(warned)
