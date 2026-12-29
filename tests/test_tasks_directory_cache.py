"""The user directory goes through the server cache: a bulk of 200 tasks and a list page read it once, and a user or group event drops it
(Node: tasks-directory-cache.test.ts)."""

from __future__ import annotations

import time

import pytest

from qodalis_server_tasks.service import TasksCaller

from .tasks_api_helpers import expect, spy, world

V1 = "/api/v1/qd"
pytestmark = pytest.mark.parametrize("store", ["memory", "sql"])


def setup(w):
    from .tasks_api_helpers import make_project

    make_project(w, "ann")
    ann = TasksCaller(can=lambda p: True, user_id=w.ids["ann"], user_name="ann")
    refs = []
    for i in range(200):
        refs.append(w.call(w.tasks.service.create_task, ann, {"project": "RB", "title": f"task {i}", "assignees": ["bob"]})["ref"])
    w.run(w.tasks.when_notified())
    return refs


def wait_for(check, seconds=5.0):
    end = time.time() + seconds
    while True:
        try:
            check()
            return
        except AssertionError:
            if time.time() > end:
                raise
            time.sleep(0.05)


def test_a_bulk_of_200_tasks_reads_the_directory_at_most_once(store):
    with world(store, {"ann": ["tasks:use"], "bob": ["tasks:use"]}) as w:
        refs = setup(w)
        reads = spy(w.users.user_store, "get_users")
        res = expect(w.api("post", "/tasks/bulk", "ann", {"refs": refs, "set": {"priority": "high", "addAssignees": ["ann"]}}), 200)
        assert res.json()["succeeded"] == 200
        assert len(reads) <= 1


def test_a_list_page_reads_the_directory_at_most_once_and_the_next_request_none(store):
    with world(store, {"ann": ["tasks:use"], "bob": ["tasks:use"]}) as w:
        setup(w)
        reads = spy(w.users.user_store, "get_users")
        page = expect(w.api("get", "/tasks?project=RB&size=50", "ann"), 200)
        assert len(page.json()["items"]) == 50
        assert len(reads) <= 1
        before = len(reads)
        expect(w.api("get", "/tasks?project=RB&size=50&page=2", "ann"), 200)
        assert len(reads) == before


def test_a_user_created_or_a_group_changed_drops_it(store):
    with world(store, {"ann": ["tasks:use"], "bob": ["tasks:use"]}) as w:
        setup(w)
        reads = spy(w.users.user_store, "get_users")
        expect(w.api("get", "/tasks/RB-1", "ann"), 200)
        warm = len(reads)
        expect(w.api("get", "/tasks/RB-2", "ann"), 200)
        assert len(reads) == warm
        root = {"Authorization": f"Bearer {w.tokens['root']}"}
        expect(w.client.post(f"{V1}/users", headers=root, json={"name": "zed", "email": "zed@x.io", "password": "zedpass", "groups": []}), 201)

        def read_again():
            at = len(reads)
            expect(w.api("get", "/tasks/RB-1", "ann"), 200)
            assert len(reads) > at

        wait_for(read_again)
        settled = len(reads)
        expect(w.api("get", "/tasks/RB-1", "ann"), 200)
        assert len(reads) == settled
        expect(w.client.put(f"{V1}/groups/bobs", headers=root, json={"permissions": ["tasks:use"], "description": "changed"}), 200)
        wait_for(read_again)
