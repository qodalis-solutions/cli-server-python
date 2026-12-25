"""Harness of the runtime job tests: a server with command processors, the jobs plugin, optionally flows and messaging.  :func:`start_jobs` runs on
the test's own event loop (service-level tests); :func:`jobs_rig` is a synchronous ``TestClient`` behind the users plugin (API, terminal and MCP tests)."""

from __future__ import annotations

import asyncio
import time
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Any, Callable, Iterator, Optional

from fastapi.testclient import TestClient

from qodalis_cli import CliServerOptions, create_cli_server
from qodalis_cli.services import get_cli_caller
from qodalis_cli_flows import CliFlowsBuilder
from qodalis_cli_flows.plugin_steps import plugin_steps_from_services
from qodalis_cli_jobs import CliJobsBuilder
from qodalis_cli_jobs.definitions.service import SYSTEM_JOBS_CALLER, JobsCaller
from qodalis_cli_server_abstractions import CliCommandProcessor, CliProcessCommand, GuardedResponse

from .command_helpers import add_users, protect

V1 = "/api/v1/qcli"
D = f"{V1}/jobs/definitions"

__all__ = ["D", "Harness", "JobsRig", "SYSTEM_JOBS_CALLER", "V1", "caller", "jobs_rig", "start_jobs", "wait_until"]


def proc(command: str, handler: Callable[[CliProcessCommand], Any], **attrs: Any) -> CliCommandProcessor:
    async def handle_async(self: Any, cmd: CliProcessCommand, cancellation_event: Any = None) -> str:
        result = handler(cmd)
        if asyncio.iscoroutine(result):
            result = await result
        return result

    return type(f"Proc_{command}", (CliCommandProcessor,), {"command": command, "description": command, "handle_async": handle_async, **attrs})()


class FakeNotifications:
    def __init__(self) -> None:
        self.notified: dict[str, dict[str, str]] = {}
        self.resolved: list[str] = []

    def notify(self, item: dict[str, Any]) -> dict[str, Any]:
        self.notified[item["key"]] = {"title": item["title"], "message": item["message"]}
        return item

    def resolve(self, key: str) -> None:
        self.resolved.append(key)
        self.notified.pop(key, None)

    def resolve_missing(self, *_args: Any) -> int:
        return 0

    def get(self, *_args: Any) -> None:
        return None


def processors(ran: list[str], callers: list[Optional[str]], extra: Optional[Callable[[Any], None]] = None) -> Callable[[Any], None]:
    def echo(c: CliProcessCommand) -> str:
        ran.append(f"echo {c.value or ''}")
        caller_ = get_cli_caller()
        callers.append(caller_.user_id if caller_ else None)
        return str(c.value or "")

    def who(c: CliProcessCommand) -> str:
        ran.append("who")
        caller_ = get_cli_caller()
        callers.append(caller_.user_id if caller_ else None)
        return caller_.user_id if caller_ else "nobody"

    def boom(c: CliProcessCommand) -> str:
        ran.append("boom")
        raise RuntimeError("it broke")

    async def slow(c: CliProcessCommand) -> str:
        ran.append("slow")
        await asyncio.sleep(0.4)
        return "slow ok"

    def configure(b: Any) -> None:
        b.add_processor(proc("echo", echo, value_required=False, accepts_value=True))
        b.add_processor(proc("who", who))
        b.add_processor(proc("boom", boom))
        b.add_processor(proc("slow", slow))
        if extra is not None:
            extra(b)

    return configure


@dataclass
class Harness:
    cli: Any
    jobs: Any
    flows: Any = None
    messaging: Any = None
    provider: Any = None
    ran: list[str] = field(default_factory=list)
    callers: list[Optional[str]] = field(default_factory=list)
    notes: FakeNotifications = field(default_factory=FakeNotifications)
    requests: list[dict[str, Any]] = field(default_factory=list)

    @property
    def notified(self) -> dict[str, dict[str, str]]:
        return self.notes.notified

    @property
    def resolved(self) -> list[str]:
        return self.notes.resolved

    @property
    def definitions(self) -> Any:
        return self.jobs.definitions

    @property
    def scheduler(self) -> Any:
        return self.jobs.scheduler

    def dto(self, job_id: str) -> Optional[dict[str, Any]]:
        from qodalis_cli_jobs.cli_jobs_controller import _job_dto

        reg = self.scheduler.registrations.get(job_id)
        return _job_dto(reg, self.scheduler.history_retention) if reg else None

    async def runs(self, name: str) -> Any:
        from qodalis_cli_server_abstractions.jobs import JobExecutionQuery

        items, total = await self.scheduler.query_executions(JobExecutionQuery(job_ids=[f"def:{name}"], limit=50))
        return list(items), total

    async def finished_runs(self, name: str, count: int) -> list[Any]:
        async def read() -> Any:
            items, _ = await self.runs(name)
            done = [e for e in items if e.status != "running"]
            return items if len(done) >= count else None

        return await wait_until(read)

    async def dispose(self) -> None:
        await self.scheduler.stop()
        await self.jobs.dispose()
        if self.flows is not None:
            await self.flows.dispose()
        if self.messaging is not None:
            await self.messaging.dispose()


