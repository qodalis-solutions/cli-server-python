"""The permission matrix of section 5 over every route (the table is the shared vectors file): no permission, tasks:use outside a project, viewer,
member, project admin and tasks:admin, on a public and on a private project, on both stores.  Then what must not differ between a project that is
hidden and one that does not exist: the answer, and the reads the plugin makes to give it (Node: tasks-permissions.test.ts)."""

from __future__ import annotations

import inspect
import json
import re
from pathlib import Path
from typing import Any

import pytest

from .tasks_api_helpers import expect, world

VECTORS = json.loads((Path(__file__).parent / "fixtures" / "2026-12-26-tasks-vectors.json").read_text(encoding="utf-8"))
MATRIX = VECTORS["permissionMatrix"]
ACTORS = list(MATRIX["actors"].keys())
NOT_FOUND = {"error": "not_found", "message": "not found"}

ROUTES = [
    "GET /projects", "POST /projects", "GET /projects/:p", "PUT /projects/:p", "DELETE /projects/:p", "POST /projects/:p/archive", "POST /projects/:p/unarchive", "GET /projects/:p/members",
    "PUT /projects/:p/members", "GET /projects/:p/statuses", "POST /projects/:p/statuses", "PUT /projects/:p/statuses/:p", "DELETE /projects/:p/statuses/:p", "PUT /projects/:p/statuses/order",
    "GET /projects/:p/labels", "POST /projects/:p/labels", "PUT /projects/:p/labels/:p", "DELETE /projects/:p/labels/:p", "GET /projects/:p/board", "GET /projects/:p/board/:p", "GET /tasks",
    "POST /tasks", "GET /tasks/:p", "PUT /tasks/:p", "DELETE /tasks/:p", "POST /tasks/:p/move", "POST /tasks/bulk", "GET /tasks/:p/comments", "POST /tasks/:p/comments",
    "PUT /tasks/:p/comments/:p", "DELETE /tasks/:p/comments/:p", "GET /tasks/:p/activity", "PUT /tasks/:p/watch", "DELETE /tasks/:p/watch", "GET /my-work", "GET /my-work/count",
    "POST /my-work/mentions/read", "GET /people",
]


def test_every_route_of_section_6_is_in_the_table():
    have = {f"{r['method']} {re.sub(r'{[^}]+}', ':p', r['path'])}" for r in MATRIX["routes"]}
    for route in ROUTES:
        assert route in have, route


def test_the_matrix_says_what_the_rules_say():
    def status(id_, kind, actor):
        return next(r for r in MATRIX["routes"] if r["id"] == id_)["expect"][kind][actor]

    assert status("task.get", "private", "outsider") == 404
    assert status("task.get", "public", "outsider") == 200
    assert status("task.update", "public", "outsider") == 403
    assert status("task.update", "private", "viewer") == 403
    assert status("task.update", "private", "member") == 200
    assert status("statuses.post", "private", "member") == 403
    assert status("statuses.post", "private", "projectAdmin") == 201
    assert status("project.delete", "private", "projectAdmin") == 403
    assert status("project.delete", "private", "tasksAdmin") == 204
    for route in MATRIX["routes"]:
        for kind in ("public", "private"):
            assert route["expect"][kind]["none"] == 403, route["id"]


