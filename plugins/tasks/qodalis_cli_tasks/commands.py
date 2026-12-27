"""``todo``: the verbs of the tasks plugin on the server (``ls``, ``add``, ``edit``, ``done``, ``toggle``, ``rm``, ``show``, ``move``, ``assign``,
``comment``, ``board``, ``projects``), through the same service the routes use.  Every one takes ``--json``.  An option a command does not know
is an error (``--asignee``), never ignored."""

from __future__ import annotations

import json
from typing import Any, Mapping, Optional

from qodalis_cli_server_abstractions import (
    CliCommandExample,
    CliCommandParameterDescriptor as Param,
    CliCommandProcessor,
    CliOutput,
    CliProcessCommand,
    col,
    get_positionals,
)

from .actions import TasksActions, normalize_ref
from .errors import TasksError
from .line import parse_line, signed, split_list, words_after

__all__ = ["CliTasksCommandProcessor", "terminal_caller"]

try:  # the server's paging error, when the server package is there
    from qodalis_cli_server_abstractions.paging import PagingError
except ImportError:  # pragma: no cover
    PagingError = None  # type: ignore[assignment,misc]


def terminal_caller() -> Any:
    """The caller of the terminal command being run: the signed-in user, or (a server without sign-in) the system."""
    from .controller import caller_from_auth

    ctx = None
    try:
        from qodalis_cli.services.cli_command_executor_service import command_auth

        ctx = command_auth.get()
    except ImportError:  # pragma: no cover - without the server package
        pass
    if ctx is None:
        try:
            from qodalis_cli import get_cli_caller

            ctx = get_cli_caller()
        except ImportError:  # pragma: no cover
            ctx = None
    return caller_from_auth(ctx)


def _error_text(err: BaseException) -> str:
    if isinstance(err, TasksError):
        return f"{err.message}{f' ({err.field})' if err.field else ''}"
    if PagingError is not None and isinstance(err, PagingError):
        return f"{err} ({getattr(err, 'field', '')})"
    return str(err)


def _fail(out: CliOutput, err: BaseException) -> int:
    out.error(f"Error: {_error_text(err)}")
    return 1


PRIORITY_TONES = {"urgent": "error", "high": "warning", "medium": "info", "low": "muted", "none": "muted"}


def _json(out: CliOutput, value: Any) -> None:
    out.text(json.dumps(value, indent=2, ensure_ascii=False))


JSON_FLAG = Param("json", "Print the result as JSON", False, "boolean")
YES_FLAG = Param("yes", "Confirm the action", False, "boolean")


def _param(name: str, description: str, aliases: Optional[list[str]] = None, type: str = "string") -> Param:  # noqa: A002
    return Param(name, description, False, type, aliases)


def _flag_param(name: str, description: str, aliases: Optional[list[str]] = None) -> Param:
    return _param(name, description, aliases, "boolean")


def _page_params() -> list[Param]:
    return [_param("page", "Page, from 1", None, "number"), _param("size", "Rows per page (1-100)", None, "number")]


#: The short forms the commands know: ``-p KEY``, ``-a @user``, ``-l label``, ``-d date``.
def _is_clear_word(text: str) -> bool:
    """The command line's words for no date: the API takes ``None`` for it."""
    return text.strip().lower() in ("none", "clear", "-")


SHORT = {"p": "project", "a": "assignee", "l": "label", "d": "due"}

LIST_SPEC = {"values": ["project", "status", "assignee", "label", "priority", "q", "sort", "page", "size"], "lists": [],
             "bools": ["all", "pending", "completed", "overdue", "json"], "short": SHORT}
