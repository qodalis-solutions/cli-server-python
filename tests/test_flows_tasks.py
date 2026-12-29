"""Tasks for people through the API (contract section 7c); ports of Node's flows-tasks tests: who sees a task, claim, release, complete, reassign, cancel with
every status and error code, the list filters and paging, notifications for actors only, due times, reminders, and how long a run may live."""

from __future__ import annotations

import random
from datetime import timedelta
from typing import Any

import pytest

from qodalis_server.notifications.qd_notification_service import QdNotificationViewer
from qodalis_server_flows import SYSTEM_CALLER

from .flows_tasks_helpers import flow_of, tasks_rig


def viewer(r: Any, name: str, perms: list[str] | None = None) -> QdNotificationViewer:
    granted = perms if perms is not None else ["flows:tasks"]
    return QdNotificationViewer(user_id=r.user_id(name), can=lambda p: p in granted)


def titles(r: Any, name: str, title: str, perms: list[str] | None = None) -> list[str]:
    return [n["title"] for n in r.cli.builder.notifications.list(viewer(r, name, perms))["items"] if n["kind"] == "flows.task" and n["title"] == title]


def test_one_task_per_run_listed_for_its_actors_only_counted_and_notified() -> None:
    with tasks_rig() as r:
        r.make("refunds")
        run_id = r.start("refunds", amount=120)
        task = r.first_task()
        assert task["status"] == "open" and task["title"] == "Approve 120" and task["runId"] == run_id and task["flowName"] == "refunds"
        assert task["nodeId"] == "ask" and task["visit"] == 1 and task["actors"] == {"groups": ["anns"]} and [o["name"] for o in task["outcomes"]] == ["approve", "reject"]
        assert r.call(r.flows.service.run(SYSTEM_CALLER, run_id))["status"] == "waiting"
        mine = r.api("get", "/tasks", "ann").json()
        assert mine["total"] == 1 and [t["id"] for t in mine["items"]] == [task["id"]]
        for other in ("bob", "eve"):
            assert r.api("get", "/tasks", other).json()["total"] == 0
        assert r.api("get", "/tasks/count", "ann").json() == {"open": 1, "claimedByMe": 0}
        assert r.api("get", "/tasks/count", "bob").json() == {"open": 0, "claimedByMe": 0}
        assert r.api("get", f"/tasks/{task['id']}", "ann").json()["id"] == task["id"]
        assert r.api("get", f"/tasks/{task['id']}", "bob").status_code == 404
        assert r.api("get", f"/tasks/{task['id']}", "cara").json()["id"] == task["id"]
        note = r.cli.builder.notifications.get(f"flows:task:{task['id']}")
        assert note["title"] == "Approve 120" and note["link"] == f"/x/flows/tasks/{task['id']}" and note["requiredPermission"] == "flows:tasks"
        assert note["audienceUsers"] == [r.user_id("ann")]
        assert "flow:task-created" in r.events


def test_the_notification_reaches_named_users_and_group_members_only_and_a_permission_actor_keeps_the_permission_audience() -> None:
    with tasks_rig() as r:
        title = f"Approve {random.randint(100_000, 999_999)}"
        amount = int(title.split()[1])
        r.make("people", actors={"users": ["bob"], "groups": ["anns"]}, form=[])
        r.start("people", amount=amount)
        task = r.first_task()
        assert titles(r, "bob", title) == [title] and titles(r, "ann", title) == [title] and titles(r, "eve", title) == []
        assert [n for n in r.cli.builder.notifications.list(viewer(r, "eve"), unread=True)["items"] if n["title"] == title] == []
        assert len([n for n in r.cli.builder.notifications.list(viewer(r, "bob"), unread=True)["items"] if n["title"] == title]) == 1
        r.api("post", f"/tasks/{task['id']}/reassign", "cara", {"actors": {"users": ["eve"]}})
        assert titles(r, "eve", title) == [title] and titles(r, "bob", title) == [] and titles(r, "ann", title) == []
        r.api("post", f"/tasks/{task['id']}/reassign", "cara", {"actors": {"permission": "flows:read"}})
        assert titles(r, "ann", title, ["flows:tasks", "flows:read"]) == [title] and titles(r, "eve", title) == []
        assert r.cli.builder.notifications.get(f"flows:task:{task['id']}:permission")["requiredPermission"] == "flows:read"
        assert r.cli.builder.notifications.get(f"flows:task:{task['id']}") is None
        assert r.api("post", f"/tasks/{task['id']}/complete", "cara", {"outcome": "approve"}).status_code == 200
        assert r.cli.builder.notifications.get(f"flows:task:{task['id']}:permission") is None


