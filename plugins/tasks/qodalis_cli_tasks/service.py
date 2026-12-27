"""Projects and tasks (the spec's sections 4 to 7, with 15 to 17): every decision (who sees what, limits, versions, the place of a card) is made
here; the store writes and the controller maps routes.  A project or task the caller may not see is ``not found``, the same answer as one that
does not exist, reached by the same sequence of store calls.

Views, records and queries are plain dicts with the camelCase keys of the Node interfaces (``TaskView``: ``id, ref, projectId, projectKey,
number, title, description?, status, priority, reporter, assignees, labels, parentId, parentRef, subtaskCount, dueAt, startAt, rank,
completedAt, version, source, sourceRef, createdAt, updatedAt, watching?``)."""

from __future__ import annotations

import asyncio
import functools
import hashlib
import inspect
import json
import re
import time
import uuid
from dataclasses import asdict, dataclass, is_dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Awaitable, Callable, Optional

from qodalis_cli_server_abstractions import FlowGuards, has_cli_permission
from qodalis_cli_server_abstractions.cache import CliCacheOptions
from qodalis_cli_server_abstractions.events import CliEventAudience, CliEventPublishOptions, CliEventSubscribeOptions
from qodalis_cli_server_abstractions.paging import PagingError, parse_page_required

from .directory import user_holds
from .errors import TasksError
from .flow_rules import DEFAULT_FLOW_TASKS_PER_HOUR, DEFAULT_FLOW_TASKS_PER_RUN, flow_limit_decision, publish_decision, publish_refusal_text, run_data_decision
from .model import (
    CATEGORIES,
    DEFAULT_STATUSES,
    FLOW_ACTOR_PREFIX,
    LIMITS,
    MEMBER_KINDS,
    NIL_ID,
    PRIORITIES,
    PROJECT_KEY_PATTERN,
    ROLES,
    TASKS_PERMISSIONS,
    added_mention_names,
    can_see_project,
    change_category_problem,
    completed_at_after,
    default_status_of,
    delete_status_problem,
    flow_actor_id,
    format_ref,
    is_member_of,
    parse_date_text,
    parse_due_day,
    parse_project_ref,
    parse_task_ref,
    role_at_least,
    role_in,
    status_move_data,
    text_length,
    workflow_problems,
)
from .my_work import MyWorkRegistry
from .notifications import (
    DEFAULT_NOTIFY_SETTINGS,
    NOTIFY_KINDS,
    REMINDERS_KEY_PREFIX,
    TasksNotifier,
    bulk_notification_input,
    notification_input,
    reminder_digest_input,
    reminder_key,
)
from .store import MY_WORK_KINDS, TASK_SORT_FIELDS, KeyTakenError, PageRequest, StatusGoneError, TasksStore
from .when import day_bounds, parse_due_text, reminder_kind, reminder_windows, server_time_zone

__all__ = [
    "DEFAULT_TASKS_SETTINGS",
    "DIRECTORY_TAG",
    "SYSTEM_CALLER",
    "TasksCaller",
    "TasksService",
    "compare_items",
    "paging_of",
]

Record = dict[str, Any]


@dataclass
class TasksCaller:
    """Who is calling: the signed-in user with their permissions, or the system (a server without sign-in, a plugin), who may do everything.
    ``can(permission)`` says what they hold."""

    can: Callable[[str], bool]
    user_id: Optional[str] = None
    user_name: Optional[str] = None
    permissions: Optional[list[str]] = None
    #: Set when the caller is a step of a flow (spec section 19): ``can`` and ``permissions`` are the flow's granted permissions, and the flow sees a
    #: project only as a member of kind ``flow``.  ``{"id", "name", "runId"?, "hops"?, "correlationId"?, "key"?}``: ``runId`` becomes the ``sourceRef``
    #: of the tasks it creates (``key``, ``<runId>:<nodeId>:<visit>``, the step's idempotency key, when given); ``hops`` (how deep the run is) and
    #: ``correlationId`` travel with the events its writes publish.
    flow: Optional[dict[str, Any]] = None


SYSTEM_CALLER = TasksCaller(can=lambda _p: True, user_name="system")

#: ``TasksSettings``: ``allowProjectCreation`` ('everyone' | 'admins'), ``deletedTaskDays``, ``defaultStatuses`` (``[{name, category, color?}]``) and
#: ``notify`` (per kind of notification: sent or not, default all sent).
DEFAULT_TASKS_SETTINGS: dict[str, Any] = {
    "allowProjectCreation": "everyone",
    "deletedTaskDays": 30,
    "defaultStatuses": [dict(s) for s in DEFAULT_STATUSES],
}

_UPDATE_FIELDS = ("title", "description", "statusId", "priority", "assignees", "labels", "parentId", "dueAt", "startAt")
_COLOR_PATTERN = re.compile(r"#[0-9a-fA-F]{6}")
_UUID36 = re.compile(r"[0-9a-f-]{36}")
LIST_CACHE_SECONDS = 10
DIRECTORY_CACHE_SECONDS = 30
#: The tag of the cached user directory; the plugin entry drops it on the users plugin's user and group events.
DIRECTORY_TAG = "directory"
DAY_SECONDS = 86_400
#: The reminder runs are kept this many days.
REMINDER_RUNS_DAYS = 30
CLIP = 1000
_WEIGHT = {"none": 0, "low": 1, "medium": 2, "high": 3, "urgent": 4}


def paging_of(query: Any) -> PageRequest:
    """The paging of a query (``page``, ``size``; 400 ``invalid_field`` through :class:`PagingError` for bad values)."""
    page, size = parse_page_required(query if isinstance(query, dict) else {})
    return PageRequest.of(page, size)


def _is_object(v: Any) -> bool:
    return isinstance(v, dict)


def _clip(text: str) -> str:
    return text[:CLIP] + "…" if len(text) > CLIP else text


def _unique(items: Any) -> list[Any]:
    return list(dict.fromkeys(items))


def _same_list(a: list[str], b: list[str]) -> bool:
    return len(a) == len(b) and sorted(a) == sorted(b)


def _iso(dt: datetime) -> str:
    d = dt.astimezone(timezone.utc)
    return f"{d.year:04d}" + d.strftime("-%m-%dT%H:%M:%S.") + f"{d.microsecond // 1000:03d}Z"  # %Y is not zero-padded below year 1000 on glibc


