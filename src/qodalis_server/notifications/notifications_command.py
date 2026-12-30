"""``notifications``: the caller's system notifications from the terminal.  ``list [--unread] [--severity s]``,
``read <id>|--all``, ``clear <id> [--all]`` (``--all`` clears it for everyone and needs ``notifications:manage``).
Ids may be shortened to a unique prefix, or given as the notification's key."""

from __future__ import annotations

import asyncio
from typing import Any, Callable, Optional, Union

from qodalis_server_abstractions import (
    QD_NOTIFICATIONS_MANAGE_PERMISSION,
    CliCommandParameterDescriptor,
    CliCommandProcessor,
    CliOutput,
    CliProcessCommand,
    ICliCommandProcessor,
    col,
    get_positionals,
)

from .qd_notification_service import QdNotificationService, QdNotificationViewer

#: The viewer of the command's caller (the server decides: the signed-in user, or everyone on an open server).
QdNotificationViewerResolver = Callable[[], QdNotificationViewer]

_SEVERITY_MARK = {"info": "i", "warning": "!", "error": "x"}


def _flag(command: CliProcessCommand, name: str) -> bool:
    value = (command.args or {}).get(name)
    return value is True or value == "true"


def format_notification_line(n: dict[str, Any]) -> str:
    """One notification as a line: ``* ! 2026-11-26 10:00  Restart required  (n_ab12…)``."""
    when = str(n.get("updatedAt", "")).replace("T", " ")[:16]
    return f"{' ' if n.get('read') else '*'} {_SEVERITY_MARK.get(n.get('severity', ''), ' ')} {when}  {n['title']}  ({n['id']})"


def _find(service: QdNotificationService, viewer: QdNotificationViewer, ref: str) -> Union[dict[str, Any], str]:
    """A notification by its id, a unique id prefix or its key; the error text otherwise."""
    exact = service.find(viewer, ref)
    if exact is not None:
        return exact
    matches = [n for n in service.list(viewer)["items"] if n["id"].startswith(ref) or n["key"] == ref]
    if len(matches) == 1:
        return matches[0]
    if matches:
        return f"Error: {ref} matches {len(matches)} notifications; use the full id"
    return f"Error: notification not found: {ref}"


class _NotificationsSubcommand(CliCommandProcessor):
    def __init__(self, service: QdNotificationService, viewer: QdNotificationViewerResolver) -> None:
        self.service = service
        self.viewer = viewer


class NotificationsListProcessor(_NotificationsSubcommand):
    command = "list"
    description = "Lists your notifications, newest first (* unread)"
    parameters = [
        CliCommandParameterDescriptor("unread", "Only the unread ones", False, "boolean"),
        CliCommandParameterDescriptor("severity", "Only info, warning or error", False, "string"),
    ]

    async def handle_output(self, command: CliProcessCommand, out: CliOutput) -> None:
        """Output v2: an info line (count, unread), a table State (status unread/read), Severity (status), Updated
        (datetime), Title, Message, ID (code); each row opens ``notifications read <id>``; action Mark all read."""
        unread = _flag(command, "unread")
        severity = (command.args or {}).get("severity")
        result = self.service.list(self.viewer(), unread=unread, severity=severity if isinstance(severity, str) else None)
        items = result["items"]
        if not items:
            return out.info("No unread notifications." if unread else "No notifications.")
        out.info(f"{len(items)} notification(s), {result['unreadCount']} unread")
        out.table(
            [["read" if n.get("read") else "unread", n.get("severity"), n.get("updatedAt"), n["title"],
              n.get("message") or "", n["id"]] for n in items],
            [
                col.status("State", {"unread": "accent", "read": "muted"}),
                col.status("Severity", {"info": "info", "warning": "warning", "error": "error"}),
                col.datetime("Updated"),
                col.text("Title"),
                col.text("Message"),
                col.code("ID"),
            ],
            row_command=[f"notifications read {n['id']}" for n in items],
        )
        if result["unreadCount"] > 0:
            out.actions([{"label": "Mark all read", "command": "notifications read --all"}])


class NotificationsReadProcessor(_NotificationsSubcommand):
    command = "read"
    description = "Marks a notification read (notifications read <id>), or all of them (--all)"
    parameters = [CliCommandParameterDescriptor("all", "Mark every notification read", False, "boolean")]

    async def handle_output(self, command: CliProcessCommand, out: CliOutput) -> int:
        """Output v2: a success text."""
        viewer = self.viewer()
        if _flag(command, "all"):
            out.success(f"Marked {self.service.mark_all_read(viewer)} notification(s) read.")
            return 0
        positionals = get_positionals(command)
        if not positionals:
            out.error("Error: usage: notifications read <id> | notifications read --all")
            return 1
        found = _find(self.service, viewer, positionals[0])
        if isinstance(found, str):
            out.error(found)
            return 1
        self.service.mark_read(viewer, found["id"])
        out.success(f"Read: {found['title']}")
        return 0


class NotificationsClearProcessor(_NotificationsSubcommand):
    command = "clear"
    destructive = True
    description = (
        f"Dismisses a notification for you (notifications clear <id>); --all clears it for everyone "
        f"({QD_NOTIFICATIONS_MANAGE_PERMISSION})"
    )
    value_required: Optional[bool] = True
    parameters = [
        CliCommandParameterDescriptor("all", f"Clear it for every user ({QD_NOTIFICATIONS_MANAGE_PERMISSION})", False, "boolean"),
    ]

    async def handle_output(self, command: CliProcessCommand, out: CliOutput) -> int:
        """Output v2: a success text."""

        def fail(text: str) -> int:
            out.error(text)
            return 1

        viewer = self.viewer()
        positionals = get_positionals(command)
        if not positionals:
            return fail("Error: usage: notifications clear <id> [--all]")
        everyone = _flag(command, "all")
        if everyone and not viewer.can(QD_NOTIFICATIONS_MANAGE_PERMISSION):
            return fail(f"Error: forbidden: missing permission {QD_NOTIFICATIONS_MANAGE_PERMISSION}")
        found = _find(self.service, viewer, positionals[0])
        if isinstance(found, str):
            return fail(found)
        if everyone:
            self.service.clear(viewer, found["id"])
            out.success(f"Cleared for everyone: {found['title']}")
            return 0
        self.service.dismiss(viewer, found["id"])
        out.success(f"Dismissed: {found['title']}")
        return 0


class CliNotificationsCommandProcessor(CliCommandProcessor):
    """``notifications``: the caller's system notifications (see the module's docstring); no permission needed, each
    caller sees their own."""

    command = "notifications"
    description = "System notifications: updates, restarts, plugin problems, security warnings"
    module = "notifications"
    icon = "🔔"

    def __init__(self, service: QdNotificationService, viewer: QdNotificationViewerResolver) -> None:
        self._list = NotificationsListProcessor(service, viewer)
        self._processors: list[ICliCommandProcessor] = [
            self._list, NotificationsReadProcessor(service, viewer), NotificationsClearProcessor(service, viewer),
        ]

    @property
    def processors(self) -> list[ICliCommandProcessor]:
        return self._processors

    @property
    def parameters(self) -> list[Any]:
        return self._list.parameters

    async def handle_output(self, command: CliProcessCommand, out: CliOutput) -> None:
        return await self._list.handle_output(command, out)
