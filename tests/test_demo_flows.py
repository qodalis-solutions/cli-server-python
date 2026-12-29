"""The demo's example flows and jobs load from files, the simple ones run, and the demo's people seed."""

from __future__ import annotations

import asyncio
import os
import sys

import pytest

from contextlib import contextmanager

from fastapi.testclient import TestClient

from qodalis_server import QdServerOptions, create_qd_server
from qodalis_server_flows import QdFlowsBuilder
from qodalis_server_jobs import QdJobsBuilder
from qodalis_server_messaging import QdMessagingBuilder
from qodalis_server_abstractions import COMMANDS_EXECUTOR_SERVICE, CliCommandProcessor
from qodalis_server_tasks import QdTasksBuilder

from .flows_actions_helpers import F

HOSTS = ["api.open-meteo.com", "cli.qodalis.com"]

DEMO = os.path.join(os.path.dirname(__file__), "..", "demo")
sys.path.insert(0, os.path.abspath(DEMO))

from demo_flows import CREATE_ACCOUNT_ACTION, GREET_ACTION, HELLO_FROM_CODE_FLOW, ROLL_DICE_STEP, seed_demo_people  # noqa: E402
from qodalis_server_flows import SYSTEM_CALLER  # noqa: E402
from qodalis_server_jobs.definitions.files import job_directory  # noqa: E402


class Rig:
    def __init__(self, cli, flows, client):
        self.cli, self.flows, self.client = cli, flows, client

    def call(self, coro):
        return self.client.portal.call(lambda: coro)

    def run(self, name):
        async def go():
            started = await self.flows.service.start_run(name, {"input": {}}, SYSTEM_CALLER)
            return await self.flows.service.wait_for_run(SYSTEM_CALLER, started["runId"], timeout_ms=15_000, poll_ms=20)

        return self.client.portal.call(go)


@contextmanager
def demo_rig():
    """The demo's wiring: users-less server, the jobs plugin with the job files and the flows plugin with the flow files, step, flow and actions."""
    class Echo(CliCommandProcessor):
        command = "echo"
        description = "echo"
        accepts_value = True
        value_required = False

        async def handle_async(self, command, cancellation_event=None):
            return str(command.value or "")

    cli = create_qd_server(QdServerOptions(allow_anonymous_admin=True, configure=lambda b: b.add_processor(Echo())))
    abs_demo = os.path.abspath(DEMO)
    jobs = (QdJobsBuilder().add_job_directory(os.path.join(abs_demo, "jobs"), base_dir=abs_demo, id="demo-jobs", title="demo/jobs")
            .set_http_allowed_hosts(lambda: HOSTS).set_notifications(lambda: cli.builder.notifications).build())
    # The permissions the users plugin registers in the demo (the example flows name them)
    cli.builder.add_permissions([{"name": "users:read", "description": "Read users", "group": "Users"}], surface="cli")
    cli.mount_plugin(jobs)
    cli.mount_plugin(QdMessagingBuilder().dev_provider("capture").secret("demo-secret").build())
    # The tasks plugin is mounted before the flows: the example flow task-follow-up uses trigger.task and the tasks.* steps
    tasks = QdTasksBuilder().background(False).set_console_dir(False).use_memory().build()
    cli.mount_plugin(tasks)
    flows = (QdFlowsBuilder().use_memory().set_console_dir(False).add_step(ROLL_DICE_STEP).add_flow(HELLO_FROM_CODE_FLOW).add_action(GREET_ACTION).add_action(CREATE_ACCOUNT_ACTION)
             .add_flow_directory(os.path.join(abs_demo, "flows"), base_dir=abs_demo, id="demo-flows", title="demo/flows").set_settings(lambda: {"httpAllowedHosts": HOSTS})
             .set_scheduler(jobs.scheduler).set_executor(lambda: cli.builder.plugin_services.get(COMMANDS_EXECUTOR_SERVICE))
             .set_notifications(lambda: cli.builder.notifications).build())
    cli.mount_plugin(flows)
    with TestClient(cli.app) as client:
        client.portal.call(tasks.ready)
        try:
            yield Rig(cli, flows, client)
        finally:
            pass


