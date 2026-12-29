"""Mentions are checked when they are added: one already in the text stays valid when that person later loses access (Node: tasks-mentions-added.test.ts)."""

from __future__ import annotations

import pytest

from qodalis_server_tasks.model import added_mention_names

from .tasks_api_helpers import expect, make_project, make_task, match, world


def test_added_mention_names(store):
    assert added_mention_names("ask @bob", "ask @Bob and @ann") == ["ann"]
    assert added_mention_names("", "@a1 @b2") == ["a1", "b2"]
    assert added_mention_names("@bob", "nobody") == []


pytestmark = pytest.mark.parametrize("store", ["memory", "sql"])


def W(store):
    return world(store, {"ann": ["tasks:use"], "bob": ["tasks:use"], "cy": ["tasks:use"]})


def private_project(w):
    make_project(w, "ann", private=True)
    expect(w.api("put", "/projects/RB/members", "ann", {"members": [{"kind": "user", "subjectId": "ann", "role": "admin"}, {"kind": "user", "subjectId": "bob", "role": "member"}]}), 200)


def leave(w):
    return expect(w.api("put", "/projects/RB/members", "ann", {"members": [{"kind": "user", "subjectId": "ann", "role": "admin"}]}), 200)


def test_a_description_that_keeps_a_mention_of_someone_who_left_can_be_edited(store):
    with W(store) as w:
        private_project(w)
        t = make_task(w, "ann", "RB", description="ask @bob")
        leave(w)
        edit = w.api("put", f"/tasks/{t['ref']}", "ann", {"expectedVersion": t["version"], "description": "ask @bob (left), edited"})
        assert edit.status_code == 200
        refused = w.api("put", f"/tasks/{t['ref']}", "ann", {"expectedVersion": edit.json()["version"], "description": "ask @bob (left), edited, and @cy"})
        assert refused.status_code == 400
        match(refused.json(), {"error": "invalid_field", "field": "description"})
        create = w.api("post", "/tasks", "ann", {"project": "RB", "title": "x", "description": "ping @cy"})
        assert create.status_code == 400


def test_a_comment_that_keeps_a_mention_of_someone_who_left_can_be_edited(store):
    with W(store) as w:
        private_project(w)
        t = make_task(w, "ann", "RB")
        c = expect(w.api("post", f"/tasks/{t['ref']}/comments", "ann", {"body": "cc @bob"}), 201)
        leave(w)
        expect(w.api("put", f"/tasks/{t['ref']}/comments/{c.json()['id']}", "ann", {"body": "cc @bob, typo fixed"}), 200)
        refused = w.api("put", f"/tasks/{t['ref']}/comments/{c.json()['id']}", "ann", {"body": "cc @bob, typo fixed, @cy"})
        assert refused.status_code == 400


def test_a_mention_that_stays_in_the_text_does_not_notify_again(store):
    with W(store) as w:
        private_project(w)
        t = make_task(w, "ann", "RB", description="ask @bob")

        def mine():
            return w.api("get", "/my-work", "bob").json()["totals"]["mentioned"]

        assert mine() == 1
        expect(w.api("get", f"/tasks/{t['ref']}", "bob"), 200)
        assert mine() == 1
        expect(w.api("post", "/my-work/mentions/read", "bob", {"refs": [t["ref"]]}), 200)
        assert mine() == 0
        expect(w.api("put", f"/tasks/{t['ref']}", "ann", {"expectedVersion": t["version"], "description": "ask @bob please"}), 200)
        assert mine() == 0
