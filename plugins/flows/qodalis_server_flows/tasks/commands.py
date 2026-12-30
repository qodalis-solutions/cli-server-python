"""``flows tasks [--all]``, ``show <id>``, ``claim <id>``, ``release <id>``, ``complete <id> --outcome <name>``."""

from __future__ import annotations

import json
from typing import Any, Optional

from qodalis_server_abstractions import CliCommandParameterDescriptor as Param, CliCommandProcessor, CliOutput, QdPaging, CliProcessCommand, col, get_positionals

from ..commands import JSON_FLAG, _fail, _json, arg, flag, terminal_caller
from ..errors import FlowsError
from .service import TASKS_PERMISSION, FlowTasksService

__all__ = ["FlowsTasksProcessor"]


class _Processor(CliCommandProcessor):
    value_required = False

    def __init__(self, tasks: FlowTasksService) -> None:
        self.tasks = tasks

    async def handle_output(self, command: CliProcessCommand, out: CliOutput) -> int:
        try:
            return await self.run(command, out) or 0
        except Exception as exc:  # noqa: BLE001 - shown to the user
            return _fail(out, exc.message if isinstance(exc, FlowsError) else exc)

    async def run(self, command: CliProcessCommand, out: CliOutput) -> Optional[int]:  # pragma: no cover - abstract
        raise NotImplementedError

    @staticmethod
    def id_of(command: CliProcessCommand, usage: str) -> str:
        positional = get_positionals(command)
        if not positional:
            raise FlowsError(400, "invalid_input", f"name the task: {usage}")
        return positional[0]


class _List(_Processor):
    command = "list"
    read_only = True
    description = "Your open tasks (those for you and those you claimed); --all lists every task (flows:admin); --status open|completed|cancelled|expired"
    required_permissions = [TASKS_PERMISSION]
    parameters = [Param("all", "Every task of every flow (flows:admin)", False, "boolean"), Param("status", "open, completed, cancelled or expired (a list with commas)", False, "string"),
                  JSON_FLAG, *QdPaging.parameters()]

    async def run(self, command: CliProcessCommand, out: CliOutput) -> Optional[int]:
        page = QdPaging.from_command(command, 20)
        size = min(max(page.take, 1), 100)
        query: dict[str, Any] = {"page": page.skip // size + 1, "size": size}
        if flag(command, "all"):
            query["scope"] = "all"
        if arg(command, "status"):
            query["status"] = arg(command, "status")
        result = await self.tasks.list(terminal_caller(), query)
        if flag(command, "json"):
            _json(out, result)
            return 0
        if not result["items"]:
            out.info("No tasks.")
            return 0
        out.table([[t["id"], t["title"], t["flowName"], t["status"], (t["claimedBy"] or {}).get("name", ""), t["dueAt"] or ""] for t in result["items"]],
                  [col.code("Id"), col.text("Title"), col.text("Flow"), col.text("Status"), col.text("Claimed by"), col.datetime("Due")], row_command=[f"flows tasks show {t['id']}" for t in result["items"]])
        return 0


class _Show(_Processor):
    command = "show"
    read_only = True
    description = "Shows a task: its description, form and outcomes"
    required_permissions = [TASKS_PERMISSION]
    parameters = [JSON_FLAG]

    async def run(self, command: CliProcessCommand, out: CliOutput) -> Optional[int]:
        task = await self.tasks.get(terminal_caller(), self.id_of(command, "flows tasks show <id>"))
        if flag(command, "json"):
            _json(out, task)
            return 0
        rows = [{"key": "Id", "value": task["id"]}, {"key": "Title", "value": task["title"]}, {"key": "Flow", "value": f"{task['flowName']} (run {task['runId']})"},
                {"key": "Status", "value": task["status"]}, {"key": "Actors", "value": json.dumps(task["actors"], ensure_ascii=False, separators=(",", ":"))},
                {"key": "Outcomes", "value": ", ".join(o["name"] for o in task["outcomes"])}]
        if task["claimedBy"]:
            rows.append({"key": "Claimed by", "value": task["claimedBy"]["name"]})
        if task["dueAt"]:
            rows.append({"key": "Due", "value": task["dueAt"]})
        out.key_value(rows)
        if task["description"]:
            out.text(task["description"])
        if task["form"]:
            out.text("Form: " + ", ".join(f"{f['name']} ({f['type']}{', required' if f.get('required') else ''})" for f in task["form"]))
        return 0


class _Claim(_Processor):
    verb = "claim"
    required_permissions = [TASKS_PERMISSION]
    parameters = [JSON_FLAG]

    async def run(self, command: CliProcessCommand, out: CliOutput) -> Optional[int]:
        task_id = self.id_of(command, f"flows tasks {self.verb} <id>")
        task = await (self.tasks.claim if self.verb == "claim" else self.tasks.release)(terminal_caller(), task_id)
        if flag(command, "json"):
            _json(out, task)
        else:
            out.success(f"{task['title']}: {'claimed' if self.verb == 'claim' else 'released'}.")
        return 0


class _ClaimTask(_Claim):
    verb = "claim"
    command = "claim"
    description = "Takes a task: nobody else can complete it until you release it"


class _ReleaseTask(_Claim):
    verb = "release"
    command = "release"
    description = "Gives your claim on a task up"


class _Complete(_Processor):
    command = "complete"
    description = "Completes a task with an outcome: --outcome <name> [--values <json>] [--comment <text>]"
    required_permissions = [TASKS_PERMISSION]
    parameters = [Param("outcome", "The outcome (a button of the task)", True, "string"), Param("values", "The form values as JSON", False, "string"), Param("comment", "A note", False, "string"), JSON_FLAG]

    async def run(self, command: CliProcessCommand, out: CliOutput) -> Optional[int]:
        task_id = self.id_of(command, "flows tasks complete <id> --outcome <name>")
        values: Any = None
        text = arg(command, "values")
        if text is not None:
            try:
                values = json.loads(text)
            except ValueError:
                raise FlowsError(400, "invalid_input", "--values must be JSON", "values") from None
        task = await self.tasks.complete(terminal_caller(), task_id, {"outcome": arg(command, "outcome"), "values": values, "comment": arg(command, "comment")})
        if flag(command, "json"):
            _json(out, task)
        else:
            out.success(f"{task['title']}: {task['outcome']}.")
        return 0


class FlowsTasksProcessor(CliCommandProcessor):
    command = "tasks"
    description = "Tasks for people in flows: your open tasks (default), show, claim, release, complete"
    value_required = False
    required_permissions = [TASKS_PERMISSION]
    parameters = [Param("all", "Every task (flows:admin)", False, "boolean"), JSON_FLAG]

    def __init__(self, tasks: FlowTasksService) -> None:
        self._list = _List(tasks)
        self._processors = [self._list, _Show(tasks), _ClaimTask(tasks), _ReleaseTask(tasks), _Complete(tasks)]

    @property
    def processors(self) -> list:
        return self._processors

    async def handle_output(self, command: CliProcessCommand, out: CliOutput) -> int:
        return await self._list.handle_output(command, out)