ADD_SPEC = {"values": ["project", "due", "start", "priority", "status", "description", "parent"], "lists": ["assignee", "label"], "bools": ["json"], "short": SHORT}
EDIT_SPEC = {"values": ["due", "start", "priority", "status", "description"], "lists": ["assignee", "label"], "bools": ["json"], "short": SHORT}
REF_SPEC = {"values": [], "lists": [], "bools": ["json", "yes"], "short": {}}
ASSIGN_SPEC = {"values": [], "lists": [], "bools": ["json", "only"], "short": {}}
BOARD_SPEC = {"values": ["project"], "lists": [], "bools": ["json"], "short": SHORT}
PROJECTS_SPEC = {"values": ["page", "size"], "lists": [], "bools": ["json", "archived"], "short": {}}


def _truthy(v: Any) -> bool:
    return v is True or v == "true"


def _read(command: CliProcessCommand, names: list[str], spec: Mapping[str, Any]) -> dict[str, Any]:
    """What the line says: parsed from the raw line (repeated and signed values survive), and for a caller that sent only structured ``args``
    and ``positionals`` (a script, another plugin), read from those."""
    words = words_after(command.raw_command, names)
    args = command.args or {}
    if words or (not args and not command.positionals):
        return parse_line(words, spec)
    parsed: dict[str, Any] = {"positionals": get_positionals(command), "values": {}, "lists": {}, "bools": set(), "unknown": []}
    for key, raw in args.items():
        name = (spec.get("short") or {}).get(key, key)
        if name in spec["bools"]:
            if _truthy(raw):
                parsed["bools"].add(name)
        elif name in spec["lists"]:
            parsed["lists"][name] = [str(x) for x in (raw if isinstance(raw, list) else [raw])]
        elif name in spec["values"]:
            if raw is not True and raw is not False and raw is not None:
                parsed["values"][name] = str(raw)
        else:
            parsed["unknown"].append(f"--{key}")
    return parsed


class _TodoProcessor(CliCommandProcessor):
    value_required = False
    spec: Mapping[str, Any] = {}

    def __init__(self, actions: TasksActions) -> None:
        self.actions = actions

    @property
    def service(self) -> Any:
        return self.actions.service

    @property
    def _names(self) -> list[str]:
        """The sub-command and its names, to find the words after it in the raw line."""
        return [self.command, *(self.aliases or [])]

    def _parsed(self, command: CliProcessCommand) -> dict[str, Any]:
        line = _read(command, self._names, self.spec)
        # An option the command does not know is a mistake (``--asignee``), never ignored: it would list or change something else than was asked
        if line["unknown"]:
            raise TasksError.invalid_request(f"unknown option {', '.join(dict.fromkeys(line['unknown']))}")
        return line

    async def handle_output(self, command: CliProcessCommand, out: CliOutput) -> int:
        """Runs the work; an error is written and ends the command with 1."""
        try:
            return await self.run(self._parsed(command), out, terminal_caller())
        except Exception as err:  # noqa: BLE001 - shown to the user
            return _fail(out, err)

    async def run(self, line: dict[str, Any], out: CliOutput, caller: Any) -> int:  # pragma: no cover - abstract
        raise NotImplementedError

    @staticmethod
    def ref(line: dict[str, Any], usage: str) -> str:
        if not line["positionals"]:
            raise TasksError.invalid_request(f"name the task: {usage}")
        return line["positionals"][0]


def _people(items: list[Mapping[str, Any]]) -> str:
    return ", ".join(p["name"] for p in items)


def _sorted_people(items: list[Mapping[str, Any]]) -> str:
    return ", ".join(sorted(p["name"] for p in items))


def _task_row(t: Mapping[str, Any]) -> list[Any]:
    return [t["ref"], t["title"], t["status"]["name"], t["priority"], _people(t["assignees"]), [lb["name"] for lb in t["labels"]], t.get("dueAt")]


def _task_columns() -> list[dict[str, Any]]:
    return [col.code("Ref"), col.text("Title"), col.text("Status"), col.status("Priority", PRIORITY_TONES), col.text("Assignees"), col.tags("Labels"), col.datetime("Due")]