@pytest.mark.parametrize("store", ["memory", "sql"])
def test_every_route_every_actor_both_kinds_of_project(store):
    counter = [100]

    def nxt() -> int:
        counter[0] += 1
        return counter[0]

    with world(store, MATRIX["actors"]) as w:
        def members():
            return [{"kind": "user", "subjectId": "root", "role": "admin"}, *[{"kind": "user", "subjectId": n, "role": r} for n, r in MATRIX["members"].items()]]

        def make(key, kind):
            created = w.api("post", "/projects", "root", {"key": key, "name": f"Project {key}", "private": kind == "private"})
            assert created.status_code == 201, f"creating {key}"
            expect(w.api("put", f"/projects/{key}/members", "root", {"members": members()}), 200)
            return {"key": key, "kind": kind, "doneStatusId": next(s["id"] for s in created.json()["statuses"] if s["name"] == "Done")}

        fixtures = {kind: make(MATRIX["projects"][kind]["key"], kind) for kind in ("public", "private")}
        failures: list[str] = []
        cases = 0
        for route in MATRIX["routes"]:
            for kind in ("public", "private"):
                for actor in ACTORS:
                    cases += 1
                    fixture = fixtures[kind]
                    vars_: dict[str, str] = {"unique": str(nxt()), "newKey": f"K{nxt()}"}
                    prepare = route.get("prepare") or []
                    if "project" in prepare:
                        fixture = make(f"F{nxt()}", kind)
                    vars_["key"] = fixture["key"]
                    vars_["doneStatusId"] = fixture["doneStatusId"]
                    if "archived" in prepare:
                        expect(w.api("post", f"/projects/{fixture['key']}/archive", "root"), 200)
                    if "task" in prepare:
                        t = w.api("post", "/tasks", "root", {"project": fixture["key"], "title": "Prepared"})
                        vars_["ref"] = t.json()["ref"]
                        vars_["version"] = str(t.json()["version"])
                    if "status" in prepare:
                        vars_["extraStatusId"] = w.api("post", f"/projects/{fixture['key']}/statuses", "root", {"name": f"Prepared {vars_['unique']}", "category": "active"}).json()["id"]
                    if "label" in prepare:
                        vars_["labelId"] = w.api("post", f"/projects/{fixture['key']}/labels", "root", {"name": f"prepared {vars_['unique']}"}).json()["id"]
                    if "ownComment" in prepare or "otherComment" in prepare:
                        # an own comment is the actor's when the actor can comment in the project, else root's
                        can_comment = actor in ("member", "projectAdmin", "tasksAdmin")
                        author = actor if "ownComment" in prepare and can_comment else "root"
                        c = w.api("post", f"/tasks/{vars_['ref']}/comments", author, {"body": "Prepared comment"})
                        vars_["commentId"] = c.json()["id"]
                    status_ids: list[str] = []
                    if "$statusIds" in json.dumps(route.get("body", "")):
                        status_ids = [s["id"] for s in w.api("get", f"/projects/{fixture['key']}/statuses", "root").json()["items"]]

                    def fill(text: str) -> str:
                        return re.sub(r"\{(\w+)\}", lambda m: vars_.get(m.group(1), m.group(0)), text)

                    def deep(value: Any) -> Any:
                        if isinstance(value, str):
                            if value == "$members":
                                return members()
                            if value == "$statusIds":
                                return status_ids
                            filled = fill(value)
                            return int(filled) if re.fullmatch(r"\{version\}", value) else filled
                        if isinstance(value, list):
                            return [deep(v) for v in value]
                        if isinstance(value, dict):
                            return {k: deep(v) for k, v in value.items()}
                        return value

                    body = None if "body" not in route else deep(route["body"])
                    res = w.api(route["method"].lower(), f"{fill(route['path'])}{fill(route.get('query') or '')}", actor, body)
                    want = route["expect"][kind][actor]
                    label = f"{route['id']} as {actor} on the {kind} project"
                    try:
                        data = res.json()
                    except ValueError:
                        data = None
                    if res.status_code != want:
                        failures.append(f"{label}: {res.status_code}, wanted {want} {json.dumps(data)[:160]}")
                    elif want == 404 and json.dumps(data) != json.dumps(NOT_FOUND):
                        failures.append(f"{label}: a 404 with another body {json.dumps(data)}")
                    elif route.get("expectResult"):
                        result = route["expectResult"][kind][actor]
                        got = (data.get("results") or [None])[0] if isinstance(data, dict) else None
                        if result and (not got or got.get("ok") != result["ok"] or got.get("error") != result.get("error")):
                            failures.append(f"{label}: result {json.dumps(got)}, wanted {json.dumps(result)}")
        assert failures == []
        assert cases == len(MATRIX["routes"]) * 2 * len(ACTORS)


