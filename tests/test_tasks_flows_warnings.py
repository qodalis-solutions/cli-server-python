"""Every answer that carries ``issues`` carries the same guard warnings (tasks_use_missing, not_a_member) for the same definition (Node: tasks-flows-warnings.test.ts)."""

from __future__ import annotations

import pytest

from .tasks_flows_helpers import ORDERS, both

BOTH = ["not_a_member", "tasks_use_missing"]


def definition(permissions: list[str], project: str = "DEMO") -> dict:
    return {"schema": 1, "permissions": permissions,
            "nodes": [{"id": "trigger", "type": "trigger.task", "config": {"on": ["created"], "project": project}}, {"id": "finish", "type": "control.end", "config": {}}],
            "edges": [{"id": "e1", "from": "trigger", "to": "finish", "port": "out"}]}


def codes(issues: list[dict]) -> list[str]:
    return sorted(i["code"] for i in issues if i["severity"] == "warning")


def world(order: str):
    cm = both(order=order, users={"ann": ["tasks:use", "flows:read"]})
    w = cm.__enter__()
    w.new_project("ann", "DEMO")
    return cm, w


@pytest.mark.parametrize("order", ORDERS)
def test_create_answers_the_warnings_no_grant_and_no_membership_and_tasks_use_without_membership(order):
    cm, w = world(order)
    try:
        a = w.flow_api("post", "", "root", {"name": "no-grant", "definition": definition([])})
        assert a.status_code == 201
        assert codes(a.json()["issues"]) == BOTH
        b = w.flow_api("post", "", "root", {"name": "no-member", "definition": definition(["tasks:use"])})
        assert codes(b.json()["issues"]) == ["not_a_member"]
    finally:
        cm.__exit__(None, None, None)


@pytest.mark.parametrize("order", ORDERS)
def test_save_draft_get_validate_publish_restore_and_duplicate_carry_the_same_warnings(order):
    cm, w = world(order)
    try:
        made = w.flow_api("post", "", "root", {"name": "w1", "definition": definition(["tasks:use"])}).json()
        saved = w.flow_api("put", f"/{made['id']}", "root", {"definition": definition([]), "expectedRevision": made["draftRevision"]})
        assert saved.status_code == 200
        assert codes(saved.json()["issues"]) == BOTH
        assert codes(w.flow_api("get", f"/{made['id']}", "root").json()["issues"]) == BOTH
        assert codes(w.flow_api("post", f"/{made['id']}/validate", "root", {}).json()["issues"]) == BOTH
        published = w.flow_api("post", f"/{made['id']}/publish", "root", {})
        assert published.status_code == 200
        assert codes(published.json()["issues"]) == BOTH and published.json()["version"] == 1
        restored = w.flow_api("post", f"/{made['id']}/versions/{published.json()['version']}/restore", "root")
        assert codes(restored.json()["issues"]) == BOTH
        copy = w.flow_api("post", f"/{made['id']}/duplicate", "root", {"name": "w1-copy"})
        assert codes(copy.json()["issues"]) == BOTH
    finally:
        cm.__exit__(None, None, None)


@pytest.mark.parametrize("order", ORDERS)
def test_yaml_check_and_import_carry_them_too(order):
    cm, w = world(order)
    try:
        text = w.flow_api("post", "/yaml", "root", {"name": "fromyaml", "definition": definition([])}).json()["yaml"]
        checked = w.flow_api("post", "/yaml/check", "root", {"yaml": text})
        assert checked.status_code == 200
        # not stored yet: no id, so only the grant can be judged
        assert codes(checked.json()["flows"][0]["issues"]) == ["tasks_use_missing"]
        imported = w.flow_api("post", "/import", "root", {"yaml": text})
        assert imported.status_code == 200
        assert codes(imported.json()["flows"][0]["issues"]) == BOTH
        # stored now: the check knows the flow by name and judges the membership too
        assert codes(w.flow_api("post", "/yaml/check", "root", {"yaml": text}).json()["flows"][0]["issues"]) == BOTH
    finally:
        cm.__exit__(None, None, None)