class _Ls(_TodoProcessor):
    command = "ls"
    aliases = ["list"]
    description = "My open tasks (--all: every task of the projects you see); filters: --project KEY, --status, --label, --assignee @user, --pending, --completed, --overdue"
    spec = LIST_SPEC
    parameters = [
        _param("project", "Only this project (its key)", ["p"]),
        _param("status", "Only this status (a name)"),
        _param("label", "Only tasks with this label", ["l"]),
        _param("assignee", "Assigned to @user (or me); default: me", ["a"]),
        _param("priority", "none, low, medium, high or urgent"),
        _param("q", "Text in the title or description, or a ref"),
        _param("sort", "created, updated, due, priority, title or number, with a leading - for descending (default: due)"),
        _flag_param("all", "Every task of the projects you see, not only yours and the open ones"),
        _flag_param("pending", "Only tasks that are not done"),
        _flag_param("completed", "Only done tasks"),
        _flag_param("overdue", "Only open tasks past their due date"),
        *_page_params(),
        JSON_FLAG,
    ]
    examples = [CliCommandExample("todo ls --project RB --overdue"), CliCommandExample("todo ls --all --completed")]

    async def run(self, line: dict[str, Any], out: CliOutput, caller: Any) -> int:
        v = line["values"]
        bools = line["bools"]
        options = {
            "project": v.get("project"), "status": v.get("status"), "label": v.get("label"), "assignee": v.get("assignee"), "priority": v.get("priority"),
            "q": v.get("q") or " ".join(line["positionals"]) or None, "sort": v.get("sort"), "page": v.get("page"), "size": v.get("size"),
            "all": "all" in bools, "pending": "pending" in bools, "completed": "completed" in bools, "overdue": "overdue" in bools,
        }
        result = await self.actions.list(caller, options)
        if "json" in bools:
            _json(out, result)
            return 0
        if not result["items"]:
            out.info("No tasks.")
            return 0
        size = min(_num(v.get("size")), 100) if _num(v.get("size")) > 0 else 20
        page = _num(v.get("page")) if _num(v.get("page")) > 0 else 1
        out.table([_task_row(t) for t in result["items"]], _task_columns(), page={"skip": (page - 1) * size, "take": size}, total=result["total"],
                  row_command=[f"todo show {t['ref']}" for t in result["items"]])
        return 0


def _num(value: Any) -> int:
    try:
        n = float(value)
    except (TypeError, ValueError):
        return 0
    return int(n) if n == n else 0


class _Add(_TodoProcessor):
    command = "add"
    description = 'Adds a task: todo add "title" [-p KEY] [-a @user] [-l label] [--due tomorrow] [--priority high]'
    spec = ADD_SPEC
    parameters = [
        _param("project", "The project key (default: your only project)", ["p"]),
        _param("assignee", "Assign to @user (repeat or separate with commas)", ["a"]),
        _param("label", "A label of the project (repeat or separate with commas)", ["l"]),
        _param("due", "ISO date or time, today, tomorrow, a weekday (fri) or +3d", ["d"]),
        _param("start", "Start date or time (as --due)"),
        _param("priority", "none, low, medium, high or urgent"),
        _param("status", "A status of the project (default: the first todo status)"),
        _param("description", "The description (markdown)"),
        _param("parent", "The parent task (a subtask is one level deep)"),
        JSON_FLAG,
    ]
    examples = [CliCommandExample('todo add "Fix the login" -p RB -a @ann -l bug --due fri --priority high')]

    async def run(self, line: dict[str, Any], out: CliOutput, caller: Any) -> int:
        title = " ".join(line["positionals"]).strip()
        if not title:
            raise TasksError.invalid_request('give a title: todo add "title"')
        v = line["values"]
        task = await self.actions.create(caller, {
            "project": v.get("project"), "title": title, "description": v.get("description"), "status": v.get("status"), "priority": v.get("priority"),
            "assignees": split_list(line["lists"].get("assignee")), "labels": split_list(line["lists"].get("label")),
            "due": None if v.get("due") is not None and _is_clear_word(v["due"]) else v.get("due"),
            "start": None if v.get("start") is not None and _is_clear_word(v["start"]) else v.get("start"), "parent": v.get("parent"),
        })
        if "json" in line["bools"]:
            _json(out, task)
        else:
            due = f" (due {task['dueAt'][:10]})" if task.get("dueAt") else ""
            out.success(f"Created {task['ref']}: {task['title']}{due}")
        return 0


