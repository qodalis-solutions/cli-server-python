"""The flow steps and the flow trigger of the tasks plugin (spec sections 9 and 19), shared with the flows plugin as the service ``flows.steps:tasks``:
``tasks.create``, ``tasks.update``, ``tasks.move``, ``tasks.comment``, ``tasks.wait`` and ``trigger.task``.  A step acts as the flow: the permissions the
flow was granted (without ``tasks:use`` it fails with ``forbidden``), in the projects the flow is a member of.  Neither plugin imports the other: the
flows plugin gives the steps their context (``FlowStepContext``), and this file reads only the contract types of the abstractions."""

from __future__ import annotations

import inspect
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Optional

from qodalis_cli_server_abstractions import (
    FlowEventTriggerSpec,
    FlowEventWaitSpec,
    FlowStepError,
    FlowStepPort,
    FlowStepType,
    FlowStepWait,
    has_cli_permission,
)
from qodalis_cli_server_abstractions.js_compat import is_number, js_number_to_string

from .actions import TasksActions
from .errors import TasksError
from .flow_rules import (
    FLOW_TRIGGER_MAX_DEPTH,
    decide_task_trigger,
    parse_wait_timeout,
    read_trigger_config,
    task_trigger_prefilter,
    task_trigger_refusal,
    trigger_config_problems,
    trigger_event_types,
    wait_config_problems,
    wait_reached,
    wait_resolution,
    wait_target,
)
from .model import CATEGORIES, PRIORITIES
from .service import TasksCaller, TasksService

__all__ = ["create_tasks_flow_steps", "flow_caller"]

GROUP = "Tasks"
PERMISSION = "tasks:use"


def _is_object(v: Any) -> bool:
    return isinstance(v, dict)


def _has_template(v: Any) -> bool:
    return isinstance(v, str) and "{{" in v


def flow_caller(flow: dict[str, Any], permissions: Any, run: Optional[dict[str, Any]] = None) -> TasksCaller:
    """The caller a step of a run is: the flow, with the permissions it was granted and where the run is in a chain of flows."""
    held = list(permissions)
    return TasksCaller(user_name=f"flow:{flow['name']}", permissions=held, can=lambda p: has_cli_permission(held, p), flow={"id": flow["id"], "name": flow["name"], **(run or {})})


def _caller_of(ctx: Any) -> TasksCaller:
    run = ctx.context.run or {}
    return flow_caller(ctx.flow, ctx.caller.permissions or [], {"runId": ctx.run_id, "hops": run.get("hops") or 0, "correlationId": run.get("correlationId"), "key": ctx.idempotency_key})


def _not_stopped(ctx: Any) -> None:
    """A step whose run was stopped (its timeout, a cancel) writes nothing."""
    if ctx.cancellation_event.is_set():
        raise FlowStepError("aborted", "the step was stopped before it wrote")


def _step_error(err: BaseException) -> None:
    """A failure of the tasks service is the failure of the step, with its code (``not_found``, ``forbidden``, ``invalid_field``, ``conflict``, ...)."""
    if isinstance(err, TasksError):
        raise FlowStepError(err.code, err.message, {"status": err.status, **({"field": err.field} if err.field else {})}) from None
    raise err


async def _guarded(work: Callable[[], Any]) -> Any:
    try:
        return await work()
    except Exception as err:  # noqa: BLE001
        _step_error(err)


async def _with_one_retry(work: Callable[[], Any]) -> Any:
    """A write on the task's current version: a version conflict is tried once more, and the second one fails the step with ``conflict``."""

    async def attempt() -> Any:
        try:
            return await work()
        except TasksError as err:
            if err.code == "conflict":
                return await work()
            raise

    return await _guarded(attempt)


def _text(v: Any) -> Optional[str]:
    """JavaScript's ``String(v)`` of a value that is not missing; ``None`` for a missing one."""
    if v is None:
        return None
    if isinstance(v, str):
        return v
    if isinstance(v, bool):
        return "true" if v else "false"
    if is_number(v):
        return js_number_to_string(v)
    return str(v)


def _list(v: Any) -> Optional[list[str]]:
    """A list as the builder writes it (a list), or as a text of names (``ann, bob``); ``None`` when it was not given."""
    if v is None or v == "":
        return None
    items = v if isinstance(v, list) else (_text(v) or "").split(",")
    return [t for t in ((_text(x) or "").strip() for x in items) if t]