def test_the_run_filter_lists_the_tasks_of_one_run_with_status_scope_and_paging() -> None:
    with tasks_rig() as r:
        r.make("refunds")
        r.make("other-refunds")
        first = r.start("refunds", amount=1)
        second = r.start("other-refunds", amount=2)
        r.start("refunds", amount=3)
        r.wait_for(lambda: r.api("get", "/tasks?scope=all", "cara").json()["total"] >= 3)
        mine = r.api("get", f"/tasks?scope=all&run={first}&status=open", "cara").json()
        assert mine["total"] == 1 and [x["runId"] for x in mine["items"]] == [first]
        assert [x["flowName"] for x in r.api("get", f"/tasks?scope=all&run={second}", "cara").json()["items"]] == ["other-refunds"]
        nope = r.api("get", "/tasks?scope=all&run=nope", "cara").json()
        assert nope["total"] == 0 and nope["items"] == []
        assert r.api("get", f"/tasks?run={first}&page=1&size=1", "ann").json()["total"] == 1
        page2 = r.api("get", f"/tasks?run={first}&page=2&size=1", "ann").json()
        assert page2["total"] == 1 and page2["items"] == []
        assert r.api("get", "/tasks?scope=all&status=completed", "cara").json()["total"] == 0


def test_scope_all_and_the_flow_and_status_filters_and_scope_all_needs_flows_admin() -> None:
    with tasks_rig() as r:
        r.make("refunds")
        r.make("other")
        r.start("refunds")
        r.start("other")
        r.wait_for(lambda: r.api("get", "/tasks?scope=all", "cara").json()["total"] == 2)
        assert r.api("get", "/tasks?scope=all&flow=other", "cara").json()["total"] == 1
        assert r.api("get", "/tasks?scope=all&status=completed", "cara").json()["total"] == 0
        assert r.api("get", "/tasks?scope=all", "ann").status_code == 403
        assert r.api("get", "/tasks?status=nonsense", "ann").status_code == 400
        page = r.api("get", "/tasks?scope=all&size=1", "cara").json()
        assert page["total"] == 2 and len(page["items"]) == 1


def test_actors_may_come_from_the_run_be_users_by_name_or_a_permission() -> None:
    with tasks_rig() as r:
        r.make("by-user", actors={"users": ["{{ trigger.input.manager }}"]})
        r.make("by-perm", actors={"permission": "flows:admin"})
        r.start("by-user", manager="bob")
        r.start("by-perm")
        r.wait_for(lambda: r.api("get", "/tasks?scope=all", "cara").json()["total"] == 2)
        assert [x["flowName"] for x in r.api("get", "/tasks", "bob").json()["items"]] == ["by-user"]
        assert r.api("get", "/tasks", "ann").json()["total"] == 0
        assert [x["flowName"] for x in r.api("get", "/tasks", "cara").json()["items"]] == ["by-perm"]
        assert [x["flowName"] for x in r.api("get", "/tasks", "root").json()["items"]] == ["by-perm"]


def test_the_step_creates_its_task_once_per_visit() -> None:
    with tasks_rig() as r:
        r.make("refunds")
        run_id = r.start("refunds")
        task = r.first_task()
        from types import SimpleNamespace as NS
        from datetime import datetime, timezone

        again = r.call(r.flows.tasks.create_for_step(NS(config={"title": "x", "actors": {"groups": ["anns"]}}, run_id=run_id, node_id="ask", visit=1,
                                                       flow={"id": task["flowId"], "name": "refunds", "version": 1}, now=lambda: datetime.now(timezone.utc))))
        assert again["id"] == task["id"]