class _Edit(_TodoProcessor):
    command = "edit"
    description = 'Changes a task: todo edit <ref> ["new title"] [--due fri|none] [--priority high] [-l +label -label] [-a +@user -@user]'
    spec = EDIT_SPEC
    parameters = [
        _param("due", "ISO date or time, today, tomorrow, a weekday, +3d, or none to clear", ["d"]),
        _param("start", "Start date or time (as --due), or none to clear"),
        _param("priority", "none, low, medium, high or urgent"),
        _param("label", "Labels to add (+name or name) or remove (-name)", ["l"]),
        _param("assignee", "People to add (+@user or @user) or remove (-@user)", ["a"]),
        _param("status", "Move to a status of the project"),
        _param("description", "Replace the description"),
        JSON_FLAG,
    ]
    examples = [CliCommandExample('todo edit RB-12 "Better title" --due +3d -l +ui -bug -a +@ann')]

    async def run(self, line: dict[str, Any], out: CliOutput, caller: Any) -> int:
        ref = self.ref(line, 'todo edit <ref> ["new title"]')
        title = " ".join(line["positionals"][1:]).strip()
        labels = signed(line["lists"].get("label"))
        assignees = signed(line["lists"].get("assignee"), True)
        v = line["values"]
        edits: dict[str, Any] = {
            "title": title or None, "description": v.get("description"), "priority": v.get("priority"), "status": v.get("status"),
            "addLabels": labels["add"], "removeLabels": labels["remove"], "addAssignees": assignees["add"], "removeAssignees": assignees["remove"],
        }
        if v.get("due") is not None:
            edits["due"] = None if _is_clear_word(v["due"]) else v["due"]
        if v.get("start") is not None:
            edits["start"] = None if _is_clear_word(v["start"]) else v["start"]
        task = await self.actions.edit(caller, ref, edits)
        if "json" in line["bools"]:
            _json(out, task)
        else:
            out.success(f"Updated {task['ref']}: {task['title']}")
        return 0


class _Done(_TodoProcessor):
    command = "done"
    description = "Marks a task done: moves it to the project's first done status"
    spec = REF_SPEC
    parameters = [JSON_FLAG]

    async def run(self, line: dict[str, Any], out: CliOutput, caller: Any) -> int:
        task = await self.actions.done(caller, self.ref(line, "todo done <ref>"))
        if "json" in line["bools"]:
            _json(out, task)
        else:
            out.success(f"{task['ref']} is done ({task['status']['name']})")
        return 0


class _Toggle(_TodoProcessor):
    command = "toggle"
    description = "Done to the project's first todo status, anything else to done"
    spec = REF_SPEC
    parameters = [JSON_FLAG]

    async def run(self, line: dict[str, Any], out: CliOutput, caller: Any) -> int:
        task = await self.actions.toggle(caller, self.ref(line, "todo toggle <ref>"))
        if "json" in line["bools"]:
            _json(out, task)
        else:
            out.success(f"{task['ref']} is now {task['status']['name']}")
        return 0


class _Rm(_TodoProcessor):
    command = "rm"
    aliases = ["delete", "remove"]
    description = "Deletes a task (kept 30 days, then removed); needs --yes and the project role admin"
    spec = REF_SPEC
    parameters = [YES_FLAG, JSON_FLAG]

    async def run(self, line: dict[str, Any], out: CliOutput, caller: Any) -> int:
        ref = self.ref(line, "todo rm <ref> --yes")
        if "yes" not in line["bools"]:
            raise TasksError.invalid_request(f"this deletes {ref}: add --yes to confirm")
        await self.actions.remove(caller, ref)
        if "json" in line["bools"]:
            _json(out, {"deleted": normalize_ref(ref)})
        else:
            out.success(f"{ref} is deleted.")
        return 0