def _require_text(config: dict[str, Any], field: str) -> str:
    value = (_text(config.get(field)) or "").strip()
    if not value:
        raise FlowStepError("invalid_field", f"{field} is required", {"field": field})
    return value


def _present(value: Optional[str]) -> Optional[str]:
    """``text(x)?.trim() || undefined``."""
    return ((value or "").strip()) or None


PROJECT = {"type": "string", "title": "Project", "description": "The key of the project (the flow must be a member of it)", "format": "task-project", "choices": {"provider": "tasks.projects"}}
REF = {"type": "string", "title": "Task", "description": "The task, such as RB-42 (usually a template like {{ trigger.input.task.ref }})", "format": "task-ref",
       "choices": {"provider": "tasks.tasks", "paramsFrom": {"project": "project"}, "allowCustom": True}}
DUE = {"type": "string", "title": "Due", "description": "A day (2026-12-30) or a word: today, tomorrow, a weekday, +3d, +2w", "format": "task-due"}
START = {"type": "string", "title": "Start", "description": "A day or a word, as the due day", "format": "task-due"}
PRIORITY = {"type": "string", "title": "Priority", "enum": list(PRIORITIES)}


def _people(title: str) -> dict[str, Any]:
    return {"type": "array", "title": title, "items": {"type": "string"}, "description": "Names or ids of accounts that can see the project", "format": "task-people",
            "choices": {"provider": "tasks.people", "paramsFrom": {"project": "project"}, "allowCustom": True}}


def _labels(title: str) -> dict[str, Any]:
    return {"type": "array", "title": title, "items": {"type": "string"}, "description": "Names of labels of the project", "format": "task-labels",
            "choices": {"provider": "tasks.labels", "paramsFrom": {"project": "project"}, "allowCustom": True}}


TASK_OUTPUT = {
    "type": "object",
    "properties": {
        "ref": {"type": "string"},
        "id": {"type": "string"},
        "projectKey": {"type": "string"},
        "title": {"type": "string"},
        "status": {"type": "object", "properties": {"id": {"type": "string"}, "name": {"type": "string"}, "category": {"type": "string"}}},
        "priority": {"type": "string"},
        "assignees": {"type": "array"},
        "dueAt": {"type": "string"},
        "version": {"type": "integer"},
        "source": {"type": "string"},
        "sourceRef": {"type": "string"},
    },
}


def _task_of(view: dict[str, Any]) -> dict[str, Any]:
    """The task as a step's output and a trigger's input: the view without what is the viewer's own (``watching``)."""
    return {k: v for k, v in view.items() if k != "watching"}


def _wait_ms(value: Any) -> float:
    """The wait's time as a duration text (``30s``, ``5m``, ``2d``; default 7 days, at most 30)."""
    parsed = parse_wait_timeout(value)
    if "error" in parsed:
        raise FlowStepError("config_error", parsed["error"], {"field": "timeout"})
    return parsed["ms"]


def _iso_ms(moment: datetime) -> str:
    moment = moment.astimezone(timezone.utc)
    return f"{moment.year:04d}" + moment.strftime("-%m-%dT%H:%M:%S.") + f"{moment.microsecond // 1000:03d}Z"  # %Y is not zero-padded below year 1000 on glibc


def _wait_problems_as_written(config: dict[str, Any]) -> list[dict[str, str]]:
    return wait_config_problems({k: v for k, v in config.items() if not _has_template(v)})


def _trigger_problems_as_written(config: dict[str, Any]) -> list[dict[str, str]]:
    # The trigger's settings are read as written, never rendered (there is no run yet): a template in one never fires
    return [
        *[{"field": k, "message": f"{k} cannot be a template: a trigger is read as written, before any run exists"} for k, v in config.items() if _has_template(v)],
        *trigger_config_problems({k: v for k, v in config.items() if not _has_template(v)}),
    ]


def _event_like(event: Any) -> dict[str, Any]:
    return {"type": event.type, "hops": getattr(event, "hops", 0) or 0, "data": event.data if isinstance(event.data, dict) else {}}


