"""The shared vectors of the tasks plugin (``fixtures/2026-12-26-tasks-vectors.json``) that need the service and its routes: the shape of the lists
(sort fields, the default sort, the due filters, the page sizes) and the table of who may do what, whose every row is run in
``test_tasks_permissions.py`` (the pure sections are in ``test_tasks_vectors_pure.py``)."""

from __future__ import annotations

import json
import urllib.parse
from pathlib import Path

import pytest

from .tasks_api_helpers import expect, make_project, make_task, match, world

VECTORS = json.loads((Path(__file__).parent / "fixtures" / "2026-12-26-tasks-vectors.json").read_text(encoding="utf-8"))
LISTS = VECTORS["lists"]


@pytest.fixture(scope="module")
def filled():
    with world("memory", {"ann": ["tasks:use"]}) as w:
        make_project(w, "ann")
        for i in range(25):
            make_task(w, "ann", "RB", title=f"task {i:02d}", priority=["none", "low", "high"][i % 3], dueAt=f"2027-01-{(i % 9) + 1:02d}")
        yield w


@pytest.mark.parametrize("field", LISTS["sortFields"])
def test_every_sort_field_is_accepted_both_ways(filled, field):
    for sort in (field, f"-{field}"):
        res = filled.api("get", f"/tasks?sort={sort}&project=RB", "ann")
        assert res.status_code == 200, sort
        assert res.json()["total"] == 25


@pytest.mark.parametrize("sort", LISTS["invalidSorts"])
def test_an_invalid_sort_is_refused(filled, sort):
    res = filled.api("get", f"/tasks?sort={urllib.parse.quote(sort)}", "ann")
    assert res.status_code == 400, sort
    match(res.json(), {"error": "invalid_field", "field": "sort"})


def test_the_default_sort_is_the_newest_change_first(filled):
    assert LISTS["defaultSort"] == "-updated"
    default = [t["ref"] for t in filled.api("get", "/tasks?project=RB&size=100", "ann").json()["items"]]
    explicit = [t["ref"] for t in filled.api("get", "/tasks?project=RB&size=100&sort=-updated", "ann").json()["items"]]
    assert default == explicit


@pytest.mark.parametrize("due", LISTS["dueFilters"])
def test_the_due_filters_are_accepted(filled, due):
    expect(filled.api("get", f"/tasks?due={due}", "ann"), 200)


def test_the_page_sizes(filled):
    size = LISTS["pageSize"]
    assert len(filled.api("get", "/tasks?project=RB", "ann").json()["items"]) == size["default"]
    assert len(filled.api("get", f"/tasks?project=RB&size={size['min']}", "ann").json()["items"]) == size["min"]
    expect(filled.api("get", f"/tasks?project=RB&size={size['max']}", "ann"), 200)
    for bad in (size["min"] - 1, size["max"] + 1):
        match(filled.api("get", f"/tasks?project=RB&size={bad}", "ann").json(), {"error": "invalid_field", "field": "size"})
    board = filled.api("get", "/projects/RB/board", "ann").json()["statuses"][0]
    assert board["total"] == 25 and len(board["items"]) == min(25, LISTS["boardPageSize"])


def test_the_bulk_limit_is_the_vectors(filled):
    refs = [f"RB-{i + 1}" for i in range(LISTS["bulkMax"])]
    expect(filled.api("post", "/tasks/bulk", "ann", {"refs": refs, "set": {"priority": "low"}}), 200)
    match(filled.api("post", "/tasks/bulk", "ann", {"refs": [*refs, "RB-1x"], "set": {"priority": "low"}}).json(), {"error": "invalid_field", "field": "refs"})


def test_the_permission_matrix_is_the_one_the_permission_tests_run():
    matrix = VECTORS["permissionMatrix"]
    assert len(matrix["routes"]) >= 38
    assert set(matrix["actors"]) >= {"none", "outsider", "viewer", "member", "projectAdmin", "tasksAdmin"}
    from . import test_tasks_permissions

    assert test_tasks_permissions.MATRIX is not None and test_tasks_permissions.MATRIX["routes"] == matrix["routes"]
