"""The step ``human.task`` (contract section 7c): creates a task for people and waits for it to be completed."""

from __future__ import annotations

from typing import Any

from qodalis_cli_server_abstractions import FlowStepType, FlowStepWait

from .model import task_ports

__all__ = ["create_task_step"]


def create_task_step(tasks: Any) -> FlowStepType:
    async def execute(ctx: Any) -> Any:
        task = await tasks.create_for_step(ctx)
        note = {"taskId": task["id"], "title": task["title"], "actors": task["actors"]}
        return FlowStepWait(signal=True, until=task["dueAt"], note=note) if task["dueAt"] else FlowStepWait(signal=True, note=note)

    return FlowStepType(
        type="human.task", title="Ask a person", group="People", icon="🙋",
        description="Creates a task for people (users, groups or a permission) and waits until one of them completes it; the run leaves by the port of the outcome they choose.",
        ports=lambda config: task_ports(config),
        config_schema={"type": "object", "properties": {
            "title": {"type": "string", "title": "Title", "description": "What the person is asked; a template"},
            "description": {"type": "string", "format": "multiline", "title": "Description", "description": "Details, a template"},
            "actors": {"type": "object", "title": "Who may act", "description": "users (ids or names), groups (roles of the users plugin) and permission; each text may be a template",
                       "properties": {"users": {"type": "array", "items": {"type": "string"}}, "groups": {"type": "array", "items": {"type": "string"}}, "permission": {"type": "string", "format": "permission"}}},
            "form": {"type": "array", "title": "Form", "description": "What the person fills in: a parameter list", "items": {"type": "object", "additionalProperties": True}},
            "outcomes": {"type": "array", "title": "Outcomes", "description": "The buttons: name, title, style (default: approve, reject)", "items": {"type": "object", "additionalProperties": True}},
            "due": {"type": "string", "format": "duration", "title": "Due", "description": "After this the task expires and the run leaves by the port timeout (at most 30 days)"},
            "remind": {"type": "string", "format": "duration", "title": "Remind after", "description": "A reminder notification to the actors"},
        }, "required": ["title"]},
        output_schema={"type": "object", "properties": {"outcome": {"type": "string"}, "values": {"type": "object"}, "comment": {"type": "string"}, "completedBy": {"type": "object"}, "completedAt": {"type": "string"}}},
        execute=execute)