def fake_fetch(h_requests: list[dict[str, Any]], status: int) -> Callable[..., Any]:
    async def fetch(url: str, **kwargs: Any) -> GuardedResponse:
        h_requests.append({"url": url, "method": kwargs.get("method"), "headers": kwargs.get("headers") or {}, "body": kwargs.get("body")})
        return GuardedResponse(status=status, headers={"content-type": "text/plain"}, text="ok")

    return fetch


async def start_jobs(flows: bool = False, messaging: bool = False, data_dir: Optional[str] = None, http_status: int = 200, real_http: bool = False,
                     configure: Optional[Callable[[Any, Any], None]] = None, flows_configure: Optional[Callable[[Any, Any], None]] = None,
                     processors_extra: Optional[Callable[[Any], None]] = None) -> Harness:
    ran: list[str] = []
    callers: list[Optional[str]] = []
    cli = create_cli_server(CliServerOptions(allow_anonymous_admin=True, configure=processors(ran, callers, processors_extra)))
    h = Harness(cli=cli, jobs=None, ran=ran, callers=callers)
    b = CliJobsBuilder().set_source_debounce(40).set_notifications(lambda: h.notes)
    if not real_http:
        b.set_http_client(fake_fetch(h.requests, http_status))
    if data_dir:
        b.set_data_dir(data_dir)
    if configure:
        configure(b, cli)
    jobs = b.build()
    h.jobs = jobs
    cli.mount_plugin(jobs)
    if messaging:
        from .messaging_helpers import FakeProvider, started

        h.provider = FakeProvider("fake", ("email",))
        h.messaging = await started("memory", None, h.provider)
        from qodalis_cli_messaging.flow_steps import create_messaging_flow_steps

        cli.builder.plugin_services.set("flows.steps:messaging", create_messaging_flow_steps(h.messaging.service))
    if flows:
        fb = CliFlowsBuilder().use_memory().set_console_dir(False).set_plugin_steps(plugin_steps_from_services(cli.builder.plugin_services))
        if flows_configure:
            flows_configure(fb, h)
        h.flows = fb.build()
        cli.mount_plugin(h.flows)
        await h.flows.start()
        await asyncio.sleep(0.02)
    await jobs.scheduler.start()
    await jobs.start()
    return h


async def wait_until(read: Callable[[], Any], ms: float = 5000) -> Any:
    end = time.monotonic() + ms / 1000
    while True:
        value = read()
        if asyncio.iscoroutine(value):
            value = await value
        if value:
            return value
        if time.monotonic() > end:
            raise AssertionError("timed out waiting")
        await asyncio.sleep(0.015)


def caller(*permissions: str) -> JobsCaller:
    return JobsCaller(user_id="u", user_name="ann", permissions=list(permissions), can=lambda p: p in permissions)


class JobsRig:
    def __init__(self, client: TestClient, cli: Any, jobs: Any, tokens: dict[str, str], harness: Harness) -> None:
        self.client, self.cli, self.jobs, self.tokens, self.h = client, cli, jobs, tokens, harness

    def headers(self, who: Optional[str]) -> dict[str, str]:
        return {"Authorization": f"Bearer {self.tokens[who]}"} if who else {}

    def api(self, method: str, path: str, who: Optional[str] = None, body: Any = None, **kwargs: Any) -> Any:
        if body is not None:
            kwargs["json"] = body
        return self.client.request(method.upper(), f"{D}{path}", headers=self.headers(who), **kwargs)

    def call(self, coro: Any) -> Any:
        return self.client.portal.call(lambda: coro)


@contextmanager
def jobs_rig(users: Optional[dict[str, list[str]]] = None, flows: bool = False, mcp: bool = False, configure: Optional[Callable[[Any], None]] = None) -> Iterator[JobsRig]:
    ran: list[str] = []
    callers: list[Optional[str]] = []
    cli = create_cli_server(CliServerOptions(allow_anonymous_admin=True, mcp=mcp, configure=processors(ran, callers)))
    h = Harness(cli=cli, jobs=None, ran=ran, callers=callers)
    b = CliJobsBuilder().set_source_debounce(40).set_notifications(lambda: h.notes).set_http_client(fake_fetch(h.requests, 200))
    if configure:
        configure(b)
    jobs = b.build()
    h.jobs = jobs
    cli.mount_plugin(jobs)
    if flows:
        fb = CliFlowsBuilder().use_memory().set_console_dir(False).set_plugin_steps(plugin_steps_from_services(cli.builder.plugin_services))
        h.flows = fb.build()
        cli.mount_plugin(h.flows)
    if users is not None:
        protect(cli)
    with TestClient(cli.app) as client:
        client.portal.call(jobs.scheduler.start)
        client.portal.call(jobs.start)
        tokens = add_users(client, users) if users is not None else {}
        try:
            yield JobsRig(client, cli, jobs, tokens, h)
        finally:
            client.portal.call(jobs.scheduler.stop)
            client.portal.call(jobs.dispose)
