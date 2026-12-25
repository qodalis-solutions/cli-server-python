"""A job built from a definition (contract section 17), run by the scheduler as ``def:<name>``."""

from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass
from typing import Any, Callable, Optional

from qodalis_cli_server_abstractions import CliCaller, FlowStepError, has_cli_permission
from qodalis_cli_server_abstractions.actions import CliActionError, CommandActionDeps, CommandActionInput, HttpActionDeps, HttpActionInput, run_command_action, run_http_action
from qodalis_cli_server_abstractions.expressions import render_config
from qodalis_cli_server_abstractions.jobs import ICliJob

__all__ = ["FlowsCallerLike", "RuntimeJob", "RuntimeJobDeps", "failed_key", "job_caller", "notify_failure"]


@dataclass
class FlowsCallerLike:
    """The caller the flows service is given (it asks ``can``)."""

    can: Callable[[str], bool]
    user_id: Optional[str] = None
    user_name: Optional[str] = None
    permissions: Optional[list[str]] = None


@dataclass
class RuntimeJobDeps:
    #: The server's command executor (``None`` until it exists).
    executor: Callable[[], Any]
    #: The shared flows service (``None`` without the flows plugin).
    flows: Callable[[], Any]
    notifications: Callable[[], Any]
    http_allowed_hosts: Callable[[], list[str]]
    fetch: Any = None
    #: The retry attempt of the execution that is running now (0 for the first), to tell the last attempt.
    attempt_of: Optional[Callable[[str], Any]] = None


def failed_key(name: str) -> str:
    """The notification of a failing runtime job: ``jobs:failed:<name>``."""
    return f"jobs:failed:{name}"


def job_caller(name: str, permissions: list[str]) -> CliCaller:
    """The caller a runtime job runs as: ``job:<name>`` with the definition's permissions."""
    return CliCaller(user_id=f"job:{name}", user_name=f"job:{name}", permissions=list(permissions))


def _brief(value: Any, maximum: int = 500) -> str:
    s = value if isinstance(value, str) else (json.dumps(value, ensure_ascii=False, default=str) if value is not None else "")
    return s if len(s) <= maximum else f"{s[:maximum]}..."


def notify_failure(notifications: Any, definition: dict[str, Any], message: str) -> None:
    """Raises the failure notification of a job (key ``jobs:failed:<name>``)."""
    if notifications is None:
        return
    name = definition["name"]
    from urllib.parse import quote

    notifications.notify({
        "key": failed_key(name), "kind": "jobs.failed", "severity": "error", "title": f"Job {definition.get('title') or name} failed"[:200], "message": message[:2000],
        "link": f"/jobs/{quote('def:' + name, safe='')}", "requiredPermission": "jobs:read", "data": {"job": name},
    })


