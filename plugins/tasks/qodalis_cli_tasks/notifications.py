"""What the plugin tells people (spec section 10), through the server's notifications service (the Console's bell).  The rules are plain
functions of what happened; the :class:`TasksNotifier` only looks who may see the project at the moment of sending and publishes.

A situation (``NotifySituation``) is a dict with the camelCase keys of the Node interface: ``actorId``, ``assigned``, ``mentioned``,
``commentAudience``, ``statusAudience``, ``due``, ``overdue`` (lists of account ids) and the two callables ``canSee(user_id)`` and
``enabled(kind)``.  Content (``NotifyContent``) is a dict with ``ref``, ``taskId``, ``projectKey``, ``taskTitle`` and optionally ``actorName``,
``excerpt``, ``statusName``, ``dueAt``."""

from __future__ import annotations

import re
from typing import Any, Awaitable, Callable, Mapping, Optional, Sequence

from qodalis_cli_server_abstractions.config.config_types import has_cli_permission

from .model import TASKS_PERMISSIONS, can_see_project

__all__ = [
    "DEFAULT_NOTIFY_SETTINGS",
    "NOTIFY_KINDS",
    "REMINDERS_KEY_PREFIX",
    "TasksNotifier",
    "bulk_notification_input",
    "notification_input",
    "plan_notifications",
    "reminder_digest_input",
    "reminder_key",
    "task_link",
]

#: The kinds, in the order of precedence: a person named by two of them in one write gets the first only.
NOTIFY_KINDS = ("assigned", "mentioned", "comment", "status", "due", "overdue")

#: Per kind: whether the plugin sends it.
DEFAULT_NOTIFY_SETTINGS = {"assigned": True, "mentioned": True, "comment": True, "status": True, "due": True, "overdue": True}

_NAMED = {"assigned": "assigned", "mentioned": "mentioned", "comment": "commentAudience", "status": "statusAudience", "due": "due", "overdue": "overdue"}


def plan_notifications(s: Mapping[str, Any]) -> list[dict[str, str]]:
    """Who is told what.  Never the actor, never an account that cannot see the project, never a kind that is switched off; one notification
    per person (the first of :data:`NOTIFY_KINDS` that names them), people in the order they were named.  Entries are ``{userId, kind}``."""
    taken: set[str] = set()
    out: list[dict[str, str]] = []
    actor = s.get("actorId")
    can_see = s["canSee"]
    enabled = s["enabled"]
    for kind in NOTIFY_KINDS:
        named = s.get(_NAMED[kind])
        if not named or not enabled(kind):
            continue
        for user_id in named:
            if not user_id or user_id in taken or user_id == actor or not can_see(user_id):
                continue
            taken.add(user_id)
            out.append({"userId": user_id, "kind": kind})
    return out


def _clip(text: str, max_length: int) -> str:
    plain = re.sub(r"\s+", " ", text).strip()
    return f"{plain[: max_length - 1]}…" if len(plain) > max_length else plain


def task_link(ref: str) -> str:
    """The Console path of a task."""
    return f"/x/tasks?task={ref}"


def notification_input(kind: str, user_id: str, c: Mapping[str, Any], token: str) -> dict[str, Any]:
    """The notification of one kind for one person.  The key names the situation (kind, task, person and what happened: the version of the
    task, the comment, the due day), so telling the same thing twice changes nothing and each new event is a new notification.  Texts are
    English: the server's notifications carry no translations."""
    who = c.get("actorName") or "Someone"
    day = c["dueAt"][:10] if c.get("dueAt") else ""
    ref, title, excerpt = c["ref"], c["taskTitle"], c.get("excerpt")
    text = {
        "assigned": (f"{who} assigned {ref} to you", title),
        "mentioned": (f"{who} mentioned you in {ref}", _clip(excerpt, 300) if excerpt else title),
        "comment": (f"{who} commented on {ref}", _clip(excerpt, 300) if excerpt else title),
        "status": (f"{who} moved {ref} to {c.get('statusName') or 'another status'}", title),
        "due": (f"{ref} is due tomorrow", title),
        "overdue": (f"{ref} is overdue", f"{title} (was due {day})" if day else title),
    }
    head, message = text[kind]
    return {
        "key": f"tasks.{kind}:{c['taskId']}:{user_id}:{token}",
        "kind": f"tasks.{kind}",
        "severity": "warning" if kind == "overdue" else "info",
        "title": _clip(head, 200),
        "message": _clip(message, 2000),
        "link": task_link(ref),
        "audienceUsers": [user_id],
        "data": {"ref": ref, "taskId": c["taskId"], "projectKey": c["projectKey"], "kind": kind},
    }


