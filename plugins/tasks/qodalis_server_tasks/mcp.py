"""MCP tools of the tasks plugin (``tasks_*``): the same service as the routes and the ``todo`` commands, with the same permissions and project
roles (the service decides, so a tool never sees a project the caller cannot).  The four reads are annotated read-only; the four writes are
not, so the server's read-only switch hides and refuses them.  Imported lazily (needs ``qodalis_server``)."""

from __future__ import annotations

import json
from typing import Any, Awaitable, Callable, Dict

from qodalis_server.mcp import McpCallContext, McpTool, McpToolResult, object_schema
from qodalis_server_abstractions.paging import PagingError

from .actions import TasksActions, normalize_key, normalize_ref, person_name
from .controller import caller_from_auth
from .errors import TasksError
from .model import LIMITS, PRIORITIES

__all__ = ["TasksMcpToolProvider"]

Handler = Callable[[Dict[str, Any], Any], Awaitable[McpToolResult]]


def _ok(value: Any, text: str | None = None) -> McpToolResult:
    return McpToolResult(text=text if text is not None else json.dumps(value, indent=2, ensure_ascii=False), structured=value if isinstance(value, dict) else {"items": value})


_PAGING = {
    "page": {"type": "integer", "description": "Page, from 1", "default": 1, "minimum": 1},
    "size": {"type": "integer", "description": "Rows per page (1-100)", "default": 20, "minimum": 1, "maximum": 100},
}


def _str(v: Any) -> str | None:
    return v if isinstance(v, str) and v != "" else None


def _list(v: Any) -> list[str] | None:
    return [x for x in v if isinstance(x, str)] if isinstance(v, list) else None


_REF = {"type": "string", "description": "The task: its ref (RB-42) or id", "maxLength": 64}
_PRIORITY = {"type": "string", "enum": list(PRIORITIES), "description": "none, low, medium, high or urgent"}


def _date_text(what: str) -> dict[str, Any]:
    return {"type": "string", "description": f"{what}: an ISO date or time (2026-12-30, 2026-12-30T08:15Z), today, tomorrow, a weekday (fri), +3d, -2d or +2w", "maxLength": 40}


def _guarded(fn: Callable[[Dict[str, Any], Any], Awaitable[McpToolResult]]) -> Callable[[Dict[str, Any], McpCallContext], Awaitable[McpToolResult]]:
    async def call(args: Dict[str, Any], context: McpCallContext) -> McpToolResult:
        try:
            return await fn(args, caller_from_auth(context.auth))
        except TasksError as err:
            body = err.to_body()
            return McpToolResult(text=json.dumps(body), structured=body, is_error=True)
        except PagingError as err:
            body = {"error": "invalid_field", "message": str(err), "field": err.field}
            return McpToolResult(text=json.dumps(body), structured=body, is_error=True)
        except Exception as err:  # noqa: BLE001 - the tool's error
            return McpToolResult.error(str(err))

    return call


def _page_of(args: Dict[str, Any]) -> dict[str, Any]:
    return {k: args[k] for k in ("page", "size") if args.get(k) is not None}


