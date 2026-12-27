"""The events the tasks plugin publishes (its event catalog entries; source ``tasks``).  The audience is declared ``authenticated`` and every
publish narrows it to the accounts that can see the project (a list of user ids per event), so a person outside a private project never
receives its events."""

from __future__ import annotations

from typing import Any

from qodalis_cli_server_abstractions import CliEventDeclaration, event_fields

__all__ = ["TASKS_EVENTS"]

_FIELDS = event_fields({
    "projectId": "string",
    "projectKey": "string",
    "ref": "string",
    "taskId": "string",
    "actor": "object",
    "version": "integer",
    "fromStatusId": "string",
    "toStatusId": "string",
    "fromCategory": "string",
    "toCategory": "string",
    "fields": {"type": "array", "description": "The names of the fields that changed, never their values"},
    "commentId": "string",
    "commentAction": "string",
})

_SAMPLE: dict[str, Any] = {"projectId": "p1", "projectKey": "RB", "ref": "RB-42", "taskId": "t1", "actor": {"id": "u1", "name": "ann"}, "version": 3}


def _event(type_: str, description: str, sample: dict[str, Any], schema: dict[str, Any] = _FIELDS) -> CliEventDeclaration:
    return CliEventDeclaration(type_, description, "Tasks", audience="authenticated", sample=sample, schema=schema)


TASKS_EVENTS: list[CliEventDeclaration] = [
    _event("task:created", "A task was created", _SAMPLE),
    _event("task:updated", "A task was changed (the names of the fields, not their values)", {**_SAMPLE, "fields": ["title", "priority"]}),
    _event("task:moved", "A task changed status or place on the board (every status change is a move: the move route, an update, a bulk change, a status deleted with its tasks moved)",
           {**_SAMPLE, "fields": ["status"], "fromStatusId": "s1", "toStatusId": "s2", "fromCategory": "todo", "toCategory": "active"}),
    _event("task:deleted", "A task was deleted", _SAMPLE),
    _event("task:commented", "A comment was added, edited or deleted on a task", _SAMPLE),
    _event("task:mentions-read", "A person read their unread mentions (their My work count changed); sent to that person only",
           {"actor": {"id": "u1", "name": "ann"}, "marked": 3}, event_fields({"actor": "object", "marked": "integer"})),
    _event("task:project-changed", "A project, its members, workflow or labels changed", {"projectId": "p1", "projectKey": "RB", "actor": {"id": "u1", "name": "ann"}, "version": 2, "fields": ["members"]}),
]