def _plural(n: int, one: str, many: str) -> str:
    return f"{n} {one if n == 1 else many}"


_FIRST_REFS = 5


def _refs_text(tasks: Sequence[Mapping[str, Any]]) -> str:
    """``RB-1 Fix the login; RB-4 Docs; and 3 more``"""
    shown = [f"{t['ref']} {t['title']}" for t in tasks[:_FIRST_REFS]]
    return "; ".join(shown) + f"; and {len(tasks) - len(shown)} more" if len(tasks) > len(shown) else "; ".join(shown)


def bulk_notification_input(kind: str, user_id: str, tasks: Sequence[Mapping[str, Any]], who: str, request_id: str, status_name: Optional[str] = None) -> dict[str, Any]:
    """One notification for a person about several tasks of one request (a bulk change): "ann assigned you 12 tasks", with the first refs.
    The key names the request, so each bulk request is its own notification.  ``tasks`` are ``{ref, taskId, title}``."""
    n = len(tasks)
    title = {
        "assigned": f"{who} assigned you {_plural(n, 'task', 'tasks')}",
        "mentioned": f"{who} mentioned you in {_plural(n, 'task', 'tasks')}",
        "comment": f"{who} commented on {_plural(n, 'task', 'tasks')}",
        "status": f"{who} moved {_plural(n, 'task', 'tasks')} to {status_name}" if status_name else f"{who} changed the status of {_plural(n, 'task', 'tasks')}",
        "due": f"{_plural(n, 'task is', 'tasks are')} due tomorrow",
        "overdue": f"{_plural(n, 'task is', 'tasks are')} overdue",
    }
    return {
        "key": f"tasks.{kind}:bulk:{user_id}:{request_id}",
        "kind": f"tasks.{kind}",
        "severity": "info",
        "title": _clip(title[kind], 200),
        "message": _clip(_refs_text(tasks), 2000),
        "link": "/x/tasks",
        "audienceUsers": [user_id],
        "data": {"kind": kind, "count": n, "refs": [t["ref"] for t in tasks[:20]]},
    }


#: The key prefix of the digests; the digest of a person and a day is ``tasks.reminders:<userId>:<day>``.
REMINDERS_KEY_PREFIX = "tasks.reminders:"


def reminder_key(user_id: str, day: str) -> str:
    return f"{REMINDERS_KEY_PREFIX}{user_id}:{day}"


def reminder_digest_input(user_id: str, day: str, digest: Mapping[str, Sequence[Mapping[str, Any]]]) -> dict[str, Any]:
    """The daily digest of one person: "2 tasks are due tomorrow, 1 is overdue", linking to My work.  ``digest`` is ``{due, overdue}``, lists
    of ``{ref, taskId, title}``."""
    due, overdue = list(digest.get("due") or []), list(digest.get("overdue") or [])
    parts: list[str] = []
    if due:
        parts.append(f"{_plural(len(due), 'task is', 'tasks are')} due tomorrow")
    if overdue:
        parts.append(f"{len(overdue)} {'is' if len(overdue) == 1 else 'are'} overdue" if due else f"{_plural(len(overdue), 'task is', 'tasks are')} overdue")
    lines = ([f"Overdue: {_refs_text(overdue)}"] if overdue else []) + ([f"Due tomorrow: {_refs_text(due)}"] if due else [])
    return {
        "key": reminder_key(user_id, day),
        "kind": "tasks.reminders",
        "severity": "warning" if overdue else "info",
        "title": _clip(", ".join(parts), 200),
        "message": _clip(". ".join(lines), 2000),
        "link": "/x/tasks",
        "audienceUsers": [user_id],
        "data": {"day": day, "due": len(due), "overdue": len(overdue), "refs": [t["ref"] for t in [*overdue, *due][:20]]},
    }