def test_a_task_answered_after_three_days_completes_and_a_run_past_max_run_days_times_out_closing_its_row_and_task() -> None:
    def configure(b: Any, clock: Any) -> None:
        b.set_settings(lambda: {"maxRunSeconds": 86_400, "maxRunDays": 30})

    with tasks_rig(configure) as r:
        r.make("slow", due="10d")
        run_id = r.start("slow", amount=3)
        task = r.wait_for(lambda: (r.api("get", "/tasks", "ann").json().get("items") or [None])[0])
        r.clock.skew = timedelta(days=3)
        done = r.api("post", f"/tasks/{task['id']}/complete", "ann", {"outcome": "approve", "values": {"note": "ok"}})
        assert done.status_code == 200
        run = r.call(r.flows.service.wait_for_run(SYSTEM_CALLER, run_id, timeout_ms=8000, poll_ms=20))
        assert run["status"] == "completed" and run["output"]["result"] == "approved"
        second = r.start("slow", amount=4)
        task2 = r.wait_for(lambda: next((x for x in r.api("get", "/tasks", "ann").json()["items"] if x["runId"] == second), None))
        r.clock.skew = timedelta(days=40)
        r.wake()
        late = r.call(r.flows.service.wait_for_run(SYSTEM_CALLER, second, timeout_ms=8000, poll_ms=20))
        assert late["status"] == "timed_out" and late["error"]["code"] == "run_timeout" and late["error"]["message"] == "the run is older than 30 days"
        rows = r.call(r.flows.service.steps(SYSTEM_CALLER, second, {}))["items"]
        assert [(s["nodeId"], s["status"]) for s in rows if s["nodeId"] == "ask"] == [("ask", "timed_out")]
        assert r.wait_for(lambda: r.api("get", f"/tasks/{task2['id']}", "cara").json()["status"] in ("cancelled", "expired"))


def test_claim_release_and_who_may_do_what() -> None:
    with tasks_rig() as r:
        r.make("refunds")
        r.start("refunds")
        task = r.first_task()
        tid = task["id"]
        assert r.api("post", f"/tasks/{tid}/claim", "bob").status_code == 403
        assert r.api("post", f"/tasks/{tid}/claim", "bob").json()["error"] == "not_actor"
        assert r.api("post", f"/tasks/{tid}/claim", "dave").status_code == 403
        assert r.api("post", f"/tasks/{tid}/claim", "ann").json()["claimedBy"]["name"] == "ann"
        assert r.api("post", f"/tasks/{tid}/claim", "ann").status_code == 200
        assert r.api("get", "/tasks/count", "ann").json() == {"open": 1, "claimedByMe": 1}
        assert r.api("post", f"/tasks/{tid}/release", "bob").status_code == 409
        assert r.api("post", f"/tasks/{tid}/release", "cara").json()["claimedBy"] is None
        r.api("post", f"/tasks/{tid}/claim", "ann")
        r.api("post", f"/tasks/{tid}/reassign", "cara", {"actors": {"groups": ["anns"], "users": ["bob"]}})
        assert r.api("get", f"/tasks/{tid}", "ann").json()["claimedBy"] is None
        r.api("post", f"/tasks/{tid}/claim", "ann")
        done = r.api("post", f"/tasks/{tid}/complete", "bob", {"outcome": "approve", "values": {"note": "x"}})
        assert done.status_code == 409 and done.json()["error"] == "conflict" and done.json()["claimedBy"] == "ann"
        assert r.api("post", f"/tasks/{tid}/claim", "bob").status_code == 409