def _is_whole(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


async def _maybe(value: Any) -> Any:
    return await value if inspect.isawaitable(value) else value


def _json_default(value: Any) -> Any:
    return asdict(value) if is_dataclass(value) and not isinstance(value, type) else str(value)


class TasksService:
    def __init__(self, store: TasksStore, directory: Optional[Callable[[], Any]] = None, settings: Optional[Callable[[], dict[str, Any]]] = None,
                 clock: Optional[Callable[[], datetime]] = None, logger: Any = None, audit: Optional[Callable[[Any], Any]] = None,
                 my_work_timeout_ms: float = 2000, notifications: Optional[Callable[[], Any]] = None, time_zone: Optional[str] = None,
                 flows: Optional[Callable[[], Any]] = None) -> None:
        self.store = store
        #: The flows plugin's shared service (names of flows), read live; without it a member of kind flow cannot be added and a flow's name reads as deleted.
        self._flows_fn = flows
        self._unsubscribe_flows: Optional[Callable[[], None]] = None
        #: How long the prune waits for the flows plugin to be ready before it gives up until the next cleanup.
        self.prune_ready_seconds: float = 30
        self._provider_watches: list[Callable[[], None]] = []
        self._restricted: dict[str, tuple[bool, float]] = {}
        self._directory_fn = directory
        self._settings_fn = settings
        self.clock = clock
        self.logger = logger
        self.audit_log = audit
        self._notifications_fn = notifications
        self._time_zone = time_zone
        self._bus: Any = None
        #: The server's cache, the namespace ``tasks`` (set when mounted).
        self.cache: Any = None
        self.notifier = TasksNotifier(
            notifications=lambda: self._notifications_fn() if self._notifications_fn else None,
            users=self._notifier_users,
            settings=lambda: {**DEFAULT_NOTIFY_SETTINGS, **(self.settings.get("notify") or {})},
            logger=logger,
        )
        self.my_work = MyWorkRegistry(my_work_timeout_ms, self._warn, lambda: self.watch_providers())
        #: The notifications being sent (after the writes that made them).
        self._pending: set[asyncio.Future] = set()

    # ------------------------------------------------------------------ small helpers

    def _warn(self, message: str) -> None:
        if self.logger is not None:
            try:
                self.logger.warning("%s", message)
            except Exception:  # noqa: BLE001
                pass

    def set_event_bus(self, bus: Any) -> None:
        self._bus = bus
        if self._unsubscribe_flows is not None:
            self._unsubscribe_flows()
            self._unsubscribe_flows = None
        # A flow that is deleted leaves the projects it was a member of (every copy does it, which is harmless: the removal is the same)
        if bus is not None:
            def on_deleted(event: Any) -> Any:
                data = getattr(event, "data", None)
                return self._flow_deleted_safely(str((data or {}).get("flowId") or "") if isinstance(data, dict) else "")

            self._unsubscribe_flows = bus.subscribe("flow:deleted", on_deleted, CliEventSubscribeOptions(title="Removes a deleted flow from the members of the projects", system=True))

    async def _flow_deleted_safely(self, flow_id: str) -> None:
        try:
            await self.on_flow_deleted(flow_id)
        except Exception as err:  # noqa: BLE001
            self._warn(f"tasks: removing a deleted flow from the projects: {err}")

    def dispose(self) -> None:
        """Stops listening (the server's shutdown)."""
        if self._unsubscribe_flows is not None:
            self._unsubscribe_flows()
            self._unsubscribe_flows = None
        self._drop_provider_watches()

    async def prune_stale_flow_members(self) -> int:
        """Removes the memberships of flows that no longer exist (deleted while this plugin was not listening: server down, plugin mounted later, another
        copy).  Asks the flows plugin which of the member flow ids exist, in pages of 200, only after it says it is ready; a membership goes only when flows
        answered every page successfully and did not return its id.  Flows absent, not ready within ``prune_ready_seconds``, or a failing lookup remove
        nothing (logged; the next cleanup tries again).  Returns how many memberships were removed."""
        try:
            ids = await self.store.flow_member_ids()
            if not ids:
                return 0
            port = self._flows_fn() if self._flows_fn else None
            if port is None or not callable(getattr(port, "flow_names", None)):
                self._warn(f"tasks: {len(ids)} flow memberships were not checked: the flows plugin is not there")
                return 0
            ready = getattr(port, "when_ready", None)
            if callable(ready):
                try:
                    await asyncio.wait_for(ready(), self.prune_ready_seconds)
                except asyncio.TimeoutError:
                    self._warn(f"tasks: flow memberships were not checked: the flows plugin was not ready within {self.prune_ready_seconds:g} seconds")
                    return 0
            found: set[str] = set()
            for start in range(0, len(ids), 200):
                found.update((await port.flow_names(ids[start:start + 200])).keys())
            missing = [i for i in ids if i not in found]
            removed = 0
            counts: dict[str, int] = {}
            for flow_id in missing:
                for project_id in await self.on_flow_deleted(flow_id):
                    counts[project_id] = counts.get(project_id, 0) + 1
                    removed += 1
                end = getattr(port, "fail_event_waits", None)
                if callable(end):
                    await end(flow_id, "tasks.wait", {"code": "forbidden", "message": "the flow no longer exists"}, lambda _wait: True)
            if counts:
                for project in await self.store.get_projects(list(counts)):
                    self._warn(f"tasks: removed {counts[project['id']]} stale flow memberships from the project {project['key']}")
            return removed
        except Exception as err:  # noqa: BLE001
            self._warn(f"tasks: checking the flow memberships failed, nothing was removed: {err}")
            return 0

    async def on_flow_deleted(self, flow_id: str) -> list[str]:
        """A flow was deleted: it is no longer a member of any project; the projects it was in are told (their members changed).  Answers their ids."""
        if not flow_id:
            return []
        project_ids = await self.store.remove_members_of("flow", flow_id)
        self._restricted.clear()
        if not project_ids:
            return []
        access = await self._access(SYSTEM_CALLER)
        for project in await self.store.get_projects(project_ids):
            members = await self.store.get_members(project["id"])
            await self._emit("task:project-changed", access, {"project": project, "members": members, "role": "admin", "member": False}, {"fields": ["members"]})
        return project_ids

    def _now(self) -> datetime:
        return self.clock() if self.clock else datetime.now(timezone.utc)

    def _stamp(self) -> str:
        return _iso(self._now())

    @property
    def settings(self) -> dict[str, Any]:
        return (self._settings_fn() if self._settings_fn else None) or DEFAULT_TASKS_SETTINGS

    def _directory(self) -> Any:
        return self._directory_fn() if self._directory_fn else None

    async def _notifier_users(self) -> list[Record]:
        directory = self._directory()
        return await self._directory_users(directory) if directory else []

    @property
    def time_zone(self) -> str:
        """The tasks time zone: the plugin option, else the server's."""
        return self._time_zone or server_time_zone()

    # ------------------------------------------------------------------ access

    async def _access(self, caller: TasksCaller) -> Record:
        """Who is calling and what they hold; without ``tasks:use`` (or ``tasks:admin``) nothing here is open to them (403, the same for every route)."""
        admin = bool(caller.can(TASKS_PERMISSIONS["admin"]))
        use = admin or bool(caller.can(TASKS_PERMISSIONS["use"]))
        if not use:
            raise TasksError.forbidden(TASKS_PERMISSIONS["use"])
        if caller.flow:
            # A flow has no account and no groups: it acts with what it was granted, in the projects that list it as a member
            flow = caller.flow
            return {
                "caller": caller, "userId": None, "actorId": flow_actor_id(flow["id"]), "actorName": f"Flow: {flow['name']}",
                "subject": {"flowId": flow["id"], "groups": [], "use": use, "admin": admin},
                "scope": {"all": True} if admin else {"userId": flow_actor_id(flow["id"]), "groups": [], "membersOnly": True},
                "identity": f"f:{flow['id']}", "flow": flow,
            }
        user_id = caller.user_id
        groups: list[str] = []
        directory = self._directory()
        if directory and user_id:
            try:
                groups = list(await directory.groups_of(user_id))
            except Exception as err:  # noqa: BLE001
                self._warn(f"tasks: groups of {user_id}: {err}")
        subject = {"userId": user_id, "groups": groups, "use": use, "admin": admin}
        scope: Record = {"all": True} if admin or not user_id else {"userId": user_id, "groups": groups}
        identity = "all" if "all" in scope else f"u:{user_id}|{','.join(sorted(g.lower() for g in groups))}"
        return {
            "caller": caller, "userId": user_id, "actorId": user_id or "system", "actorName": caller.user_name or user_id or "system",
            "subject": subject, "scope": scope, "identity": identity,
        }

    @staticmethod
    def _subject_of(user: Record) -> Record:
        return {"userId": user["id"], "groups": user["groups"], "use": user_holds(user, TASKS_PERMISSIONS["use"]), "admin": user_holds(user, TASKS_PERMISSIONS["admin"])}

    async def _project(self, access: Record, ref: Any, need: str) -> Record:
        """The project, its members and the caller's role; a project they cannot see, a malformed key and a missing one are all ``not found`` after
        the same two reads."""
        parsed = parse_project_ref(ref)
        if parsed:
            project = await self.store.get_project({"key": parsed["key"]} if parsed["kind"] == "key" else {"id": parsed["id"]})
        else:
            project = await self.store.get_project({"id": NIL_ID})
        members = await self.store.get_members(project["id"] if project else NIL_ID)
        return self._checked(access, project, members, need)

    @staticmethod
    def _checked(access: Record, project: Optional[Record], members: list[Record], need: str) -> Record:
        role = role_in(project, members, access["subject"]) if project else None
        if not project or role is None:
            raise TasksError.not_found()
        if not role_at_least(role, need):
            raise TasksError.forbidden(f"the project role {need}")
        if need != "viewer" and project["archivedAt"]:
            raise TasksError.archived()
        return {"project": project, "members": members, "role": role, "member": is_member_of(members, access["subject"])}

    async def _task(self, access: Record, ref: Any, need: str) -> Record:
        """A task by ``KEY-n`` or id, with its project: the reads are the same whether the task is missing or hidden."""
        parsed = parse_task_ref(ref)
        if parsed and parsed["kind"] == "ref":
            project = await self.store.get_project({"key": parsed["key"]})
            members = await self.store.get_members(project["id"] if project else NIL_ID)
            ctx = self._checked(access, project, members, "viewer")
            task = await self.store.get_task({"projectId": ctx["project"]["id"], "number": parsed["number"]})
            if not task:
                raise TasksError.not_found()
            return self._with_need(access, {**ctx, "task": task}, need)
        task = await self.store.get_task({"id": parsed["id"] if parsed and parsed["kind"] == "id" else NIL_ID})
        project = await self.store.get_project({"id": task["projectId"] if task else NIL_ID})
        members = await self.store.get_members(project["id"] if project else NIL_ID)
        ctx = self._checked(access, project, members, "viewer")
        if not task:
            raise TasksError.not_found()
        return self._with_need(access, {**ctx, "task": task}, need)

    @staticmethod
    def _with_need(_access: Record, ctx: Record, need: str) -> Record:
        if not role_at_least(ctx["role"], need):
            raise TasksError.forbidden(f"the project role {need}")
        if need != "viewer" and ctx["project"]["archivedAt"]:
            raise TasksError.archived()
        return ctx

    @staticmethod
    async def _guard_status(write: Callable[[], Awaitable[Any]]) -> Any:
        """A write the store refused because its status is gone: 409 ``conflict``."""
        try:
            return await write()
        except StatusGoneError:
            raise TasksError.status_gone() from None

    # ------------------------------------------------------------------ small parsers

    # ------------------------------------------------------------------ flows: limits, guards and waits (spec 19.1)

    async def _check_flow_limits(self, flow: Record) -> None:
        """A flow creates at most ``flowTasksPerRun`` tasks in a run and ``flowTasksPerHour`` in an hour (0: no limit); the step then fails with ``limit_reached``."""
        per_run = self.settings.get("flowTasksPerRun", DEFAULT_FLOW_TASKS_PER_RUN)
        per_hour = self.settings.get("flowTasksPerHour", DEFAULT_FLOW_TASKS_PER_HOUR)
        if per_run <= 0 and per_hour <= 0:
            return
        in_run = await self.store.count_flow_tasks({"runId": flow["runId"]}) if per_run > 0 and flow.get("runId") else 0
        since = _iso(self._now() - timedelta(hours=1))
        in_hour = await self.store.count_flow_tasks({"reporterId": flow_actor_id(flow["id"]), "since": since}) if per_hour > 0 else 0
        decided = flow_limit_decision(per_run, per_hour, in_run, in_hour)
        if decided["ok"]:
            return
        # A step that runs again and finds the task it made is no new task: it is answered by the store
        if flow.get("key") and await self.store.count_flow_tasks({"sourceRef": flow["key"]}) > 0:
            return
        raise TasksError.limit_reached(f"a flow creates at most {decided['max']} tasks in one run" if decided["limit"] == "run" else f"a flow creates at most {decided['max']} tasks in an hour")

    async def _flow_projects(self, flow_id: str) -> list[Record]:
        """The projects a flow is a member of, with their members (read once for the guards): ``[{project, members, flowRole}]``."""
        mine = await self.store.memberships_of("flow", flow_id)
        if not mine:
            return []
        ids = _unique(m["projectId"] for m in mine)
        projects, members = await asyncio.gather(self.store.get_projects(ids), self.store.get_members_of(ids))
        return [{"project": p, "members": [m for m in members if m["projectId"] == p["id"]], "flowRole": next(m["role"] for m in mine if m["projectId"] == p["id"])} for p in projects]

    async def _guard_subject(self, caller: Any) -> Optional[Record]:
        """The caller as the tasks service sees them, or ``None`` when they hold no ``tasks:use`` (nothing is open to them)."""
        try:
            return await self._access(TasksCaller(can=lambda p: bool(caller.can(p)), user_id=getattr(caller, "user_id", None), user_name=getattr(caller, "user_id", None)))
        except TasksError as err:
            if err.status == 403:
                return None
            raise

    def flow_guards(self) -> FlowGuards:
        """The guards the flows plugin asks (shared as ``flows.guards:tasks``): who reads what the runs of a flow hold, who puts a version of it live."""

        async def can_see_run_data(caller: Any, flow: Record) -> bool:
            admin = bool(caller.can(TASKS_PERMISSIONS["admin"]))
            projects = await self._flow_projects(flow["id"])
            if not any(p["project"]["private"] for p in projects):
                return True
            if admin:
                return True
            access = await self._guard_subject(caller)
            return run_data_decision(False, [{"private": p["project"]["private"], "callerCanSee": access is not None and role_in(p["project"], p["members"], access["subject"]) is not None} for p in projects])

        async def restricts_run_data(flow: Record) -> bool:
            known = self._restricted.get(flow["id"])
            if known and time.monotonic() - known[1] < 5:
                return known[0]
            value = any(p["project"]["private"] for p in await self._flow_projects(flow["id"]))
            self._restricted[flow["id"]] = (value, time.monotonic())
            return value

        async def can_publish(caller: Any, flow: Record, definition: Optional[Record]) -> Optional[Record]:
            admin = bool(caller.can(TASKS_PERMISSIONS["admin"]))
            projects = await self._flow_projects(flow["id"])
            grants_admin = has_cli_permission((definition or {}).get("permissions") or [], TASKS_PERMISSIONS["admin"])
            if not projects and not grants_admin:
                return None
            access = await self._guard_subject(caller)
            decision = publish_decision(admin, grants_admin, [
                {"key": p["project"]["key"], "flowRole": p["flowRole"], "callerRole": role_in(p["project"], p["members"], access["subject"]) if access else None} for p in projects])
            return None if decision["allowed"] else {"message": publish_refusal_text(decision)}

        async def validate(flow: Record, definition: Record) -> list[Record]:
            out: list[Record] = []
            uses = [n for n in definition["nodes"] if n["type"] == "trigger.task" or n["type"].startswith("tasks.")]
            if not uses:
                return out
            if not has_cli_permission(definition.get("permissions") or [], TASKS_PERMISSIONS["use"]):
                out.append({"nodeId": uses[0]["id"], "field": "permissions", "code": "tasks_use_missing", "message": "the flow does not grant tasks:use: its task steps and trigger will fail"})
            if flow.get("id"):
                keys = {p["project"]["key"] for p in await self._flow_projects(flow["id"])}
                for node in definition["nodes"]:
                    config = node.get("config") or {}
                    named = node["type"] in ("trigger.task", "tasks.create")
                    if named:
                        written = config.get("project")
                    elif node["type"].startswith("tasks."):
                        written = str(config.get("ref") if config.get("ref") is not None else "").split("-")[0]
                    else:
                        written = None
                    if not isinstance(written, str) or not written.strip() or "{{" in written:
                        continue
                    key = written.strip().upper()
                    if key not in keys:
                        out.append({"nodeId": node["id"], "field": "project" if named else "ref", "code": "not_a_member",
                                    "message": f"the flow is not a member of the project {key}: ask a project admin to add it in the project's members"})
            return out

        return FlowGuards(can_see_run_data=can_see_run_data, restricts_run_data=restricts_run_data, can_publish=can_publish, validate=validate)

    async def task_exists(self, id_: str) -> bool:
        """Whether the task exists (not deleted), whoever may read it: a wait tells a task that is gone from one it can no longer read."""
        return bool(await self.store.get_task({"id": id_}))

    async def _end_flow_waits(self, flow_id: str, project_key: str) -> None:
        """The waits of a flow on tasks of a project end with ``forbidden`` (the flow lost its place there)."""
        port = self._flows_fn() if self._flows_fn else None
        fail = getattr(port, "fail_event_waits", None)
        if not callable(fail):
            return
        prefix = f"{project_key}-"
        try:
            await fail(flow_id, "tasks.wait", {"code": "forbidden", "message": f"the flow is no longer a member of the project {project_key}"},
                       lambda wait: str(((wait or {}).get("match") or {}).get("ref") or "").startswith(prefix))
        except Exception as err:  # noqa: BLE001
            self._warn(f"tasks: ending the waits of flow {flow_id}: {err}")

    async def _flow_names(self, ids: list[str]) -> dict[str, str]:
        """The names of flows by id from the flows plugin (none known without it, or when it fails: a flow then reads as deleted)."""
        port = self._flows_fn() if self._flows_fn else None
        if port is None or not ids:
            return {}
        try:
            return dict(await port.flow_names(ids))
        except Exception as err:  # noqa: BLE001
            self._warn(f"tasks: the names of flows: {err}")
            return {}

    @staticmethod
    def _text(value: Any, field: str, max_length: int, min_length: int = 0, trim: bool = True) -> str:
        if not isinstance(value, str):
            raise TasksError.invalid_field(field, f"{field} must be text")
        v = value.strip() if trim else value
        length = text_length(v)
        if length < min_length:
            raise TasksError.invalid_field(field, f"{field} is required")
        if length > max_length:
            raise TasksError.invalid_field(field, f"{field} is at most {max_length} characters")
        return v

    def resolve_due_at(self, value: Any, field: str = "dueAt") -> Optional[str]:
        """A due date (spec sections 17 and 18), the one place that reads it: ``YYYY-MM-DD``, an ISO date-time (only its date part counts) or a word
        (``today``, ``tomorrow``, ``yesterday``, a weekday, ``+3d``, ``-2d``, ``+2w``) counted from today in the tasks time zone at the service's clock;
        ``None`` clears.  Answers the stored day ``YYYY-MM-DDT00:00:00.000Z``.  ``none``, ``clear`` and ``-`` are not dates here (they are a
        command-line convenience)."""
        if value is None:
            return None
        message = f"{field} must be a date (2026-12-30), a word (today, tomorrow, fri, +3d) or null"
        if not isinstance(value, str):
            raise TasksError.invalid_field(field, message)
        parsed = parse_due_text(value, self._now(), self.time_zone)
        if not parsed["ok"]:
            raise TasksError.invalid_field(field, parsed["message"])
        day = parse_due_day(parsed["value"]) if parsed["value"] is not None else None
        if day is None:
            raise TasksError.invalid_field(field, message)
        return day

    def resolve_start_at(self, value: Any, field: str = "startAt") -> Optional[str]:
        """A start (spec section 18): the words and days of :meth:`resolve_due_at`, resolved the same way, answered as the stored day
        ``YYYY-MM-DDT00:00:00.000Z``.  A start keeps its time of day, unlike a due date (it is an instant): an ISO date-time is kept as the instant it names."""
        if isinstance(value, str):
            instant = parse_date_text(value.strip())
            if instant is not None:
                return instant
        return self.resolve_due_at(value, field)

    @staticmethod
    def _one_of(value: Any, field: str, options: Any) -> str:
        if not isinstance(value, str) or value not in options:
            raise TasksError.invalid_field(field, f"{field} must be one of {', '.join(options)}")
        return value

    @staticmethod
    def _color(value: Any, field: str) -> Optional[str]:
        if value is None:
            return None
        if not isinstance(value, str) or not _COLOR_PATTERN.fullmatch(value):
            raise TasksError.invalid_field(field, f"{field} must be a color like #1a2b3c")
        return value.lower()

    @staticmethod
    def _version(value: Any) -> int:
        if value is None or value == "":
            raise TasksError.invalid_field("expectedVersion", "expectedVersion is required")
        n: Optional[int] = None
        if _is_whole(value):
            n = value
        elif isinstance(value, float) and value.is_integer():
            n = int(value)
        elif isinstance(value, str) and re.fullmatch(r"[0-9]+", value):
            n = int(value)
        if n is None or n < 1:
            raise TasksError.invalid_field("expectedVersion", "expectedVersion must be the version you read (a whole number)")
        return n

    @staticmethod
    def _body_of(value: Any) -> Record:
        return value if _is_object(value) else {}

    # ------------------------------------------------------------------ people

    async def _directory_users(self, directory: Any) -> list[Record]:
        """Every account with its groups and permissions, read through the server cache (30 seconds, this copy's memory, dropped on the users
        plugin's user and group events): one read serves a whole bulk or list instead of one per task."""
        cache = self.cache.local if self.cache is not None else None
        if cache is not None:
            return await cache.get_or_create("directory:users", directory.users, CliCacheOptions(ttl=DIRECTORY_CACHE_SECONDS, tags=[DIRECTORY_TAG]))
        return await directory.users()

    async def _users_by_any_id(self) -> dict[str, Record]:
        directory = self._directory()
        if not directory:
            return {}
        try:
            return {u["id"]: u for u in await self._directory_users(directory)}
        except Exception as err:  # noqa: BLE001
            self._warn(f"tasks: reading the users: {err}")
            return {}

    async def _names(self, ids: list[str]) -> dict[str, str]:
        users = await self._users_by_any_id()
        unique = _unique(ids)
        flows = await self._flow_names([i[len(FLOW_ACTOR_PREFIX):] for i in unique if i.startswith(FLOW_ACTOR_PREFIX)])
        out: dict[str, str] = {}
        for i in unique:
            if i.startswith(FLOW_ACTOR_PREFIX):
                out[i] = f"Flow: {flows.get(i[len(FLOW_ACTOR_PREFIX):], '(deleted)')}"
                continue
            user = users.get(i)
            out[i] = user["name"] if user else ("system" if i == "system" else i)
        return out

    async def _people(self, value: Any, field: str, ctx: Record, max_people: int) -> list[str]:
        """People named as assignees: ids or names of accounts that can see the project; anyone else is ``invalid_field``, whether they exist or not."""
        if not isinstance(value, list) or any(not isinstance(x, str) for x in value):
            raise TasksError.invalid_field(field, f"{field} must be a list of people")
        names = _unique(x.strip() for x in value if x.strip())
        if len(names) > max_people:
            raise TasksError.invalid_field(field, f"{field} has at most {max_people} people")
        directory = self._directory()
        if not directory:
            return names
        users = await self._directory_users(directory)
        out: list[str] = []
        for name in names:
            user = next((u for u in users if u["id"] == name), None) or next((u for u in users if u["name"].lower() == name.lower()), None)
            if not user or user["disabled"] or not can_see_project(ctx["project"], ctx["members"], self._subject_of(user)):
                raise TasksError.invalid_field(field, f"{name} cannot be named here: they cannot see this project")
            out.append(user["id"])
        return out

    async def _mentions_in(self, text: str, field: str, ctx: Record, before: str = "") -> list[str]:
        """The ids of the accounts a text mentions that its previous text (``before``, empty for a new one) did not.  A name that is nobody is plain
        text; one that cannot see the project is ``invalid_field``.  A mention already in ``before`` is not looked at again: it stays valid when
        that person later loses access."""
        names = added_mention_names(before, text)
        if not names:
            return []
        directory = self._directory()
        if not directory:
            return []
        users = [u for u in await self._directory_users(directory) if not u["disabled"]]
        out: list[str] = []
        for name in names:
            user = next((u for u in users if u["name"].lower() == name.lower()), None)
            if not user:
                continue
            if not can_see_project(ctx["project"], ctx["members"], self._subject_of(user)):
                raise TasksError.invalid_field(field, f"@{name} cannot see this project")
            out.append(user["id"])
        return _unique(out)

    @staticmethod
    def _mention(task_id: str, comment_id: Optional[str], user_id: str, access: Record, at: str) -> Record:
        return {"id": str(uuid.uuid4()), "taskId": task_id, "commentId": comment_id, "userId": user_id, "byId": access["actorId"], "at": at, "readAt": None}

    # ------------------------------------------------------------------ views

    @staticmethod
    def _project_view(p: Record, role: str, member: bool, extra: Optional[Record] = None) -> Record:
        return {
            "id": p["id"], "key": p["key"], "name": p["name"], "description": p["description"], "private": p["private"], "archived": p["archivedAt"] is not None,
            "archivedAt": p["archivedAt"], "version": p["version"], "role": role, "member": member, "createdAt": p["createdAt"], "updatedAt": p["updatedAt"], **(extra or {}),
        }

    @staticmethod
    def _status_view(s: Record) -> Record:
        return {"id": s["id"], "name": s["name"], "category": s["category"], "position": s["position"], "color": s["color"]}

    @staticmethod
    def _label_view(label: Record) -> Record:
        return {"id": label["id"], "name": label["name"], "color": label["color"]}

    async def _task_views(self, rows: list[Record], description: bool = False) -> list[Record]:
        """Task views for rows of any projects: the projects, statuses, labels and people are read once for all of them."""
        if not rows:
            return []
        projects, statuses, labels, people = await asyncio.gather(
            self.store.get_projects(_unique(r["projectId"] for r in rows)),
            self.store.get_statuses(_unique(r["statusId"] for r in rows)),
            self.store.get_labels(_unique(label for r in rows for label in r["labels"])),
            self._names(_unique(i for r in rows for i in [*r["assignees"], *([r["reporterId"]] if r["reporterId"] else [])])),
        )
        by_project = {p["id"]: p for p in projects}
        by_status = {s["id"]: s for s in statuses}
        by_label = {label["id"]: label for label in labels}

        def person(i: str) -> Record:
            return {"id": i, "name": people.get(i, i)}

        out: list[Record] = []
        for r in rows:
            project = by_project[r["projectId"]]
            status = by_status.get(r["statusId"])
            if "subtaskCount" in r:
                subtask_count = r["subtaskCount"]
                parent_number = r.get("parentNumber")
            else:
                subtask_count = await self.store.count_subtasks(r["id"])
                parent_number = None
                if r["parentId"]:
                    parent = await self.store.get_task({"id": r["parentId"]})
                    parent_number = parent["number"] if parent else None
            view: Record = {
                "id": r["id"], "ref": format_ref(project["key"], r["number"]), "projectId": project["id"], "projectKey": project["key"], "number": r["number"],
                "title": r["title"],
            }
            if description and "description" in r:
                view["description"] = r["description"]
            view.update({
                "status": {"id": status["id"], "name": status["name"], "category": status["category"], "color": status["color"]} if status
                else {"id": r["statusId"], "name": "", "category": "todo", "color": None},
                "priority": r["priority"],
                "reporter": person(r["reporterId"]) if r["reporterId"] else None,
                "assignees": [person(a) for a in r["assignees"]],
                "labels": [self._label_view(by_label[i]) for i in r["labels"] if i in by_label],
                "parentId": r["parentId"],
                "parentRef": format_ref(project["key"], parent_number) if r["parentId"] and parent_number else None,
                "subtaskCount": subtask_count,
                "dueAt": r["dueAt"], "startAt": r["startAt"], "rank": r["rank"], "completedAt": r["completedAt"], "version": r["version"],
                "source": r["source"], "sourceRef": r["sourceRef"], "createdAt": r["createdAt"], "updatedAt": r["updatedAt"],
            })
            out.append(view)
        return out

    async def _task_view(self, task: Record) -> Record:
        return (await self._task_views([task], True))[0]

    # ------------------------------------------------------------------ events and the cache

    async def _invalidate(self, project_id: str) -> None:
        cache = self.cache
        if cache is None:
            return
        # The event path (``invalidate_on``, set up when the plugin is mounted) does the same for every copy; this one makes the writer's own next read fresh
        try:
            await asyncio.gather(cache.delete_by_tag(f"project:{project_id}"), cache.delete_by_tag("lists"))
        except Exception as err:  # noqa: BLE001
            self._warn(f"tasks: dropping cached answers: {err}")

    async def _audience_of(self, ctx: Record) -> Optional[CliEventAudience]:
        """The accounts that may see a project: the audience of its events (everyone, on a server without a users plugin)."""
        directory = self._directory()
        if not directory:
            return None
        try:
            users = await self._directory_users(directory)
            return CliEventAudience(user_ids=tuple(u["id"] for u in users if not u["disabled"] and can_see_project(ctx["project"], ctx["members"], self._subject_of(u))))
        except Exception as err:  # noqa: BLE001
            # Never wider than known: a failing directory sends the event to nobody
            self._warn(f"tasks: the audience of an event: {err}")
            return CliEventAudience(user_ids=())

    async def _emit(self, type_: str, access: Record, ctx: Record, data: Optional[Record] = None) -> None:
        await self._emit_many(type_, access, ctx, [data or {}])

    async def _emit_many(self, type_: str, access: Record, ctx: Record, items: list[Record]) -> None:
        """Publishes one event per item with one audience (the accounts that can see the project) and one drop of the cached answers."""
        await self._invalidate(ctx["project"]["id"])
        if self._bus is None or not items:
            return
        try:
            audience = await self._audience_of(ctx)
            # A step of a flow publishes one event deeper than its run and keeps the run's correlation id; flows started by it tell the chain by ``hops``
            flow = access.get("flow")
            options = CliEventPublishOptions(hops=(flow.get("hops") or 0) + 1, **({"correlation_id": flow["correlationId"]} if flow.get("correlationId") else {})) if flow else None
            for data in items:
                payload: Record = {"projectId": ctx["project"]["id"], "projectKey": ctx["project"]["key"]}
                task = data.get("task")
                if task:
                    payload.update({"ref": format_ref(ctx["project"]["key"], task["number"]), "taskId": task["id"], "version": task["version"]})
                else:
                    payload["version"] = ctx["project"]["version"]
                payload["actor"] = {"id": access["actorId"], "name": access["actorName"],
                                    **({"flowId": flow["id"], **({"runId": flow["runId"]} if flow.get("runId") else {})} if flow else {})}
                if "fields" in data:
                    payload["fields"] = data["fields"]
                if data.get("comment"):
                    payload["commentId"], payload["commentAction"] = data["comment"]["id"], data["comment"]["action"]
                move = data.get("move")
                if move:
                    payload.update(status_move_data(move["from"], move["to"]))
                if options is not None:
                    await self._bus.publish(type_, payload, audience, options=options)
                else:
                    await self._bus.publish(type_, payload, audience)
        except Exception as err:  # noqa: BLE001
            self._warn(f"tasks: publishing {type_}: {err}")

    async def _audit(self, access: Record, action: str, target: str) -> None:
        if self.audit_log is None:
            return
        try:
            entry: Record = {"event": f"tasks.{action}", "username": access["actorName"], "actor": access["actorName"], "target": target}
            if access["userId"]:
                entry["actor_id"] = access["userId"]
            await _maybe(self.audit_log(entry))
        except Exception:  # noqa: BLE001 - an audit that fails never stops the work
            pass

    # ------------------------------------------------------------------ notifications

    def _tell(self, access: Record, ctx: Record, task: Record, situation: Callable[[], Any], content: Record, token: str) -> None:
        """Tells the people a write concerns (never the actor, never someone who cannot see the project now).  Called after the write was committed
        and does not wait: reading the watchers and the user directory, and sending, happen off the request, each notification in its own guard,
        and a failure is logged and never reaches the caller (spec section 17)."""

        async def work() -> None:
            sit = await _maybe(situation())
            await self.notifier.deliver(ctx["project"], ctx["members"], {**sit, "actorId": access["userId"]}, self._notify_content(access, ctx, task, content), token)

        self._track(work, "notifying")

    @staticmethod
    def _notify_content(access: Record, ctx: Record, task: Record, content: Record) -> Record:
        return {
            "ref": format_ref(ctx["project"]["key"], task["number"]), "taskId": task["id"], "projectKey": ctx["project"]["key"], "taskTitle": task["title"],
            "actorName": access["actorName"], **{k: v for k, v in content.items() if v is not None},
        }

    def _track(self, work: Callable[[], Awaitable[None]], what: str) -> None:
        async def run() -> None:
            try:
                await work()
            except Exception as err:  # noqa: BLE001
                self._warn(f"tasks: {what}: {err}")

        future = asyncio.ensure_future(run())
        self._pending.add(future)
        future.add_done_callback(self._pending.discard)

    async def when_notified(self) -> None:
        """Resolves when the notifications of the writes so far were sent (they are sent after the answer): tests and the shutdown wait for it."""
        while True:
            # A finished one is dropped here, not left to its done callback: awaiting only finished futures does not give the loop a turn to run it
            running = [f for f in self._pending if not f.done()]
            self._pending.difference_update([f for f in self._pending if f.done()])
            if not running:
                return
            await asyncio.gather(*running, return_exceptions=True)

    def _tell_bulk(self, access: Record, entries: list[Record], request_id: str) -> None:
        """The notifications of a bulk request: one per person (spec section 17), not one per task.  Each person is told by the first kind of
        ``NOTIFY_KINDS`` that names them in any of the tasks; one task alone reads as the notification of a single write."""
        if not entries:
            return

        async def work() -> None:
            users = await self.notifier.directory()
            by_user: dict[str, dict[str, list[Record]]] = {}
            for entry in entries:
                sit = await _maybe(entry["situation"]())
                for target in await self.notifier.plan(entry["ctx"]["project"], entry["ctx"]["members"], {**sit, "actorId": access["userId"]}, users):
                    kinds = by_user.setdefault(target["userId"], {})
                    kinds.setdefault(target["kind"], []).append(entry)
            for user_id, kinds in by_user.items():
                kind = next(k for k in NOTIFY_KINDS if k in kinds)
                lst = kinds[kind]
                if len(lst) == 1:
                    e = lst[0]
                    self.notifier.send(notification_input(kind, user_id, self._notify_content(access, e["ctx"], e["task"], e["content"]), e["token"]))
                else:
                    statuses = {e["content"].get("statusName") for e in lst}
                    tasks = [{"ref": format_ref(e["ctx"]["project"]["key"], e["task"]["number"]), "taskId": e["task"]["id"], "title": e["task"]["title"]} for e in lst]
                    self.notifier.send(bulk_notification_input(kind, user_id, tasks, access["actorName"], request_id, next(iter(statuses)) if len(statuses) == 1 else None))

        self._track(work, "notifying a bulk change")

    @staticmethod
    def _activity(task_id: str, access: Record, at: str, kind: str, field: Optional[str], from_: Any = None, to: Any = None) -> Record:
        return {"id": str(uuid.uuid4()), "taskId": task_id, "actorId": access["actorId"], "at": at, "kind": kind, "field": field, "from": from_, "to": to}

    # ================================================================== projects

    async def list_projects(self, caller: TasksCaller, query: Optional[Record] = None) -> Record:
        query = query or {}
        access = await self._access(caller)
        paging = paging_of(query)
        archived = "false" if query.get("archived") is None or query.get("archived") == "" else str(query["archived"])
        if archived not in ("true", "false", "all"):
            raise TasksError.invalid_field("archived", "archived must be true, false or all")
        page = await self.store.list_projects({"scope": access["scope"], "archived": archived, "q": query["q"] if isinstance(query.get("q"), str) else None, "paging": paging})
        members = await self.store.get_members_of([p["id"] for p in page["items"]])
        return {
            "total": page["total"],
            "items": [
                self._project_view(p, role_in(p, [m for m in members if m["projectId"] == p["id"]], access["subject"]) or "viewer",
                                   is_member_of([m for m in members if m["projectId"] == p["id"]], access["subject"]), {"taskCount": p["taskCount"], "openCount": p["openCount"]})
                for p in page["items"]
            ],
        }

    async def create_project(self, caller: TasksCaller, input_: Any) -> Record:
        access = await self._access(caller)
        if self.settings.get("allowProjectCreation") == "admins" and not access["subject"]["admin"]:
            raise TasksError.forbidden(TASKS_PERMISSIONS["admin"])
        body = self._body_of(input_)
        key = body.get("key")
        if not isinstance(key, str) or not PROJECT_KEY_PATTERN.fullmatch(key):
            raise TasksError.invalid_field("key", "key is 2 to 10 upper-case letters and digits, starting with a letter")
        name = self._text(body.get("name"), "name", LIMITS["projectName"], 1)
        description = "" if "description" not in body else self._text(body["description"], "description", LIMITS["projectDescription"], trim=False)
        if "private" in body and not isinstance(body["private"], bool):
            raise TasksError.invalid_field("private", "private must be true or false")
        now = self._stamp()
        project: Record = {"id": str(uuid.uuid4()), "key": key, "name": name, "description": description, "private": body.get("private") is True, "archivedAt": None,
                           "nextNumber": 1, "version": 1, "createdAt": now, "updatedAt": now}
        statuses = self._default_statuses(project["id"])
        members: list[Record] = [{"projectId": project["id"], "kind": "user", "subjectId": access["userId"], "role": "admin"}] if access["userId"] else []
        if "members" in body:
            extra = await self._member_list(body["members"], project["id"], "members", access)
            members = [*extra, *[m for m in members if not any(e["kind"] == m["kind"] and e["subjectId"] == m["subjectId"] for e in extra)]]
            if not any(m["role"] == "admin" and m["kind"] != "flow" for m in members) and access["userId"]:
                raise TasksError.invalid_field("members", "a project needs at least one admin")
        try:
            await self.store.create_project(project, statuses, members)
        except KeyTakenError:
            raise TasksError.key_taken(project["key"]) from None
        ctx = {"project": project, "members": members, "role": "admin", "member": is_member_of(members, access["subject"])}
        await self._audit(access, "project.create", project["key"])
        await self._emit("task:project-changed", access, ctx, {"fields": ["created"]})
        return self._project_view(project, "admin", ctx["member"], {"statuses": [self._status_view(s) for s in statuses], "labels": [], "taskCount": 0, "openCount": 0})

    def _default_statuses(self, project_id: str) -> list[Record]:
        configured = self.settings.get("defaultStatuses")
        usable = (
            isinstance(configured, list) and 0 < len(configured) <= LIMITS["statusesPerProject"]
            and all(isinstance(s, dict) and isinstance(s.get("name"), str) and s["name"].strip() and text_length(s["name"]) <= LIMITS["statusName"] and s.get("category") in CATEGORIES for s in configured)
        )
        base = configured if usable and not workflow_problems([{"id": str(i), "category": s["category"]} for i, s in enumerate(configured)]) else DEFAULT_STATUSES
        return [{"id": str(uuid.uuid4()), "projectId": project_id, "name": s["name"].strip(), "category": s["category"], "position": position, "color": s.get("color")}
                for position, s in enumerate(base)]

    async def get_project(self, caller: TasksCaller, ref: Any) -> Record:
        access = await self._access(caller)
        ctx = await self._project(access, ref, "viewer")
        statuses, labels = await asyncio.gather(self.store.list_statuses(ctx["project"]["id"]), self.store.list_labels(ctx["project"]["id"]))
        return self._project_view(ctx["project"], ctx["role"], ctx["member"], {"statuses": [self._status_view(s) for s in statuses], "labels": [self._label_view(x) for x in labels]})

    async def update_project(self, caller: TasksCaller, ref: Any, input_: Any) -> Record:
        access = await self._access(caller)
        ctx = await self._project(access, ref, "admin")
        body = self._body_of(input_)
        expected = self._version(body.get("expectedVersion"))
        if "key" in body and body["key"] != ctx["project"]["key"]:
            raise TasksError.invalid_field("key", "the key of a project cannot be changed")
        patch: Record = {}
        if "name" in body:
            patch["name"] = self._text(body["name"], "name", LIMITS["projectName"], 1)
        if "description" in body:
            patch["description"] = self._text(body["description"], "description", LIMITS["projectDescription"], trim=False)
        if "private" in body:
            if not isinstance(body["private"], bool):
                raise TasksError.invalid_field("private", "private must be true or false")
            patch["private"] = body["private"]
        result = await self.store.update_project(ctx["project"]["id"], expected, patch, self._stamp())
        if not result["ok"]:
            if result["reason"] == "not_found":
                raise TasksError.not_found()
            raise TasksError.conflict({"project": self._project_view(result["current"], ctx["role"], ctx["member"])})
        nxt = {**ctx, "project": result["value"]}
        await self._audit(access, "project.update", ctx["project"]["key"])
        await self._emit("task:project-changed", access, nxt, {"fields": list(patch.keys())})
        return self._project_view(result["value"], ctx["role"], ctx["member"])

    async def archive(self, caller: TasksCaller, ref: Any, archived: bool) -> Record:
        access = await self._access(caller)
        # Unarchiving must work on an archived project: the archived check is for what changes inside it
        ctx = await self._project(access, ref, "viewer")
        if not role_at_least(ctx["role"], "admin"):
            raise TasksError.forbidden("the project role admin")
        if (ctx["project"]["archivedAt"] is not None) == archived:
            return self._project_view(ctx["project"], ctx["role"], ctx["member"])
        result = await self.store.update_project(ctx["project"]["id"], None, {"archivedAt": self._stamp() if archived else None}, self._stamp())
        if not result["ok"]:
            raise TasksError.not_found()
        await self._audit(access, "project.archive" if archived else "project.unarchive", ctx["project"]["key"])
        await self._emit("task:project-changed", access, {**ctx, "project": result["value"]}, {"fields": ["archived"]})
        return self._project_view(result["value"], ctx["role"], ctx["member"])

    async def delete_project(self, caller: TasksCaller, ref: Any, confirm: Any) -> None:
        """Deleting a project is for ``tasks:admin``, with its key typed as confirmation."""
        access = await self._access(caller)
        ctx = await self._project(access, ref, "viewer")
        if not access["subject"]["admin"]:
            raise TasksError.forbidden(TASKS_PERMISSIONS["admin"])
        if confirm != ctx["project"]["key"]:
            raise TasksError.invalid_field("confirm", f"type the key {ctx['project']['key']} to confirm")
        await self._emit("task:project-changed", access, ctx, {"fields": ["deleted"]})
        await self.store.delete_project(ctx["project"]["id"])
        await self._audit(access, "project.delete", ctx["project"]["key"])
        await self._invalidate(ctx["project"]["id"])

    # ------------------------------------------------------------------ members

    async def _member_list(self, value: Any, project_id: str, field: str, access: Record, current: Optional[list[Record]] = None) -> list[Record]:
        items = value["members"] if _is_object(value) and isinstance(value.get("members"), list) else value
        if not isinstance(items, list):
            raise TasksError.invalid_field(field, f"{field} must be a list")
        if len(items) > LIMITS["membersPerProject"]:
            raise TasksError.invalid_field(field, f"a project has at most {LIMITS['membersPerProject']} members")
        directory = self._directory()
        users = await self._directory_users(directory) if directory else []
        groups = await directory.group_names() if directory else []
        flow_ids = [item["subjectId"].strip() for item in items if _is_object(item) and item.get("kind") == "flow" and isinstance(item.get("subjectId"), str)]
        flows = await self._flow_names(flow_ids) if flow_ids else {}
        current = current or []
        out: list[Record] = []
        for i, item in enumerate(items):
            at = f"{field}[{i}]"
            if not _is_object(item):
                raise TasksError.invalid_field(at, f"{at} must be an object {{ kind, subjectId, role }}")
            kind = self._one_of(item.get("kind"), f"{at}.kind", MEMBER_KINDS)
            role = self._one_of(item.get("role"), f"{at}.role", ROLES)
            subject_id = item.get("subjectId")
            if not isinstance(subject_id, str) or not subject_id.strip():
                raise TasksError.invalid_field(f"{at}.subjectId", f"{at}.subjectId is required")
            subject_id = subject_id.strip()
            if kind == "user" and directory:
                user = next((u for u in users if u["id"] == subject_id), None) or next((u for u in users if u["name"].lower() == subject_id.lower()), None)
                if not user:
                    raise TasksError.invalid_field(f"{at}.subjectId", f"{subject_id} is not an account")
                subject_id = user["id"]
            elif kind == "group" and directory:
                found = next((g for g in groups if g.lower() == subject_id.lower()), None)
                if not found:
                    raise TasksError.invalid_field(f"{at}.subjectId", f"{subject_id} is not a group")
                subject_id = found
            elif kind == "flow":
                # Only a flow that exists, and only a person who may read flows adds one (a flow already in the list stays when the list is saved again)
                if not (self._flows_fn() if self._flows_fn else None):
                    raise TasksError.invalid_field(f"{at}.subjectId", "flows are not available: the flows plugin is not mounted")
                if not flows.get(subject_id):
                    raise TasksError.invalid_field(f"{at}.subjectId", f"{subject_id} is not a flow")
                if not any(m["kind"] == "flow" and m["subjectId"] == subject_id for m in current) and not access["caller"].can("flows:read"):
                    raise TasksError.invalid_field(f"{at}.subjectId", f"{subject_id} is a flow you cannot read: adding one needs flows:read")
            if any(m["kind"] == kind and m["subjectId"].lower() == subject_id.lower() for m in out):
                raise TasksError.invalid_field(f"{at}.subjectId", f"{subject_id} is listed twice")
            out.append({"projectId": project_id, "kind": kind, "subjectId": subject_id, "role": role})
        return out

    async def get_members(self, caller: TasksCaller, ref: Any) -> Record:
        access = await self._access(caller)
        ctx = await self._project(access, ref, "viewer")
        return await self._member_views(ctx["members"])

    async def _member_views(self, members: list[Record]) -> Record:
        names = await self._names([m["subjectId"] for m in members if m["kind"] == "user"])
        flows = await self._flow_names([m["subjectId"] for m in members if m["kind"] == "flow"])

        def name_of(m: Record) -> str:
            if m["kind"] == "user":
                return names.get(m["subjectId"], m["subjectId"])
            return flows.get(m["subjectId"], m["subjectId"]) if m["kind"] == "flow" else m["subjectId"]

        items = [{"kind": m["kind"], "subjectId": m["subjectId"], "name": name_of(m), "role": m["role"]} for m in members]
        return {"items": items, "total": len(items)}

    async def set_members(self, caller: TasksCaller, ref: Any, input_: Any) -> Record:
        access = await self._access(caller)
        ctx = await self._project(access, ref, "admin")
        members = await self._member_list(input_, ctx["project"]["id"], "members", access, ctx["members"])
        if not any(m["role"] == "admin" and m["kind"] != "flow" for m in members):
            raise TasksError.invalid_field("members", "a project needs at least one admin (a person or a group)")
        await self.store.replace_members(ctx["project"]["id"], members, self._stamp())
        self._restricted.clear()
        await self._audit(access, "project.members", ctx["project"]["key"])
        await self._emit("task:project-changed", access, {**ctx, "members": members}, {"fields": ["members"]})
        # A flow taken out of the members no longer reads the project: its runs that wait for a task there stop with ``forbidden``
        for gone in [m for m in ctx["members"] if m["kind"] == "flow" and not any(n["kind"] == "flow" and n["subjectId"] == m["subjectId"] for n in members)]:
            await self._end_flow_waits(gone["subjectId"], ctx["project"]["key"])
        return await self._member_views(members)

    # ------------------------------------------------------------------ workflow

    async def list_statuses(self, caller: TasksCaller, ref: Any) -> Record:
        access = await self._access(caller)
        ctx = await self._project(access, ref, "viewer")
        items = [self._status_view(s) for s in await self.store.list_statuses(ctx["project"]["id"])]
        return {"items": items, "total": len(items)}

    def _status_name(self, value: Any, existing: list[Record], except_id: Optional[str] = None) -> str:
        name = self._text(value, "name", LIMITS["statusName"], 1)
        if any(s["id"] != except_id and s["name"].lower() == name.lower() for s in existing):
            raise TasksError.name_taken("name", name)
        return name

    async def add_status(self, caller: TasksCaller, ref: Any, input_: Any) -> Record:
        access = await self._access(caller)
        ctx = await self._project(access, ref, "admin")
        body = self._body_of(input_)
        existing = await self.store.list_statuses(ctx["project"]["id"])
        if len(existing) >= LIMITS["statusesPerProject"]:
            raise TasksError.invalid_field("statuses", f"a project has at most {LIMITS['statusesPerProject']} statuses")
        status: Record = {
            "id": str(uuid.uuid4()),
            "projectId": ctx["project"]["id"],
            "name": self._status_name(body.get("name"), existing),
            "category": self._one_of(body.get("category"), "category", CATEGORIES),
            "position": max(s["position"] for s in existing) + 1 if existing else 0,
            "color": self._color(body.get("color"), "color"),
        }
        await self.store.insert_status(status, self._stamp())
        await self._emit("task:project-changed", access, ctx, {"fields": ["statuses"]})
        return self._status_view(status)

    async def _status_of(self, ctx: Record, id_: str) -> Record:
        all_ = await self.store.list_statuses(ctx["project"]["id"])
        status = next((s for s in all_ if s["id"] == id_), None)
        if not status:
            raise TasksError.not_found()
        return {"status": status, "all": all_}

    async def update_status(self, caller: TasksCaller, ref: Any, id_: str, input_: Any) -> Record:
        access = await self._access(caller)
        ctx = await self._project(access, ref, "admin")
        body = self._body_of(input_)
        found = await self._status_of(ctx, id_)
        status, all_ = found["status"], found["all"]
        nxt = dict(status)
        if "name" in body:
            nxt["name"] = self._status_name(body["name"], all_, status["id"])
        if "color" in body:
            nxt["color"] = self._color(body["color"], "color")
        completed = "keep"
        if "category" in body:
            nxt["category"] = self._one_of(body["category"], "category", CATEGORIES)
            if nxt["category"] != status["category"]:
                if change_category_problem(all_, status["id"], nxt["category"]):
                    raise TasksError.last_of_category("last_of_category", "a project keeps at least one todo and one done status")
                # Any change of category bumps the versions of the tasks; only a change into or out of done sets or clears ``completedAt``
                completed = "set" if nxt["category"] == "done" else ("clear" if status["category"] == "done" else "bump")
        await self.store.update_status(nxt, completed, self._stamp())
        await self._emit("task:project-changed", access, ctx, {"fields": ["statuses"]})
        return self._status_view(nxt)

    async def delete_status(self, caller: TasksCaller, ref: Any, id_: str, move_to: Any) -> None:
        access = await self._access(caller)
        ctx = await self._project(access, ref, "admin")
        found = await self._status_of(ctx, id_)
        status, all_ = found["status"], found["all"]
        target = move_to if isinstance(move_to, str) else None
        problem = delete_status_problem(all_, id_, target)
        if problem == "last_of_category":
            raise TasksError.last_of_category(problem, "a project keeps at least one todo and one done status")
        if problem:
            raise TasksError.invalid_field("moveTo", "moveTo is required: the status the tasks go to" if problem == "move_to_required"
                                           else "moveTo must be another status" if problem == "move_to_same" else "moveTo is not a status of this project")
        to = next(s for s in all_ if s["id"] == target)
        if status["category"] == "done" and to["category"] != "done":
            completed = "clear"
        elif status["category"] != "done" and to["category"] == "done":
            completed = "set"
        else:
            completed = "keep"
        moved = await self._guard_status(lambda: self.store.delete_status(ctx["project"]["id"], id_, to["id"], completed, self._stamp()))
        # Every task the delete moved is a move like any other, then the project changed
        await self._emit_many("task:moved", access, ctx, [{"task": t, "fields": ["status"], "move": {"from": status, "to": to}} for t in moved])
        await self._emit("task:project-changed", access, ctx, {"fields": ["statuses"]})

    async def order_statuses(self, caller: TasksCaller, ref: Any, input_: Any) -> Record:
        access = await self._access(caller)
        ctx = await self._project(access, ref, "admin")
        body = self._body_of(input_)
        lst = input_ if isinstance(input_, list) else body.get("ids")
        all_ = await self.store.list_statuses(ctx["project"]["id"])
        if not isinstance(lst, list) or any(not isinstance(x, str) for x in lst) or len(lst) != len(all_) or not _same_list(lst, [s["id"] for s in all_]):
            raise TasksError.invalid_field("ids", "ids must list every status of the project once, in the new order")
        await self.store.reorder_statuses(ctx["project"]["id"], lst, self._stamp())
        await self._emit("task:project-changed", access, ctx, {"fields": ["statuses"]})
        return await self.list_statuses(caller, ref)

    # ------------------------------------------------------------------ labels

    async def list_labels(self, caller: TasksCaller, ref: Any) -> Record:
        access = await self._access(caller)
        ctx = await self._project(access, ref, "viewer")
        items = [self._label_view(x) for x in await self.store.list_labels(ctx["project"]["id"])]
        return {"items": items, "total": len(items)}

    def _label_name(self, value: Any, existing: list[Record], except_id: Optional[str] = None) -> str:
        name = self._text(value, "name", LIMITS["labelName"], 1)
        if any(x["id"] != except_id and x["name"].lower() == name.lower() for x in existing):
            raise TasksError.name_taken("name", name)
        return name

    async def add_label(self, caller: TasksCaller, ref: Any, input_: Any) -> Record:
        access = await self._access(caller)
        ctx = await self._project(access, ref, "admin")
        body = self._body_of(input_)
        existing = await self.store.list_labels(ctx["project"]["id"])
        if len(existing) >= LIMITS["labelsPerProject"]:
            raise TasksError.invalid_field("labels", f"a project has at most {LIMITS['labelsPerProject']} labels")
        label: Record = {"id": str(uuid.uuid4()), "projectId": ctx["project"]["id"], "name": self._label_name(body.get("name"), existing), "color": self._color(body.get("color"), "color")}
        await self.store.insert_label(label, self._stamp())
        await self._emit("task:project-changed", access, ctx, {"fields": ["labels"]})
        return self._label_view(label)

    async def update_label(self, caller: TasksCaller, ref: Any, id_: str, input_: Any) -> Record:
        access = await self._access(caller)
        ctx = await self._project(access, ref, "admin")
        body = self._body_of(input_)
        existing = await self.store.list_labels(ctx["project"]["id"])
        label = next((x for x in existing if x["id"] == id_), None)
        if not label:
            raise TasksError.not_found()
        nxt = dict(label)
        if "name" in body:
            nxt["name"] = self._label_name(body["name"], existing, id_)
        if "color" in body:
            nxt["color"] = self._color(body["color"], "color")
        await self.store.update_label(nxt, self._stamp())
        await self._emit("task:project-changed", access, ctx, {"fields": ["labels"]})
        return self._label_view(nxt)

    async def delete_label(self, caller: TasksCaller, ref: Any, id_: str) -> None:
        access = await self._access(caller)
        ctx = await self._project(access, ref, "admin")
        if not any(x["id"] == id_ for x in await self.store.list_labels(ctx["project"]["id"])):
            raise TasksError.not_found()
        await self.store.delete_label(ctx["project"]["id"], id_)
        await self._emit("task:project-changed", access, ctx, {"fields": ["labels"]})

    # ================================================================== tasks

    async def _update_input(self, body: Record, ctx: Record, task: Optional[Record]) -> Record:
        """Parses and checks the fields of a write against the project; the lists are the final lists."""
        out: Record = {}
        if "title" in body:
            out["title"] = self._text(body["title"], "title", LIMITS["title"], 1)
        if "description" in body:
            out["description"] = self._text(body["description"], "description", LIMITS["description"], trim=False)
        if "priority" in body:
            out["priority"] = self._one_of(body["priority"], "priority", PRIORITIES)
        if "dueAt" in body:
            out["dueAt"] = self.resolve_due_at(body["dueAt"], "dueAt")
        if "startAt" in body:
            out["startAt"] = self.resolve_start_at(body["startAt"], "startAt")
        start = out["startAt"] if "startAt" in out else (task["startAt"] if task else None)
        due = out["dueAt"] if "dueAt" in out else (task["dueAt"] if task else None)
        if ("startAt" in out or "dueAt" in out) and start and due and start[:10] > due[:10]:
            raise TasksError.invalid_field("startAt", "startAt is after dueAt")
        if "statusId" in body:
            if not isinstance(body["statusId"], str):
                raise TasksError.invalid_field("statusId", "statusId must be a status of the project")
            statuses = await self.store.list_statuses(ctx["project"]["id"])
            if not any(s["id"] == body["statusId"] for s in statuses):
                raise TasksError.invalid_field("statusId", "statusId is not a status of this project")
            out["statusId"] = body["statusId"]
        if "assignees" in body:
            out["assignees"] = await self._people(body["assignees"], "assignees", ctx, LIMITS["assigneesPerTask"])
        if "labels" in body:
            if not isinstance(body["labels"], list) or any(not isinstance(x, str) for x in body["labels"]):
                raise TasksError.invalid_field("labels", "labels must be a list of label ids")
            ids = _unique(body["labels"])
            if len(ids) > LIMITS["labelsPerTask"]:
                raise TasksError.invalid_field("labels", f"a task has at most {LIMITS['labelsPerTask']} labels")
            known = {x["id"] for x in await self.store.list_labels(ctx["project"]["id"])}
            unknown = next((i for i in ids if i not in known), None)
            if unknown:
                raise TasksError.invalid_field("labels", f"{unknown} is not a label of this project")
            out["labels"] = ids
        if "parentId" in body:
            out["parentId"] = await self._parent_of(body["parentId"], ctx, task)
        return out

    async def _parent_of(self, value: Any, ctx: Record, task: Optional[Record]) -> Optional[str]:
        """A parent: a task of the same project that has no parent itself; a task that has subtasks cannot get one."""
        if value is None:
            return None

        def bad() -> TasksError:
            return TasksError.invalid_field("parentId", "parentId must be a task of this project that is not a subtask itself")

        parsed = parse_task_ref(value)
        if not parsed:
            raise bad()
        if parsed["kind"] == "id":
            parent = await self.store.get_task({"id": parsed["id"]})
        elif parsed["key"] == ctx["project"]["key"]:
            parent = await self.store.get_task({"projectId": ctx["project"]["id"], "number": parsed["number"]})
        else:
            parent = None
        if not parent or parent["projectId"] != ctx["project"]["id"] or parent["parentId"] is not None or (task and parent["id"] == task["id"]):
            raise bad()
        if task and await self.store.count_subtasks(task["id"]) > 0:
            raise TasksError.invalid_field("parentId", "a task that has subtasks cannot become a subtask")
        return parent["id"]

    async def create_task(self, caller: TasksCaller, input_: Any) -> Record:
        access = await self._access(caller)
        body = self._body_of(input_)
        ctx = await self._project(access, body.get("project"), "member")
        flow = access.get("flow")
        if not flow and ("source" in body or "sourceRef" in body) and not access["subject"]["admin"]:
            raise TasksError.forbidden(TASKS_PERMISSIONS["admin"])
        if "title" not in body:
            raise TasksError.invalid_field("title", "title is required")
        fields = await self._update_input(body, ctx, None)
        statuses = await self.store.list_statuses(ctx["project"]["id"])
        status = next((s for s in statuses if s["id"] == fields.get("statusId")), None) or default_status_of(statuses)
        if not status:
            raise TasksError.invalid_field("statusId", "the project has no status")
        now = self._stamp()
        id_ = str(uuid.uuid4())
        assignees = fields.get("assignees") or []
        mentions = [self._mention(id_, None, u, access, now) for u in await self._mentions_in(fields.get("description") or "", "description", ctx)]
        # A step of a flow says where the task came from: the flows plugin and the run (never what its config says)
        source = "flows" if flow else None if body.get("source") is None else self._text(body["source"], "source", 64, 1)
        if flow:
            await self._check_flow_limits(flow)
        source_ref = (flow.get("key") or flow.get("runId")) if flow else None if body.get("sourceRef") is None else self._text(body["sourceRef"], "sourceRef", 200, 1)
        # Only a step's own create (it has the key ``<runId>:<nodeId>:<visit>``) is looked up; a command or tool of a step has the bare run id
        once = bool(flow and flow.get("key"))
        task = await self._guard_status(lambda: self.store.create_task(
            {
                "id": id_,
                "projectId": ctx["project"]["id"],
                "title": fields["title"],
                "description": fields.get("description") or "",
                "statusId": status["id"],
                "priority": fields.get("priority") or "none",
                "reporterId": access["userId"] or (access["actorId"] if flow else None),
                "parentId": fields.get("parentId"),
                "dueAt": fields.get("dueAt"),
                "startAt": fields.get("startAt"),
                "completedAt": completed_at_after(None, status["category"], None, now),
                "source": source,
                "sourceRef": source_ref,
                "createdAt": now,
                "assignees": assignees,
                "labels": fields.get("labels") or [],
                "activity": [self._activity(id_, access, now, "created", None)],
                "watchers": _unique([*([access["userId"]] if access["userId"] else []), *assignees]),
                "mentions": mentions,
            },
            now,
            once,
        ))
        # The step ran before and made this task: it is answered again, nothing is published a second time
        if task.get("existed"):
            return await self._task_view(task)
        await self._emit("task:created", access, ctx, {"task": task})
        self._tell(access, ctx, task, lambda: {"assigned": assignees, "mentioned": [m["userId"] for m in mentions]}, {"excerpt": fields.get("description")}, f"v{task['version']}")
        return await self._task_view(task)

    async def get_task(self, caller: TasksCaller, ref: Any) -> Record:
        access = await self._access(caller)
        ctx = await self._task(access, ref, "viewer")
        view, watchers = await asyncio.gather(self._task_view(ctx["task"]), self.store.list_watchers(ctx["task"]["id"]))
        # A read never writes (spec section 17): the caller's mentions stay unread until ``POST /my-work/mentions/read``
        return {**view, "watching": bool(access["userId"]) and access["userId"] in watchers}

    async def update_task(self, caller: TasksCaller, ref: Any, input_: Any) -> Record:
        return await self._write_task(caller, ref, input_, True)

    async def update_task_latest(self, caller: TasksCaller, ref: Any, input_: Any) -> Record:
        """The same write without a version from the caller: for a terminal command or a tool, where nobody holds an older view of the task (it
        writes on the version it reads, and reads again when someone else wrote in between).  The routes keep ``expectedVersion``."""
        return await self._write_task(caller, ref, input_, False)

    async def _write_task(self, caller: TasksCaller, ref: Any, input_: Any, versioned: bool) -> Record:
        access = await self._access(caller)
        body = self._body_of(input_)
        attempt = 1
        while True:
            ctx = await self._task(access, ref, "member")
            expected = self._version(body.get("expectedVersion")) if versioned else ctx["task"]["version"]
            if ctx["task"]["version"] != expected:
                raise TasksError.conflict({"task": await self._task_view(ctx["task"])})
            # The four relative fields become the final lists, unless the body gives a full list itself
            rel = await self._relative_lists(body, ctx)
            fields = await self._update_input({**rel, **body}, ctx, ctx["task"])
            try:
                return await self._task_view(await self._apply_update(access, ctx, fields, expected))
            except TasksError as err:
                if versioned or attempt >= 3 or err.code != "conflict" or err.field:
                    raise
            attempt += 1

    async def _apply_update(self, access: Record, ctx: Record, fields: Record, expected_version: Optional[int], bulk: Optional[list[Record]] = None) -> Record:
        """Writes the changes of ``fields`` over the task: activity rows, ``completedAt`` and the place at the end of the column for a status change,
        mentions, watchers.  Nothing changed: nothing written."""
        task = ctx["task"]
        now = self._stamp()
        set_: Record = {}
        activity: list[Record] = []
        changed: list[str] = []

        def change(field: str, from_: Any, to: Any) -> None:
            changed.append(field)
            activity.append(self._activity(task["id"], access, now, "changed", field, from_, to))

        if "title" in fields and fields["title"] != task["title"]:
            set_["title"] = fields["title"]
            change("title", task["title"], fields["title"])
        new_mentions: list[str] = []
        status_move: Optional[Record] = None
        place: Optional[Record] = None
        if "description" in fields and fields["description"] != task["description"]:
            set_["description"] = fields["description"]
            change("description", _clip(task["description"]), _clip(fields["description"]))
            new_mentions = await self._mentions_in(fields["description"], "description", ctx, task["description"])
        if "priority" in fields and fields["priority"] != task["priority"]:
            set_["priority"] = fields["priority"]
            change("priority", task["priority"], fields["priority"])
        if "dueAt" in fields and fields["dueAt"] != task["dueAt"]:
            set_["dueAt"] = fields["dueAt"]
            change("dueAt", task["dueAt"], fields["dueAt"])
        if "startAt" in fields and fields["startAt"] != task["startAt"]:
            set_["startAt"] = fields["startAt"]
            change("startAt", task["startAt"], fields["startAt"])
        if "parentId" in fields and fields["parentId"] != task["parentId"]:
            set_["parentId"] = fields["parentId"]
            change("parent", task["parentId"], fields["parentId"])
        assignees: Optional[list[str]] = None
        if "assignees" in fields and not _same_list(fields["assignees"], task["assignees"]):
            assignees = fields["assignees"]
            names = await self._names([*task["assignees"], *fields["assignees"]])
            change("assignees", [{"id": i, "name": names.get(i)} for i in task["assignees"]], [{"id": i, "name": names.get(i)} for i in fields["assignees"]])
        labels: Optional[list[str]] = None
        if "labels" in fields and not _same_list(fields["labels"], task["labels"]):
            labels = fields["labels"]
            known = {x["id"]: x["name"] for x in await self.store.list_labels(ctx["project"]["id"])}
            change("labels", [{"id": i, "name": known.get(i)} for i in task["labels"]], [{"id": i, "name": known.get(i)} for i in fields["labels"]])
        if "statusId" in fields and fields["statusId"] != task["statusId"]:
            statuses = await self.store.list_statuses(ctx["project"]["id"])
            from_ = next((s for s in statuses if s["id"] == task["statusId"]), None)
            to = next((s for s in statuses if s["id"] == fields["statusId"]), None)
            if not to:
                raise TasksError.status_gone()
            set_["statusId"] = to["id"]
            place = {"statusId": to["id"]}
            set_["completedAt"] = completed_at_after(from_["category"] if from_ else "todo", to["category"], task["completedAt"], now)
            change("status", {"id": from_["id"], "name": from_["name"]} if from_ else None, {"id": to["id"], "name": to["name"]})
            status_move = {"from": from_, "to": to}
        if not changed:
            return task
        result = await self._guard_status(lambda: self.store.update_task(task["id"], {
            "expectedVersion": expected_version,
            "projectId": task["projectId"],
            "set": set_,
            "assignees": assignees,
            "labels": labels,
            "activity": activity,
            "watchers": assignees or [],
            "mentions": [self._mention(task["id"], None, u, access, now) for u in new_mentions],
            "place": place,
            "now": now,
        }))
        if not result["ok"]:
            if result["reason"] == "not_found":
                raise TasksError.not_found()
            raise TasksError.conflict({"task": await self._task_view(result["current"])})
        value = result["value"]
        # A change of status is a move, whichever way it was made; the other fields of the same write are an update
        if status_move:
            await self._emit("task:moved", access, ctx, {"task": value, "fields": ["status"], "move": status_move})
        others = [f for f in changed if f != "status"]
        if others:
            await self._emit("task:updated", access, ctx, {"task": value, "fields": others})

        async def situation() -> Record:
            # The watchers as they are after the write (a person just assigned is one)
            return {
                "assigned": [a for a in assignees if a not in task["assignees"]] if assignees is not None else None,
                "mentioned": new_mentions,
                "statusAudience": await self.store.list_watchers(task["id"]) if status_move else None,
            }

        note: Record = {
            "ctx": ctx,
            "task": value,
            "situation": situation,
            "content": {"excerpt": set_.get("description"), "statusName": status_move["to"]["name"] if status_move else None},
            "token": f"v{value['version']}",
        }
        if bulk is not None:
            bulk.append(note)
        else:
            self._tell(access, ctx, note["task"], note["situation"], note["content"], note["token"])
        return value

    async def delete_task(self, caller: TasksCaller, ref: Any, expected_version: Any) -> None:
        await self._remove_task(caller, ref, expected_version, True)

    async def delete_task_latest(self, caller: TasksCaller, ref: Any) -> None:
        """:meth:`delete_task` on the version it reads (a terminal command or a tool)."""
        await self._remove_task(caller, ref, None, False)

    async def _remove_task(self, caller: TasksCaller, ref: Any, expected_version: Any, versioned: bool) -> None:
        access = await self._access(caller)
        ctx = await self._task(access, ref, "admin")
        expected = self._version(expected_version) if versioned else ctx["task"]["version"]
        if ctx["task"]["version"] != expected:
            raise TasksError.conflict({"task": await self._task_view(ctx["task"])})
        result = await self.store.soft_delete_task(ctx["task"]["id"], expected, self._activity(ctx["task"]["id"], access, self._stamp(), "deleted", None), self._stamp())
        if not result["ok"]:
            if result["reason"] == "not_found":
                raise TasksError.not_found()
            raise TasksError.conflict({"task": await self._task_view(result["current"])})
        await self._audit(access, "task.delete", format_ref(ctx["project"]["key"], ctx["task"]["number"]))
        await self._emit("task:deleted", access, ctx, {"task": result["value"]})

    # ------------------------------------------------------------------ move

    async def _neighbour_id(self, value: Any, ctx: Record) -> Optional[str]:
        """A neighbour named in a move: ``KEY-n`` of this project or an id; anything else (or nothing) is no neighbour."""
        parsed = parse_task_ref(value)
        if not parsed:
            return None
        if parsed["kind"] == "id":
            return parsed["id"]
        if parsed["key"] != ctx["project"]["key"]:
            return None
        task = await self.store.get_task({"projectId": ctx["project"]["id"], "number": parsed["number"]})
        return task["id"] if task else None

    async def move_task(self, caller: TasksCaller, ref: Any, input_: Any) -> Record:
        access = await self._access(caller)
        ctx = await self._task(access, ref, "member")
        body = self._body_of(input_)
        statuses = await self.store.list_statuses(ctx["project"]["id"])
        to = next((s for s in statuses if s["id"] == body["statusId"]), None) if isinstance(body.get("statusId"), str) else None
        if not to:
            raise TasksError.invalid_field("statusId", "statusId must be a status of this project")
        moved = await self._place(access, ctx, statuses, to, await self._neighbour_id(body.get("before"), ctx), await self._neighbour_id(body.get("after"), ctx))
        return await self._task_view(moved)

    async def _place(self, access: Record, ctx: Record, statuses: list[Record], to: Record, before: Optional[str], after: Optional[str]) -> Record:
        """Puts the task in a status at a place: the store reads the neighbours and plans the rank inside the write (renumbering the column on a
        tie), without a version check."""
        task = ctx["task"]
        now = self._stamp()
        set_: Record = {}
        activity: list[Record] = []
        fields = ["rank"]
        if to["id"] != task["statusId"]:
            from_ = next((s for s in statuses if s["id"] == task["statusId"]), None)
            set_["statusId"] = to["id"]
            set_["completedAt"] = completed_at_after(from_["category"] if from_ else "todo", to["category"], task["completedAt"], now)
            activity.append(self._activity(task["id"], access, now, "changed", "status", {"id": from_["id"], "name": from_["name"]} if from_ else None, {"id": to["id"], "name": to["name"]}))
            fields = ["status"]
        result = await self._guard_status(lambda: self.store.update_task(task["id"], {
            "projectId": task["projectId"], "set": set_, "place": {"statusId": to["id"], "before": before, "after": after}, "activity": activity, "watchers": [], "mentions": [], "now": now}))
        if not result["ok"]:
            raise TasksError.not_found()
        value = result["value"]
        await self._emit("task:moved", access, ctx, {"task": value, "fields": fields, "move": {"from": next((s for s in statuses if s["id"] == task["statusId"]), None), "to": to}})
        if to["id"] != task["statusId"]:
            async def situation() -> Record:
                return {"statusAudience": await self.store.list_watchers(task["id"])}

            self._tell(access, ctx, value, situation, {"statusName": to["name"]}, f"v{value['version']}")
        return value

    # ------------------------------------------------------------------ bulk

    async def bulk(self, caller: TasksCaller, input_: Any) -> Record:
        access = await self._access(caller)
        body = self._body_of(input_)
        refs = body.get("refs")
        if not isinstance(refs, list) or len(refs) == 0 or any(not isinstance(r, str) for r in refs):
            raise TasksError.invalid_field("refs", "refs must be a list of task refs")
        if len(refs) > LIMITS["bulkRefs"]:
            raise TasksError.invalid_field("refs", f"refs has at most {LIMITS['bulkRefs']} tasks")
        set_ = self._body_of(body.get("set"))
        allowed = ("statusId", "priority", "addAssignees", "removeAssignees", "addLabels", "removeLabels", "dueAt")
        # What the body says besides these changes is ignored, like every unknown field
        if not any(key in set_ for key in allowed):
            raise TasksError.invalid_field("set", "set must name at least one change")
        # The shape of the change is checked once, whatever the tasks
        if "priority" in set_:
            self._one_of(set_["priority"], "set.priority", PRIORITIES)
        # Resolved once for the whole request, so every task gets the same day even across midnight
        due_at = self.resolve_due_at(set_["dueAt"], "set.dueAt") if "dueAt" in set_ else None
        if "statusId" in set_ and not isinstance(set_["statusId"], str):
            raise TasksError.invalid_field("set.statusId", "statusId must be a status id")
        for f in ("addAssignees", "removeAssignees", "addLabels", "removeLabels"):
            if f in set_ and (not isinstance(set_[f], list) or any(not isinstance(x, str) for x in set_[f])):
                raise TasksError.invalid_field(f"set.{f}", f"{f} must be a list")
        results: list[Record] = []
        # What each task would have told: one notification per person for the whole request, sent when it is done
        notes: list[Record] = []
        try:
            for ref in _unique(refs):
                results.append(await self._bulk_item(access, ref, set_, due_at, "dueAt" in set_, notes))
        finally:
            # Whatever happened to the last item, the people the earlier items touched are told (once each)
            self._tell_bulk(access, notes, str(uuid.uuid4()))
        return {"results": results, "succeeded": sum(1 for r in results if r["ok"]), "failed": sum(1 for r in results if not r["ok"])}

    async def _bulk_item(self, access: Record, ref: str, set_: Record, due_at: Any, has_due: bool, notes: list[Record]) -> Record:
        """One task of a bulk request, applied to the task as it is now: a version conflict (someone wrote between the read and the write) re-reads the task and
        applies the change once more; a second conflict is the item's result ``conflict``.  Anything unexpected is ``internal`` (logged, nothing of it in the answer)."""
        attempt = 0
        while True:
            attempt += 1
            try:
                # Each task is checked on its own: visible, writable, in a project that takes the change
                ctx = await self._task(access, ref, "member")
                patch: Record = dict(await self._relative_lists(set_, ctx))
                for key in ("statusId", "priority"):
                    if key in set_:
                        patch[key] = set_[key]
                if has_due:
                    patch["dueAt"] = due_at
                fields = await self._update_input(patch, ctx, ctx["task"])
                done = await self._apply_update(access, ctx, fields, ctx["task"]["version"], notes)
                return {"ref": ref, "ok": True, "task": await self._task_view(done)}
            except TasksError as err:
                if err.code == "conflict" and attempt < 2:
                    continue
                entry: Record = {"ref": ref, "ok": False, "error": err.code, "message": err.message}
                if err.field:
                    entry["field"] = err.field
                return entry
            except Exception as err:  # noqa: BLE001
                if self.logger is not None:
                    self.logger.warning(f"tasks: bulk change of {ref}: {type(err).__name__}: {err}", exc_info=True)
                return {"ref": ref, "ok": False, "error": "internal"}

    async def _relative_lists(self, set_: Record, ctx: Record) -> Record:
        """``addAssignees``, ``removeAssignees``, ``addLabels`` and ``removeLabels`` of a write (a bulk ``set``, a terminal command's edit) as the
        final lists of the task: people by id or name, labels by id or name; the people added must be able to see the project."""
        out: Record = {}
        for f in ("addAssignees", "removeAssignees", "addLabels", "removeLabels"):
            if f in set_ and (not isinstance(set_[f], list) or any(not isinstance(x, str) for x in set_[f])):
                raise TasksError.invalid_field(f, f"{f} must be a list")
        if "addAssignees" in set_ or "removeAssignees" in set_:
            remove_ids = await self._resolve_names(set_.get("removeAssignees") or [], ctx["task"]["assignees"])
            add = await self._people(set_["addAssignees"], "addAssignees", ctx, LIMITS["assigneesPerTask"]) if set_.get("addAssignees") else []
            out["assignees"] = _unique([*[a for a in ctx["task"]["assignees"] if a not in remove_ids], *add])
        if "addLabels" in set_ or "removeLabels" in set_:
            known = await self.store.list_labels(ctx["project"]["id"])

            def pick(lst: Any) -> list[str]:
                return [next((x["id"] for x in known if x["id"] == v or x["name"].lower() == v.lower()), v) for v in (lst or [])]

            remove = pick(set_.get("removeLabels"))
            out["labels"] = _unique([*[x for x in ctx["task"]["labels"] if x not in remove], *pick(set_.get("addLabels"))])
        return out

    async def _resolve_names(self, names: list[str], among: list[str]) -> list[str]:
        users = await self._users_by_any_id()
        out: list[str] = []
        for n in names:
            if n in among:
                out.append(n)
            else:
                out.append(next((u["id"] for u in users.values() if u["name"].lower() == n.lower()), n))
        return _unique(out)

    # ------------------------------------------------------------------ lists

    @staticmethod
    def _parse_sort(value: Any) -> Record:
        if value is None or value == "":
            return {"field": "updated", "desc": True}
        if not isinstance(value, str):
            raise TasksError.invalid_field("sort", "sort must be text")
        desc = value.startswith("-")
        field = value[1:] if desc else value
        if field not in TASK_SORT_FIELDS:
            raise TasksError.invalid_field("sort", f"sort must be one of {', '.join(TASK_SORT_FIELDS)}, with a leading - for descending")
        return {"field": field, "desc": desc}

    async def _person_filter(self, value: Any, field: str, access: Record) -> str:
        """A person named in a filter: ``me``, an id or a name; someone unknown matches nobody (the same answer as a person without tasks)."""
        if not isinstance(value, str) or not value:
            raise TasksError.invalid_field(field, f"{field} must be me, an id or a name")
        if value == "me":
            return access["userId"] or NIL_ID
        users = await self._users_by_any_id()
        if value in users:
            return value
        found = next((u["id"] for u in users.values() if u["name"].lower() == value.lower()), None)
        if found:
            return found
        return NIL_ID if self._directory() else value

    def _day_bounds(self) -> Record:
        b = day_bounds(self._now(), self.time_zone)
        return {"startOfToday": b["startOfToday"], "endOfToday": b["endOfToday"], "endOfWeek": b["endOfWeek"]}

    async def list_tasks(self, caller: TasksCaller, query: Optional[Record] = None) -> Record:
        query = query or {}
        access = await self._access(caller)
        paging = paging_of(query)
        sort = self._parse_sort(query.get("sort"))
        q: Record = {"scope": access["scope"], "sort": sort, "paging": paging, **self._day_bounds()}
        project_id: Optional[str] = None
        if query.get("project") is not None and query.get("project") != "":
            project_id = (await self._project(access, query["project"], "viewer"))["project"]["id"]
        if project_id:
            q["projectId"] = project_id

        def string(name: str) -> Optional[str]:
            v = query.get(name)
            if v is None or v == "":
                return None
            if not isinstance(v, str):
                raise TasksError.invalid_field(name, f"{name} must be text")
            return v

        status = string("status")
        if status:
            q["statusId" if _UUID36.fullmatch(status) else "statusName"] = status
        category = string("category")
        if category:
            q["category"] = self._one_of(category, "category", [*CATEGORIES, "open"])
        priority = string("priority")
        if priority:
            q["priority"] = self._one_of(priority, "priority", PRIORITIES)
        due = string("due")
        if due:
            q["due"] = self._one_of(due, "due", ["overdue", "today", "week", "none"])
        if string("assignee"):
            q["assigneeId"] = await self._person_filter(string("assignee"), "assignee", access)
        if string("reporter"):
            q["reporterId"] = await self._person_filter(string("reporter"), "reporter", access)
        label = string("label")
        if label:
            q["labelId" if _UUID36.fullmatch(label) else "labelName"] = label
        parent = string("parent")
        if parent:
            q["parentId"] = "none" if parent == "none" else (await self._task(access, parent, "viewer"))["task"]["id"]
        text = string("q")
        if text:
            q["q"] = text[:200]
            ref = parse_task_ref(text.strip())
            if ref and ref["kind"] == "ref":
                q["qRef"] = {"key": ref["key"], "number": ref["number"]}

        async def run() -> Record:
            page = await self.store.list_tasks(q)
            return {"total": page["total"], "items": await self._task_views(page["items"])}

        cache = self.cache
        if cache is None:
            return await run()
        # The key says who asks and what: the answer depends on the caller's projects and on ``assignee=me``; one project's writes drop its lists, any write the cross-project ones
        # The days are part of the key: after midnight in the tasks time zone the same question has another answer
        digest = hashlib.sha256(json.dumps([access["identity"], q], sort_keys=True, default=_json_default).encode()).hexdigest()[:40]
        return await cache.get_or_create(f"list:{digest}", run, CliCacheOptions(ttl=LIST_CACHE_SECONDS, tags=[f"project:{project_id}" if project_id else "lists"]))

    def _my_work_query(self, access: Record, limit: int) -> Record:
        return {"userId": access["userId"] or NIL_ID, "scope": access["scope"], "limit": limit, "dueBefore": day_bounds(self._now(), self.time_zone)["dueBefore"]}

    # ------------------------------------------------------------------ the board

    async def board(self, caller: TasksCaller, ref: Any) -> Record:
        access = await self._access(caller)
        ctx = await self._project(access, ref, "viewer")

        async def run() -> Record:
            statuses, columns = await asyncio.gather(self.store.list_statuses(ctx["project"]["id"]), self.store.board(ctx["project"]["id"], LIMITS["boardPageSize"]))
            by_status = {c["statusId"]: c for c in columns}
            views = await self._task_views([i for c in columns for i in c["items"]])
            by_id = {v["id"]: v for v in views}
            return {
                "project": {"id": ctx["project"]["id"], "key": ctx["project"]["key"], "name": ctx["project"]["name"], "archived": ctx["project"]["archivedAt"] is not None, "version": ctx["project"]["version"]},
                "statuses": [{**self._status_view(s), "total": by_status[s["id"]]["total"] if s["id"] in by_status else 0, "items": [by_id[i["id"]] for i in (by_status[s["id"]]["items"] if s["id"] in by_status else [])]} for s in statuses],
            }

        return await self._cached(f"board:{ctx['project']['id']}", ctx["project"]["id"], run)

    async def board_page(self, caller: TasksCaller, ref: Any, status_id: str, query: Optional[Record] = None) -> Record:
        access = await self._access(caller)
        ctx = await self._project(access, ref, "viewer")
        base = paging_of({"size": LIMITS["boardPageSize"], **(query or {})})
        status = next((s for s in await self.store.list_statuses(ctx["project"]["id"]) if s["id"] == status_id), None)
        if not status:
            raise TasksError.not_found()

        async def run() -> Record:
            page = await self.store.board_page(ctx["project"]["id"], status_id, base)
            return {"total": page["total"], "items": await self._task_views(page["items"])}

        return await self._cached(f"boardpage:{ctx['project']['id']}:{status_id}:{base.page}:{base.size}", ctx["project"]["id"], run)

    async def _cached(self, key: str, project_id: str, run: Callable[[], Awaitable[Any]]) -> Any:
        if self.cache is None:
            return await run()
        return await self.cache.get_or_create(key, run, CliCacheOptions(ttl=LIST_CACHE_SECONDS, tags=[f"project:{project_id}"]))

    # ------------------------------------------------------------------ comments, activity, watching

    @staticmethod
    def _comment_view(c: Record, names: dict[str, str]) -> Record:
        return {
            "id": c["id"], "taskId": c["taskId"], "author": {"id": c["authorId"], "name": names.get(c["authorId"], c["authorId"])}, "body": None if c["deletedAt"] else c["body"],
            "editedAt": c["editedAt"], "deletedAt": c["deletedAt"], "createdAt": c["createdAt"], "updatedAt": c["updatedAt"],
        }

    async def list_comments(self, caller: TasksCaller, ref: Any, query: Optional[Record] = None) -> Record:
        access = await self._access(caller)
        ctx = await self._task(access, ref, "viewer")
        page = await self.store.list_comments(ctx["task"]["id"], paging_of(query or {}))
        names = await self._names([c["authorId"] for c in page["items"]])
        return {"total": page["total"], "items": [self._comment_view(c, names) for c in page["items"]]}

    async def add_comment(self, caller: TasksCaller, ref: Any, input_: Any) -> Record:
        access = await self._access(caller)
        ctx = await self._task(access, ref, "member")
        body = self._body_of(input_)
        text = self._text(body.get("body"), "body", LIMITS["comment"], 1, trim=False)
        if not text.strip():
            raise TasksError.invalid_field("body", "body is required")
        now = self._stamp()
        id_ = str(uuid.uuid4())
        mentions = [self._mention(ctx["task"]["id"], id_, u, access, now) for u in await self._mentions_in(text, "body", ctx)]
        comment: Record = {"id": id_, "taskId": ctx["task"]["id"], "authorId": access["actorId"], "body": text, "editedAt": None, "deletedAt": None, "createdAt": now, "updatedAt": now,
                           **({"sourceRef": access["flow"]["key"]} if access.get("flow") and access["flow"].get("key") else {})}
        # A retried step of a flow finds the comment it wrote (same key): the task is not told twice
        earlier = await self.store.insert_comment(comment, self._activity(ctx["task"]["id"], access, now, "commented", None), mentions, [])
        if earlier:
            return self._comment_view(earlier, await self._names([earlier["authorId"]]))
        await self._emit("task:commented", access, ctx, {"task": ctx["task"], "comment": {"id": id_, "action": "added"}})

        async def situation() -> Record:
            return {"mentioned": [m["userId"] for m in mentions], "commentAudience": _unique([*await self.store.list_watchers(ctx["task"]["id"]), *ctx["task"]["assignees"]])}

        self._tell(access, ctx, ctx["task"], situation, {"excerpt": text}, comment["id"])
        return self._comment_view(comment, await self._names([comment["authorId"]]))

    async def _comment_of(self, ctx: Record, id_: str) -> Record:
        comment = await self.store.get_comment(id_)
        if not comment or comment["taskId"] != ctx["task"]["id"] or comment["deletedAt"]:
            raise TasksError.not_found()
        return comment

    async def edit_comment(self, caller: TasksCaller, ref: Any, comment_id: str, input_: Any) -> Record:
        access = await self._access(caller)
        ctx = await self._task(access, ref, "member")
        comment = await self._comment_of(ctx, comment_id)
        # Everyone edits their own comments; nobody edits another's
        if comment["authorId"] != access["actorId"]:
            raise TasksError.forbidden("to edit only your own comments")
        body = self._body_of(input_)
        text = self._text(body.get("body"), "body", LIMITS["comment"], 1, trim=False)
        if not text.strip():
            raise TasksError.invalid_field("body", "body is required")
        now = self._stamp()
        mentions = [self._mention(ctx["task"]["id"], comment["id"], u, access, now) for u in await self._mentions_in(text, "body", ctx, comment["body"])]
        updated = await self.store.update_comment(comment["id"], {"body": text, "editedAt": now}, self._activity(ctx["task"]["id"], access, now, "comment_edited", None), mentions, now)
        if not updated:
            raise TasksError.not_found()
        await self._emit("task:commented", access, ctx, {"task": ctx["task"], "comment": {"id": comment["id"], "action": "edited"}})
        self._tell(access, ctx, ctx["task"], lambda: {"mentioned": [m["userId"] for m in mentions]}, {"excerpt": text}, comment["id"])
        return self._comment_view(updated, await self._names([updated["authorId"]]))

    async def delete_comment(self, caller: TasksCaller, ref: Any, comment_id: str) -> None:
        access = await self._access(caller)
        ctx = await self._task(access, ref, "member")
        comment = await self._comment_of(ctx, comment_id)
        # The author, or an admin of the project, deletes a comment
        if comment["authorId"] != access["actorId"] and not role_at_least(ctx["role"], "admin"):
            raise TasksError.forbidden("the project role admin to delete the comments of others")
        now = self._stamp()
        await self.store.update_comment(comment["id"], {"deletedAt": now}, self._activity(ctx["task"]["id"], access, now, "comment_deleted", None), [], now)
        await self._emit("task:commented", access, ctx, {"task": ctx["task"], "comment": {"id": comment["id"], "action": "deleted"}})

    async def get_comment(self, caller: TasksCaller, ref: Any, comment_id: str) -> Record:
        """One comment of a task (what a flow's trigger hands to its run)."""
        access = await self._access(caller)
        ctx = await self._task(access, ref, "viewer")
        comment = await self._comment_of(ctx, comment_id)
        return self._comment_view(comment, await self._names([comment["authorId"]]))

    async def flow_member_role(self, caller: TasksCaller, project_key: str) -> Optional[str]:
        """The role a flow has in a project as a member of it (``None`` when it is not in the members list, whatever ``tasks:admin`` would give it, and
        when the project is hidden from it): the rule of ``trigger.task``, which fires only for projects the flow is a member of."""
        access = await self._access(caller)
        try:
            ctx = await self._project(access, project_key, "viewer")
            return ctx["role"] if ctx["member"] else None
        except TasksError as err:
            if err.status == 404:
                return None
            raise

    async def list_activity(self, caller: TasksCaller, ref: Any, query: Optional[Record] = None) -> Record:
        access = await self._access(caller)
        ctx = await self._task(access, ref, "viewer")
        page = await self.store.list_activity(ctx["task"]["id"], paging_of(query or {}))
        names = await self._names([a["actorId"] for a in page["items"]])
        return {"total": page["total"], "items": [
            {"id": a["id"], "kind": a["kind"], "field": a["field"], "from": a["from"], "to": a["to"], "at": a["at"], "actor": {"id": a["actorId"], "name": names.get(a["actorId"], a["actorId"])}}
            for a in page["items"]]}

    async def watch(self, caller: TasksCaller, ref: Any, watching: bool) -> Record:
        access = await self._access(caller)
        ctx = await self._task(access, ref, "viewer")
        if not access["userId"]:
            raise TasksError.invalid_request("only a signed-in account can watch a task")
        if watching:
            await self.store.add_watchers(ctx["task"]["id"], [access["userId"]], self._stamp())
        else:
            await self.store.remove_watcher(ctx["task"]["id"], access["userId"])
        return {"watching": watching}

    # ------------------------------------------------------------------ people

    async def people_list(self, caller: TasksCaller, query: Optional[Record] = None) -> Record:
        query = query or {}
        access = await self._access(caller)
        if query.get("project") is None or query.get("project") == "":
            raise TasksError.invalid_field("project", "project is required")
        ctx = await self._project(access, query["project"], "viewer")
        paging = paging_of(query)
        directory = self._directory()
        needle = query["q"].strip().lower() if isinstance(query.get("q"), str) else ""
        if directory:
            users = [u for u in await self._directory_users(directory)
                     if not u["disabled"] and can_see_project(ctx["project"], ctx["members"], self._subject_of(u)) and (not needle or needle in u["name"].lower())]
            users.sort(key=lambda u: (u["name"].lower(), u["id"]))
        else:
            users = []
        return {"total": len(users), "items": [{"id": u["id"], "name": u["name"]} for u in users[paging.skip:paging.skip + paging.size]]}

    # ------------------------------------------------------------------ my work

    async def my_work_list(self, caller: TasksCaller, query: Optional[Record] = None) -> Record:
        query = query or {}
        access = await self._access(caller)
        paging = paging_of(query)
        kind = None if query.get("kind") is None or query.get("kind") == "" else str(query["kind"])
        own = list(MY_WORK_KINDS)
        if kind is not None and kind not in own and kind not in self.my_work.kinds():
            raise TasksError.invalid_field("kind", f"kind must be one of {', '.join([*own, *self.my_work.kinds()])}")
        q = self._my_work_query(access, paging.skip + paging.size)
        own_kinds = own if kind is None else [k for k in own if k == kind]
        rows: list[Record] = []
        for k in own_kinds:
            rows.extend(await self.store.my_work(k, q))
        task_items = await self._task_items(rows)
        counts = await self.store.my_work_counts(q) if access["userId"] else {"assigned": 0, "due": 0, "mentioned": 0, "watching": 0}
        provided = await self.my_work.collect(access["caller"], kind, q["limit"])
        items = sorted([*task_items, *provided["items"]], key=functools.cmp_to_key(compare_items))
        totals: Record = {**counts, **provided["totals"]}
        wanted = list(totals.keys()) if kind is None else [kind]
        return {
            "total": sum(totals.get(k, 0) for k in wanted),
            "totals": totals,
            "unavailable": provided["unavailable"],
            "items": items[paging.skip:paging.skip + paging.size],
        }

    async def _drop_counts(self, user_id: str) -> None:
        if self.cache is None:
            return
        try:
            await self.cache.delete_by_tag(f"mywork:{user_id}")
        except Exception as err:  # noqa: BLE001
            self._warn(f"tasks: dropping cached counts: {err}")

    async def my_work_count(self, caller: TasksCaller) -> Record:
        """The number of things waiting on the caller, for a menu badge: counts only, per kind (``assigned``, ``due``, ``mentioned``, ``watching`` and
        the kinds of the providers), and ``total``, what is waiting on them: assigned, mentioned and every provider's kinds (``due`` is a part of
        ``assigned`` and ``watching`` is only for information).  Cached for 10 seconds per person; any task write and the person's own reading of
        mentions drop it, so it follows what they do at once."""
        access = await self._access(caller)

        def day() -> Record:
            # The day is not cached: it must not be yesterday's after midnight
            return {"timeZone": self.time_zone, "today": day_bounds(self._now(), self.time_zone)["today"]}

        async def run() -> Record:
            q = self._my_work_query(access, 0)

            async def own_counts() -> Record:
                return await self.store.my_work_counts(q) if access["userId"] else {"assigned": 0, "due": 0, "mentioned": 0, "watching": 0}

            own, provided = await asyncio.gather(own_counts(), self.my_work.counts(caller))
            totals: Record = {**own, **provided["totals"]}
            waiting = own["assigned"] + own["mentioned"] + sum(provided["totals"].values())
            return {"total": waiting, "totals": totals, "unavailable": provided["unavailable"]}

        cache = self.cache
        if cache is None:
            return {**await run(), **day()}
        counts = await cache.get_or_create(f"mywork-count:{access['userId'] or 'system'}|{access['identity']}", run,
                                           CliCacheOptions(ttl=LIST_CACHE_SECONDS, tags=["lists", "mywork", *([f"mywork:{access['userId']}"] if access["userId"] else [])]))
        return {**counts, **day()}

    def _drop_provider_watches(self) -> None:
        for off in self._provider_watches:
            off()
        self._provider_watches.clear()

    def watch_providers(self) -> None:
        """The cached My work counts go when an event a provider named in ``invalidate_on`` is published (the flows plugin: the events that open or close
        an approval), on every copy.  Called when a provider is registered or removed and when the cache is set."""
        self._drop_provider_watches()
        cache = self.cache
        if cache is None:
            return
        for event_type in dict.fromkeys(self.my_work.invalidate_on()):
            self._provider_watches.append(cache.invalidate_on(event_type, lambda _e: ["mywork"], title="Drops the cached My work counts of the tasks plugin"))

    async def mark_mentions_read(self, caller: TasksCaller, input_: Any) -> Record:
        """Marks the caller's unread mentions read: ``{ refs: [<task ref or id>, ...] }`` (the id of a ``mentioned`` item of My work is its task's ref;
        ``ids`` is the same list under its old name) or ``{ all: true }`` (``{ ids: 'all' }`` too).  A task the caller cannot see is skipped.  Answers
        ``marked``, the number of the caller's mentions that changed, and the unread count now.  This is the only way mentions become read."""
        access = await self._access(caller)
        body = self._body_of(input_)
        lst = body["refs"] if "refs" in body else body.get("ids")
        all_ = body.get("all") is True or lst == "all"
        if not all_ and (not isinstance(lst, list) or len(lst) == 0 or any(not isinstance(x, str) for x in lst)):
            raise TasksError.invalid_field("refs", "refs must be a list of task refs, or { all: true }")
        if not all_ and len(lst) > LIMITS["bulkRefs"]:
            raise TasksError.invalid_field("refs", f"refs has at most {LIMITS['bulkRefs']} tasks")
        if not access["userId"]:
            raise TasksError.invalid_request("only a signed-in account has mentions")
        now = self._stamp()
        marked = 0
        if all_:
            marked = await self.store.mark_mentions_read(access["userId"], access["scope"], now)
        else:
            ids: list[str] = []
            for ref in _unique(lst):
                try:
                    ids.append((await self._task(access, ref, "viewer"))["task"]["id"])
                except TasksError:
                    pass
            if ids:
                marked = await self.store.mark_mentions_read(access["userId"], access["scope"], now, ids)
        await self._drop_counts(access["userId"])
        # Nothing changed: nothing to tell the person's other windows
        if marked and self._bus is not None:
            try:
                await self._bus.publish("task:mentions-read", {"actor": {"id": access["actorId"], "name": access["actorName"]}, "marked": marked}, CliEventAudience(user_ids=(access["userId"],)))
            except Exception as err:  # noqa: BLE001
                self._warn(f"tasks: publishing task:mentions-read: {err}")
        counts = await self.store.my_work_counts(self._my_work_query(access, 0))
        return {"marked": marked, "mentioned": counts["mentioned"]}

    # ------------------------------------------------------------------ the daily reminders

    async def send_due_reminders(self) -> Record:
        """The daily reminders (spec section 17): each person gets one digest, "2 tasks are due tomorrow, 1 is overdue" (key
        ``tasks.reminders:<user>:<day>``, linking to My work), made of the open tasks they are assigned that are due tomorrow and those that became
        overdue in the last 7 days ("tomorrow" and "today" are days of the tasks time zone).  Only people who can see the project now, are enabled
        and hold ``tasks:use`` are told, and only for the kinds that are on.  The digest of an earlier day is resolved, and so is the one of a person
        with nothing left to say.  Runs once per day per deployment: the copy of the server that inserts the day into the reminder runs does the work,
        the others skip it.  Without the notifications service or the users plugin nobody is told."""
        result: Record = {"checked": 0, "due": 0, "overdue": 0, "notified": 0, "skipped": False}
        if not self.notifier.available:
            return result
        kinds = [k for k in ("due", "overdue") if self.notifier.enabled(k)]
        if not kinds:
            return result
        now = self._now()
        w = reminder_windows(now, self.time_zone)
        if not await self.store.claim_reminder_run(w["today"], _iso(now)):
            return {**result, "skipped": True}
        try:
            await self.store.prune_reminder_runs(_iso(now - timedelta(days=REMINDER_RUNS_DAYS)))
        except Exception as err:  # noqa: BLE001
            self._warn(f"tasks: removing old reminder runs: {err}")
        users = await self.notifier.directory()
        bounds = self._day_bounds()
        projects: dict[str, Optional[Record]] = {}
        digests: dict[str, Record] = {}
        for kind, from_, to in (("due", w["startOfTomorrow"], w["startOfDayAfter"]), ("overdue", w["overdueFrom"], w["startOfToday"])):
            if kind not in kinds:
                continue
            page_no = 1
            while True:
                paging = PageRequest.of(page_no, 100)
                found = await self.store.list_tasks({"scope": {"all": True}, "category": "open", "dueFrom": from_, "dueTo": to, "sort": {"field": "due", "desc": False}, "paging": paging, **bounds})
                for row in found["items"]:
                    result["checked"] += 1
                    if not row["dueAt"] or reminder_kind(row["dueAt"], w) != kind or not row["assignees"]:
                        continue
                    if row["projectId"] not in projects:
                        project = await self.store.get_project({"id": row["projectId"]})
                        projects[row["projectId"]] = {"project": project, "members": await self.store.get_members(project["id"])} if project and not project["archivedAt"] else None
                    known = projects[row["projectId"]]
                    if not known:
                        continue
                    result[kind] += 1
                    task = {"ref": format_ref(known["project"]["key"], row["number"]), "taskId": row["id"], "title": row["title"]}
                    for target in await self.notifier.plan(known["project"], known["members"], {kind: row["assignees"]}, users):
                        digest = digests.setdefault(target["userId"], {"due": [], "overdue": []})
                        digest[kind].append(task)
                if page_no * 100 >= found["total"]:
                    break
                page_no += 1
        kept: list[str] = []
        for user_id, digest in digests.items():
            if self.notifier.send(reminder_digest_input(user_id, w["today"], digest)):
                kept.append(reminder_key(user_id, w["today"]))
                result["notified"] += 1
        try:
            service = self._notifications_fn() if self._notifications_fn else None
            if service is not None:
                service.resolve_missing(REMINDERS_KEY_PREFIX, kept)
        except Exception as err:  # noqa: BLE001
            self._warn(f"tasks: withdrawing old reminders: {err}")
        return result

    async def _task_items(self, rows: list[Record]) -> list[Record]:
        if not rows:
            return []
        views, projects = await asyncio.gather(self._task_views([r["task"] for r in rows]), self.store.get_projects(_unique(r["task"]["projectId"] for r in rows)))
        names = {p["id"]: p["name"] for p in projects}
        out: list[Record] = []
        for r, v in zip(rows, views):
            out.append({
                "kind": r["kind"],
                "id": v["ref"],
                "title": v["title"],
                "subtitle": f"{v['ref']} · {names.get(v['projectId'], v['projectKey'])}",
                "url": f"/x/tasks?task={v['ref']}",
                "dueAt": v["dueAt"],
                "priority": v["priority"],
                "state": v["status"]["name"],
                "source": "tasks",
                "createdAt": r.get("at") or v["createdAt"],
            })
        return out

    # ------------------------------------------------------------------ housekeeping

    async def cleanup(self) -> int:
        """Removes for good the tasks deleted more than ``deletedTaskDays`` ago.  Returns how many."""
        before = _iso(self._now() - timedelta(days=self.settings["deletedTaskDays"]))
        removed = await self.store.purge_deleted(before)
        # Flows deleted while this plugin was not listening leave their memberships behind: the daily cleanup removes them (never fails the cleanup)
        await self.prune_stale_flow_members()
        return removed

    @staticmethod
    def is_user_error(err: Any) -> bool:
        """Whether an error is the sort a caller made (a 400 of paging)."""
        return isinstance(err, (TasksError, PagingError))

    @staticmethod
    def holds(permissions: Optional[list[str]], permission: str) -> bool:
        """The permission check for a plugin that acts on the server's behalf."""
        return has_cli_permission(permissions, permission)


def compare_items(a: Record, b: Record) -> int:
    """The order of My work: the most urgent first, then the newest, then by kind and id."""
    w = _WEIGHT.get(b.get("priority") or "none", 0) - _WEIGHT.get(a.get("priority") or "none", 0)
    if w:
        return w
    if a["createdAt"] != b["createdAt"]:
        return 1 if a["createdAt"] < b["createdAt"] else -1
    if a["kind"] != b["kind"]:
        return -1 if a["kind"] < b["kind"] else 1
    return -1 if a["id"] < b["id"] else (1 if a["id"] > b["id"] else 0)
