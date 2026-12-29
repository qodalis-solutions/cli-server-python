"""Spec section 18, second part: ``startAt`` takes the same words as ``dueAt`` (routes, tools, commands; the shared ``dueTexts`` vectors run against
it), the status filter matches a name ignoring case, spaces, dashes and underscores (one project and across projects, both stores, the commands'
matcher), and every project answer says ``member``.  Plus: a project key is compared exactly by the SQL store.
(Node: tasks-s18-start-status-member.test.ts)"""

from __future__ import annotations

import asyncio
import json
import re
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

import pytest

from qodalis_server_tasks.errors import TasksError
from qodalis_server_tasks.model import parse_date_text

from .command_helpers import run_command
from .tasks_api_helpers import expect, make_project, make_task, match, status_of, world

CASES = json.loads((Path(__file__).parent / "fixtures" / "2026-12-26-tasks-vectors.json").read_text(encoding="utf-8"))["dueTexts"]["cases"]
STORES = ["memory", "sql"]


def marker(day: str) -> str:
    return f"{day}T00:00:00.000Z"


def has_time(text: str) -> bool:
    # A start is an instant: an ISO date-time keeps its time of day, so those cases answer the instant instead of the day
    return re.match(r"^\s*\d{4}-\d{2}-\d{2}[T ]\d", text) is not None


class Clock:
    def __init__(self, now: str) -> None:
        self.now = now

    def __call__(self) -> datetime:
        return datetime.fromisoformat(self.now.replace("Z", "+00:00")).astimezone(timezone.utc)


def configured(clock: Clock, zone: str):
    return lambda b: b.set_clock(clock).set_time_zone(zone)


def test_start_at_resolves_every_due_text_case_like_due_at_a_date_time_stays_the_instant_it_names():
    for zone in sorted({c["timeZone"] for c in CASES}):
        clock = Clock("2026-12-27T10:00:00.000Z")
        with world("memory", {"ann": ["tasks:use"]}, configured(clock, zone)) as w:
            service = w.tasks.service
            for c in (x for x in CASES if x["timeZone"] == zone):
                clock.now = c["now"]
                label = f"{zone} {c['now']} {c['text']!r}"
                if c.get("error"):
                    with pytest.raises(TasksError) as caught:
                        service.resolve_start_at(c["text"])
                    assert caught.value.code == "invalid_field" and caught.value.field == "startAt", label
                elif has_time(c["text"]):
                    assert service.resolve_start_at(c["text"]) == parse_date_text(c["text"].strip()), label
                else:
                    assert service.resolve_start_at(c["text"]) == marker(c["day"]), label


@contextmanager
def started(store, users=None, **server):
    clock = Clock("2026-12-27T10:00:00.000Z")
    with world(store, users or {"ann": ["commands:execute", "tasks:use"]}, configured(clock, "UTC"), **server) as w:
        make_project(w, "ann")
        yield w


class TestStartAt:
    @pytest.mark.parametrize("store", STORES)
    def test_post_and_put_take_a_word_an_instant_stays_an_instant_null_clears_none_is_refused(self, store):
        with started(store) as w:
            created = expect(w.api("post", "/tasks", "ann", {"project": "RB", "title": "a", "startAt": " Tomorrow "}), 201).json()
            assert created["startAt"] == marker("2026-12-28")
            put = expect(w.api("put", f"/tasks/{created['ref']}", "ann", {"expectedVersion": created["version"], "startAt": "FRI", "dueAt": "+2w"}), 200).json()
            match(put, {"startAt": marker("2027-01-01"), "dueAt": marker("2027-01-10")})
            instant = expect(w.api("put", f"/tasks/{created['ref']}", "ann", {"expectedVersion": put["version"], "startAt": "2026-12-30T08:15:00Z"}), 200).json()
            assert instant["startAt"] == "2026-12-30T08:15:00.000Z"
            for start in ["none", "clear", "-", "someday", ""]:
                bad = w.api("put", f"/tasks/{created['ref']}", "ann", {"expectedVersion": instant["version"], "startAt": start})
                assert bad.status_code == 400, repr(start)
                match(bad.json(), {"error": "invalid_field", "field": "startAt"})
            assert expect(w.api("put", f"/tasks/{created['ref']}", "ann", {"expectedVersion": instant["version"], "startAt": None}), 200).json()["startAt"] is None

    @pytest.mark.parametrize("store", STORES)
    def test_a_start_word_after_the_due_day_is_still_refused_by_day(self, store):
        with started(store) as w:
            res = w.api("post", "/tasks", "ann", {"project": "RB", "title": "a", "startAt": "tomorrow", "dueAt": "today"})
            assert res.status_code == 400
            match(res.json(), {"field": "startAt"})

    @pytest.mark.parametrize("store", STORES)
    def test_tasks_create_and_tasks_update_take_a_word_and_null(self, store):
        from .test_tasks_mcp import Rig

        with started(store, mcp=True) as w:
            rig = Rig(w)
            created = rig.call("tasks_create", {"project": "RB", "title": "a", "startAt": "mon"}, "ann")
            assert created["structuredContent"]["startAt"] == marker("2026-12-28")
            ref = created["structuredContent"]["ref"]
            updated = rig.call("tasks_update", {"ref": ref, "startAt": "+3d"}, "ann")
            assert updated["structuredContent"]["startAt"] == marker("2026-12-30")
            versioned = rig.call("tasks_update", {"ref": ref, "startAt": "sat", "expectedVersion": updated["structuredContent"]["version"]}, "ann")
            assert versioned["structuredContent"]["startAt"] == marker("2027-01-02")
            bad = rig.call("tasks_update", {"ref": ref, "startAt": "none"}, "ann")
            assert bad["isError"] is True
            match(bad["structuredContent"], {"error": "invalid_field", "field": "startAt"})
            assert rig.call("tasks_update", {"ref": ref, "startAt": None}, "ann")["structuredContent"]["startAt"] is None

    @pytest.mark.parametrize("store", STORES)
    def test_todo_add_start_and_todo_edit_start_pass_the_text_through_the_clear_words_clear(self, store):
        with started(store) as w:
            def run(line):
                return run_command(w.client, w.cli, line, w.tokens["ann"], 2)

            add = run('todo add "Plan" -p RB --start tomorrow --json')
            assert add.exit_code == 0, add.text
            task = json.loads(add.text)
            assert task["startAt"] == marker("2026-12-28")
            edit = run(f"todo edit {task['ref']} --start +3d --json")
            assert edit.exit_code == 0, edit.text
            assert json.loads(edit.text)["startAt"] == marker("2026-12-30")
            cleared = run(f"todo edit {task['ref']} --start none --json")
            assert cleared.exit_code == 0, cleared.text
            assert json.loads(cleared.text)["startAt"] is None
            assert run(f"todo edit {task['ref']} --start someday").exit_code == 1