class TasksMcpToolProvider:
    """``tasks_my_work``, ``tasks_list``, ``tasks_get``, ``tasks_create``, ``tasks_update``, ``tasks_move``, ``tasks_comment``, ``tasks_projects``."""

    name = "tasks"

    def __init__(self, actions: TasksActions) -> None:
        self.actions = actions

    def get_tools(self, context: McpCallContext | None = None) -> list[McpTool]:
        a = self.actions
        s = a.service
        ro = {"readOnlyHint": True}

        async def my_work(args: Dict[str, Any], caller: Any) -> McpToolResult:
            return _ok(await s.my_work_list(caller, {"kind": _str(args.get("kind")), **_page_of(args)}))

        async def list_(args: Dict[str, Any], caller: Any) -> McpToolResult:
            q: dict[str, Any] = {}
            for key in ("project", "status", "category", "assignee", "reporter", "label", "priority", "due", "parent", "q", "sort", "page", "size"):
                if args.get(key) is not None:
                    q[key] = normalize_key(args[key]) if key == "project" else person_name(args[key]) if key in ("assignee", "reporter") else args[key]
            return _ok(await s.list_tasks(caller, q))

        async def get(args: Dict[str, Any], caller: Any) -> McpToolResult:
            task = await a.get(caller, str(args.get("ref") or ""))
            return _ok({**task, "comments": await s.list_comments(caller, task["ref"], {"size": 20})})

        async def create(args: Dict[str, Any], caller: Any) -> McpToolResult:
            return _ok(await a.create(caller, {
                "project": _str(args.get("project")), "title": str(args.get("title") or ""),
                "description": args["description"] if isinstance(args.get("description"), str) else None, "status": _str(args.get("status")),
                "priority": _str(args.get("priority")), "assignees": _list(args.get("assignees")), "labels": _list(args.get("labels")),
                "due": _str(args.get("dueAt")), "start": _str(args.get("startAt")), "parent": _str(args.get("parent"))}))

        async def update(args: Dict[str, Any], caller: Any) -> McpToolResult:
            version = args.get("expectedVersion")
            if isinstance(version, int) and not isinstance(version, bool):
                # The caller holds a version: the same optimistic write as ``PUT /tasks/{ref}``
                r = normalize_ref(str(args.get("ref")))
                body: dict[str, Any] = {"expectedVersion": version}
                for key in ("title", "description", "priority", "assignees", "addAssignees", "removeAssignees", "addLabels", "removeLabels"):
                    if args.get(key) is not None:
                        body[key] = args[key]
                if args.get("dueAt") is None and "dueAt" in args or _str(args.get("dueAt")):
                    body["dueAt"] = args["dueAt"]
                if "startAt" in args and (args["startAt"] is None or _str(args["startAt"])):
                    body["startAt"] = args["startAt"]
                if _str(args.get("status")):
                    body["statusId"] = (await a.status_of(caller, await a.project_of(caller, r), str(args["status"])))["id"]
                return _ok(await s.update_task(caller, r, body))
            edits: dict[str, Any] = {
                "title": _str(args.get("title")), "description": args["description"] if isinstance(args.get("description"), str) else None,
                "status": _str(args.get("status")), "priority": _str(args.get("priority")),
                "assignees": _list(args.get("assignees")), "addAssignees": _list(args.get("addAssignees")), "removeAssignees": _list(args.get("removeAssignees")),
                "addLabels": _list(args.get("addLabels")), "removeLabels": _list(args.get("removeLabels"))}
            if "dueAt" in args and (args["dueAt"] is None or _str(args["dueAt"])):
                edits["due"] = args["dueAt"]
            if "startAt" in args and (args["startAt"] is None or _str(args["startAt"])):
                edits["start"] = args["startAt"]
            return _ok(await a.edit(caller, str(args.get("ref") or ""), edits))

        async def move(args: Dict[str, Any], caller: Any) -> McpToolResult:
            if not args.get("before") and not args.get("after"):
                return _ok(await a.move(caller, str(args.get("ref") or ""), str(args.get("status") or "")))
            r = normalize_ref(str(args.get("ref")))
            found = await a.status_of(caller, await a.project_of(caller, r), str(args.get("status")))
            body: dict[str, Any] = {"statusId": found["id"]}
            if args.get("before"):
                body["before"] = normalize_ref(str(args["before"]))
            if args.get("after"):
                body["after"] = normalize_ref(str(args["after"]))
            return _ok(await s.move_task(caller, r, body))

        async def comment(args: Dict[str, Any], caller: Any) -> McpToolResult:
            return _ok(await a.comment(caller, str(args.get("ref") or ""), str(args.get("body") or "")))

        async def projects(args: Dict[str, Any], caller: Any) -> McpToolResult:
            query: dict[str, Any] = {}
            if args.get("archived") is True:
                query["archived"] = "all"
            if _str(args.get("q")):
                query["q"] = args["q"]
            query["size"] = 20
            query.update(_page_of(args))
            page = await s.list_projects(caller, query)
            items = []
            for p in page["items"]:
                # The workflow of each project, for the names a write takes
                statuses = (await s.list_statuses(caller, p["key"]))["items"]
                labels = (await s.list_labels(caller, p["key"]))["items"]
                items.append({**p, "statuses": [{"name": x["name"], "category": x["category"]} for x in statuses], "labels": [lb["name"] for lb in labels]})
            return _ok({"total": page["total"], "items": items})

        def tool(name: str, description: str, properties: dict[str, Any], required: list[str], fn: Handler, annotations: dict[str, Any]) -> McpTool:
            return McpTool(name, description, object_schema(properties, required), _guarded(fn), [], annotations)

        write = {"readOnlyHint": False, "destructiveHint": False}
        return [
            tool("tasks_my_work",
                 "My work: what is waiting on the caller, newest and most urgent first: tasks assigned to them, due within 3 days or overdue, unread mentions, tasks they watch, and what other plugins add (flow approvals). Counts per kind in totals",
                 {"kind": {"type": "string", "description": "assigned, due, mentioned, watching, or a kind another plugin adds"}, **_PAGING}, [], my_work, ro),
            tool("tasks_list",
                 'Lists tasks across the projects the caller sees, filtered. Each task has ref, title, status (name and category), priority, assignees, labels, dueAt, version. assignee "me" is the caller',
                 {"project": {"type": "string", "description": "A project key (RB)", "maxLength": 10},
                  "status": {"type": "string", "description": "A status name or id"},
                  "category": {"type": "string", "enum": ["todo", "active", "done", "open"], "description": "open: every status that is not done"},
                  "assignee": {"type": "string", "description": "me, a user name or id"},
                  "reporter": {"type": "string", "description": "me, a user name or id"},
                  "label": {"type": "string", "description": "A label name or id"},
                  "priority": _PRIORITY,
                  "due": {"type": "string", "enum": ["overdue", "today", "week", "none"]},
                  "parent": {"type": "string", "description": "A parent task, or none for top-level tasks"},
                  "q": {"type": "string", "description": "Text in the title or description, or a ref", "maxLength": 200},
                  "sort": {"type": "string", "description": "created, updated, due, priority, title or number; a leading - is descending (default -updated)"},
                  **_PAGING}, [], list_, ro),
            tool("tasks_get", "One task with its description, subtask count, watching flag and its first 20 comments", {"ref": _REF}, ["ref"], get, ro),
            tool("tasks_create", "Creates a task in a project (needs the project role member). People are user names (@ is dropped), labels and the status are names of the project",
                 {"project": {"type": "string", "description": "The project key (RB)", "maxLength": 10},
                  "title": {"type": "string", "description": "The title", "minLength": 1, "maxLength": LIMITS["title"]},
                  "description": {"type": "string", "description": "The description (markdown); a @name in it mentions that person", "maxLength": LIMITS["description"]},
                  "status": {"type": "string", "description": "A status of the project (default: its first todo status)"},
                  "priority": _PRIORITY,
                  "assignees": {"type": "array", "items": {"type": "string"}, "description": "User names", "maxItems": LIMITS["assigneesPerTask"]},
                  "labels": {"type": "array", "items": {"type": "string"}, "description": "Label names of the project", "maxItems": LIMITS["labelsPerTask"]},
                  "dueAt": _date_text("The due date"), "startAt": _date_text("The start date"),
                  "parent": {"type": "string", "description": "The parent task (a subtask is one level deep)"}},
                 ["project", "title"], create, write),
            tool("tasks_update",
                 "Changes fields of a task (needs the project role member). Only the fields given change. add/remove lists change the assignees or labels relatively, assignees replaces them. A status change is a move. expectedVersion (the version you read) makes it fail with a conflict when someone changed the task meanwhile",
                 {"ref": _REF,
                  "title": {"type": "string", "minLength": 1, "maxLength": LIMITS["title"]},
                  "description": {"type": "string", "maxLength": LIMITS["description"]},
                  "status": {"type": "string", "description": "A status of the project (name or id)"},
                  "priority": _PRIORITY,
                  "dueAt": {**_date_text("The due date, or null to clear it"), "type": ["string", "null"]},
                  "startAt": {**_date_text("The start date, or null to clear it"), "type": ["string", "null"]},
                  "assignees": {"type": "array", "items": {"type": "string"}, "description": "Replace the assignees (user names)", "maxItems": LIMITS["assigneesPerTask"]},
                  "addAssignees": {"type": "array", "items": {"type": "string"}, "maxItems": LIMITS["assigneesPerTask"]},
                  "removeAssignees": {"type": "array", "items": {"type": "string"}, "maxItems": LIMITS["assigneesPerTask"]},
                  "addLabels": {"type": "array", "items": {"type": "string"}, "maxItems": LIMITS["labelsPerTask"]},
                  "removeLabels": {"type": "array", "items": {"type": "string"}, "maxItems": LIMITS["labelsPerTask"]},
                  "expectedVersion": {"type": "integer", "description": "The version of the task you read", "minimum": 1}},
                 ["ref"], update, {**write, "idempotentHint": True}),
            tool("tasks_move",
                 "Moves a task to a status of its project (needs the project role member), to the end of that column, or between two tasks with before/after",
                 {"ref": _REF, "status": {"type": "string", "description": "The status: a name of the project (In progress) or an id"},
                  "before": {"type": "string", "description": "Put it before this task of the status"}, "after": {"type": "string", "description": "Put it after this task of the status"}},
                 ["ref", "status"], move, {**write, "idempotentHint": True}),
            tool("tasks_comment", "Adds a comment to a task (needs the project role member); a @name in it mentions that person and notifies them",
                 {"ref": _REF, "body": {"type": "string", "description": "The comment (markdown)", "minLength": 1, "maxLength": LIMITS["comment"]}}, ["ref", "body"], comment, write),
            tool("tasks_projects",
                 "The projects the caller sees: key, name, their role, open and all task counts, and the statuses and labels of each (use them for status and label names)",
                 {"archived": {"type": "boolean", "description": "Include archived projects"}, "q": {"type": "string", "maxLength": 200}, **_PAGING}, [], projects, ro),
        ]