class _Show(_TodoProcessor):
    command = "show"
    aliases = ["get"]
    description = "One task: its fields, description and comments"
    spec = REF_SPEC
    parameters = [JSON_FLAG]

    async def run(self, line: dict[str, Any], out: CliOutput, caller: Any) -> int:
        ref = self.ref(line, "todo show <ref>")
        task = await self.actions.get(caller, ref)
        comments = await self.service.list_comments(caller, task["ref"], {"size": 20})
        if "json" in line["bools"]:
            _json(out, {**task, "comments": comments})
            return 0
        out.heading(f"{task['ref']}  {task['title']}", icon="file")
        reporter = task.get("reporter")
        due = task.get("dueAt")
        out.key_value([
            {"key": "Project", "value": task["projectKey"]},
            {"key": "Status", "value": task["status"]["name"]},
            {"key": "Priority", "value": task["priority"]},
            {"key": "Assignees", "value": _people(task["assignees"])},
            {"key": "Reporter", "value": reporter["name"] if reporter else ""},
            {"key": "Labels", "value": ", ".join(lb["name"] for lb in task["labels"])},
            {"key": "Due", "value": {"value": due, "type": "datetime"} if due else ""},
            {"key": "Parent", "value": task.get("parentRef") or ""},
            {"key": "Subtasks", "value": str(task["subtaskCount"])},
            {"key": "Watching", "value": "yes" if task.get("watching") else "no"},
            {"key": "Created", "value": {"value": task["createdAt"], "type": "datetime"}},
            {"key": "Updated", "value": {"value": task["updatedAt"], "type": "datetime"}},
        ])
        if task.get("description"):
            out.text(task["description"])
        if comments["items"]:
            out.table([[c["author"]["name"], c["createdAt"], c["body"] if c.get("body") is not None else "(deleted)"] for c in comments["items"]],
                      [col.text("Author"), col.datetime("When"), col.text("Comment")])
        return 0


class _Move(_TodoProcessor):
    command = "move"
    description = "Moves a task to a status of its project: todo move <ref> <status>"
    spec = REF_SPEC
    parameters = [JSON_FLAG]

    async def run(self, line: dict[str, Any], out: CliOutput, caller: Any) -> int:
        ref = self.ref(line, "todo move <ref> <status>")
        status = " ".join(line["positionals"][1:]).strip()
        if not status:
            raise TasksError.invalid_request("name the status: todo move <ref> <status>")
        task = await self.actions.move(caller, ref, status)
        if "json" in line["bools"]:
            _json(out, task)
        else:
            out.success(f"{task['ref']} moved to {task['status']['name']}")
        return 0


class _Assign(_TodoProcessor):
    command = "assign"
    description = "Adds people to a task: todo assign <ref> @user [@user ...] (--only: they become the only assignees)"
    spec = ASSIGN_SPEC
    parameters = [_flag_param("only", "Replace the assignees with these people"), JSON_FLAG]

    async def run(self, line: dict[str, Any], out: CliOutput, caller: Any) -> int:
        ref = self.ref(line, "todo assign <ref> @user")
        task = await self.actions.assign(caller, ref, [x for p in line["positionals"][1:] for x in p.split(",")], "only" in line["bools"])
        if "json" in line["bools"]:
            _json(out, task)
        else:
            out.success(f"{task['ref']} is assigned to {_sorted_people(task['assignees']) or 'nobody'}")
        return 0


