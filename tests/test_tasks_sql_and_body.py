"""LIKE escaping through the API and unknown body fields that are ignored (the SQL Server widths, ``like_escape`` and the migration's indexes are the
store tests') (Node: tasks-sql-and-body.test.ts)."""

from __future__ import annotations

import pytest

from .tasks_api_helpers import expect, make_project, make_task, match, status_of, world


def test_a_query_with_a_bracket_finds_the_literal_text():
    with world("sql", {"ann": ["tasks:use"]}) as w:
        make_project(w, "ann")
        make_task(w, "ann", "RB", title="[ab] literal")
        make_task(w, "ann", "RB", title="a plain one")
        res = expect(w.api("get", "/tasks?project=RB&q=%5Bab%5D", "ann"), 200)
        assert [t["title"] for t in res.json()["items"]] == ["[ab] literal"]


@pytest.mark.parametrize("store", ["memory", "sql"])
def test_unknown_body_fields_are_ignored(store):
    with world(store, {"ann": ["tasks:use"]}) as w:
        p = w.api("post", "/projects", "ann", {"key": "RB", "name": "RateBell", "color": "red", "extra": {"a": 1}})
        assert p.status_code == 201
        t = w.api("post", "/tasks", "ann", {"project": "RB", "title": "one", "whatever": True})
        assert t.status_code == 201
        body = t.json()
        # a client that puts back what it read
        back = w.api("put", f"/tasks/{body['ref']}", "ann", {**body, "expectedVersion": body["version"], "title": "two"})
        assert back.status_code == 200
        assert back.json()["title"] == "two"
        moved = w.api("post", f"/tasks/{body['ref']}/move", "ann", {"statusId": status_of(p.json(), "Done"), "place": 1})
        assert moved.status_code == 200
        bulk = w.api("post", "/tasks/bulk", "ann", {"refs": [body["ref"]], "note": "x", "set": {"priority": "high", "mystery": 1}})
        assert bulk.status_code == 200
        assert bulk.json()["succeeded"] == 1
        none = w.api("post", "/tasks/bulk", "ann", {"refs": [body["ref"]], "set": {"mystery": 1}})
        assert none.status_code == 400
        match(none.json(), {"error": "invalid_field", "field": "set"})
        assert w.api("put", "/projects/RB", "ann", {"expectedVersion": p.json()["version"], "name": "Renamed", "nonsense": 1}).status_code == 200
        assert w.api("post", "/projects/RB/labels", "ann", {"name": "bug", "size": 3}).status_code == 201
        assert w.api("post", f"/tasks/{body['ref']}/comments", "ann", {"body": "hi", "mood": "ok"}).status_code == 201