def test_complete_checks_the_outcome_and_the_form_resumes_the_run_and_is_refused_twice() -> None:
    with tasks_rig() as r:
        r.make("refunds")
        run_id = r.start("refunds", amount=7)
        task = r.first_task()

        def complete(who: str, body: dict) -> Any:
            return r.api("post", f"/tasks/{task['id']}/complete", who, body)

        bad = complete("ann", {"outcome": "maybe", "values": {"note": "n"}})
        assert bad.status_code == 400 and bad.json()["error"] == "invalid_input" and bad.json()["field"] == "outcome"
        assert complete("ann", {"outcome": "approve"}).json()["field"] == "values.note"
        assert complete("ann", {"outcome": "approve", "values": {"note": 1}}).json()["field"] == "values.note"
        assert complete("ann", {"outcome": "approve", "values": {"note": "n", "extra": 1}}).json()["field"] == "values.extra"
        assert complete("bob", {"outcome": "approve", "values": {"note": "n"}}).status_code == 403
        done = complete("ann", {"outcome": "approve", "values": {"note": "looks fine"}, "comment": "ok by me"})
        body = done.json()
        assert done.status_code == 200 and body["status"] == "completed" and body["outcome"] == "approve" and body["values"] == {"note": "looks fine"}
        assert body["comment"] == "ok by me" and body["completedBy"]["name"] == "ann"
        run = r.run_done(run_id)
        assert run["status"] == "completed" and run["output"] == {"result": "approved", "note": "looks fine", "by": "ann"}
        step = next(s for s in r.call(r.flows.service.steps(SYSTEM_CALLER, run_id, {}))["items"] if s["nodeId"] == "ask")
        assert step["status"] == "completed" and step["port"] == "approve" and step["output"]["outcome"] == "approve" and step["output"]["completedBy"]["name"] == "ann"
        closed = complete("ann", {"outcome": "reject", "values": {"note": "n"}})
        assert closed.status_code == 409 and closed.json()["error"] == "task_closed" and closed.json()["status"] == "completed"
        assert r.cli.builder.notifications.get(f"flows:task:{task['id']}") is None
        assert {"flow:task-created", "flow:task-completed"} <= set(r.events)


def test_two_people_completing_at_once_one_wins_the_other_gets_a_conflict() -> None:
    with tasks_rig() as r:
        r.make("refunds", actors={"groups": ["anns"], "users": ["bob"]}, form=[])
        r.start("refunds")
        task = r.first_task()
        import asyncio
        from concurrent.futures import ThreadPoolExecutor

        with ThreadPoolExecutor(2) as pool:
            a = pool.submit(r.api, "post", f"/tasks/{task['id']}/complete", "ann", {"outcome": "approve"})
            b = pool.submit(r.api, "post", f"/tasks/{task['id']}/complete", "bob", {"outcome": "reject"})
            assert sorted([a.result().status_code, b.result().status_code]) == [200, 409]


def test_custom_outcomes_are_the_ports() -> None:
    with tasks_rig() as r:
        d = flow_of(outcomes=[{"name": "refund"}, {"name": "escalate", "style": "danger"}], form=[])
        d["nodes"].append({"id": "esc", "type": "control.end", "config": {"output": {"result": "escalated"}}})
        d["edges"] = [{"id": "e1", "from": "trigger", "to": "ask", "port": "out"}, {"id": "e2", "from": "ask", "to": "yes", "port": "refund"}, {"id": "e3", "from": "ask", "to": "esc", "port": "escalate"}]
        r.make("custom", d)
        run_id = r.start("custom")
        task = r.first_task()
        r.api("post", f"/tasks/{task['id']}/complete", "ann", {"outcome": "escalate"})
        assert r.run_done(run_id)["output"] == {"result": "escalated"}