def wait_for_flows(r, count):
    items = []
    for _ in range(200):
        items = r.client.get(f"{F}?size=100").json()["items"]
        if len(items) >= count:
            return items
        r.call(asyncio.sleep(0.02))
    return items


def test_every_example_flow_loads_from_its_file() -> None:
    files = sorted(f[: -len(".flow.yaml")] for f in os.listdir(os.path.join(DEMO, "flows")) if f.endswith(".flow.yaml"))
    assert len(files) == 13
    with demo_rig() as r:
        items = wait_for_flows(r, len(files) + 1)
        # the file task-follow-up.flow.yaml holds the flow named follow-up
        assert sorted(i["name"] for i in items) == sorted([*(f if f != "task-follow-up" else "follow-up" for f in files), "hello-from-code"])
        follow_up = r.client.get(f"{F}/follow-up").json()
        # it compiles with the tasks plugin mounted; what is left is that the flow is no member of the projects WEB and QA (they do not exist in this rig)
        assert {i["code"] for i in follow_up.get("issues") or []} <= {"not_a_member"}, follow_up.get("issues")


def test_the_simple_examples_run() -> None:
    with demo_rig() as r:
        wait_for_flows(r, 14)
        for name in ("hello", "roll-dice", "hello-from-code"):
            run = r.run(name)
            assert run["status"] == "completed", (name, run.get("error"))


def test_every_example_job_file_loads() -> None:
    directory = os.path.join(DEMO, "jobs")
    names = sorted(f for f in os.listdir(directory) if f.endswith(".job.yaml"))
    assert len(names) == 5
    source = job_directory(directory, base_dir=os.path.abspath(DEMO), id="demo-jobs", title="demo/jobs")

    async def load():
        return await source.load(type("Ctx", (), {"signal": None})())

    items = asyncio.run(load())
    assert len(items) == len(names)


@pytest.mark.asyncio
async def test_the_demo_seeds_finance_it_ann_and_bob() -> None:
    from qodalis_server_users import QdUsersBuilder

    users = QdUsersBuilder().set_default_admin_password("admin").build()
    await users.startup()
    try:
        await seed_demo_people(users)
        await seed_demo_people(users)
        assert (await users.group_store.get_group("finance")).permissions == ["admin:access", "commands:execute", "flows:read", "flows:tasks", "tasks:use"]
        assert (await users.user_store.get_user("ann")).groups == ["finance"] and (await users.user_store.get_user("bob")).groups == ["it"]
        assert {"finance", "it"} <= set((await users.user_store.get_user("root")).groups)
    finally:
        await users.shutdown()


def test_debug_me_can_be_debugged_pause_first_step_trace_continue() -> None:
    with demo_rig() as r:
        wait_for_flows(r, 14)
        service = r.flows.service

        async def go():
            run_id = (await service.start_run("debug-me", {"input": {"amount": 1500}, "debug": True, "pause": "first"}, SYSTEM_CALLER))["runId"]

            async def wait_for(kind, node=None):
                for _ in range(400):
                    w = (await service.run(SYSTEM_CALLER, run_id)).get("waitingFor")
                    if w and w["kind"] == kind and (not node or w.get("nodeId") == node):
                        return w
                    await asyncio.sleep(0.02)
                raise AssertionError(f"never waited for {kind}")

            assert (await wait_for("debugger", "quote"))["detail"] == "paused before quote"
            await service.debug_action(SYSTEM_CALLER, run_id, {"action": "step"})
            await wait_for("debugger", "big")
            await service.debug_action(SYSTEM_CALLER, run_id, {"action": "continue"})
            wait = await wait_for("timer", "pause")
            assert wait.get("until")
            explained = await service.explain_run(SYSTEM_CALLER, run_id)
            quote = next(s for s in explained["steps"] if s["nodeId"] == "quote")["trace"]
            assert [e["value"] for e in quote["evaluations"]] == [30, "Order of 1500"]
            assert next(s for s in explained["steps"] if s["nodeId"] == "big")["trace"]["decision"]["port"] == "true"

        r.client.portal.call(go)
