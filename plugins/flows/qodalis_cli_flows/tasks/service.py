"""Tasks for people (contract section 7c): the step ``human.task`` creates one and the run waits for a signal; a person who matches the actors claims and
completes it, which signals the run with the outcome as its port."""

from __future__ import annotations

import asyncio
import uuid
from datetime import datetime, timezone
from typing import Any, Awaitable, Callable, Optional

from qodalis_cli_server_abstractions import CliEventAudience, ParameterValuesError, actors_empty, actors_match, check_parameter_values, cli_event_bus_with_source, has_cli_permission, validate_actors
from qodalis_cli_server_abstractions.paging import PagingError, parse_page_required

from ..console_page import FLOWS_CONSOLE_PAGE
from ..errors import FlowsError
from ..model import parse_duration
from ..store import FlowsStore, PageRequest, Record
from .model import outcomes_of

__all__ = ["ADMIN", "FlowTasksService", "TASKS_PERMISSION", "TaskDirectory", "users_directory"]

TASKS_PERMISSION = "flows:tasks"
ADMIN = "flows:admin"
SWEEP_SECONDS = 30.0
FLOWS_CONSOLE_MODULE = FLOWS_CONSOLE_PAGE["id"]


class TaskDirectory:
    """What the users plugin knows that tasks need: the groups of an account (``groups_of``) and, optionally, the ids of the enabled accounts named in
    ``users`` (ids or names) or members of ``groups`` (``resolve_people``)."""

    def __init__(self, groups_of: Callable[[str], Awaitable[list[str]]], resolve_people: Optional[Callable[[list[str], list[str]], Awaitable[list[str]]]] = None) -> None:
        self.groups_of = groups_of
        self.resolve_people = resolve_people


def users_directory(services: Any) -> Optional[TaskDirectory]:
    """The groups of an account and the people of users and groups, from the users plugin's service (``users``: its ``user_store``), or None without it."""
    users = services.get("users") if services is not None else None
    store = getattr(users, "user_store", None) if users is not None else None
    if store is None:
        return None

    async def groups_of(id_or_name: str) -> list[str]:
        user = await store.get_user(id_or_name)
        return list(getattr(user, "groups", None) or []) if user is not None else []

    async def resolve_people(names: list[str], groups: list[str]) -> list[str]:
        everyone = [u for u in await store.get_users() if not getattr(u, "disabled", False)]
        wanted: dict[str, None] = {}
        for name in names:
            user = next((u for u in everyone if u.id == name or u.name.lower() == name.lower()), None)
            if user is not None:
                wanted[user.id] = None
        lower = {g.lower() for g in groups}
        if lower:
            for u in everyone:
                if any(g.lower() in lower for g in (getattr(u, "groups", None) or [])):
                    wanted[u.id] = None
        return list(wanted)

    return TaskDirectory(groups_of, resolve_people)


def _text(value: Any, maximum: int) -> Optional[str]:
    return value[:maximum] if isinstance(value, str) and value != "" else None


def _notification_key(task_id: str) -> str:
    return f"flows:task:{task_id}"


def _permission_key(task_id: str) -> str:
    return f"flows:task:{task_id}:permission"