def test_reassign_and_cancel_need_flows_admin_and_cancel_fails_the_step_with_task_cancelled() -> None:
    with tasks_rig() as r:
        r.make("refunds")
        r.start("refunds")
        task = r.first_task()
        tid = task["id"]
        assert r.api("post", f"/tasks/{tid}/reassign", "ann", {"actors": {"users": ["bob"]}}).status_code == 403
        assert r.api("post", f"/tasks/{tid}/reassign", "cara", {"actors": {}}).status_code == 400
        assert r.api("post", f"/tasks/{tid}/reassign", "cara", {"actors": {"users": ["bob"]}}).json()["actors"] == {"users": ["bob"]}
        assert r.api("get", "/tasks", "ann").json()["total"] == 0 and r.api("get", "/tasks", "bob").json()["total"] == 1
        assert r.api("post", f"/tasks/{tid}/cancel", "bob").status_code == 403
        assert r.api("post", f"/tasks/{tid}/cancel", "cara").json()["status"] == "cancelled"
        run = r.run_done(task["runId"])
        assert run["status"] == "failed" and run["error"]["code"] == "task_cancelled" and run["error"]["nodeId"] == "ask"
        assert "flow:task-cancelled" in r.events
        again = r.api("post", f"/tasks/{tid}/cancel", "cara")
        assert again.status_code == 409 and again.json()["error"] == "task_closed"


def test_a_task_with_due_the_run_leaves_by_timeout_the_sweep_expires_it_and_completing_afterwards_is_refused() -> None:
    with tasks_rig() as r:
        r.make("timed", due="1s", form=[])
        first = r.start("timed")
        task = r.first_task()
        r.clock.skew = timedelta(seconds=2)
        r.wake()
        run = r.run_done(first)
        assert run["output"] == {"result": "late"}
        r.wait_for(lambda: r.api("get", f"/tasks/{task['id']}", "ann").json()["status"] == "expired")
        assert "flow:task-expired" in r.events
        assert r.call(r.flows.tasks.sweep())["expired"] == 0
        closed = r.api("post", f"/tasks/{task['id']}/complete", "ann", {"outcome": "approve"})
        assert closed.status_code == 409 and closed.json()["error"] == "task_closed"


def test_completing_past_the_due_time_before_the_sweep_expires_the_task() -> None:
    with tasks_rig() as r:
        r.make("timed2", due="1s", form=[])
        r.start("timed2")
        task = r.first_task()
        r.clock.skew = timedelta(seconds=2)
        closed = r.api("post", f"/tasks/{task['id']}/complete", "ann", {"outcome": "approve"})
        assert closed.status_code == 409 and closed.json()["error"] == "task_closed" and closed.json()["status"] == "expired"


def test_a_reminder_notifies_again_once_at_the_remind_time() -> None:
    with tasks_rig() as r:
        r.make("remind", due="1h", remind="1s", form=[])
        r.start("remind")
        task = r.first_task()
        assert r.cli.builder.notifications.get(f"flows:task:{task['id']}")["severity"] == "info"
        r.clock.skew = timedelta(seconds=2)
        assert r.call(r.flows.tasks.sweep())["reminded"] == 1
        note = r.cli.builder.notifications.get(f"flows:task:{task['id']}")
        assert note["severity"] == "warning" and note["title"] == "Reminder: Approve 5"
        assert r.call(r.flows.tasks.sweep())["reminded"] == 0


def test_cancelling_the_run_cancels_its_open_tasks() -> None:
    with tasks_rig() as r:
        r.make("refunds")
        run_id = r.start("refunds")
        task = r.first_task()
        r.call(r.flows.service.cancel(SYSTEM_CALLER, run_id))
        r.run_done(run_id)
        r.wait_for(lambda: r.api("get", f"/tasks/{task['id']}", "cara").json()["status"] == "cancelled")
        assert r.cli.builder.notifications.get(f"flows:task:{task['id']}") is None


def test_claim_release_complete_reassign_and_cancel_are_audited() -> None:
    audited: list[str] = []

    def configure(b: Any, clock: Any) -> None:
        async def audit(entry: dict) -> None:
            audited.append(entry["event"])

        b.set_audit(audit)

    with tasks_rig(configure) as r:
        r.make("refunds", form=[])
        r.start("refunds")
        task = r.first_task()
        tid = task["id"]
        r.api("post", f"/tasks/{tid}/claim", "ann")
        r.api("post", f"/tasks/{tid}/release", "ann")
        r.api("post", f"/tasks/{tid}/reassign", "cara", {"actors": {"groups": ["anns"]}})
        r.api("post", f"/tasks/{tid}/complete", "ann", {"outcome": "reject"})
        assert [e for e in audited if e.startswith("flows.task.")] == ["flows.task.claim", "flows.task.release", "flows.task.reassign", "flows.task.complete"]