VARIANTS = ["In progress", "in-progress", "IN_PROGRESS", "in  progress", " In - Progress ", "in_progress"]


@contextmanager
def status_world(store):
    with world(store, {"ann": ["commands:execute", "tasks:use"], "bob": ["commands:execute", "tasks:use"]}, mcp=True) as w:
        rb = make_project(w, "ann")
        qa = make_project(w, "ann", key="QA", name="Quality")
        a = make_task(w, "ann", "RB", title="rb progress", statusId=status_of(rb, "In progress"), assignees=["ann"])
        make_task(w, "ann", "QA", title="qa progress", statusId=status_of(qa, "In progress"), assignees=["ann"])
        make_task(w, "ann", "RB", title="rb review", statusId=status_of(rb, "Review"), assignees=["ann"])
        make_task(w, "ann", "QA", title="qa todo", assignees=["ann"])
        yield w, rb, a


class TestStatusFilter:
    @pytest.mark.parametrize("store", STORES)
    def test_finds_the_status_by_any_spelling_across_projects_and_in_one_project(self, store):
        from urllib.parse import quote

        with status_world(store) as (w, _, _):
            for status in VARIANTS:
                across = expect(w.api("get", f"/tasks?status={quote(status)}", "ann"), 200).json()
                assert sorted(t["title"] for t in across["items"]) == ["qa progress", "rb progress"], status
                assert across["total"] == 2, status
                one = expect(w.api("get", f"/tasks?project=RB&status={quote(status)}", "ann"), 200).json()
                assert [t["title"] for t in one["items"]] == ["rb progress"], status
            for status in ["inprogress", "in-progres"]:
                assert expect(w.api("get", f"/tasks?status={status}", "ann"), 200).json()["total"] == 0, status
            assert expect(w.api("get", "/tasks?status=done", "ann"), 200).json()["total"] == 0

    @pytest.mark.parametrize("store", STORES)
    def test_a_status_id_still_matches_exactly(self, store):
        with status_world(store) as (w, rb, a):
            res = expect(w.api("get", f"/tasks?status={status_of(rb, 'In progress')}", "ann"), 200).json()
            assert [t["ref"] for t in res["items"]] == [a["ref"]]

    @pytest.mark.parametrize("store", STORES)
    def test_the_tool_tasks_list_and_the_command_todo_ls_status_take_the_same_spellings(self, store):
        from .test_tasks_mcp import Rig

        with status_world(store) as (w, _, _):
            rig = Rig(w)
            for status in VARIANTS:
                assert rig.call("tasks_list", {"status": status}, "ann")["structuredContent"]["total"] == 2, status
            for status in ["in-progress", "IN_PROGRESS", "in_progress", "In progress"]:
                r = run_command(w.client, w.cli, f"todo ls --status {chr(34) + status + chr(34) if ' ' in status else status} --json", w.tokens["ann"], 2)
                assert r.exit_code == 0, f"{status}: {r.text}"
                body = json.loads(r.text)
                assert sorted(t["title"] for t in (body["items"] if isinstance(body, dict) else body)) == ["qa progress", "rb progress"], status

    @pytest.mark.parametrize("store", STORES)
    def test_moves_by_name_use_the_same_matcher_as_the_filter(self, store):
        with status_world(store) as (w, _, a):
            r = run_command(w.client, w.cli, f"todo move {a['ref']} TO-DO", w.tokens["ann"], 2)
            assert r.exit_code == 0, r.text
            # ``inprogress`` is not "In progress" for a command either: one matcher
            assert run_command(w.client, w.cli, f"todo move {a['ref']} inprogress", w.tokens["ann"], 2).exit_code == 1
            assert w.api("get", f"/tasks/{a['ref']}", "ann").json()["status"]["name"] == "To do"