class _Available:
    """``bool(notifier.available)`` and ``notifier.available()`` both answer whether the notifications service is there."""

    def __init__(self, fn: Callable[[], Any]) -> None:
        self._fn = fn

    def __bool__(self) -> bool:
        return bool(self._fn())

    def __call__(self) -> bool:
        return bool(self._fn())


class TasksNotifier:
    """Plans what :func:`plan_notifications` says for the people who can see the project when it is sent, and sends it, each notification in its
    own guard.  ``notifications()`` answers the server's ``ICliNotifications`` (or None), ``users()`` the cached directory (list of
    ``{id, name, disabled, groups, permissions}``; async), ``settings()`` the per-kind switches."""

    def __init__(
        self,
        notifications: Callable[[], Any],
        users: Callable[[], Awaitable[list[dict[str, Any]]]],
        settings: Callable[[], Mapping[str, bool]],
        logger: Any = None,
    ) -> None:
        self._notifications = notifications
        self._users = users
        self._settings = settings
        self._logger = logger

    @property
    def available(self) -> _Available:
        return _Available(self._notifications)

    def enabled(self, kind: str) -> bool:
        """Whether the plugin sends this kind (its setting)."""
        return self._settings().get(kind) is not False

    async def directory(self) -> dict[str, dict[str, Any]]:
        """The accounts by id (read once for many plans)."""
        return {u["id"]: u for u in await self._users()}

    async def plan(self, project: Mapping[str, Any], members: Sequence[Mapping[str, Any]], base: Mapping[str, Any], users: Optional[Mapping[str, Mapping[str, Any]]] = None) -> list[dict[str, str]]:
        """Who is told what (never the actor, never an account that cannot see the project now, never a kind that is switched off).  ``project``
        and ``members`` are read by the caller just before.  ``users`` is the directory when the caller already has it."""
        named = [x for key in ("assigned", "mentioned", "commentAudience", "statusAudience", "due", "overdue") for x in (base.get(key) or [])]
        if not named:
            return []
        known = users if users is not None else await self.directory()
        visible: dict[str, bool] = {}

        def can_see(user_id: str) -> bool:
            if user_id not in visible:
                user = known.get(user_id)
                perms = (user or {}).get("permissions")
                visible[user_id] = bool(user) and not user.get("disabled") and can_see_project(  # type: ignore[union-attr]
                    project, members,
                    {"userId": user["id"], "groups": user.get("groups") or [], "use": has_cli_permission(perms, TASKS_PERMISSIONS["use"]), "admin": has_cli_permission(perms, TASKS_PERMISSIONS["admin"])})  # type: ignore[index]
            return visible[user_id]

        return plan_notifications({**base, "canSee": can_see, "enabled": self.enabled})

    def send(self, input: Mapping[str, Any]) -> bool:  # noqa: A002
        """Sends one notification; a failure is logged and never stops the others.  True when it was sent."""
        try:
            service = self._notifications()
            if not service:
                return False
            service.notify(input)
            return True
        except Exception as err:  # noqa: BLE001 - one notification never stops the others
            self._warn(f"tasks: notifying {input.get('key')}: {err}")
            return False

    async def deliver(self, project: Mapping[str, Any], members: Sequence[Mapping[str, Any]], base: Mapping[str, Any], content: Mapping[str, Any], token: str) -> list[dict[str, str]]:
        """Plans and sends the notifications of one write; each in its own guard.  Returns the targets told; a failure is logged, never raised."""
        try:
            if not self.available:
                return []
            told: list[dict[str, str]] = []
            for t in await self.plan(project, members, base):
                if self.send(notification_input(t["kind"], t["userId"], content, token)):
                    told.append(t)
            return told
        except Exception as err:  # noqa: BLE001
            self._warn(f"tasks: notifying: {err}")
            return []

    def _warn(self, message: str) -> None:
        if self._logger is not None:
            try:
                self._logger.warning(message) if hasattr(self._logger, "warning") else self._logger.warn(message)
            except Exception:  # noqa: BLE001
                pass