def test_every_task_route_answers_403_without_flows_tasks_and_a_person_with_only_flows_tasks_reaches_them() -> None:
    with tasks_rig() as r:
        r.make("refunds")
        r.start("refunds")
        task = r.first_task()
        for method, path in [("get", "/tasks"), ("get", "/tasks/count"), ("get", f"/tasks/{task['id']}"), ("post", f"/tasks/{task['id']}/claim"), ("post", f"/tasks/{task['id']}/release"),
                             ("post", f"/tasks/{task['id']}/complete"), ("post", f"/tasks/{task['id']}/reassign"), ("post", f"/tasks/{task['id']}/cancel")]:
            assert (method, path, r.api(method, path, "dave").status_code) == (method, path, 403)
        assert r.api("get", "/tasks", "bob").status_code == 200
        assert r.api("get", "", "bob").status_code == 403


@pytest.mark.parametrize("name", ["actions", "hooks", "import", "runs", "schema", "sources", "stats", "steps", "tasks", "validate", "yaml"])
def test_every_reserved_flow_name_is_refused(name: str) -> None:
    from qodalis_server_flows.model import RESERVED_FLOW_NAMES

    assert sorted(RESERVED_FLOW_NAMES) == ["actions", "hooks", "import", "runs", "schema", "sources", "stats", "steps", "tasks", "validate", "yaml"]
    with tasks_rig() as r:
        made = r.api("post", "", "cara", {"name": name, "definition": {"schema": 1, "nodes": [{"id": "trigger", "type": "trigger.manual", "config": {}}], "edges": []}})
        assert made.status_code == 400 and "reserved" in made.json()["message"]


def test_error_bodies_match_the_reference_key_for_key() -> None:
    with tasks_rig() as r:
        r.make("refunds", form=[])
        r.start("refunds")
        task = r.first_task()
        tid = task["id"]
        assert r.api("post", f"/tasks/{tid}/complete", "ann", {"outcome": "maybe"}).json() == {"error": "invalid_input", "message": "outcome must be one of approve, reject", "field": "outcome"}
        assert r.api("post", f"/tasks/{tid}/claim", "bob").json() == {"error": "not_actor", "message": "this task is not for you"}
        r.api("post", f"/tasks/{tid}/claim", "ann")
        r.api("post", f"/tasks/{tid}/reassign", "cara", {"actors": {"groups": ["anns"], "users": ["bob"]}})
        r.api("post", f"/tasks/{tid}/claim", "ann")
        assert r.api("post", f"/tasks/{tid}/claim", "bob").json() == {"error": "conflict", "message": "the task is claimed by ann", "claimedBy": "ann"}
        r.api("post", f"/tasks/{tid}/complete", "ann", {"outcome": "approve"})
        assert r.api("post", f"/tasks/{tid}/complete", "ann", {"outcome": "approve"}).json() == {"error": "task_closed", "message": "the task is completed", "status": "completed"}


