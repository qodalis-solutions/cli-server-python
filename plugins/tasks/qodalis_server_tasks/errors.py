"""An error of the tasks API: ``status`` is the HTTP status, ``code`` the ``error`` of the answer (``{error, message, field?}``),
``details`` the extra members the code carries (``task``, ``project``, ...), merged into the answer."""

from __future__ import annotations

from typing import Any, Optional

__all__ = ["TasksError"]


class TasksError(Exception):
    def __init__(self, status: int, code: str, message: str, field: Optional[str] = None, details: Optional[dict[str, Any]] = None) -> None:
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message
        self.field = field
        self.details = details

    def to_body(self) -> dict[str, Any]:
        """The JSON body of the answer."""
        body: dict[str, Any] = {"error": self.code, "message": self.message}
        if self.field:
            body["field"] = self.field
        if self.details:
            body.update(self.details)
        return body

    @staticmethod
    def forbidden(permission: str) -> "TasksError":
        """Signed in but without ``tasks:use``, or a role too low for a project the caller can see."""
        return TasksError(403, "forbidden", f"requires {permission}", None, {"permission": permission})

    @staticmethod
    def not_found() -> "TasksError":
        """What the caller may not see and what does not exist answer alike: the same body, whatever it was."""
        return TasksError(404, "not_found", "not found")

    @staticmethod
    def invalid_field(field: str, message: str) -> "TasksError":
        return TasksError(400, "invalid_field", message, field)

    @staticmethod
    def invalid_request(message: str) -> "TasksError":
        return TasksError(400, "invalid_request", message)

    @staticmethod
    def conflict(details: dict[str, Any]) -> "TasksError":
        return TasksError(409, "conflict", "it was changed by someone else", None, details)

    @staticmethod
    def status_gone() -> "TasksError":
        """A task was written into a status that was deleted meanwhile."""
        return TasksError(409, "conflict", "the status was deleted meanwhile: pick another one", "statusId")

    @staticmethod
    def key_taken(key: str) -> "TasksError":
        return TasksError(409, "key_taken", f"the project key {key} is taken", "key")

    @staticmethod
    def name_taken(field: str, name: str) -> "TasksError":
        return TasksError(409, "name_taken", f"the name {name} is taken", field)

    @staticmethod
    def limit_reached(message: str) -> "TasksError":
        """A flow made as many tasks as it may in one run or in an hour."""
        return TasksError(429, "limit_reached", message)

    @staticmethod
    def archived() -> "TasksError":
        return TasksError(409, "project_archived", "the project is archived: unarchive it to change it")

    @staticmethod
    def last_of_category(code: str, message: str) -> "TasksError":
        return TasksError(409, "last_of_category", message, None, {"rule": code})