class RuntimeJob(ICliJob):
    def __init__(self, definition: dict[str, Any], definition_version: Optional[int], deps: RuntimeJobDeps, job_id: str) -> None:
        self.definition = definition
        self.definition_version = definition_version
        self.deps = deps
        self.job_id = job_id
        #: The event that started the current run (an ``on_event`` job).
        self.last_event: Optional[dict[str, Any]] = None

    @property
    def params(self) -> Optional[list[dict]]:
        """The parameters of the definition: a trigger or a test may give values for them."""
        return self.definition.get("params") or None

    async def execute_async(self, context: Any, cancellation_event: asyncio.Event) -> None:
        d = self.definition
        context.properties["kind"] = d["run"]["type"]
        if self.definition_version is not None:
            context.properties["definitionVersion"] = self.definition_version
        event = None
        if self.last_event:
            event = self.last_event
            context.logger.info(f"Started by the event {event['type']}")
            context.properties["event"] = {"type": event["type"], **({"id": event["id"]} if event.get("id") else {})}
            self.last_event = None
        try:
            await self._run(context, cancellation_event, event)
        except Exception as err:
            if not cancellation_event.is_set():
                await self._failed(err)
            raise
        notifications = self.deps.notifications()
        if notifications is not None:
            notifications.resolve(failed_key(d["name"]))

    async def _failed(self, err: BaseException) -> None:
        """The system notification of a run that failed for good (the last retry)."""
        d = self.definition
        if not d.get("notifyOnFailure"):
            return
        attempt = 0
        if self.deps.attempt_of is not None:
            try:
                found = self.deps.attempt_of(self.job_id)
                if hasattr(found, "__await__"):
                    found = await found
                attempt = found or 0
            except Exception:  # noqa: BLE001
                attempt = 0
        if attempt < ((d.get("retry") or {}).get("times") or 0):
            return
        notify_failure(self.deps.notifications(), d, str(err))

    async def _run(self, context: Any, cancel: asyncio.Event, event: Optional[dict[str, Any]]) -> None:
        d = self.definition
        flows = self.deps.flows()
        scope = flows.secret_scope() if flows is not None and hasattr(flows, "secret_scope") else None
        mask: Callable[[str], str] = scope["mask"] if scope else (lambda t: t)
        raw = context.logger

        class Log:
            def info(self, m: str) -> None:
                raw.info(mask(m))

            def error(self, m: str) -> None:
                raw.error(mask(m))

            def warning(self, m: str) -> None:
                raw.warning(mask(m))

        log = Log()
        # Every text of ``run`` is a template over the job's own values (contract section 7b); without the flows plugin there are no secrets
        templates: dict[str, Any] = {"params": context.params or {}, "job": {"id": self.job_id, "name": d["name"]}, "run": {"id": context.execution_id or self.job_id}}
        if event:
            templates["event"] = {"type": event["type"], "id": event.get("id"), "data": event.get("data") or {}, "timestamp": event.get("timestamp"), "source": event.get("source")}
        if scope and d["run"].get("type") in ("command", "http"):
            templates["secrets"] = scope["secrets"]

        def render(value: Any, schema: Optional[dict] = None) -> Any:
            try:
                return render_config(value, schema, templates)
            except Exception as err:  # noqa: BLE001
                raise RuntimeError(f"run: {err}") from None

        with_settings = d["run"].get("with")
        rest = {k: v for k, v in d["run"].items() if k != "with"}
        run = dict(render(rest, {"properties": {"commands": {"items": {"format": "command"}}}}))
        if with_settings:
            kind = flows.step_kind(d["run"]["type"]) if flows is not None else None
            run["with"] = render(with_settings, kind["configSchema"] if kind else None)
        try:
            await self._run_kind(run, context, cancel, log, mask, flows)
        except Exception as err:
            # The failure is stored and shown: what a secret rendered into never leaves
            if mask(str(err)) != str(err):
                err.args = (mask(str(err)),)
            raise

    @staticmethod
    async def _cancel_flow_run(flows: Any, fc: Any, run_id: str) -> None:
        try:
            await flows.cancel(fc, run_id)
        except Exception:  # noqa: BLE001 - it may have ended meanwhile
            pass

    async def _run_kind(self, run: dict[str, Any], context: Any, cancel: asyncio.Event, log: Any, mask: Callable[[str], str], flows: Any) -> None:
        d = self.definition
        caller = job_caller(d["name"], d.get("permissions") or [])
        kind = run["type"]
        if kind == "command":
            executor = self.deps.executor()
            if executor is None:
                raise RuntimeError("the command executor is not available on this server")
            failures: list[str] = []
            for command in run.get("commands") or []:
                if cancel.is_set():
                    return
                log.info(f"$ {command}")
                result = await run_command_action(CommandActionDeps(executor=executor), CommandActionInput(commands=[command]), caller, cancel)
                if result.text:
                    log.info(result.text)
                if result.exit_code != 0:
                    log.error(f"exit code {result.exit_code}")
                    failures.append(f"{command} (exit code {result.exit_code})")
                    if not run.get("continueOnError"):
                        break
            if failures:
                raise RuntimeError(f"command failed: {'; '.join(failures)}")
            return
        if kind == "http":
            method = (run.get("method") or "GET").upper()
            log.info(f"{method} {run['url']}")
            try:
                answer = await run_http_action(HttpActionDeps(fetch=self.deps.fetch), HttpActionInput(
                    url=run["url"], method=method, headers=run.get("headers"), body=run.get("body"), expect_status=run.get("expectStatus"),
                    allowed_hosts=self.deps.http_allowed_hosts()), cancel)
                log.info(f"HTTP {answer.status}")
            except CliActionError as err:
                if err.code == "http_status":
                    log.error(err.message)
                raise
            return
        if flows is None:
            raise RuntimeError(f"the flows plugin is not installed, so this {'flow' if kind == 'flow' else kind} job cannot run")
        if kind == "flow":
            # The job may follow the run it started: reading it is part of that
            perms = [*(caller.permissions or []), "flows:read"]
            fc = FlowsCallerLike(can=lambda p: p == "flows:read" or has_cli_permission(caller.permissions, p), user_id=caller.user_id, user_name=caller.user_name, permissions=perms)
            body: dict[str, Any] = {} if run.get("input") is None else {"input": run["input"]}
            started = await flows.start_run(run["flow"], body, fc, {"kind": "manual", "checkedAtSave": True, **({"templatedName": True} if isinstance(d["run"].get("flow"), str) and "{{" in d["run"]["flow"] else {})})
            log.info(f"Started flow run {started['runId']}")
            context.properties["flowRunId"] = started["runId"]
            if run.get("wait") is False:
                return
            try:
                finished = await flows.wait_for_run(fc, started["runId"], timeout_ms=86_400_000, abort=cancel, poll_ms=100)
            except asyncio.CancelledError:
                await self._cancel_flow_run(flows, fc, started["runId"])
                raise
            if cancel.is_set():
                await self._cancel_flow_run(flows, fc, started["runId"])
                log.warning(f"Cancelled flow run {started['runId']}")
                return
            log.info(f"Flow run {started['runId']}: {finished['status']}")
            if finished["status"] != "completed":
                error = finished.get("error")
                raise RuntimeError(f"the flow run {started['runId']} {finished['status']}{': ' + error['message'] if error else ''}")
            return
        try:
            log.info(f"{kind} {_brief(run.get('with') or {})}")
            result = await flows.run_step(kind, run.get("with") or {}, {"userId": caller.user_id, "userName": caller.user_name, "permissions": caller.permissions}, signal=cancel,
                                          label=f"job:{d['name']}", run_id=context.execution_id)
            output = result.get("output")
            log.info(f"{kind}: ok{'' if output is None else ' ' + _brief(output)}")
        except FlowStepError as err:
            raise RuntimeError(f"{kind} failed ({err.code}): {err.message}") from None
