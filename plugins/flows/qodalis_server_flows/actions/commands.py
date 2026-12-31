"""``flows actions list | show | create | update | delete | test``: the custom actions from the terminal."""

from __future__ import annotations

import json
from typing import Any, Optional

from qodalis_server_abstractions import CliCommandParameterDescriptor as Param, CliCommandProcessor, CliOutput, QdPaging, CliProcessCommand, col, get_positionals

from ..commands import JSON_FLAG, YES_FLAG, _fail, _json, arg, flag, terminal_caller
from ..errors import FlowsError
from ..service import FlowsPermissions as P
from .parse import parse_action_text
from .service import FlowActionsService

__all__ = ["FlowsActionsProcessor"]

DEFINITION = Param("definition", "The action as YAML or JSON text", True, "string")


class _Processor(CliCommandProcessor):
    value_required = False

    def __init__(self, actions: FlowActionsService) -> None:
        self.actions = actions

    async def handle_output(self, command: CliProcessCommand, out: CliOutput) -> int:
        try:
            return await self.run(command, out) or 0
        except Exception as exc:  # noqa: BLE001 - shown to the user
            return self.explain(out, exc)

    def explain(self, out: CliOutput, exc: Exception) -> int:
        if isinstance(exc, FlowsError) and exc.code == "invalid_definition":
            for i in (exc.details or {}).get("issues", []):
                out.error(f"{i['field'] or '(definition)'}: {i['message']}")
            out.error("Error: nothing was saved")
            return 1
        return _fail(out, exc.message if isinstance(exc, FlowsError) else exc)

    async def run(self, command: CliProcessCommand, out: CliOutput) -> Optional[int]:  # pragma: no cover - abstract
        raise NotImplementedError

    @staticmethod
    def name_of(command: CliProcessCommand, usage: str) -> str:
        positional = get_positionals(command)
        if not positional:
            raise FlowsError(400, "invalid_input", f"name the action: {usage}")
        return positional[0]


class _List(_Processor):
    command = "list"
    description = "Lists the custom actions: name, title, group, origin and revision"
    required_permissions = [P.read]
    parameters = [JSON_FLAG, *QdPaging.parameters()]

    async def run(self, command: CliProcessCommand, out: CliOutput) -> Optional[int]:
        result = await self.actions.list(terminal_caller(), {"size": 100})
        if flag(command, "json"):
            _json(out, result)
            return 0
        out.table([[a["name"], a["title"], a["group"], a["origin"], a["revision"]] for a in result["items"]],
                  [col.code("Name"), col.text("Title"), col.text("Group"), col.text("Origin"), col.number("Revision")], row_command=[f"flows actions show {a['name']}" for a in result["items"]])
        return 0


class _Show(_Processor):
    command = "show"
    read_only = True
    description = "Shows a custom action and its definition"
    required_permissions = [P.read]
    parameters = [JSON_FLAG]

    async def run(self, command: CliProcessCommand, out: CliOutput) -> Optional[int]:
        action = await self.actions.get(terminal_caller(), self.name_of(command, "flows actions show <name>"))
        if flag(command, "json"):
            _json(out, action)
            return 0
        out.key_value([{"key": "Name", "value": action["name"]}, {"key": "Step type", "value": action["type"]}, {"key": "Title", "value": action["title"]},
                       {"key": "Group", "value": action["group"]}, {"key": "Origin", "value": action["origin"]}, {"key": "Revision", "value": str(action["revision"])},
                       {"key": "Permissions", "value": ", ".join(action["definition"].get("permissions") or []) or "(none)"}])
        out.text(json.dumps(action["definition"], indent=2, ensure_ascii=False))
        return 0


class _Create(_Processor):
    command = "create"
    description = "A custom action is a reusable step, not a flow (to create a flow use flows_import). Creates a custom action from YAML or JSON text"
    required_permissions = [P.edit]
    parameters = [DEFINITION, JSON_FLAG]

    async def run(self, command: CliProcessCommand, out: CliOutput) -> Optional[int]:
        created = await self.actions.create(terminal_caller(), {"definition": parse_action_text(arg(command, "definition"))})
        if flag(command, "json"):
            _json(out, created)
        else:
            out.success(f"{created['name']} created (step type {created['type']}).")
        return 0


class _Update(_Processor):
    command = "update"
    description = "Replaces the definition of a custom action (the name cannot change)"
    required_permissions = [P.edit]
    parameters = [DEFINITION, JSON_FLAG]

    async def run(self, command: CliProcessCommand, out: CliOutput) -> Optional[int]:
        caller = terminal_caller()
        name = self.name_of(command, "flows actions update <name> --definition <yaml|json>")
        current = await self.actions.get(caller, name)
        updated = await self.actions.update(caller, name, {"definition": parse_action_text(arg(command, "definition")), "expectedRevision": current["revision"]})
        if flag(command, "json"):
            _json(out, updated)
        else:
            out.success(f"{updated['name']} updated (revision {updated['revision']}).")
        return 0


class _Delete(_Processor):
    command = "delete"
    destructive = True
    description = "Deletes a custom action (needs --yes; --force also when flows use it)"
    required_permissions = [P.edit]
    parameters = [YES_FLAG, Param("force", "Delete even when flows use it", False, "boolean")]

    async def run(self, command: CliProcessCommand, out: CliOutput) -> Optional[int]:
        name = self.name_of(command, "flows actions delete <name> --yes [--force]")
        if not flag(command, "yes"):
            return _fail(out, f"this deletes {name}: add --yes to confirm")
        await self.actions.remove(terminal_caller(), name, flag(command, "force"))
        out.success(f"{name} is deleted.")
        return 0


class _Test(_Processor):
    command = "test"
    description = "Runs a custom action once as you with --input <json> (nothing is stored); exit code 1 when it fails"
    required_permissions = [P.run]
    parameters = [Param("input", "The inputs as JSON: --input '{\"name\":\"Ana\"}'", False, "string"), JSON_FLAG]

    async def run(self, command: CliProcessCommand, out: CliOutput) -> Optional[int]:
        name = self.name_of(command, "flows actions test <name> --input <json>")
        text = arg(command, "input")
        values: Any = {}
        if text:
            try:
                values = json.loads(text)
            except ValueError:
                raise FlowsError(400, "invalid_input", "--input must be JSON") from None
        result = await self.actions.test(terminal_caller(), name, {"input": values})
        if flag(command, "json"):
            _json(out, result)
        elif result["status"] == "completed":
            out.success(f"{name}: completed in {result['durationMs']} ms")
            out.text(f"Output: {json.dumps(result.get('output'), ensure_ascii=False, separators=(',', ':'))}")
        else:
            out.error(f"{name}: failed in {result['durationMs']} ms")
            out.error(f"Error {result['error']['code']}: {result['error']['message']}")
        return 0 if result["status"] == "completed" else 1


class FlowsActionsProcessor(CliCommandProcessor):
    """``flows actions``: step types defined without code."""

    command = "actions"
    description = "Custom actions: step types defined without code (list, show, create, update, delete, test)"
    value_required = False
    required_permissions = [P.read]
    parameters = [JSON_FLAG]

    def __init__(self, actions: FlowActionsService) -> None:
        self._list = _List(actions)
        self._processors = [self._list, _Show(actions), _Create(actions), _Update(actions), _Delete(actions), _Test(actions)]

    @property
    def processors(self) -> list:
        return self._processors

    async def handle_output(self, command: CliProcessCommand, out: CliOutput) -> int:
        return await self._list.handle_output(command, out)
