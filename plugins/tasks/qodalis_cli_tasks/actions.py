"""The verbs of the ``todo`` commands and the MCP tools: one place that turns what a person types (a ref in lower case, ``@ann``, a status or a
label by name, ``tomorrow``) into what the service takes, then calls the SAME service methods the routes call.  There is no permission or
visibility check here: the service makes every one of them, so a command, a tool and a route can never differ.

Inputs (``CreateInput``, ``EditInput``, ``ListOptions``) are dicts with the camelCase keys of the Node interfaces."""

from __future__ import annotations

import re
from datetime import datetime, timezone
from typing import Any, Callable, Mapping, Optional, Sequence

from .errors import TasksError
from .model import PRIORITIES, parse_task_ref, role_at_least
from .when import parse_due_text, server_time_zone

__all__ = [
    "TasksActions",
    "first_of_category",
    "list_query_of",
    "loose_name",
    "normalize_key",
    "normalize_ref",
    "person_name",
    "pick_status",
    "toggle_target",
]

_REF_TEXT = re.compile(r"^[A-Za-z][A-Za-z0-9]{1,9}-\d+$", re.ASCII)


def normalize_ref(text: Any) -> str:
    """``rb-42`` as ``RB-42``; an id and anything else are left as they are (the service answers 404 for what is not a task)."""
    t = ("" if text is None else str(text)).strip()
    return t.upper() if _REF_TEXT.match(t) else t


def normalize_key(text: Any) -> str:
    """A project key as typed (``rb``)."""
    return ("" if text is None else str(text)).strip().upper()


def person_name(text: Any) -> str:
    """A person as typed: ``@ann`` and ``ann`` are ``ann``."""
    return re.sub(r"^@", "", ("" if text is None else str(text)).strip())


def loose_name(text: Any) -> str:
    """A name compared loosely: case, and spaces, ``-`` and ``_`` count alike (``in-progress`` is ``In progress``)."""
    return re.sub(r"[\s_-]+", " ", ("" if text is None else str(text)).strip().lower())


def _by_position(items: Sequence[Mapping[str, Any]]) -> list[Mapping[str, Any]]:
    return sorted(items, key=lambda s: s.get("position") or 0)


def pick_status(statuses: Sequence[Mapping[str, Any]], text: Any) -> Optional[Mapping[str, Any]]:
    """A status by id or by name (loosely)."""
    t = ("" if text is None else str(text)).strip()
    for s in statuses:
        if s["id"] == t:
            return s
    return next((s for s in _by_position(statuses) if loose_name(s["name"]) == loose_name(t)), None)


def first_of_category(statuses: Sequence[Mapping[str, Any]], category: str) -> Optional[Mapping[str, Any]]:
    """The first status of a category, in the order of the workflow."""
    return next((s for s in _by_position(statuses) if s["category"] == category), None)


def toggle_target(statuses: Sequence[Mapping[str, Any]], current: str) -> Optional[Mapping[str, Any]]:
    """Where ``todo toggle`` sends a task: a done task goes back to the first ``todo`` status, any other one to the first ``done`` status."""
    return first_of_category(statuses, "todo" if current == "done" else "done")


def list_query_of(o: Mapping[str, Any]) -> dict[str, str]:
    """The query of ``todo ls``, for ``GET /tasks``: my open tasks by default (``assignee=me``, ``category=open``), by due date, soonest first.
    ``all`` drops "mine" and "open"; ``assignee`` names someone else (or ``me``); ``pending`` is ``category=open``, ``completed``
    ``category=done`` (they exclude each other); ``status`` names one status, so the default "open" is not added; ``overdue`` is ``due=overdue``."""
    if o.get("pending") and o.get("completed"):
        raise TasksError.invalid_request("--pending and --completed exclude each other")
    q: dict[str, str] = {}
    if o.get("project"):
        q["project"] = normalize_key(o["project"])
    if o.get("status"):
        q["status"] = o["status"]
    if o.get("label"):
        q["label"] = o["label"]
    if o.get("priority"):
        q["priority"] = o["priority"]
    if o.get("q"):
        q["q"] = o["q"]
    if o.get("assignee"):
        q["assignee"] = person_name(o["assignee"])
    elif not o.get("all"):
        q["assignee"] = "me"
    if o.get("completed"):
        q["category"] = "done"
    elif o.get("pending") or (not o.get("all") and not o.get("status")):
        q["category"] = "open"
    if o.get("overdue"):
        q["due"] = "overdue"
    q["sort"] = o.get("sort") or "due"
    if o.get("page") is not None and o["page"] != "":
        q["page"] = str(o["page"])
    if o.get("size") is not None and o["size"] != "":
        q["size"] = str(o["size"])
    return q