class FlowTasksService:
    def __init__(self, store: FlowsStore, signal: Callable[[str, str, int, dict[str, Any]], Awaitable[bool]], event_bus: Any, audit: Optional[Callable[[dict[str, Any]], Awaitable[None]]] = None,
                 notifications: Optional[Callable[[], Any]] = None, directory: Optional[Callable[[], Optional[TaskDirectory]]] = None, logger: Any = None,
                 clock: Optional[Callable[[], datetime]] = None) -> None:
        self.store, self.signal, self.audit_log, self.notifications, self.directory, self.logger = store, signal, audit, notifications, directory, logger
        self.clock = clock or (lambda: datetime.now(timezone.utc))
        self.bus = cli_event_bus_with_source(event_bus, "flows")
        self._task: Optional["asyncio.Task[None]"] = None

    # -- lifecycle ----------------------------------------------------------------------------------------------------------

    def start(self, sweep_seconds: float = SWEEP_SECONDS) -> None:
        """Starts the sweep: expiry and reminders."""
        if sweep_seconds > 0:
            async def loop() -> None:
                while True:
                    await asyncio.sleep(sweep_seconds)
                    try:
                        await self.sweep()
                    except asyncio.CancelledError:
                        raise
                    except Exception as err:  # noqa: BLE001
                        if self.logger is not None:
                            self.logger.warning("flows: sweeping tasks: %s", err)

            self._task = asyncio.ensure_future(loop())

    def dispose(self) -> None:
        if self._task is not None:
            self._task.cancel()
            self._task = None

    # -- helpers ------------------------------------------------------------------------------------------------------------

    def _now(self) -> str:
        moment = self.clock().astimezone(timezone.utc)
        return moment.strftime("%Y-%m-%dT%H:%M:%S.") + f"{moment.microsecond // 1000:03d}Z"

    @staticmethod
    def _require(caller: Any, permission: str) -> None:
        if not caller.can(permission):
            raise FlowsError.forbidden(permission)

    @staticmethod
    def _who(caller: Any) -> dict[str, str]:
        ident = caller.user_id or "system"
        return {"id": ident, "name": caller.user_name or ident}

    async def _groups_of(self, caller: Any) -> list[str]:
        directory = self.directory() if self.directory else None
        if directory is None or not caller.user_id or caller.user_id == "system":
            return []
        try:
            return await directory.groups_of(caller.user_id)
        except Exception as err:  # noqa: BLE001
            if self.logger is not None:
                self.logger.warning("flows: groups of %s: %s", caller.user_id, err)
            return []

    async def _candidate(self, caller: Any) -> dict[str, Any]:
        """What the caller is as an actor: id, name, groups and permissions (the system holds every permission)."""
        who = self._who(caller)
        permissions = caller.permissions if caller.permissions is not None else (["*"] if caller.can("*") else [])
        return {"userId": who["id"], "userName": who["name"], "groups": await self._groups_of(caller), "permissions": permissions}

    async def _mine_of(self, caller: Any) -> Record:
        c = await self._candidate(caller)
        keys: list[Record] = [{"kind": "user", "value": c["userId"].lower()}]
        if c["userName"].lower() != c["userId"].lower():
            keys.append({"kind": "user", "value": c["userName"].lower()})
        keys += [{"kind": "group", "value": g.lower()} for g in c["groups"]]
        for p in await self.store.open_task_permissions():
            if has_cli_permission(c["permissions"], p):
                keys.append({"kind": "permission", "value": p})
        return {"userId": c["userId"], "keys": keys}

    async def matches(self, caller: Any, actors: dict[str, Any]) -> bool:
        """Whether the caller is one of the actors (also used for who may start a flow)."""
        return actors_match(actors, await self._candidate(caller))

    async def _can_act(self, caller: Any, task: Record) -> bool:
        who = self._who(caller)
        if task["claimedBy"] and task["claimedBy"]["id"] == who["id"]:
            return True
        return actors_match(task["actors"], await self._candidate(caller))

    @staticmethod
    def _paging(query: dict[str, Any]) -> PageRequest:
        try:
            page, size = parse_page_required(query)
        except PagingError as err:
            raise FlowsError.invalid_field(err.field, str(err)) from None
        return PageRequest(page, size, (page - 1) * size)

    async def _audit(self, event: str, caller: Any, task: Record, details: str, properties: Optional[dict[str, Any]] = None) -> None:
        if self.audit_log is None:
            return
        try:
            name = self._who(caller)["name"]
            await self.audit_log({"event": event, "username": name, "actor": name, "target": f"task:{task['id']}", "details": details,
                                  "properties": {"taskId": task["id"], "runId": task["runId"], "flow": task["flowName"], **(properties or {})}})
        except Exception as err:  # noqa: BLE001
            if self.logger is not None:
                self.logger.warning("flows: audit failed: %s", err)

    async def _emit(self, event_type: str, task: Record, **extra: Any) -> None:
        await self.bus.publish(event_type, {"taskId": task["id"], "runId": task["runId"], "flowId": task["flowId"], "flowName": task["flowName"], "nodeId": task["nodeId"],
                                            "title": task["title"], **extra}, CliEventAudience(permission=TASKS_PERMISSION))

    async def _tell(self, task: Record, reminder: bool = False) -> None:
        """One notification for the people the actors name: the users and the members of the groups (resolved now) see it, nobody else; a second one, by the
        permission, for a permission actor.  Without a directory that can resolve people, by the permission of tasks."""
        notifications = self.notifications() if self.notifications else None
        if notifications is None:
            return
        try:
            base = {"kind": "flows.task", "severity": "warning" if reminder else "info", "title": f"{'Reminder: ' if reminder else ''}{task['title']}"[:200],
                    "message": (task["description"] or f"A task of the flow {task['flowName']} waits for you.")[:2000], "link": f"/x/{FLOWS_CONSOLE_MODULE}/tasks/{task['id']}",
                    "data": {"taskId": task["id"], "runId": task["runId"], "flow": task["flowName"]}}
            actors = task["actors"]
            users, groups, permission = actors.get("users") or [], actors.get("groups") or [], actors.get("permission")
            directory = self.directory() if self.directory else None
            resolve = directory.resolve_people if directory is not None else None
            if resolve is None:
                notifications.notify({**base, "key": _notification_key(task["id"]), "requiredPermission": permission or TASKS_PERMISSION})
                return
            if users or groups:
                ids = await resolve(users, groups)
                # A task for people who cannot be found is seen by nobody in the notifications; the task list still has it
                if ids:
                    notifications.notify({**base, "key": _notification_key(task["id"]), "requiredPermission": TASKS_PERMISSION, "audienceUsers": ids})
                else:
                    notifications.resolve(_notification_key(task["id"]))
            else:
                notifications.resolve(_notification_key(task["id"]))
            if permission:
                notifications.notify({**base, "key": _permission_key(task["id"]), "requiredPermission": permission})
            else:
                notifications.resolve(_permission_key(task["id"]))
        except Exception as err:  # noqa: BLE001
            if self.logger is not None:
                self.logger.warning("flows: notifying task %s: %s", task["id"], err)

    def _untell(self, task: Record) -> None:
        try:
            notifications = self.notifications() if self.notifications else None
            if notifications is not None:
                notifications.resolve(_notification_key(task["id"]))
                notifications.resolve(_permission_key(task["id"]))
        except Exception:  # noqa: BLE001 - a notification nobody sees is not a failure
            pass

    # -- the step -----------------------------------------------------------------------------------------------------------

    async def create_for_step(self, ctx: Any) -> Record:
        """Creates the task of a ``human.task`` step, once per visit (a resumed run finds the one it made)."""
        visit = ctx.visit or 1
        existing = await self.store.get_task_by_visit(ctx.run_id, ctx.node_id, visit)
        if existing is not None:
            return existing
        c = ctx.config
        actors: dict[str, Any] = {}
        if isinstance(c.get("actors"), dict):
            users = [str(x) for x in c["actors"].get("users") or [] if str(x).strip() != ""] if isinstance(c["actors"].get("users"), list) else []
            groups = [str(x) for x in c["actors"].get("groups") or [] if str(x).strip() != ""] if isinstance(c["actors"].get("groups"), list) else []
            if users:
                actors["users"] = users
            if groups:
                actors["groups"] = groups
            if isinstance(c["actors"].get("permission"), str) and c["actors"]["permission"].strip() != "":
                actors["permission"] = c["actors"]["permission"].strip()
        rendered = validate_actors(actors, "actors")
        if rendered or actors_empty(actors):
            raise FlowsError(400, "invalid_actors", rendered[0]["message"] if rendered else "the task has nobody to act: its actors rendered to nothing")
        now = ctx.now()
        due = parse_duration(c["due"]) if isinstance(c.get("due"), str) and c["due"] else None
        remind = parse_duration(c["remind"]) if isinstance(c.get("remind"), str) and c["remind"] else None

        def iso(ms: float) -> str:
            moment = datetime.fromtimestamp(ms / 1000, tz=timezone.utc)
            return moment.strftime("%Y-%m-%dT%H:%M:%S.") + f"{moment.microsecond // 1000:03d}Z"

        base_ms = now.timestamp() * 1000
        due_at = iso(base_ms + due) if due is not None else None
        remind_at = iso(base_ms + remind) if remind is not None and (due is None or remind < due) else None
        task: Record = {
            "id": str(uuid.uuid4()), "runId": ctx.run_id, "flowId": ctx.flow["id"], "flowName": ctx.flow["name"], "nodeId": ctx.node_id, "visit": visit,
            "title": _text(c.get("title"), 200) or "A task", "description": _text(c.get("description"), 2000), "form": c["form"] if isinstance(c.get("form"), list) else [],
            "outcomes": outcomes_of(c), "actors": actors, "status": "open", "claimedBy": None, "claimedAt": None, "completedBy": None, "completedAt": None, "outcome": None,
            "values": None, "comment": None, "dueAt": due_at, "remindAt": remind_at, "createdAt": iso(base_ms),
        }
        if not await self.store.insert_task(task):
            return await self.store.get_task_by_visit(ctx.run_id, ctx.node_id, visit)  # type: ignore[return-value]
        await self._tell(task)
        await self._emit("flow:task-created", task, actors=task["actors"], dueAt=task["dueAt"])
        return task

    # -- the API ------------------------------------------------------------------------------------------------------------

    async def list(self, caller: Any, query: Optional[dict[str, Any]] = None) -> Record:
        query = query or {}
        self._require(caller, TASKS_PERMISSION)
        everyone = query.get("scope") == "all"
        if everyone:
            self._require(caller, ADMIN)
        statuses = [x.strip() for x in (query["status"] if isinstance(query.get("status"), str) and query["status"] else "open").split(",") if x.strip()]
        for st in statuses:
            if st not in ("open", "completed", "cancelled", "expired"):
                raise FlowsError.invalid_field("status", "status must be open, completed, cancelled or expired")
        return await self.store.list_tasks(statuses, query["flow"] if isinstance(query.get("flow"), str) and query["flow"] else None,
                                           query["run"] if isinstance(query.get("run"), str) and query["run"] else None, None if everyone else await self._mine_of(caller), self._paging(query),
                                           now=self._now())

    async def count(self, caller: Any) -> Record:
        self._require(caller, TASKS_PERMISSION)
        counted = await self.store.count_tasks(await self._mine_of(caller), self._now())
        return {"open": counted["open"], "claimedByMe": counted["claimedByMe"]}

    async def count_actable(self, caller: Any) -> int:
        """The open tasks the caller may act on: those nobody else claimed (what My work counts)."""
        self._require(caller, TASKS_PERMISSION)
        counted = await self.store.count_tasks(await self._mine_of(caller), self._now())
        return counted["open"] - counted["claimedByOthers"]

    async def _load(self, task_id: str) -> Record:
        task = await self.store.get_task(task_id)
        if task is None:
            raise FlowsError.not_found("task")
        return task

    async def get(self, caller: Any, task_id: str) -> Record:
        self._require(caller, TASKS_PERMISSION)
        task = await self._load(task_id)
        if not caller.can(ADMIN) and not await self._can_act(caller, task):
            raise FlowsError.not_found("task")
        # A read never writes: an open task past its due time reads as expired (the sweep or an action makes it so in the store)
        if task["status"] == "open" and task["dueAt"] and task["dueAt"] <= self._now():
            return {**task, "status": "expired"}
        return task

    async def _open_or_expire(self, task: Record) -> None:
        """An open task whose due time passed is expired first (the worker's transition) and then refused: 409 ``task_closed``, status ``expired``."""
        if task["status"] != "open":
            raise FlowsError.task_closed(task["status"])
        if task["dueAt"] and task["dueAt"] <= self._now():
            await self._expire(task)
            raise FlowsError.task_closed("expired")

    async def _actable(self, caller: Any, task_id: str) -> Record:
        self._require(caller, TASKS_PERMISSION)
        task = await self._load(task_id)
        if not await self._can_act(caller, task):
            raise FlowsError.not_an_actor()
        await self._open_or_expire(task)
        return task

    async def claim(self, caller: Any, task_id: str) -> Record:
        task = await self._actable(caller, task_id)
        who = self._who(caller)
        if not await self.store.claim_task(task_id, who, self._now()):
            now = await self._load(task_id)
            raise FlowsError.task_closed(now["status"]) if now["status"] != "open" else FlowsError.task_claimed((now["claimedBy"] or {}).get("name", "someone"))
        claimed = await self._load(task_id)
        await self._audit("flows.task.claim", caller, task, f"Claimed the task {task['title']}")
        await self._emit("flow:task-claimed", claimed, claimedBy=who)
        return claimed

    async def release(self, caller: Any, task_id: str) -> Record:
        self._require(caller, TASKS_PERMISSION)
        task = await self._load(task_id)
        await self._open_or_expire(task)
        admin = caller.can(ADMIN)
        if not admin and (task["claimedBy"] or {}).get("id") != self._who(caller)["id"]:
            raise FlowsError.task_claimed(task["claimedBy"]["name"]) if task["claimedBy"] else FlowsError.not_an_actor()
        if not await self.store.release_task(task_id, None if admin else self._who(caller)["id"]):
            raise FlowsError.task_claimed((task["claimedBy"] or {}).get("name", "nobody"))
        await self._audit("flows.task.release", caller, task, f"Released the task {task['title']}")
        return await self._load(task_id)

    async def complete(self, caller: Any, task_id: str, body: dict[str, Any]) -> Record:
        task = await self._actable(caller, task_id)
        who = self._who(caller)
        if task["claimedBy"] and task["claimedBy"]["id"] != who["id"]:
            raise FlowsError.task_claimed(task["claimedBy"]["name"])
        now = self._now()
        outcome = body.get("outcome") if isinstance(body.get("outcome"), str) else ""
        if not any(o["name"] == outcome for o in task["outcomes"]):
            raise FlowsError.invalid_input("outcome", f"outcome must be one of {', '.join(o['name'] for o in task['outcomes'])}")
        values: Optional[dict[str, Any]] = None
        if task["form"] or body.get("values") is not None:
            try:
                values = check_parameter_values(task["form"], body.get("values"))
            except ParameterValuesError as err:
                raise FlowsError.invalid_input(f"values.{err.field}" if err.field else "values", str(err)) from None
        if body.get("comment") is not None and not isinstance(body["comment"], str):
            raise FlowsError.invalid_input("comment", "comment must be text")
        comment = _text(body.get("comment"), 4000)
        if not await self.store.complete_task(task_id, who, {"outcome": outcome, "values": values, "comment": comment}, now):
            current = await self._load(task_id)
            raise FlowsError.task_closed(current["status"]) if current["status"] != "open" else FlowsError.task_claimed((current["claimedBy"] or {}).get("name", "someone"))
        done = await self._load(task_id)
        self._untell(done)
        await self._audit("flows.task.complete", caller, done, f"Completed the task {done['title']}: {outcome}", {"outcome": outcome})
        await self._emit("flow:task-completed", done, outcome=outcome, completedBy=who)
        delivered = await self.signal(task["runId"], task["nodeId"], task["visit"], {"port": outcome, "output": {"outcome": outcome, "values": values, "comment": comment, "completedBy": who, "completedAt": now}})
        if not delivered and self.logger is not None:
            self.logger.info("flows: the run %s was not waiting for the task %s any more", task["runId"], task["id"])
        return done

    async def reassign(self, caller: Any, task_id: str, body: dict[str, Any]) -> Record:
        self._require(caller, TASKS_PERMISSION)
        self._require(caller, ADMIN)
        task = await self._load(task_id)
        await self._open_or_expire(task)
        issues = validate_actors(body.get("actors"), "actors")
        if issues:
            raise FlowsError.invalid_input(issues[0]["field"], issues[0]["message"])
        actors = body["actors"]
        if actors_empty(actors):
            raise FlowsError.invalid_input("actors", "name at least one user, group or permission")
        if not await self.store.reassign_task(task_id, actors):
            raise FlowsError.task_closed("closed")
        updated = await self._load(task_id)
        await self._tell(updated)
        await self._audit("flows.task.reassign", caller, updated, f"Reassigned the task {updated['title']}", {"actors": actors})
        return updated

    async def cancel(self, caller: Any, task_id: str) -> Record:
        self._require(caller, TASKS_PERMISSION)
        self._require(caller, ADMIN)
        task = await self._load(task_id)
        await self._open_or_expire(task)
        if not await self.store.close_task(task_id, "cancelled", self._now()):
            raise FlowsError.task_closed("closed")
        closed = await self._load(task_id)
        self._untell(closed)
        await self._audit("flows.task.cancel", caller, closed, f"Cancelled the task {closed['title']}")
        await self._emit("flow:task-cancelled", closed)
        # The run that waits for it fails the step: its on_error decides
        await self.signal(task["runId"], task["nodeId"], task["visit"], {"port": "error", "error": {"code": "task_cancelled", "message": f"the task {task['title']} was cancelled"}})
        return closed

    # -- the sweep and the end of runs --------------------------------------------------------------------------------------

    async def _expire(self, task: Record) -> None:
        if not await self.store.close_task(task["id"], "expired", self._now()):
            return
        self._untell(task)
        await self._emit("flow:task-expired", task, dueAt=task["dueAt"])
        # The run leaves by ``timeout`` on its own clock; nothing to signal

    async def sweep(self) -> Record:
        """Expires the tasks whose due time passed and sends the reminders that are due."""
        now = self._now()
        due = await self.store.due_tasks(now, 100)
        for task in due:
            await self._expire(task)
        remind = await self.store.remindable_tasks(now, 100)
        for task in remind:
            await self._tell(task, True)
            await self.store.clear_remind(task["id"])
        return {"expired": len(due), "reminded": len(remind)}

    async def cancel_for_run(self, run_id: str) -> int:
        """A run ended (completed, failed, cancelled, timed out): its open tasks are cancelled."""
        # A task whose due time passed ended by expiring, not by the run's end
        await self.sweep()
        closed = await self.store.close_tasks_of_run(run_id, self._now())
        for task in closed:
            self._untell(task)
            await self._emit("flow:task-cancelled", task, reason="run_ended")
        return len(closed)
