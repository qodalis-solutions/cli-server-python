"""Tasks for people through the API: list, claim, complete with an outcome, the flow continues by it."""

from __future__ import annotations

from .flows_actions_helpers import F, actions_rig

FLOW = {"schema": 1, "nodes": [
    {"id": "trigger", "type": "trigger.manual", "config": {}},
    {"id": "approve", "type": "human.task", "config": {"title": "Approve it", "actors": {"permission": "flows:tasks"}}},
    {"id": "yes", "type": "control.end", "config": {"output": {"r": "approved"}}},
    {"id": "no", "type": "control.end", "config": {"output": {"r": "rejected"}}}],
    "edges": [{"id": "e1", "from": "trigger", "to": "approve", "port": "out"}, {"id": "e2", "from": "approve", "to": "yes", "port": "approve"}, {"id": "e3", "from": "approve", "to": "no", "port": "reject"}]}


def test_a_task_is_listed_claimed_and_completed_and_the_run_follows_the_outcome() -> None:
    with actions_rig() as r:
        r.publish("refund", FLOW)
        run_id = r.client.post(f"{F}/refund/run", json={}).json()["runId"]
        tasks = []
        for _ in range(100):
            tasks = r.client.get(f"{F}/tasks?scope=all").json()["items"]
            if tasks:
                break
            r.call(__import__("asyncio").sleep(0.02))
        assert [t["title"] for t in tasks] == ["Approve it"] and r.client.get(f"{F}/tasks/count").status_code == 200
        task_id = tasks[0]["id"]
        assert r.client.get(f"{F}/tasks/{task_id}").json()["status"] == "open"
        done = r.client.post(f"{F}/tasks/{task_id}/complete", json={"outcome": "approve"})
        assert done.status_code == 200 and done.json()["status"] == "completed"
        from qodalis_server_flows import SYSTEM_CALLER

        run = r.call(r.flows.service.wait_for_run(SYSTEM_CALLER, run_id, timeout_ms=10_000, poll_ms=20))
        assert run["status"] == "completed" and run["output"] == {"r": "approved"}
        assert r.client.post(f"{F}/tasks/{task_id}/complete", json={"outcome": "reject"}).status_code in (400, 409)