_PRIORITY_ALIAS = {"med": "medium", "normal": "medium", "crit": "urgent", "critical": "urgent", "p1": "urgent", "p2": "high", "p3": "medium", "p4": "low",
                   "0": "none", "1": "low", "2": "medium", "3": "high", "4": "urgent"}


def _now() -> datetime:
    return datetime.now(timezone.utc)


class TasksActions:
    def __init__(self, service: Any, clock: Callable[[], datetime] = _now, time_zone: Callable[[], str] = server_time_zone) -> None:
        self.service = service
        self._clock = clock
        self._time_zone = time_zone

    def start(self, text: str) -> Optional[str]:
        """A start text as the API's ``startAt``: a date or time, or ``None`` (cleared).  Words are counted here; the due date's are resolved by the service."""
        parsed = parse_due_text(text, self._clock(), self._time_zone(), True)
        if not parsed["ok"]:
            raise TasksError.invalid_field("start", parsed["message"])
        return parsed["value"]

    def priority(self, text: Any) -> str:
        t = ("" if text is None else str(text)).strip().lower()
        p = t if t in PRIORITIES else _PRIORITY_ALIAS.get(t)
        if not p:
            raise TasksError.invalid_field("priority", f"priority must be one of {', '.join(PRIORITIES)}")
        return p

    async def _project_key_of(self, caller: Any, ref: str) -> str:
        """The key of the project a ref belongs to: from ``RB-42``, else (an id) from the task."""
        parsed = parse_task_ref(ref)
        if parsed and parsed["kind"] == "ref":
            return parsed["key"]
        return (await self.service.get_task(caller, ref))["projectKey"]

    async def status_of(self, caller: Any, project_key: str, text: str) -> Mapping[str, Any]:
        """A status of a project by id or by name (ignoring case, spaces, dashes and underscores): the one matcher of every command and tool."""
        statuses = (await self.service.list_statuses(caller, project_key))["items"]
        found = pick_status(statuses, text)
        if not found:
            raise TasksError.invalid_field("status", f"{text} is not a status of {project_key} ({', '.join(s['name'] for s in statuses)})")
        return found

    async def _label_ids(self, caller: Any, project_key: str, names: Sequence[str]) -> list[str]:
        if not names:
            return []
        labels = (await self.service.list_labels(caller, project_key))["items"]
        out = []
        for n in names:
            hit = next((lb for lb in labels if lb["id"] == n or loose_name(lb["name"]) == loose_name(n)), None)
            out.append(hit["id"] if hit else n)
        return out

    def project_of(self, caller: Any, ref: str) -> Any:
        """The project key of a ref or an id, for a tool that names the project of a task (awaitable)."""
        return self._project_key_of(caller, normalize_ref(ref))

    async def default_project(self, caller: Any) -> str:
        """Without ``-p``: the caller's only active project they can write to (role member or admin); with several or none, a clear message."""
        projects: list[Mapping[str, Any]] = []
        for page in range(1, 11):
            found = await self.service.list_projects(caller, {"page": page, "size": 100})
            projects.extend(p for p in found["items"] if not p.get("archived") and role_at_least(p.get("role"), "member"))
            if page * 100 >= found["total"]:
                break
        if len(projects) == 1:
            return projects[0]["key"]
        raise TasksError.invalid_request(
            f"name the project with -p KEY ({', '.join(p['key'] for p in projects)})" if projects else "there is no project to add the task to: create one first")

    async def list(self, caller: Any, options: Mapping[str, Any]) -> Any:
        return await self.service.list_tasks(caller, list_query_of(options))

    async def get(self, caller: Any, ref: str) -> Any:
        return await self.service.get_task(caller, normalize_ref(ref))

    async def create(self, caller: Any, input: Mapping[str, Any]) -> Any:  # noqa: A002
        project = normalize_key(input["project"]) if input.get("project") else await self.default_project(caller)
        body: dict[str, Any] = {"project": project, "title": input.get("title")}
        if input.get("description") is not None:
            body["description"] = input["description"]
        if input.get("priority"):
            body["priority"] = self.priority(input["priority"])
        if input.get("assignees"):
            body["assignees"] = [person_name(a) for a in input["assignees"]]
        if input.get("labels"):
            body["labels"] = await self._label_ids(caller, project, input["labels"])
        if input.get("status"):
            body["statusId"] = (await self.status_of(caller, project, input["status"]))["id"]
        if input.get("due"):
            body["dueAt"] = input["due"]
        if input.get("start"):
            body["startAt"] = self.start(input["start"])
        if input.get("parent"):
            body["parentId"] = normalize_ref(input["parent"])
        return await self.service.create_task(caller, body)

    async def edit(self, caller: Any, ref: str, input: Mapping[str, Any]) -> Any:  # noqa: A002
        r = normalize_ref(ref)
        body: dict[str, Any] = {}
        if input.get("title") is not None:
            body["title"] = input["title"]
        if input.get("description") is not None:
            body["description"] = input["description"]
        if input.get("priority"):
            body["priority"] = self.priority(input["priority"])
        if "due" in input:
            # The text as typed (the service resolves it), or None to clear it
            body["dueAt"] = input["due"]
        if input.get("assignees") is not None:
            body["assignees"] = [person_name(a) for a in input["assignees"]]
        if input.get("addAssignees"):
            body["addAssignees"] = [person_name(a) for a in input["addAssignees"]]
        if input.get("removeAssignees"):
            body["removeAssignees"] = [person_name(a) for a in input["removeAssignees"]]
        if input.get("addLabels") or input.get("removeLabels"):
            key = await self._project_key_of(caller, r)
            if input.get("addLabels"):
                body["addLabels"] = await self._label_ids(caller, key, input["addLabels"])
            if input.get("removeLabels"):
                body["removeLabels"] = await self._label_ids(caller, key, input["removeLabels"])
        if input.get("status"):
            body["statusId"] = (await self.status_of(caller, await self._project_key_of(caller, r), input["status"]))["id"]
        if not body:
            raise TasksError.invalid_request("nothing to change: give a title, --due, --priority, -l or -a")
        return await self.service.update_task_latest(caller, r, body)

    async def move(self, caller: Any, ref: str, status: str) -> Any:
        """Moves a task to a status of its project (by name or id), to the end of its column."""
        r = normalize_ref(ref)
        target = await self.status_of(caller, await self._project_key_of(caller, r), status)
        return await self.service.move_task(caller, r, {"statusId": target["id"]})

    async def done(self, caller: Any, ref: str) -> Any:
        """Done: the first ``done`` status of the project."""
        r = normalize_ref(ref)
        statuses = (await self.service.list_statuses(caller, await self._project_key_of(caller, r)))["items"]
        target = first_of_category(statuses, "done")
        if not target:
            raise TasksError.invalid_field("status", "the project has no done status")
        return await self.service.move_task(caller, r, {"statusId": target["id"]})

    async def toggle(self, caller: Any, ref: str) -> Any:
        """Done, or back to the first ``todo`` status when it already is done."""
        r = normalize_ref(ref)
        task = await self.service.get_task(caller, r)
        statuses = (await self.service.list_statuses(caller, task["projectKey"]))["items"]
        target = toggle_target(statuses, task["status"]["category"])
        if not target:
            raise TasksError.invalid_field("status", "the project has no status to toggle to")
        return await self.service.move_task(caller, r, {"statusId": target["id"]})

    async def assign(self, caller: Any, ref: str, people: Sequence[str], only: bool = False) -> Any:
        """Adds people as assignees (``only``: they become the only ones)."""
        names = [n for n in (person_name(p) for p in people) if n]
        if not names:
            raise TasksError.invalid_request("name who: todo assign <ref> @user")
        return await self.service.update_task_latest(caller, normalize_ref(ref), {"assignees": names} if only else {"addAssignees": names})

    async def comment(self, caller: Any, ref: str, text: str) -> Any:
        return await self.service.add_comment(caller, normalize_ref(ref), {"body": text})

    async def remove(self, caller: Any, ref: str) -> None:
        await self.service.delete_task_latest(caller, normalize_ref(ref))

    async def projects(self, caller: Any, options: Optional[Mapping[str, Any]] = None) -> Any:
        o = options or {}
        query: dict[str, Any] = {}
        if o.get("archived"):
            query["archived"] = "all"
        if o.get("page") is not None:
            query["page"] = o["page"]
        query["size"] = o["size"] if o.get("size") is not None else 100
        return await self.service.list_projects(caller, query)

    async def board(self, caller: Any, key: Optional[str] = None) -> Any:
        """The project of a board: the given key, or the caller's only active project."""
        return await self.service.board(caller, normalize_key(key) if key else await self.default_project(caller))