def record(w: Any) -> list[str]:
    """Records which store calls a request makes."""
    log: list[str] = []
    store = w.tasks.store
    for name, original in inspect.getmembers(type(store), inspect.isfunction):
        if name.startswith("_"):
            continue

        def wrap(name=name, original=original):
            if inspect.iscoroutinefunction(original):
                async def call(*args, **kwargs):
                    log.append(name)
                    return await original(store, *args, **kwargs)
            else:
                def call(*args, **kwargs):
                    log.append(name)
                    return original(store, *args, **kwargs)
            return call

        setattr(store, name, wrap())
    return log


@pytest.mark.parametrize("store", ["memory", "sql"])
def test_hidden_is_not_distinguishable_from_missing(store):
    with world(store, {"ann": ["tasks:use"], "bob": ["tasks:use"]}) as w:
        project = w.api("post", "/projects", "ann", {"key": "PRV", "name": "Private", "private": True}).json()
        task = w.api("post", "/tasks", "ann", {"project": "PRV", "title": "secret"}).json()
        comment = w.api("post", "/tasks/PRV-1/comments", "ann", {"body": "secret"}).json()
        log = record(w)
        missing_id = "5b1c1d52-7a0f-4f6e-9c77-0d2f6b7a9e11"
        cases = [
            # (method, hidden path, missing path, label, body)
            ("get", "/projects/PRV", "/projects/ZZ", "project", None),
            ("get", f"/projects/{project['id']}", f"/projects/{missing_id}", "project by id", None),
            ("put", "/projects/PRV", "/projects/ZZ", "update project", {"name": "x", "expectedVersion": 1}),
            ("delete", "/projects/PRV?confirm=PRV", "/projects/ZZ?confirm=ZZ", "delete project", None),
            ("post", "/projects/PRV/archive", "/projects/ZZ/archive", "archive", None),
            ("get", "/projects/PRV/members", "/projects/ZZ/members", "members", None),
            ("put", "/projects/PRV/members", "/projects/ZZ/members", "set members", {"members": []}),
            ("get", "/projects/PRV/board", "/projects/ZZ/board", "board", None),
            ("get", f"/projects/PRV/board/{missing_id}", f"/projects/ZZ/board/{missing_id}", "board page", None),
            ("get", "/projects/PRV/statuses", "/projects/ZZ/statuses", "statuses", None),
            ("post", "/projects/PRV/statuses", "/projects/ZZ/statuses", "add status", {"name": "x", "category": "todo"}),
            ("put", f"/projects/PRV/statuses/{missing_id}", f"/projects/ZZ/statuses/{missing_id}", "save status", {"name": "x"}),
            ("delete", f"/projects/PRV/statuses/{missing_id}?moveTo={missing_id}", f"/projects/ZZ/statuses/{missing_id}?moveTo={missing_id}", "delete status", None),
            ("get", "/projects/PRV/labels", "/projects/ZZ/labels", "labels", None),
            ("post", "/projects/PRV/labels", "/projects/ZZ/labels", "add label", {"name": "x"}),
            ("get", "/tasks?project=PRV", "/tasks?project=ZZ", "list by project", None),
            ("get", "/tasks?parent=PRV-1", "/tasks?parent=ZZ-1", "list by parent", None),
            ("post", "/tasks", "/tasks", "create task", {"project": "PRV", "title": "x"}),
            ("get", "/tasks/PRV-1", "/tasks/ZZ-1", "task", None),
            ("get", f"/tasks/{task['id']}", f"/tasks/{missing_id}", "task by id", None),
            ("put", "/tasks/PRV-1", "/tasks/ZZ-1", "update task", {"title": "x", "expectedVersion": 1}),
            ("put", f"/tasks/{task['id']}", f"/tasks/{missing_id}", "update task by id", {"title": "x", "expectedVersion": 1}),
            ("delete", "/tasks/PRV-1?expectedVersion=1", "/tasks/ZZ-1?expectedVersion=1", "delete task", None),
            ("post", "/tasks/PRV-1/move", "/tasks/ZZ-1/move", "move", {"statusId": missing_id}),
            ("get", "/tasks/PRV-1/comments", "/tasks/ZZ-1/comments", "comments", None),
            ("post", "/tasks/PRV-1/comments", "/tasks/ZZ-1/comments", "add comment", {"body": "x"}),
            ("put", f"/tasks/PRV-1/comments/{comment['id']}", f"/tasks/ZZ-1/comments/{comment['id']}", "edit comment", {"body": "x"}),
            ("delete", f"/tasks/PRV-1/comments/{comment['id']}", f"/tasks/ZZ-1/comments/{comment['id']}", "delete comment", None),
            ("get", "/tasks/PRV-1/activity", "/tasks/ZZ-1/activity", "activity", None),
            ("put", "/tasks/PRV-1/watch", "/tasks/ZZ-1/watch", "watch", None),
            ("delete", "/tasks/PRV-1/watch", "/tasks/ZZ-1/watch", "unwatch", None),
            ("get", "/people?project=PRV", "/people?project=ZZ", "people", None),
        ]
        for method, hidden, missing, label, body in cases:
            log.clear()
            a = w.api(method, hidden, "bob", body)
            hidden_reads = list(log)
            log.clear()
            b = w.api(method, missing, "bob", {**body, "project": "ZZ"} if label == "create task" else body)
            missing_reads = list(log)
            assert a.status_code == 404, label
            assert b.status_code == 404, label
            assert a.json() == NOT_FOUND, label
            assert b.json() == a.json(), label
            assert hidden_reads, f"{label}: the reads were not recorded"
            assert hidden_reads == missing_reads, f"{label}: the reads"
        # a bulk answer for a hidden task and a missing one, and the reads
        log.clear()
        hidden_bulk = w.api("post", "/tasks/bulk", "bob", {"refs": ["PRV-1"], "set": {"priority": "low"}})
        hidden_reads = list(log)
        log.clear()
        missing_bulk = w.api("post", "/tasks/bulk", "bob", {"refs": ["ZZ-1"], "set": {"priority": "low"}})
        assert hidden_bulk.json()["results"][0] == {"ref": "PRV-1", "ok": False, "error": "not_found", "message": "not found"}
        assert {**missing_bulk.json()["results"][0], "ref": "PRV-1"} == hidden_bulk.json()["results"][0]
        assert hidden_reads == list(log)
        # and the one who may see it gets what is there
        assert w.api("get", "/tasks/PRV-1", "ann").status_code == 200


@pytest.mark.parametrize("store", ["memory", "sql"])
def test_a_hidden_project_does_not_show_up(store):
    with world(store, {"ann": ["tasks:use"], "bob": ["tasks:use"]}) as w:
        expect(w.api("post", "/projects", "ann", {"key": "PRV", "name": "Private", "private": True}), 201)
        expect(w.api("post", "/tasks", "ann", {"project": "PRV", "title": "needle", "assignees": ["ann"]}), 201)
        assert w.api("get", "/projects", "bob").json() == {"items": [], "total": 0}
        assert w.api("get", "/tasks?q=needle", "bob").json() == {"items": [], "total": 0}
        assert w.api("get", "/tasks?q=PRV-1", "bob").json() == {"items": [], "total": 0}
        assert w.api("get", "/my-work", "bob").json()["total"] == 0
        assert w.api("get", "/tasks?assignee=ann", "bob").json()["total"] == 0