class _Comment(_TodoProcessor):
    command = "comment"
    description = 'Adds a comment (a @name in it mentions that person): todo comment <ref> "text"'
    spec = REF_SPEC
    parameters = [JSON_FLAG]

    async def run(self, line: dict[str, Any], out: CliOutput, caller: Any) -> int:
        ref = self.ref(line, 'todo comment <ref> "text"')
        text = " ".join(line["positionals"][1:]).strip()
        if not text:
            raise TasksError.invalid_request('give the comment: todo comment <ref> "text"')
        comment = await self.actions.comment(caller, ref, text)
        if "json" in line["bools"]:
            _json(out, comment)
        else:
            out.success(f"Commented on {ref}")
        return 0


class _Board(_TodoProcessor):
    command = "board"
    description = "The board of a project, a table per status (the first 50 tasks of each): todo board [KEY]"
    spec = BOARD_SPEC
    parameters = [_param("project", "The project key (default: your only project)", ["p"]), JSON_FLAG]

    async def run(self, line: dict[str, Any], out: CliOutput, caller: Any) -> int:
        key = line["positionals"][0] if line["positionals"] else line["values"].get("project")
        board = await self.actions.board(caller, key)
        if "json" in line["bools"]:
            _json(out, board)
            return 0
        out.heading(f"{board['project']['key']}  {board['project']['name']}", icon="file")
        for status in board["statuses"]:
            out.heading(f"{status['name']} ({status['total']})", level=2)
            if not status["items"]:
                out.info("Nothing here.")
                continue
            out.table([[t["ref"], t["title"], t["priority"], _people(t["assignees"]), t.get("dueAt")] for t in status["items"]],
                      [col.code("Ref"), col.text("Title"), col.status("Priority", PRIORITY_TONES), col.text("Assignees"), col.datetime("Due")],
                      total=status["total"], row_command=[f"todo show {t['ref']}" for t in status["items"]])
        return 0


class _Projects(_TodoProcessor):
    command = "projects"
    description = "The projects you see: key, name, your role, open and all tasks"
    spec = PROJECTS_SPEC
    parameters = [_flag_param("archived", "Include archived projects"), *_page_params(), JSON_FLAG]

    async def run(self, line: dict[str, Any], out: CliOutput, caller: Any) -> int:
        v = line["values"]
        result = await self.actions.projects(caller, {"archived": "archived" in line["bools"], "page": v.get("page"), "size": v.get("size")})
        if "json" in line["bools"]:
            _json(out, result)
            return 0
        if not result["items"]:
            out.info("No projects.")
            return 0
        out.table([[p["key"], p["name"], p["role"], p.get("openCount") or 0, p.get("taskCount") or 0, "private" if p.get("private") else "public", "archived" if p.get("archived") else "active"]
                   for p in result["items"]],
                  [col.code("Key"), col.text("Name"), col.text("Role"), col.number("Open"), col.number("Tasks"), col.text("Visibility"),
                   col.status("State", {"active": "success", "archived": "muted"})],
                  total=result["total"], row_command=[f"todo board {p['key']}" for p in result["items"]])
        return 0


class CliTasksCommandProcessor(CliCommandProcessor):
    """``todo``: the verbs of the tasks plugin on the server, through the same service the routes use."""

    command = "todo"
    description = "Tasks: your open tasks, and add, edit, finish, move and comment on the tasks of the projects you work in"
    module = "tasks"
    icon = "✅"
    value_required = False
    #: The MCP tools ``tasks_*`` do the same work (and there is no delete among them): the commands are not offered twice.
    expose_to_mcp = False

    def __init__(self, actions: TasksActions) -> None:
        self._list = _Ls(actions)
        self._processors = [self._list, _Add(actions), _Edit(actions), _Done(actions), _Toggle(actions), _Rm(actions), _Show(actions), _Move(actions),
                            _Assign(actions), _Comment(actions), _Board(actions), _Projects(actions)]

    @property
    def processors(self) -> list:
        return self._processors

    async def handle_output(self, command: CliProcessCommand, out: CliOutput) -> int:
        return await self._list.handle_output(command, out)