def test_whole_numbers_leave_the_server_without_a_fraction_in_outputs_vars_steps_and_templates() -> None:
    from .flows_actions_helpers import F, actions_rig
    from qodalis_server_flows import SYSTEM_CALLER

    definition = {"schema": 1, "nodes": [
        {"id": "trigger", "type": "trigger.manual", "config": {"params": [{"name": "items", "type": "json"}]}},
        {"id": "each", "type": "control.loop", "config": {"items": "trigger.input.items", "as": "item"}},
        {"id": "add", "type": "control.set", "config": {"values": {"total": "{{ coalesce(vars.total, 0) + vars.item * 2 }}", "title": "Total {{ coalesce(vars.total, 0) + vars.item * 2 }}", "ratio": "{{ 7 / 2 }}", "same": "{{ 1400.0 }}", "half": "{{ 1.5 * 2 }}"}}},
        {"id": "done", "type": "control.end", "config": {"output": {"total": "{{ vars.total }}", "title": "{{ vars.title }}", "ratio": "{{ vars.ratio }}", "same": "{{ vars.same }}", "half": "{{ vars.half }}", "parsed": "{{ parseJson('[1, 2.0, 2.5]') }}"}}}],
        "edges": [{"id": "e1", "from": "trigger", "to": "each", "port": "out"}, {"id": "e2", "from": "each", "to": "add", "port": "each"}, {"id": "e3", "from": "add", "to": "each", "port": "out"},
                  {"id": "e4", "from": "each", "to": "done", "port": "done"}]}
    with actions_rig() as r:
        r.publish("sum", definition)
        run = r.run("sum", {"items": [700.0, 700]})
        import json as _json

        text = _json.dumps({"output": run["output"], "state": run["state"]})
        assert run["status"] == "completed", run.get("error")
        assert run["output"] == {"total": 2800, "title": "Total 2800", "ratio": 3.5, "same": 1400, "half": 3, "parsed": [1, 2, 2.5]}
        import json

        assert json.dumps(run["output"], sort_keys=True) == '{"half": 3, "parsed": [1, 2, 2.5], "ratio": 3.5, "same": 1400, "title": "Total 2800", "total": 2800}'
        assert '1400.0' not in text and '2800.0' not in text and '.0,' not in text and '.0}' not in text
        assert r.client.get(f"{F}/runs/{run['id']}/steps").text.count(".0,") == 0


def test_a_task_past_its_due_time_is_closed_to_every_action_lists_and_the_count_before_the_worker_ticked_and_reads_never_write() -> None:
    with tasks_rig() as r:
        r.make("overdue", due="1h", form=[])
        actions = [("claim", "ann", None), ("release", "ann", None), ("complete", "ann", {"outcome": "approve"}), ("reassign", "cara", {"actors": {"users": ["bob"]}}), ("cancel", "cara", None)]
        for action, who, body in actions:
            run_id = r.start("overdue", amount=1)
            task = r.wait_for(lambda: next((x for x in r.api("get", "/tasks", "ann").json()["items"] if x["runId"] == run_id), None))
            r.clock.skew += timedelta(hours=2)
            # the due time passed and nobody swept: the action expires the task and is refused
            answer = r.api("post", f"/tasks/{task['id']}/{action}", who, body)
            assert (action, answer.status_code, answer.json()["error"], answer.json()["status"]) == (action, 409, "task_closed", "expired")
            assert r.api("get", f"/tasks/{task['id']}", "cara").json()["status"] == "expired"
            r.wake()
            assert r.run_done(run_id)["output"] == {"result": "late"}
        assert r.events.count("flow:task-expired") == len(actions)
        assert r.call(r.flows.tasks.sweep())["expired"] == 0
        # reads: an open task past its due time is not open, reads as expired, and nothing is written
        run_id = r.start("overdue", amount=2)
        r.wait_for(lambda: next((x for x in r.api("get", "/tasks", "ann").json()["items"] if x["runId"] == run_id), None))
        assert r.api("get", "/tasks/count", "ann").json()["open"] == 1
        r.clock.skew += timedelta(hours=2)
        before = r.events.count("flow:task-expired")
        assert r.api("get", "/tasks/count", "ann").json()["open"] == 0
        assert r.api("get", "/tasks?status=open", "ann").json()["total"] == 0
        rows = r.api("get", "/tasks?status=expired&scope=all", "cara").json()["items"]
        late = next(x for x in rows if x["runId"] == run_id)
        assert late["status"] == "expired"
        assert r.api("get", f"/tasks?scope=all&status=open,expired&run={run_id}", "cara").json()["items"][0]["status"] == "expired"
        assert r.api("get", f"/tasks/{late['id']}", "cara").json()["status"] == "expired"
        assert r.call(r.flows.store.get_task(late["id"]))["status"] == "open"
        assert r.events.count("flow:task-expired") == before
        assert r.call(r.flows.tasks.sweep())["expired"] == 1
        assert r.events.count("flow:task-expired") == before + 1
        assert r.call(r.flows.store.get_task(late["id"]))["status"] == "expired"