@contextmanager
def member_world(store):
    users = {"ann": ["tasks:use"], "cy": ["tasks:use"], "boss": ["commands:execute", "tasks:admin"], "grp": ["tasks:use"]}
    with world(store, users, mcp=True) as w:
        make_project(w, "ann", key="PRIV", name="Private", private=True)
        make_project(w, "ann", key="PUB", name="Public")
        yield w


class TestMember:
    @pytest.mark.parametrize("store", STORES)
    def test_true_for_an_account_in_the_list_false_for_one_that_only_sees_the_project_false_for_tasks_admin_outside_the_list(self, store):
        with member_world(store) as w:
            def roles(who):
                items = expect(w.api("get", "/projects", who), 200).json()["items"]
                return {p["key"]: f"{p['role']}/{str(p['member']).lower()}" for p in items}

            assert roles("ann") == {"PRIV": "admin/true", "PUB": "admin/true"}
            # cy sees only the public one, as a viewer, without being a member
            assert roles("cy") == {"PUB": "viewer/false"}
            # tasks:admin has the role admin on everything, is in no list
            assert roles("boss") == {"PRIV": "admin/false", "PUB": "admin/false"}
            match(expect(w.api("get", "/projects/PRIV", "boss"), 200).json(), {"role": "admin", "member": False})
            match(expect(w.api("get", "/projects/PUB", "cy"), 200).json(), {"role": "viewer", "member": False})
            match(expect(w.api("get", "/projects/PRIV", "ann"), 200).json(), {"role": "admin", "member": True})

    @pytest.mark.parametrize("store", STORES)
    def test_a_group_in_the_list_makes_its_accounts_members_the_other_answers_carry_it_too(self, store):
        with member_world(store) as w:
            # every account has a group of its own, named like it with an s
            expect(w.api("put", "/projects/PRIV/members", "ann", {"members": [{"kind": "user", "subjectId": "ann", "role": "admin"}, {"kind": "group", "subjectId": "grps", "role": "member"}]}), 200)
            match(expect(w.api("get", "/projects/PRIV", "grp"), 200).json(), {"role": "member", "member": True})
            created = expect(w.api("post", "/projects", "ann", {"key": "NEW", "name": "New"}), 201).json()
            assert created["member"] is True
            updated = expect(w.api("put", "/projects/NEW", "boss", {"expectedVersion": created["version"], "name": "Newer"}), 200).json()
            match(updated, {"role": "admin", "member": False})
            assert expect(w.api("post", "/projects/NEW/archive", "ann"), 200).json()["member"] is True

    @pytest.mark.parametrize("store", STORES)
    def test_the_conflict_body_carries_member(self, store):
        with member_world(store) as w:
            current = expect(w.api("get", "/projects/PUB", "ann"), 200).json()
            expect(w.api("put", "/projects/PUB", "ann", {"expectedVersion": current["version"], "name": "One"}), 200)
            res = w.api("put", "/projects/PUB", "ann", {"expectedVersion": current["version"], "name": "Two"})
            assert res.status_code == 409
            match(res.json()["project"], {"role": "admin", "member": True})

    @pytest.mark.parametrize("store", STORES)
    def test_the_projects_tool_carries_member_next_to_role(self, store):
        from .test_tasks_mcp import Rig

        with member_world(store) as w:
            items = Rig(w).call("tasks_projects", {}, "boss")["structuredContent"]["items"]
            assert sorted(f"{p['key']}:{p['role']}:{str(p['member']).lower()}" for p in items) == ["PRIV:admin:false", "PUB:admin:false"]


@pytest.mark.parametrize("store", STORES)
def test_a_project_key_is_compared_exactly_the_store_finds_a_key_only_in_the_case_it_was_stored(store):
    with world(store, {"ann": ["tasks:use"]}) as w:
        make_project(w, "ann", key="DEMO", name="Demo")
        service_store = w.tasks.service.store
        assert w.run(service_store.get_project({"key": "DEMO"}))["key"] == "DEMO"
        assert w.run(service_store.get_project({"key": "demo"})) is None
        assert w.api("get", "/projects/demo", "ann").status_code == 404
        assert w.api("get", "/tasks?project=demo", "ann").status_code == 404


def test_a_year_below_1000_is_written_with_four_digits_on_every_platform():
    # strftime("%Y") is not zero-padded by glibc (CI runs on Linux): year 1 came out as "1-01-01T..."
    from datetime import datetime, timezone

    from qodalis_server_tasks import flow_steps, model, service

    moment = datetime(1, 1, 1, tzinfo=timezone.utc)
    for write in (service._iso, model._iso, flow_steps._iso_ms):
        assert write(moment) == "0001-01-01T00:00:00.000Z", write