def create_tasks_flow_steps(service: TasksService, actions: Optional[TasksActions] = None) -> list[FlowStepType]:
    """The steps and the trigger of the tasks plugin.  ``actions`` is the plugin's own command layer (names of statuses, labels and people are matched as
    the commands do); steps call it with a caller of kind ``flow``, so every rule of the service (roles, archived projects, versions, mentions) applies."""
    actions = actions or TasksActions(service)

    async def create_execute(ctx: Any) -> Any:
        _not_stopped(ctx)
        c = ctx.config
        input_: dict[str, Any] = {
            "project": _require_text(c, "project"),
            "title": _require_text(c, "title"),
            "description": _text(c.get("description")),
            "status": _present(_text(c.get("status"))),
            "priority": _present(_text(c.get("priority"))),
            "assignees": _list(c.get("assignees")),
            "labels": _list(c.get("labels")),
            "due": _present(_text(c.get("due"))),
            "start": _present(_text(c.get("start"))),
            "parent": _present(_text(c.get("parent"))),
        }
        view = await _guarded(lambda: actions.create(_caller_of(ctx), input_))
        return FlowStepPort(port="out", output=view)

    create = FlowStepType(
        type="tasks.create", title="Create a task", group=GROUP, icon="✅",
        description="Creates a task in a project the flow is a member of. The task is marked as made by this run (source flows).",
        ports=["out"],
        config_schema={
            "type": "object",
            "properties": {
                "project": PROJECT,
                "title": {"type": "string", "title": "Title", "description": "At most 300 characters; a template is rendered"},
                "description": {"type": "string", "title": "Description", "description": "Markdown; a template is rendered"},
                "status": {"type": "string", "title": "Status", "description": "The name of a status of the project (default: the first todo status)", "format": "task-status",
                       "choices": {"provider": "tasks.statuses", "paramsFrom": {"project": "project"}, "allowCustom": True}},
                "priority": PRIORITY,
                "assignees": _people("Assignees"),
                "labels": _labels("Labels"),
                "due": DUE,
                "start": START,
                "parent": {**REF, "title": "Parent task", "description": "Makes this a subtask of the task"},
            },
            "required": ["project", "title"],
        },
        output_schema=TASK_OUTPUT, required_permissions=[PERMISSION], execute=create_execute,
    )

    async def update_execute(ctx: Any) -> Any:
        _not_stopped(ctx)
        c = ctx.config
        ref = _require_text(c, "ref")
        input_: dict[str, Any] = {}
        for key, value in (
            ("title", _present(_text(c.get("title")))),
            ("description", _text(c.get("description"))),
            ("priority", _present(_text(c.get("priority")))),
            ("assignees", _list(c.get("assignees"))),
            ("addAssignees", _list(c.get("addAssignees"))),
            ("removeAssignees", _list(c.get("removeAssignees"))),
            ("addLabels", _list(c.get("addLabels"))),
            ("removeLabels", _list(c.get("removeLabels"))),
        ):
            if value is not None:
                input_[key] = value
        # A day or a word, or None to clear it (``clearDue``); a key that is not there leaves the field as it is
        for key, cleared, field in (("due", "clearDue", "due"), ("start", "clearStart", "start")):
            if c.get(cleared) is True:
                input_[key] = None
            else:
                written = _present(_text(c.get(field)))
                if written is not None:
                    input_[key] = written
        view = await _with_one_retry(lambda: actions.edit(_caller_of(ctx), ref, input_))
        return FlowStepPort(port="out", output=view)

    def update_check(c: dict[str, Any]) -> list[dict[str, str]]:
        if _has_template(c.get("due")) or _has_template(c.get("priority")):
            return []
        if c.get("priority") is not None and c.get("priority") != "" and c.get("priority") not in PRIORITIES:
            return [{"field": "priority", "message": f"priority must be one of {', '.join(PRIORITIES)}"}]
        return []

    update = FlowStepType(
        type="tasks.update", title="Update a task", group=GROUP, icon="✏️",
        description='Changes fields of a task on its current version (to change its status use "Move a task"). Fields left empty are not changed.',
        ports=["out"],
        config_schema={
            "type": "object",
            "properties": {
                "ref": REF,
                "title": {"type": "string", "title": "Title"},
                "description": {"type": "string", "title": "Description"},
                "priority": PRIORITY,
                "due": DUE,
                "clearDue": {"type": "boolean", "title": "Clear the due day"},
                "start": START,
                "clearStart": {"type": "boolean", "title": "Clear the start"},
                "assignees": _people("Assignees (replace)"),
                "addAssignees": _people("Add assignees"),
                "removeAssignees": _people("Remove assignees"),
                "addLabels": _labels("Add labels"),
                "removeLabels": _labels("Remove labels"),
            },
            "required": ["ref"],
        },
        output_schema=TASK_OUTPUT, required_permissions=[PERMISSION], check_config=update_check, execute=update_execute,
    )

    async def move_execute(ctx: Any) -> Any:
        _not_stopped(ctx)
        ref = _require_text(ctx.config, "ref")
        status = _require_text(ctx.config, "status")
        view = await _with_one_retry(lambda: actions.move(_caller_of(ctx), ref, status))
        return FlowStepPort(port="out", output=view)

    move = FlowStepType(
        type="tasks.move", title="Move a task", group=GROUP, icon="➡️",
        description="Moves a task to a status of its project, to the end of its column (a board move: the last move wins).",
        ports=["out"],
        config_schema={
            "type": "object",
            "properties": {"ref": REF, "status": {"type": "string", "title": "Status", "description": "The name of a status of the task's project, matched ignoring case, spaces, dashes and underscores", "format": "task-status",
                       "choices": {"provider": "tasks.statuses", "paramsFrom": {"project": "project"}, "allowCustom": True}}},
            "required": ["ref", "status"],
        },
        output_schema=TASK_OUTPUT, required_permissions=[PERMISSION], execute=move_execute,
    )

    async def comment_execute(ctx: Any) -> Any:
        _not_stopped(ctx)
        ref = _require_text(ctx.config, "ref")
        body = _text(ctx.config.get("body")) or ""
        made = await _guarded(lambda: actions.comment(_caller_of(ctx), ref, body))
        return FlowStepPort(port="out", output={**made, "ref": ref})

    comment = FlowStepType(
        type="tasks.comment", title="Comment on a task", group=GROUP, icon="💬",
        description="Adds a comment, written by the flow, to a task. Mentions (@name) tell people who can see the project.",
        ports=["out"],
        config_schema={
            "type": "object",
            "properties": {"ref": REF, "body": {"type": "string", "title": "Comment", "description": "Markdown, at most 50,000 characters; a template is rendered"}},
            "required": ["ref", "body"],
        },
        output_schema={"type": "object", "properties": {"id": {"type": "string"}, "taskId": {"type": "string"}, "ref": {"type": "string"}, "body": {"type": "string"}, "author": {"type": "object"}}},
        required_permissions=[PERMISSION], execute=comment_execute,
    )

    async def read_task(caller: TasksCaller, ref: str) -> dict[str, Any]:
        """The task for a wait: read as the flow (a failure of the service is the wait's own: ``not_found`` means the flow cannot see the task)."""
        return await service.get_task(caller, ref)

    async def wait_execute(ctx: Any) -> Any:
        _not_stopped(ctx)
        caller = _caller_of(ctx)
        ref = _require_text(ctx.config, "ref")
        problems = wait_config_problems(ctx.config)
        if problems:
            raise FlowStepError("config_error", problems[0]["message"], {"field": problems[0]["field"]})
        ms = _wait_ms(ctx.config.get("timeout"))
        target = wait_target(ctx.config)
        task = await _guarded(lambda: read_task(caller, ref))
        if wait_reached(target, task["status"]):
            return FlowStepPort(port="out", output=_task_of(task))
        if ctx.events is None:
            raise FlowStepError("step_unavailable", "this host has no event waits")
        until = _iso_ms(ctx.now() + timedelta(milliseconds=ms))
        match = {"data.taskId": task["id"]}
        await ctx.events.wait([FlowEventWaitSpec("task:moved", match), FlowEventWaitSpec("task:updated", match), FlowEventWaitSpec("task:deleted", match)],
                              until=until, data={"taskId": task["id"], "ref": task["ref"], "target": target})
        # An event published between the read and the registration is not seen by the wait: look once more now that it listens
        try:
            again = await read_task(caller, task["id"])
        except TasksError as err:
            if err.status not in (404, 403):
                raise
            await ctx.events.clear()
            # Gone is ``deleted``; a task that is still there and no longer readable is the flow's access lost
            if await service.task_exists(task["id"]):
                raise FlowStepError("forbidden", f"the flow can no longer read the task {task['ref']}") from None
            return FlowStepPort(port="deleted", output={"ref": task["ref"], "id": task["id"], "deleted": True})
        if wait_reached(target, again["status"]):
            await ctx.events.clear()
            return FlowStepPort(port="out", output=_task_of(again))
        return FlowStepWait(until=until, signal=True, note={"event": "task:moved", "match": {"ref": task["ref"]}, "until": {"status": target["status"]} if target.get("status") else {"category": target.get("category")}})

    async def resolve_wait(event: Any, parked: Any) -> Optional[dict[str, Any]]:
        data = parked.data if _is_object(parked.data) else {}
        if not data.get("taskId") or not data.get("target"):
            return None
        target = data["target"]
        caller = flow_caller(parked.flow, parked.permissions)
        # The task as it is now, read as the flow: the event says something changed, not what.  A task the flow cannot read any more is ``forbidden``
        # when it still exists, ``deleted`` when it is gone
        current: Any = None
        if event.type != "task:deleted":
            try:
                current = await read_task(caller, data["taskId"])
            except TasksError as err:
                if err.status not in (404, 403):
                    raise
                current = "forbidden" if await service.task_exists(data["taskId"]) else None
        # Where a move went comes from the event (the status by its id), so a task reopened before this is judged does not miss its moment
        moved: Optional[dict[str, Any]] = None
        if event.type == "task:moved" and current is not None and current != "forbidden":
            event_data = event.data if isinstance(event.data, dict) else {}
            to_id = event_data.get("toStatusId")
            moved = {}
            if event_data.get("toCategory") is not None:
                moved["toCategory"] = event_data["toCategory"]
            if to_id == current["status"]["id"]:
                moved["toStatusName"] = current["status"]["name"]
            elif target.get("status") is not None and to_id:
                statuses = (await service.list_statuses(caller, current["projectKey"]))["items"]
                moved["toStatusName"] = next((st["name"] for st in statuses if st["id"] == to_id), None)
        decided = wait_resolution(target, event.type, current, moved)
        if not decided["resolved"]:
            return None
        if "error" in decided:
            return {"port": "out", "error": {"code": "forbidden", "message": f"the flow can no longer read the task {data.get('ref') or data['taskId']}"}}
        output = _task_of(current) if current is not None and current != "forbidden" else {"ref": data.get("ref"), "id": data["taskId"], "deleted": True}
        return {"port": decided["port"], "output": output}

    wait = FlowStepType(
        type="tasks.wait", title="Wait for a task", group=GROUP, icon="⏳",
        description="Waits, without polling, until the task reaches a status (by name) or a category (default done), it is deleted, or the time is over. A task that is already there passes at once.",
        ports=["out", "timeout", "deleted"],
        config_schema={
            "type": "object",
            "properties": {
                "ref": REF,
                "status": {"type": "string", "title": "Until the status", "description": "A status name of the task's project; or leave it and choose a category", "format": "task-status",
                       "choices": {"provider": "tasks.statuses", "paramsFrom": {"project": "project"}, "allowCustom": True}},
                "category": {"type": "string", "title": "Or until the category", "enum": list(CATEGORIES), "default": "done"},
                "timeout": {"type": "string", "title": "Give up after", "description": "A duration such as 30m, 2d (at most 30 days, by default 7); then the step leaves by timeout", "format": "duration"},
            },
            "required": ["ref"],
        },
        output_schema=TASK_OUTPUT, required_permissions=[PERMISSION], parks_on_events=True, check_config=_wait_problems_as_written, execute=wait_execute, resolve_wait=resolve_wait,
    )

    def trigger_events(config: dict[str, Any]) -> list[str]:
        if trigger_config_problems(config):
            return []
        return trigger_event_types(read_trigger_config(config)["on"])

    def trigger_matches(event: Any, config: dict[str, Any], flow: dict[str, Any]) -> bool:
        if trigger_config_problems(config):
            return False
        return task_trigger_prefilter(read_trigger_config(config), flow["id"], _event_like(event))

    async def trigger_accept(event: Any, config: dict[str, Any], flow: dict[str, Any]) -> Optional[dict[str, Any]]:
        cfg = read_trigger_config(config)
        like = _event_like(event)
        data = like["data"]
        # The cheap rules first: an event of another project costs nothing
        if trigger_config_problems(config) or not task_trigger_prefilter(cfg, flow["id"], like):
            return None
        caller = flow_caller(flow, flow.get("permissions") or [])
        # The flow acts only where it is a member (a project it cannot see, or only sees, starts nothing); a flow without tasks:use is a member of nothing.
        # What its owner must fix is answered as a refusal, shown on the flow
        flow_permissions = flow.get("permissions") or []
        grants_use = has_cli_permission(flow_permissions, PERMISSION) or has_cli_permission(flow_permissions, "tasks:admin")
        member = False
        if grants_use:
            try:
                member = await service.flow_member_role(caller, cfg["project"]) is not None
            except TasksError as err:
                if err.status not in (401, 403, 404):
                    raise
        refused = task_trigger_refusal(grants_use, member, cfg["project"])
        if refused:
            return {"refused": refused}
        named = "toStatus" in cfg and event.type == "task:moved"
        statuses = [{"id": s["id"], "name": s["name"]} for s in (await service.list_statuses(caller, cfg["project"]))["items"]] if named else []
        if not decide_task_trigger(cfg, flow["id"], like, statuses)["start"]:
            return None
        if not data.get("ref"):
            return None
        try:
            task = await service.get_task(caller, data["ref"])
        except TasksError as err:
            # Deleted since, or no longer visible: nothing to start
            if err.status == 404:
                return None
            raise
        kind = event.type[len("task:"):]
        comment_view: Any = None
        if kind == "commented" and data.get("commentId"):
            try:
                comment_view = await service.get_comment(caller, data["ref"], data["commentId"])
            except TasksError as err:
                if err.status == 404:
                    return None
                raise
        actor = data.get("actor") or {}
        who: dict[str, Any] = {"id": actor.get("id"), "name": actor.get("name"), "kind": "flow" if actor.get("flowId") else "user"}
        if actor.get("flowId"):
            who["flowId"] = actor["flowId"]
            if actor.get("runId"):
                who["runId"] = actor["runId"]
        return {"input": {"event": kind, "task": _task_of(task), **({"comment": comment_view} if comment_view else {}), "actor": who}}

    trigger = FlowStepType(
        type="trigger.task", title="Task", group="trigger", icon="✅",
        description="Starts when a task of a project is created, moved or commented. The flow must be a member of the project; a change made by a step of this flow never starts it again, and a chain of flows started by task events stops at depth 5. The run's input is { event, task, comment?, actor }.",
        ports=["out"],
        config_schema={
            "type": "object",
            "properties": {
                "on": {"type": "array", "title": "On", "items": {"type": "string", "enum": ["created", "moved", "commented"]}, "description": "created, moved (a status change) and commented (a comment was added)"},
                "project": {"type": "string", "title": "Project", "description": "The key of the project; the flow must be a member of it", "format": "task-project", "choices": {"provider": "tasks.projects"}},
                "toStatus": {"type": "string", "title": "Moved to the status", "description": "For moved: a status name (ignoring case, spaces, dashes and underscores)", "format": "task-status",
                       "choices": {"provider": "tasks.statuses", "paramsFrom": {"project": "project"}, "allowCustom": True}},
                "toCategory": {"type": "string", "title": "Or to the category", "enum": list(CATEGORIES)},
            },
            "required": ["on", "project"],
        },
        output_schema={
            "type": "object",
            "properties": {
                "event": {"type": "string", "enum": ["created", "moved", "commented"]},
                "task": TASK_OUTPUT,
                "comment": {"type": "object"},
                "actor": {"type": "object", "properties": {"id": {"type": "string"}, "name": {"type": "string"}, "kind": {"type": "string", "enum": ["user", "flow"]}, "flowId": {"type": "string"}, "runId": {"type": "string"}}},
            },
        },
        check_config=_trigger_problems_as_written,
        event_trigger=FlowEventTriggerSpec(events=trigger_events, max_hops=FLOW_TRIGGER_MAX_DEPTH, matches=trigger_matches, accept=trigger_accept),
    )

    return [create, update, move, comment, wait, trigger]
